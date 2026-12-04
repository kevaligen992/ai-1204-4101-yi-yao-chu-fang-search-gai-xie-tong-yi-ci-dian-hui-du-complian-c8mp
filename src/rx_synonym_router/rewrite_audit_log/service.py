"""End-to-end orchestrator wiring M1..M6 with persisted audit lineage and rollback reconciliation."""

from __future__ import annotations

import dataclasses
import uuid
from pathlib import Path
from typing import Any

from rx_synonym_router.core import LexiconDatabase, load_rx_policy, now_utc_iso
from rx_synonym_router.dosage_extractor.contracts import DosagePolicy
from rx_synonym_router.dosage_extractor.service import DosageExtractorService
from rx_synonym_router.generic_expander.contracts import ExpanderPolicy, ExpansionCandidate
from rx_synonym_router.generic_expander.service import GenericExpanderService
from rx_synonym_router.lexicon_release.contracts import LexiconVersionPayload, RollbackReceipt
from rx_synonym_router.lexicon_release.service import LexiconReleaseService
from rx_synonym_router.pharma_tokenizer.contracts import TokenizerPolicy
from rx_synonym_router.pharma_tokenizer.service import PharmaTokenizerService
from rx_synonym_router.query_tree_builder.contracts import BeamGuardConfig
from rx_synonym_router.query_tree_builder.service import QueryTreeBuilderService
from rx_synonym_router.review_release import (
    ReviewReleaseService,
    compute_control_digest,
    normalize_term_key,
)
from rx_synonym_router.review_release.contracts import CredentialCheckResult
from rx_synonym_router.rx_compliance_gate.contracts import ComplianceAction, CompliancePolicy
from rx_synonym_router.rx_compliance_gate.service import RxComplianceGateService

from .contracts import (
    AuditEventType,
    ModuleLineageStage,
    PipelineOutcome,
    RewriteReceipt,
    RollbackReconciliation,
    VersionLineageSummary,
)
from .lineage_ledger import LineageLedgerStore


def _action_to_event_type(action: ComplianceAction) -> AuditEventType:
    if action == ComplianceAction.BLOCK_CONTRABAND:
        return AuditEventType.BLOCK_EMBARGO_ISSUED
    if action == ComplianceAction.REQUIRE_RX_VERIFY:
        return AuditEventType.REWRITE_RX_GATED
    if action == ComplianceAction.DEFER_OOD_REVIEW:
        return AuditEventType.OOD_DEFERRED
    return AuditEventType.REWRITE_ALLOWED


class RewriteAuditOrchestrator:
    """Coordinates query tokenization, dosage parsing, lexicon canary resolution, compliance, AST, and audit."""

    def __init__(
        self,
        db: LexiconDatabase,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.db = db
        self.policy = policy if policy is not None else load_rx_policy()
        self.tokenizer = PharmaTokenizerService(
            policy=TokenizerPolicy.from_mapping(self.policy.get("tokenizer"))
        )
        self.dosage = DosageExtractorService(
            policy=DosagePolicy.from_mapping(self.policy.get("dosage"))
        )
        self.lexicon = LexiconReleaseService(db)
        self.expander = GenericExpanderService(
            policy=ExpanderPolicy.from_mapping(self.policy.get("expander"))
        )
        self.compliance = RxComplianceGateService(
            policy=CompliancePolicy.from_mapping(self.policy.get("compliance"))
        )
        self.tree_builder = QueryTreeBuilderService(
            config=BeamGuardConfig.from_mapping(self.policy.get("beam_rewriter"))
        )
        self.review_release = ReviewReleaseService(
            db, policy=self.policy.get("review_release")
        )
        # Vocabulary aliases for the M8 facade.
        self.credentials = self.review_release
        self.review = self.review_release
        self._ledger = LineageLedgerStore(db)
        self._sync_tokenizer_vocab()

    def _sync_tokenizer_vocab(self) -> None:
        for spec in self.lexicon.list_versions():
            terms = self.lexicon.collect_known_terms(spec.version_id)
            self.tokenizer.register_vocab_terms(terms)

    def _propagate_lexicon_published(self, payload: LexiconVersionPayload) -> LexiconVersionPayload:
        """Register vocab and durably invalidate review credentials bound to prior rule bases."""
        terms = self.lexicon.collect_known_terms(payload.spec.version_id)
        self.tokenizer.register_vocab_terms(terms)
        self.review_release.notify_policy_change(
            channel=payload.spec.channel,
            version_id=payload.spec.version_id,
            fingerprint=payload.spec.fingerprint,
            rules=payload.compliance_rules,
            reason_code="LEXICON_VERSION_PUBLISHED",
            operator="lexicon_release",
        )
        return payload

    def publish_lexicon(self, raw_payload: dict[str, Any]) -> LexiconVersionPayload:
        """Publish a new dictionary release, register its vocab, invalidate stale caches and credentials."""
        payload = self.lexicon.publish_from_dict(raw_payload)
        return self._propagate_lexicon_published(payload)

    def publish_lexicon_file(self, json_path: str | Path) -> LexiconVersionPayload:
        """Publish a dictionary release loaded from a JSON file."""
        payload = self.lexicon.publish_from_file(json_path)
        return self._propagate_lexicon_published(payload)

    def execute_rewrite(
        self,
        *,
        raw_query: str,
        user_id: str = "u-anonymous",
        channel: str | None = None,
        request_id: str | None = None,
        evaluated_at: str | None = None,
    ) -> PipelineOutcome:
        """Execute full 7-module pharmaceutical search query rewrite and persist audit receipt."""
        eff_channel = channel or str(self.policy.get("default_channel", "app_search"))
        eff_req_id = request_id or f"req-{uuid.uuid4().hex[:10]}"
        eff_time = evaluated_at or now_utc_iso()

        # Stage 1: Resolve active dictionary release for (channel, user_id, timestamp).
        resolution = self.lexicon.resolve_for_request(
            channel=eff_channel,
            user_id=user_id,
            evaluated_at=eff_time,
        )
        self.tokenizer.register_vocab_terms(self.lexicon.collect_known_terms(resolution.version_id))

        # Stage 2: NFKC normalization & offset-aligned tokenization (M1).
        normalized = self.tokenizer.tokenize(raw_query)

        # Stage 3: Dosage strength, pack count, and formulation extraction (M2).
        dosage_res = self.dosage.extract(normalized)

        # Stage 4: Order-independent canonical generic expansion with fingerprint-scoped cache (M4).
        expansion_res = self.expander.expand_for_resolution(resolution, dosage_res.residual_terms)

        # Stage 5: Priority-resolved compliance embargo & calibrated OOD rejection (M5).
        verdict = self.compliance.evaluate(
            resolution=resolution,
            normalized=normalized,
            dosage=dosage_res,
            expansion=expansion_res,
        )

        # Stage 5.5 (M8): close the manual-review loop. OOD-deferred surfaces are matched
        # against reusable adjudicated release credentials; the credential only opens the OOD
        # door and can never downgrade an effective BLOCK/Rx verdict from Stage 5.
        effective_verdict = verdict
        effective_expansion = expansion_res
        review_block: dict[str, Any] | None = None
        if verdict.action == ComplianceAction.DEFER_OOD_REVIEW:
            try:
                effective_expansion, effective_verdict, review_block = self._apply_review_release(
                    channel=eff_channel,
                    raw_query=raw_query,
                    request_id=eff_req_id,
                    user_id=user_id,
                    resolution=resolution,
                    expansion=expansion_res,
                    verdict=verdict,
                    evaluated_at=eff_time,
                )
            except Exception as exc:  # noqa: BLE001 - M8 is an add-on loop; never break the rewrite entry
                # Fail open to the native OOD deferral rather than failing the whole search request.
                review_block = {
                    "enabled": True,
                    "released": False,
                    "native_action": verdict.action.value,
                    "error": f"review_release_unavailable:{type(exc).__name__}:{exc}",
                    "review_tickets": [],
                    "checks": [],
                }

        # Stage 6: Beam-guarded Boolean/Boosted query rewrite tree compilation (M6).
        tree = self.tree_builder.build_tree(
            normalized=normalized,
            dosage=dosage_res,
            expansion=effective_expansion,
            verdict=effective_verdict,
        )

        matched_surface = {c.source_term for c in effective_expansion.candidates}
        if effective_verdict.winning_rule is not None:
            matched_surface.add(effective_verdict.winning_rule.term)
        if review_block and review_block.get("released"):
            for app in review_block.get("applications", []):
                matched_surface.add(str(app.get("term", "")))
                cred = app.get("credential") or {}
                matched_surface.add(str(cred.get("subject_term", "")))
        highlights = tuple(self.tokenizer.build_highlight_spans(normalized, matched_surface))

        # Stage 7: Persist tamper-evident multi-module lineage receipt (M7).
        lineage = (
            ModuleLineageStage(
                module_name="pharma_tokenizer",
                status="ok",
                summary={
                    "token_count": len(normalized.tokens),
                    "dropped_zero_width": normalized.dropped_zero_width_count,
                    "combining_folded": normalized.combining_folded_count,
                },
            ),
            ModuleLineageStage(
                module_name="dosage_extractor",
                status="ok",
                summary={
                    "spec_count": len(dosage_res.specs),
                    "route_hint": dosage_res.route_hint,
                    "formulations": [f.value for f in dosage_res.formulations],
                },
            ),
            ModuleLineageStage(
                module_name="lexicon_release",
                status="ok",
                summary={
                    "version_id": resolution.version_id,
                    "fingerprint": resolution.fingerprint,
                    "user_bucket": resolution.user_bucket,
                },
            ),
            ModuleLineageStage(
                module_name="generic_expander",
                status="cache_hit" if expansion_res.cache_hit else "computed",
                summary={
                    "candidate_count": len(expansion_res.candidates),
                    "matched_ratio": round(expansion_res.matched_ratio, 4),
                    "unknown_count": len(expansion_res.unknown_terms),
                },
            ),
            ModuleLineageStage(
                module_name="rx_compliance_gate",
                status=effective_verdict.action.value,
                summary={
                    "risk_category": effective_verdict.risk_category,
                    "matched_rules": len(effective_verdict.matched_rules),
                    "calibrated_confidence": round(effective_verdict.calibration.calibrated_confidence, 4),
                    "native_action": verdict.action.value,
                    "review_credential_ids": [
                        str(app.get("credential_id"))
                        for app in (review_block or {}).get("applications", [])
                        if app.get("credential_id")
                    ]
                    if review_block and review_block.get("released")
                    else [],
                    "review_scope_layers": [
                        str(app.get("matched_layer"))
                        for app in (review_block or {}).get("applications", [])
                        if app.get("matched_layer")
                    ]
                    if review_block and review_block.get("released")
                    else [],
                },
            ),
            ModuleLineageStage(
                module_name="query_tree_builder",
                status=tree.status,
                summary={
                    "expanded_terms": tree.total_expanded_terms,
                    "truncated": tree.truncated_by_guard,
                    "repeat_guard_triggers": tree.repeat_guard_triggers,
                },
            ),
        )

        receipt = self._ledger.append_receipt(
            request_id=eff_req_id,
            user_id=user_id,
            channel=eff_channel,
            event_type=_action_to_event_type(effective_verdict.action),
            raw_query=raw_query,
            normalized_query=normalized.normalized_text,
            lexicon_version_id=resolution.version_id,
            lexicon_fingerprint=resolution.fingerprint,
            compliance_action=effective_verdict.action.value,
            block_notice_code=effective_verdict.block_notice.notice_code if effective_verdict.block_notice else "",
            confidence_score=effective_verdict.calibration.calibrated_confidence,
            expanded_terms=effective_expansion.all_expanded_terms,
            dosage_keys=tuple(s.canonical_key for s in dosage_res.specs),
            query_dsl=tree.dsl,
            lineage=lineage,
        )

        return PipelineOutcome(
            request_id=eff_req_id,
            receipt=receipt,
            query_tree=tree.to_dict(),
            compliance=effective_verdict.to_dict(),
            dosage=dosage_res.to_dict(),
            expansion=effective_expansion.to_dict(),
            lexicon=resolution.to_dict(),
            highlights=highlights,
            review_release=review_block,
        )

    def _apply_review_release(
        self,
        *,
        channel: str,
        raw_query: str,
        request_id: str,
        user_id: str,
        resolution: CanaryResolution,
        expansion: ExpansionResult,
        verdict: ComplianceVerdict,
        evaluated_at: str,
    ) -> tuple[ExpansionResult, ComplianceVerdict, dict[str, Any]]:
        """Match OOD residual terms to credentials, enroll tickets, and build the released expansion.

        Returns the (possibly augmented) expansion, the effective verdict (ALLOW_OTC when at
        least one credential releases a term), and the structured M8 review block. Never
        raises on review-store failures: the search path must degrade to the native deferral.
        """
        basis = {
            "lexicon_version_id": resolution.version_id,
            "lexicon_fingerprint": resolution.fingerprint,
            "evaluated_at": evaluated_at,
        }
        ood_reasons = list(verdict.calibration.ood_reasons)
        checks: list[CredentialCheckResult] = []
        ticket_infos: list[dict[str, Any]] = []

        for term in expansion.unknown_terms:
            check = self.review_release.check_release(
                channel=channel,
                term=term,
                resolution=resolution,
                evaluated_at=evaluated_at,
                request_id=request_id,
            )
            checks.append(check)
            if not check.allowed and self.review_release.policy.auto_create_tickets_on_defer:
                ticket = self.review_release.ensure_pipeline_ticket(
                    subject_term=term,
                    channel=channel,
                    raw_query=raw_query,
                    request_id=request_id,
                    user_id=user_id,
                    context={
                        "ood_reasons": ood_reasons,
                        "calibrated_confidence": round(verdict.calibration.calibrated_confidence, 4),
                        "native_action": verdict.action.value,
                    },
                    basis=basis,
                    at=evaluated_at,
                )
                ticket_infos.append(
                    {
                        "term": term,
                        "ticket_id": ticket.ticket_id,
                        "ticket_status": ticket.status.value,
                        "reason_code": check.reason_code,
                    }
                )

        allowed_checks = [c for c in checks if c.allowed and c.credential is not None]
        if not allowed_checks:
            return expansion, verdict, {
                "enabled": self.review_release.policy.enabled,
                "released": False,
                "native_action": verdict.action.value,
                "review_tickets": ticket_infos,
                "checks": [c.to_dict() for c in checks],
            }

        # One synthetic concept candidate per distinct credential (a group credential may
        # cover several unknown terms in the same query; never duplicate the concept slot).
        candidates = list(expansion.candidates)
        bag: list[str] = list(expansion.all_expanded_terms)
        seen_bag = {t.lower() for t in bag}
        applications: list[dict[str, Any]] = []
        seen_credential_ids: set[str] = set()
        released_risk = "OTC_GENERAL"

        for check in allowed_checks:
            cred = check.credential  # type: ignore[assignment]
            if cred.credential_id in seen_credential_ids:
                continue
            seen_credential_ids.add(cred.credential_id)
            released_risk = cred.risk_class or released_risk
            canonical = cred.canonical_generic or cred.subject_term
            canonical_key = normalize_term_key(canonical)
            aliases = tuple(
                ct.term
                for ct in cred.coverage
                if ct.key != canonical_key and ct.term.strip()
            )
            candidate = ExpansionCandidate(
                source_term=check.term,
                canonical_generic=canonical,
                group_id=cred.group_id or f"rlc-concept-{cred.credential_id}",
                aliases=aliases,
                atc_code=cred.atc_code,
                otc_class=cred.risk_class if cred.risk_class in {"OTC_A", "OTC_B", "OTC"} else "OTC_B",
                match_confidence=1.0,
            )
            candidates.append(candidate)
            for expanded in (canonical, *aliases):
                if expanded.lower() not in seen_bag:
                    seen_bag.add(expanded.lower())
                    bag.append(expanded)
            applications.append(
                {
                    "term": check.term,
                    "term_key": check.term_key,
                    "subject_term": cred.subject_term,
                    "credential_id": cred.credential_id,
                    "credential_code": cred.credential_code,
                    "ticket_id": cred.ticket_id,
                    "matched_layer": cred.scope_layer,
                    "matched_key": check.matched_key,
                    "canonical_generic": canonical,
                    "group_id": cred.group_id,
                    "group_digest": cred.group_digest,
                    "credential_hash": cred.credential_hash,
                    "control_digest": cred.control_digest,
                    "credential": cred.to_dict(),
                    "check_receipt": check.audit_receipt.to_dict() if check.audit_receipt else None,
                }
            )

        effective_expansion = dataclasses.replace(
            expansion,
            candidates=tuple(candidates),
            all_expanded_terms=tuple(bag),
        )
        effective_verdict = dataclasses.replace(
            verdict,
            action=ComplianceAction.ALLOW_OTC,
            is_blocked=False,
            requires_rx_verification=False,
            risk_category=released_risk if released_risk in {
                "OTC_ANALGESIC", "OTC_GENERAL", "OTC_A", "OTC_B"
            } else "OTC_GENERAL",
        )
        review_block = {
            "enabled": True,
            "released": True,
            "native_action": verdict.action.value,
            "applications": applications,
            "review_tickets": ticket_infos,
            "checks": [c.to_dict() for c in checks],
        }
        return effective_expansion, effective_verdict, review_block

    # ------------------------------------------------------- M8 review facade
    def create_review_ticket(self, **kwargs: Any) -> Any:
        return self.review_release.create_ticket(**kwargs)

    def submit_review_decision(
        self,
        ticket_id: str,
        decision: str,
        *,
        reviewer: str = "reviewer",
        requested_scope: str | None = None,
        confirm_generic_group: bool = False,
        confirmed_canonical: str = "",
        confirmed_aliases: tuple[str, ...] | list[str] = (),
        risk_class: str = "",
        note: str = "",
        at: str | None = None,
    ) -> Any:
        """Enrich a review decision with the ticket-bound lexicon group and current rules."""
        ticket = self.review_release.get_ticket(ticket_id)
        group_evidence: Any = None
        rules: tuple[Any, ...] = ()
        basis: dict[str, Any] = dict(ticket.basis or {})
        version_id = basis.get("lexicon_version_id")
        if version_id:
            payload = self.lexicon.get_version(str(version_id))
            rules = payload.compliance_rules
            groups = self.expander.canonicalize_pairs(payload.synonym_pairs)
            target_keys = {normalize_term_key(ticket.subject_term)}
            if confirmed_canonical:
                target_keys.add(normalize_term_key(confirmed_canonical))
            for alias in confirmed_aliases:
                target_keys.add(normalize_term_key(alias))
            for group in groups:
                member_keys = {normalize_term_key(m) for m in group.members}
                if target_keys & member_keys or normalize_term_key(group.canonical_generic) in target_keys:
                    group_evidence = group
                    break
            basis["rules"] = rules
            basis["control_digest"] = compute_control_digest(
                lexicon_fingerprint=basis.get("lexicon_fingerprint", payload.spec.fingerprint),
                rules=rules,
            )
        return self.review_release.submit_decision(
            ticket_id,
            decision,
            reviewer=reviewer,
            requested_scope=requested_scope,
            confirm_generic_group=confirm_generic_group,
            confirmed_canonical=confirmed_canonical,
            confirmed_aliases=confirmed_aliases,
            risk_class=risk_class,
            note=note,
            group=group_evidence,
            rules=rules,
            basis=basis,
            at=at,
        )

    def review_verify(
        self,
        *,
        term: str,
        channel: str = "app_search",
        evaluated_at: str | None = None,
    ) -> Any:
        resolution = self.lexicon.resolve_for_request(
            channel=channel,
            user_id="u-review-verify",
            evaluated_at=evaluated_at or now_utc_iso(),
        )
        return self.review_release.check_release(
            channel=channel, term=term, resolution=resolution,
            evaluated_at=evaluated_at, record_usage=False,
        )

    def list_review_tickets(self, *, status: str | None = None, channel: str | None = None, limit: int = 50) -> Any:
        return self.review_release.list_tickets(status=status, channel=channel, limit=limit)

    def list_release_credentials(self, *, channel: str | None = None, status: str | None = None) -> Any:
        return self.review_release.list_credentials(channel=channel, status=status)

    def list_review_audit_events(self, *, limit: int = 100) -> Any:
        return self.review_release.list_audit_events(limit=limit)

    def verify_review_audit_chain(self) -> tuple[bool, int]:
        return self.review_release.verify_audit_chain()

    def rollback_and_reconcile(
        self,
        *,
        channel: str,
        target_version_id: str,
        reason: str,
        operator: str = "system",
        extend_effective_to: str | None = None,
        replay_timestamp: str | None = None,
    ) -> tuple[RollbackReceipt, RollbackReconciliation]:
        """Roll back a dictionary channel, invalidate stale caches, and reconcile impacted receipts."""
        # Collect prior active fingerprints before rolling back so we can explicitly invalidate them.
        prior_specs = self.lexicon.list_versions(channel=channel)
        prior_fps = {s.version_id: s.fingerprint for s in prior_specs}

        rb_receipt = self.lexicon.rollback_channel(
            channel=channel,
            target_version_id=target_version_id,
            reason=reason,
            operator=operator,
            extend_effective_to=extend_effective_to,
        )

        evicted = 0
        for vid in rb_receipt.rolled_back_versions:
            old_fp = prior_fps.get(vid)
            if old_fp:
                evicted += self.expander.invalidate_fingerprint(old_fp)
        old_target_fp = prior_fps.get(target_version_id)
        if old_target_fp and old_target_fp != rb_receipt.restored_fingerprint:
            evicted += self.expander.invalidate_fingerprint(old_target_fp)

        # Inspect historical receipts served by rolled-back versions and compare against restored version.
        impacted_receipts: list[RewriteReceipt] = []
        for vid in rb_receipt.rolled_back_versions:
            impacted_receipts.extend(self._ledger.list_receipts(lexicon_version_id=vid, limit=200))

        restored_payload = self.lexicon.get_version(target_version_id)
        eval_ts = replay_timestamp or restored_payload.spec.effective_from

        # M8: a rollback is itself a policy/version change. Sweep any still-ACTIVE credentials
        # on the channel; already-INVALIDATED conclusions stay terminal and are never revived.
        review_sweep = self.review_release.notify_policy_change(
            channel=channel,
            version_id=rb_receipt.restored_version_id,
            fingerprint=rb_receipt.restored_fingerprint,
            rules=restored_payload.compliance_rules,
            reason_code="LEXICON_ROLLBACK",
            operator=operator,
        )

        deltas: list[dict[str, Any]] = []
        for old_rcpt in impacted_receipts:
            new_res = self.lexicon.resolve_for_request(
                channel=channel,
                user_id=old_rcpt.user_id,
                evaluated_at=eval_ts,
            )
            norm = self.tokenizer.tokenize(old_rcpt.raw_query)
            dose = self.dosage.extract(norm)
            exp = self.expander.expand_for_resolution(new_res, dose.residual_terms, bypass_cache=True)
            verd = self.compliance.evaluate(
                resolution=new_res,
                normalized=norm,
                dosage=dose,
                expansion=exp,
            )
            if (
                verd.action.value != old_rcpt.compliance_action
                or set(exp.all_expanded_terms) != set(old_rcpt.expanded_terms)
            ):
                deltas.append(
                    {
                        "receipt_id": old_rcpt.receipt_id,
                        "request_id": old_rcpt.request_id,
                        "raw_query": old_rcpt.raw_query,
                        "before_version": old_rcpt.lexicon_version_id,
                        "before_action": old_rcpt.compliance_action,
                        "after_version": target_version_id,
                        "after_action": verd.action.value,
                        "before_terms": list(old_rcpt.expanded_terms),
                        "after_terms": list(exp.all_expanded_terms),
                    }
                )

        reconciliation = RollbackReconciliation(
            rollback_event_id=rb_receipt.event_id,
            channel=channel,
            rolled_back_versions=rb_receipt.rolled_back_versions,
            restored_version_id=rb_receipt.restored_version_id,
            restored_fingerprint=rb_receipt.restored_fingerprint,
            inspected_receipts=len(impacted_receipts),
            decision_deltas=tuple(deltas),
            cache_entries_invalidated=evicted,
            review_credentials_invalidated=len(review_sweep.invalidated_credential_ids),
        )
        return rb_receipt, reconciliation

    def list_receipts(
        self,
        *,
        lexicon_version_id: str | None = None,
        compliance_action: str | None = None,
        limit: int = 50,
    ) -> list[RewriteReceipt]:
        return self._ledger.list_receipts(
            lexicon_version_id=lexicon_version_id,
            compliance_action=compliance_action,
            limit=limit,
        )

    def summarize_version_lineage(self, lexicon_version_id: str) -> VersionLineageSummary:
        return self._ledger.summarize_by_version(lexicon_version_id)

    def verify_audit_chain(self) -> tuple[bool, int]:
        return self._ledger.verify_chain_integrity()
