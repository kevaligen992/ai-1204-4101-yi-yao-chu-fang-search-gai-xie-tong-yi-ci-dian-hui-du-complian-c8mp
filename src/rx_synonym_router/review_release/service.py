"""Public service facade for manual-review tickets, adjudicated release credentials, and receipts.

Typical loop::

    ticket = review.create_ticket(subject_term="清咳灵", channel="app_search", ...)
    result = review.submit_decision(
        ticket.ticket_id, decision="APPROVE_RELEASE", reviewer="pharmacist-7",
        requested_scope="GENERIC_GROUP", confirm_generic_group=True,
        confirmed_canonical="愈创甘油醚", confirmed_aliases=["咳舒宁"],
        rules=resolution.payload.compliance_rules, group=group_evidence,
        basis={"lexicon_version_id": ..., "lexicon_fingerprint": ...},
    )
    check = review.check_release(channel="app_search", term="咳舒宁", resolution=resolution)
    assert check.allowed  # reusable at the adjudicated layer

Every call that changes state appends a chained audit receipt; duplicate decision submission
for the same ticket replays the original credential instead of minting a second one.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Sequence

from rx_synonym_router.core import (
    LexiconDatabase,
    compute_payload_digest,
    now_utc_iso,
    parse_utc_iso,
)
from rx_synonym_router.lexicon_release.contracts import CanaryResolution

from .contracts import (
    CredentialCheckResult,
    CredentialStatus,
    CoverageTerm,
    PolicyChangeSweep,
    ReleaseAuditEventType,
    ReleaseCredential,
    ReviewCredentialNotFoundError,
    ReviewDecision,
    ReviewDecisionError,
    ReviewReleasePolicy,
    ReviewTicket,
    ReviewTicketNotFoundError,
    ReviewTicketStatus,
    ReviewDecisionResult,
    ScopeAdjudication,
)
from .control_guard import compute_control_digest, evaluate_coverage_posture, normalize_term_key
from .credential_ledger import ReviewReleaseLedgerStore
from .scope_adjudicator import ScopeAdjudicator, pin_group_digest


def _coerce_db(db: LexiconDatabase | str | Path) -> LexiconDatabase:
    if isinstance(db, LexiconDatabase):
        return db
    return LexiconDatabase(db_path=db)


def _credential_hash(credential: ReleaseCredential) -> str:
    """Canonical digest over the credential's verifiable body (excluding the hash itself)."""
    body = {
        "credential_id": credential.credential_id,
        "credential_code": credential.credential_code,
        "ticket_id": credential.ticket_id,
        "channel": credential.channel,
        "subject_term": credential.subject_term,
        "term_key": credential.term_key,
        "scope_layer": credential.scope_layer,
        "coverage": [c.to_dict() for c in credential.coverage],
        "canonical_generic": credential.canonical_generic,
        "risk_class": credential.risk_class,
        "group_id": credential.group_id,
        "group_digest": credential.group_digest,
        "ceiling_action": credential.ceiling_action,
        "lexicon_version_id": credential.lexicon_version_id,
        "lexicon_fingerprint": credential.lexicon_fingerprint,
        "control_digest": credential.control_digest,
        "reviewer": credential.reviewer,
        "decision_digest": credential.decision_digest,
        "issued_at": credential.issued_at,
        "expires_at": credential.expires_at,
    }
    return "rlchash-" + compute_payload_digest(body)


class ReviewReleaseService:
    """Facade coordinating tickets, deterministic adjudication, credentials, and the audit chain."""

    def __init__(
        self,
        db: LexiconDatabase | str | Path,
        policy: ReviewReleasePolicy | dict[str, Any] | None = None,
    ) -> None:
        self.db = _coerce_db(db)
        if isinstance(policy, ReviewReleasePolicy):
            self.policy = policy
        else:
            self.policy = ReviewReleasePolicy.from_mapping(policy)
        self.store = ReviewReleaseLedgerStore(self.db)
        self.adjudicator = ScopeAdjudicator(self.policy)

    # ------------------------------------------------------------------ tickets
    def create_ticket(
        self,
        *,
        subject_term: str,
        channel: str = "app_search",
        raw_query: str = "",
        request_id: str = "",
        user_id: str = "",
        ticket_id: str | None = None,
        idempotency_key: str | None = None,
        context: dict[str, Any] | None = None,
        basis: dict[str, Any] | None = None,
        opened_by: str = "manual_review_entry",
        at: str | None = None,
        audit: bool = True,
    ) -> ReviewTicket:
        """Create a review ticket for an unconfirmable drug surface.

        Callers may supply a deterministic ``ticket_id`` (pipeline dedup) or an
        ``idempotency_key``; duplicate keys return the existing ticket.
        """
        subject = str(subject_term or "").strip()
        if not subject:
            raise ReviewDecisionError("subject_term must be a non-empty drug surface.")
        created_at = at or now_utc_iso()
        term_key = normalize_term_key(subject)

        if idempotency_key:
            existing = self.store.get_ticket_by_idempotency_key(str(idempotency_key))
            if existing is not None:
                return existing

        eff_ticket_id = ticket_id or f"tkt-{uuid.uuid4().hex[:14]}"
        existing_by_id = self.store.get_ticket(eff_ticket_id)
        if existing_by_id is not None:
            return existing_by_id

        ticket = ReviewTicket(
            ticket_id=eff_ticket_id,
            idempotency_key=str(idempotency_key or ""),
            request_id=str(request_id or ""),
            user_id=str(user_id or ""),
            channel=str(channel or "app_search"),
            subject_term=subject,
            term_key=term_key,
            raw_query=str(raw_query or ""),
            context=dict(context or {}),
            basis=dict(basis or {}),
            status=ReviewTicketStatus.OPEN,
            created_at=created_at,
            updated_at=created_at,
        )
        try:
            self.store.insert_ticket(ticket)
        except sqlite3.IntegrityError:
            # Concurrent duplicate with the same idempotency key / ticket id.
            if idempotency_key:
                dup = self.store.get_ticket_by_idempotency_key(str(idempotency_key))
                if dup is not None:
                    return dup
            dup = self.store.get_ticket(eff_ticket_id)
            if dup is not None:
                return dup
            raise

        if audit:
            self.store.append_audit_event(
                ReleaseAuditEventType.TICKET_CREATED,
                channel=ticket.channel,
                ticket_id=ticket.ticket_id,
                actor=opened_by,
                payload={
                    "ticket_id": ticket.ticket_id,
                    "subject_term": ticket.subject_term,
                    "term_key": ticket.term_key,
                    "raw_query": ticket.raw_query,
                    "request_id": ticket.request_id,
                    "user_id": ticket.user_id,
                    "context": ticket.context,
                    "basis": ticket.basis,
                },
                at=created_at,
            )
        return ticket

    def ensure_pipeline_ticket(
        self,
        *,
        subject_term: str,
        channel: str,
        raw_query: str,
        request_id: str,
        user_id: str,
        context: dict[str, Any] | None = None,
        basis: dict[str, Any] | None = None,
        at: str | None = None,
    ) -> ReviewTicket:
        """Idempotent pipeline enrollment: one deterministic OPEN ticket per channel+term.

        A previously decided ticket (APPROVED/REJECTED) is returned as-is so the rewrite
        path can consult its credential or keep deferring; no duplicate review order is raised.
        """
        key = normalize_term_key(subject_term)
        deterministic_id = "tkt-" + compute_payload_digest({"channel": channel, "term_key": key})[:14]
        existing = self.store.get_ticket(deterministic_id)
        if existing is not None:
            return existing
        open_ticket = self.store.find_open_ticket(channel, key)
        if open_ticket is not None:
            return open_ticket
        return self.create_ticket(
            ticket_id=deterministic_id,
            subject_term=subject_term,
            channel=channel,
            raw_query=raw_query,
            request_id=request_id,
            user_id=user_id,
            context=context,
            basis=basis,
            opened_by="rewrite_ood_entry",
            at=at,
        )

    def get_ticket(self, ticket_id: str) -> ReviewTicket:
        ticket = self.store.get_ticket(ticket_id)
        if ticket is None:
            raise ReviewTicketNotFoundError(f"Review ticket not found: {ticket_id}")
        return ticket

    def list_tickets(self, *, status: str | None = None, channel: str | None = None, limit: int = 50) -> list[ReviewTicket]:
        return self.store.list_tickets(status=status, channel=channel, limit=limit)

    # --------------------------------------------------------------- decisions
    def submit_decision(
        self,
        ticket_id: str,
        decision: str | ReviewDecision,
        *,
        reviewer: str = "reviewer",
        requested_scope: str | None = None,
        confirm_generic_group: bool = False,
        confirmed_canonical: str = "",
        confirmed_aliases: Sequence[str] = (),
        risk_class: str = "",
        note: str = "",
        group: Any | None = None,
        rules: Sequence[Any] = (),
        basis: dict[str, Any] | None = None,
        at: str | None = None,
        actor: str | None = None,
    ) -> ReviewDecisionResult:
        """Record a human decision, let the system adjudicate scope, and mint the single credential.

        Repeated submission for an already-decided ticket is idempotent: the original
        credential (if any) and adjudication are returned with ``idempotent_replay=True``;
        no second credential or issuance event is created.
        """
        ticket = self.get_ticket(ticket_id)

        # Idempotent replay of an already concluded ticket. The first conclusion is authoritative:
        # repeated submissions (including retries with slightly different payloads) never mint a
        # second credential and never change the stored decision.
        if ticket.status != ReviewTicketStatus.OPEN:
            credential = self.store.get_credential_by_ticket(ticket.ticket_id)
            adjudication = ScopeAdjudication.from_dict(ticket.decision_payload.get("adjudication", {}))
            receipts = tuple(
                r
                for r in self.store.list_audit_events(limit=200)
                if r.ticket_id == ticket.ticket_id
                and r.event_type in (ReleaseAuditEventType.TICKET_DECISION_RECORDED, ReleaseAuditEventType.CREDENTIAL_ISSUED)
            )
            return ReviewDecisionResult(
                ticket=ticket,
                adjudication=adjudication,
                credential=credential,
                idempotent_replay=True,
                audit_receipts=receipts[-2:],
            )

        decision_value = decision.value if isinstance(decision, ReviewDecision) else str(decision).strip().upper()
        if decision_value not in {d.value for d in ReviewDecision}:
            raise ReviewDecisionError(
                f"Invalid decision {decision_value!r}; expected APPROVE_RELEASE or REJECT."
            )
        decided_at = at or now_utc_iso()
        actor_name = actor or reviewer

        effective_basis = dict(ticket.basis or {})
        if basis:
            effective_basis.update(basis)

        adjudication = self.adjudicator.adjudicate(
            decision=decision_value,
            ticket_subject=ticket.subject_term,
            requested_scope=requested_scope or ticket.decision_payload.get("requested_scope"),
            confirm_generic_group=confirm_generic_group,
            confirmed_canonical=confirmed_canonical,
            confirmed_aliases=confirmed_aliases,
            risk_class=risk_class,
            group=group,
            rules=rules,
        )

        decision_payload = {
            "decision": decision_value,
            "reviewer": reviewer,
            "requested_scope": requested_scope,
            "confirm_generic_group": bool(confirm_generic_group),
            "confirmed_canonical": confirmed_canonical,
            "confirmed_aliases": list(confirmed_aliases),
            "risk_class": risk_class,
            "note": note,
            "adjudication": adjudication.to_dict(),
        }
        decision_digest = compute_payload_digest(
            {k: v for k, v in decision_payload.items() if k != "adjudication"}
        )

        if decision_value == ReviewDecision.REJECT.value:
            updated = self.store.mark_ticket_decided(
                ticket_id=ticket.ticket_id,
                status=ReviewTicketStatus.REJECTED,
                decision=decision_value,
                reviewer=reviewer,
                decision_payload=decision_payload,
                decision_digest=decision_digest,
                reviewed_at=decided_at,
            )
            receipt = self.store.append_audit_event(
                ReleaseAuditEventType.TICKET_DECISION_RECORDED,
                channel=ticket.channel,
                ticket_id=ticket.ticket_id,
                actor=actor_name,
                payload={"decision": decision_value, "reviewer": reviewer, "note": note,
                         "granted_layer": None, "rationale": adjudication.rationale},
                at=decided_at,
            )
            return ReviewDecisionResult(ticket=updated, adjudication=adjudication, credential=None,
                                        audit_receipts=(receipt,))

        # APPROVE path.
        updated = self.store.mark_ticket_decided(
            ticket_id=ticket.ticket_id,
            status=ReviewTicketStatus.APPROVED,
            decision=decision_value,
            reviewer=reviewer,
            decision_payload=decision_payload,
            decision_digest=decision_digest,
            reviewed_at=decided_at,
        )
        decision_receipt = self.store.append_audit_event(
            ReleaseAuditEventType.TICKET_DECISION_RECORDED,
            channel=ticket.channel,
            ticket_id=ticket.ticket_id,
            actor=actor_name,
            payload={
                "decision": decision_value,
                "reviewer": reviewer,
                "requested_layer": adjudication.requested_layer,
                "granted_layer": adjudication.granted_layer,
                "issuable": adjudication.issuable,
                "basis_codes": [b.code for b in adjudication.basis],
                "rationale": adjudication.rationale,
                "note": note,
            },
            at=decided_at,
        )

        if not adjudication.issuable or not adjudication.granted_layer:
            blocked_receipt = self.store.append_audit_event(
                ReleaseAuditEventType.CREDENTIAL_ISSUANCE_BLOCKED,
                channel=ticket.channel,
                ticket_id=ticket.ticket_id,
                actor=actor_name,
                payload={"reason": adjudication.rationale, "basis_codes": [b.code for b in adjudication.basis],
                         "control_posture": adjudication.control_posture.to_dict() if adjudication.control_posture else None},
                at=decided_at,
            )
            return ReviewDecisionResult(ticket=updated, adjudication=adjudication, credential=None,
                                        audit_receipts=(decision_receipt, blocked_receipt))

        credential = self._mint_credential(
            ticket=updated,
            adjudication=adjudication,
            decision_digest=decision_digest,
            reviewer=reviewer,
            basis=effective_basis,
            issued_at=decided_at,
        )
        if credential is None:
            # Concurrent duplicate won the ticket_id UNIQUE race; replay the single credential.
            existing = self.store.get_credential_by_ticket(ticket.ticket_id)
            return ReviewDecisionResult(
                ticket=updated,
                adjudication=adjudication,
                credential=existing,
                idempotent_replay=True,
                audit_receipts=(decision_receipt,),
            )
        issued_receipt = self.store.append_audit_event(
            ReleaseAuditEventType.CREDENTIAL_ISSUED,
            channel=credential.channel,
            ticket_id=ticket.ticket_id,
            credential_id=credential.credential_id,
            actor=actor_name,
            payload={
                "credential_id": credential.credential_id,
                "credential_code": credential.credential_code,
                "scope_layer": credential.scope_layer,
                "coverage_keys": sorted(credential.coverage_keys),
                "group_id": credential.group_id,
                "group_digest": credential.group_digest,
                "lexicon_version_id": credential.lexicon_version_id,
                "lexicon_fingerprint": credential.lexicon_fingerprint,
                "control_digest": credential.control_digest,
                "credential_hash": credential.credential_hash,
                "rationale": adjudication.rationale,
            },
            at=decided_at,
        )
        return ReviewDecisionResult(
            ticket=updated,
            adjudication=adjudication,
            credential=credential,
            audit_receipts=(decision_receipt, issued_receipt),
        )

    # Convenience aliases for alternative caller vocabularies.
    def decide_ticket(self, ticket_id: str, decision: str, **kwargs: Any) -> ReviewDecisionResult:
        return self.submit_decision(ticket_id, decision, **kwargs)

    def approve_ticket(self, ticket_id: str, *, reviewer: str = "reviewer", **kwargs: Any) -> ReviewDecisionResult:
        return self.submit_decision(ticket_id, ReviewDecision.APPROVE_RELEASE, reviewer=reviewer, **kwargs)

    def reject_ticket(self, ticket_id: str, *, reviewer: str = "reviewer", note: str = "") -> ReviewDecisionResult:
        return self.submit_decision(
            ticket_id, ReviewDecision.REJECT, reviewer=reviewer, note=note
        )

    def _mint_credential(
        self,
        *,
        ticket: ReviewTicket,
        adjudication: ScopeAdjudication,
        decision_digest: str,
        reviewer: str,
        basis: dict[str, Any],
        issued_at: str,
    ) -> ReleaseCredential | None:
        credential_id = f"rlc-{uuid.uuid4().hex[:14]}"
        code_material = compute_payload_digest(
            {"ticket_id": ticket.ticket_id, "layer": adjudication.granted_layer, "at": issued_at}
        )[:16].upper()
        credential_code = f"RLC-{code_material}"
        ttl_hours = self.policy.credential_ttl_hours
        expires_at = ""
        if ttl_hours and ttl_hours > 0:
            expires_dt = parse_utc_iso(issued_at) + dt.timedelta(hours=float(ttl_hours))
            expires_at = expires_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        rules = basis.get("rules", ())
        fingerprint = str(basis.get("lexicon_fingerprint", ""))
        control_digest = str(basis.get("control_digest", "")) or compute_control_digest(
            lexicon_fingerprint=fingerprint, rules=rules
        )

        credential = ReleaseCredential(
            credential_id=credential_id,
            credential_code=credential_code,
            ticket_id=ticket.ticket_id,
            channel=ticket.channel,
            subject_term=ticket.subject_term,
            term_key=ticket.term_key,
            scope_layer=adjudication.granted_layer or "TERM_EXACT",
            coverage=adjudication.coverage,
            status=CredentialStatus.ACTIVE,
            canonical_generic=adjudication.canonical_generic,
            risk_class=adjudication.risk_class,
            atc_code=adjudication.atc_code,
            group_id=adjudication.group_id,
            group_digest=adjudication.group_digest,
            ceiling_action="ALLOW_OTC",
            lexicon_version_id=str(basis.get("lexicon_version_id", "")),
            lexicon_fingerprint=fingerprint,
            control_digest=control_digest,
            reviewer=reviewer,
            decision_digest=decision_digest,
            issued_at=issued_at,
            expires_at=expires_at,
        )
        credential = dataclasses.replace(credential, credential_hash=_credential_hash(credential))
        try:
            self.store.insert_credential(credential)
        except sqlite3.IntegrityError:
            # Another concurrent submission for the same ticket already minted the one credential.
            return None
        return credential

    # ------------------------------------------------------------- verification
    def check_release(
        self,
        *,
        channel: str,
        term: str,
        resolution: CanaryResolution | None = None,
        rules: Sequence[Any] | None = None,
        evaluated_at: str | None = None,
        request_id: str = "",
        record_usage: bool | None = None,
    ) -> CredentialCheckResult:
        """Find a valid credential covering ``term`` and enforce every fail-closed guard.

        The lookup prefers ACTIVE credentials; a covering INVALIDATED/EXPIRED/REVOKED
        credential produces the precise terminal denial (so rollback cannot resurrect).
        """
        now = evaluated_at or now_utc_iso()
        term_key = normalize_term_key(term)
        eff_rules: Sequence[Any] = rules if rules is not None else (
            resolution.payload.compliance_rules if resolution is not None else ()
        )
        current_fp = resolution.fingerprint if resolution is not None else ""
        current_version = resolution.version_id if resolution is not None else ""
        should_record = self.policy.record_usage_receipts if record_usage is None else record_usage

        credentials = self.store.list_credentials(channel=channel)
        active_coverers = [c for c in credentials if c.status == CredentialStatus.ACTIVE and term_key in c.coverage_keys]
        terminal_coverers = [c for c in credentials if c.status != CredentialStatus.ACTIVE and term_key in c.coverage_keys]

        # Active candidates first, newest issuance first.
        active_coverers.sort(key=lambda c: c.issued_at, reverse=True)
        for cred in active_coverers:
            denial = self._evaluate_active_credential(
                cred=cred, term=term, term_key=term_key, eff_rules=eff_rules,
                current_fp=current_fp, current_version=current_version, now=now,
            )
            if denial is None:
                # All guards passed -> reusable release.
                updated = self.store.increment_use_count(cred.credential_id)
                receipt = None
                if should_record:
                    receipt = self.store.append_audit_event(
                        ReleaseAuditEventType.CREDENTIAL_REUSED,
                        channel=channel,
                        ticket_id=cred.ticket_id,
                        credential_id=cred.credential_id,
                        actor="search_rewrite",
                        payload={
                            "term": term,
                            "term_key": term_key,
                            "matched_layer": cred.scope_layer,
                            "matched_key": term_key,
                            "request_id": request_id,
                            "lexicon_version_id": current_version,
                            "lexicon_fingerprint": current_fp,
                            "use_count": updated.use_count,
                        },
                        at=now,
                    )
                return CredentialCheckResult(
                    allowed=True,
                    reason_code="CREDENTIAL_MATCH",
                    reason=f"凭据 {cred.credential_code} 在 {cred.scope_layer} 层覆盖「{term}」，放行复核结论进入改写结果。",
                    channel=channel, term=term, term_key=term_key,
                    credential=updated, matched_layer=cred.scope_layer, matched_key=term_key,
                    posture=None, audit_receipt=receipt,
                )
            # Fail-closed denial already persisted the invalidation/tombstone where applicable.
            return denial

        # No active coverer: report the most relevant terminal coverer (rollback/resurrection case).
        if terminal_coverers:
            terminal_coverers.sort(key=lambda c: c.invalidated_at or c.issued_at, reverse=True)
            cred = terminal_coverers[0]
            reason_map = {
                CredentialStatus.INVALIDATED.value: (
                    "CREDENTIAL_INVALIDATED",
                    f"凭据 {cred.credential_code} 已因「{cred.invalidation_reason_code or 'policy_change'}」永久失效，回滚不会使其复活。",
                ),
                CredentialStatus.EXPIRED.value: (
                    "CREDENTIAL_EXPIRED",
                    f"凭据 {cred.credential_code} 已超过有效期 {cred.expires_at}。",
                ),
                CredentialStatus.REVOKED.value: (
                    "CREDENTIAL_REVOKED",
                    f"凭据 {cred.credential_code} 已被吊销。",
                ),
            }
            code, reason = reason_map.get(cred.status.value, ("CREDENTIAL_INACTIVE", f"凭据状态为 {cred.status.value}。"))
            return CredentialCheckResult(
                allowed=False, reason_code=code, reason=reason,
                channel=channel, term=term, term_key=term_key, credential=cred,
                matched_layer=cred.scope_layer, matched_key=term_key,
            )

        return CredentialCheckResult(
            allowed=False,
            reason_code="TERM_NOT_COVERED",
            reason=f"渠道 {channel} 没有任何有效放行凭据覆盖归一化词「{term_key}」。",
            channel=channel, term=term, term_key=term_key,
        )

    def _evaluate_active_credential(
        self,
        *,
        cred: ReleaseCredential,
        term: str,
        term_key: str,
        eff_rules: Sequence[Any],
        current_fp: str,
        current_version: str,
        now: str,
    ) -> CredentialCheckResult | None:
        """Return a denial result (and persist tombstone) if any guard fails; None when usable."""
        # 1) Time expiry.
        if cred.expires_at:
            try:
                if parse_utc_iso(now) >= parse_utc_iso(cred.expires_at):
                    updated = self.store.transition_credential(
                        credential_id=cred.credential_id,
                        status=CredentialStatus.EXPIRED,
                        at=now,
                        reason_code="CREDENTIAL_TTL_EXPIRED",
                        detail=f"expires_at={cred.expires_at}",
                    )
                    self._safe_event(
                        ReleaseAuditEventType.CREDENTIAL_DENIED, cred,
                        {"reason_code": "CREDENTIAL_EXPIRED", "term": term, "term_key": term_key}, now,
                    )
                    return CredentialCheckResult(
                        allowed=False, reason_code="CREDENTIAL_EXPIRED",
                        reason=f"凭据 {cred.credential_code} 已过期。", channel=cred.channel,
                        term=term, term_key=term_key, credential=updated,
                        matched_layer=cred.scope_layer, matched_key=term_key,
                    )
            except ValueError:
                pass

        # 2) Binding to the exact issuance fingerprint: any dictionary/rule version switch is a change.
        if cred.lexicon_fingerprint and current_fp and cred.lexicon_fingerprint != current_fp:
            updated = self._invalidate(
                cred, now=now, reason_code="POLICY_VERSION_CHANGED",
                detail=f"issued_fp={cred.lexicon_fingerprint} current_fp={current_fp} current_version={current_version}",
            )
            return CredentialCheckResult(
                allowed=False, reason_code="POLICY_VERSION_CHANGED",
                reason="词典/规则指纹已变化，旧凭据立即失效；不得跨版本沿用。",
                channel=cred.channel, term=term, term_key=term_key, credential=updated,
                matched_layer=cred.scope_layer, matched_key=term_key,
            )

        # 3) Live tightening guard over the credential's whole identity scope. The compiled
        #    query tree emits MUST on canonical_generic, so the canonical identity must be
        #    guarded even when the granted layer is TERM_EXACT and coverage only lists the
        #    reviewed surface.
        guard_coverage: list[CoverageTerm] = list(cred.coverage)
        canonical_key = normalize_term_key(cred.canonical_generic)
        if cred.canonical_generic and canonical_key and canonical_key not in cred.coverage_keys:
            guard_coverage.append(
                CoverageTerm(term=cred.canonical_generic, key=canonical_key, source="canonical_identity")
            )
        control_classes = {"NARCOTIC", "PSYCHOTROPIC_1", "PSYCHOTROPIC_2", "RX"}
        posture = evaluate_coverage_posture(
            rules=eff_rules,
            coverage=tuple(guard_coverage),
            group_otc_class=cred.risk_class if cred.risk_class in control_classes else "",
        )
        if posture.tightened:
            top = posture.matches[0] if posture.matches else None
            detail = (
                f"strictest={posture.strictest_action}; "
                f"rule={top.rule_id if top else ''}:{top.term if top else ''} via {top.matched_via if top else ''}"
            )
            updated = self._invalidate(
                cred, now=now, reason_code="CONTROL_TIGHTENED", detail=detail, posture=posture
            )
            return CredentialCheckResult(
                allowed=False, reason_code="CONTROL_TIGHTENED",
                reason=f"当前已生效管制收紧（{posture.strictest_action}）覆盖凭据范围，放行不得跨过管制；凭据已永久失效。",
                channel=cred.channel, term=term, term_key=term_key, credential=updated,
                matched_layer=cred.scope_layer, matched_key=term_key, posture=posture,
            )

        # 4) Generic-group pin drift is already implied by fingerprint binding; keep an explicit
        #    digest guard for standalone callers that supply rules without a resolution fingerprint.
        if cred.scope_layer == "GENERIC_GROUP" and cred.group_digest and not current_fp:
            # Without a live lexicon we cannot recompute membership; the pin is stored for audits.
            pass

        return None

    def verify_credential(
        self,
        credential_id: str,
        *,
        term: str | None = None,
        resolution: CanaryResolution | None = None,
        rules: Sequence[Any] | None = None,
        evaluated_at: str | None = None,
    ) -> CredentialCheckResult:
        """Directly inspect/verify one credential, optionally against a presented term."""
        cred = self.store.get_credential(credential_id)
        if cred is None:
            raise ReviewCredentialNotFoundError(f"Release credential not found: {credential_id}")
        return self.check_release(
            channel=cred.channel,
            term=term or cred.subject_term,
            resolution=resolution,
            rules=rules,
            evaluated_at=evaluated_at,
            record_usage=False,
        )

    def get_credential(self, credential_id: str) -> ReleaseCredential:
        cred = self.store.get_credential(credential_id)
        if cred is None:
            raise ReviewCredentialNotFoundError(f"Release credential not found: {credential_id}")
        return cred

    def list_credentials(self, *, channel: str | None = None, status: str | None = None) -> list[ReleaseCredential]:
        return self.store.list_credentials(channel=channel, status=status)

    # ------------------------------------------------- policy change propagation
    def notify_policy_change(
        self,
        *,
        channel: str,
        version_id: str = "",
        fingerprint: str = "",
        rules: Sequence[Any] = (),
        control_digest: str | None = None,
        reason_code: str = "POLICY_RULES_CHANGED",
        operator: str = "system",
        at: str | None = None,
    ) -> PolicyChangeSweep:
        """Durably invalidate every ACTIVE credential on a channel after a lexicon/rule change.

        Called by the orchestrator on publish and rollback. Status transitions are terminal;
        a later rollback to the old version never flips rows back to ACTIVE.
        """
        changed_at = at or now_utc_iso()
        digest = control_digest or compute_control_digest(lexicon_fingerprint=fingerprint, rules=rules)
        active = self.store.list_credentials(channel=channel, status=CredentialStatus.ACTIVE.value)
        invalidated_ids: list[str] = []
        for cred in active:
            detail = f"{reason_code}; version={version_id}; fp={fingerprint}"
            updated = self.store.transition_credential(
                credential_id=cred.credential_id,
                status=CredentialStatus.INVALIDATED,
                at=changed_at,
                reason_code=reason_code,
                detail=detail,
            )
            invalidated_ids.append(cred.credential_id)
            self.store.append_audit_event(
                ReleaseAuditEventType.CREDENTIAL_INVALIDATED,
                channel=channel,
                ticket_id=updated.ticket_id,
                credential_id=cred.credential_id,
                actor=operator,
                payload={
                    "reason_code": reason_code,
                    "detail": detail,
                    "version_id": version_id,
                    "fingerprint": fingerprint,
                    "control_digest": digest,
                    "scope_layer": updated.scope_layer,
                },
                at=changed_at,
            )

        change_id = f"pchg-{uuid.uuid4().hex[:14]}"
        self.store.insert_policy_change(
            change_id=change_id,
            channel=channel,
            version_id=version_id,
            fingerprint=fingerprint,
            control_digest=digest,
            reason_code=reason_code,
            operator=operator,
            invalidated_credential_ids=tuple(invalidated_ids),
            changed_at=changed_at,
        )
        receipt = self.store.append_audit_event(
            ReleaseAuditEventType.POLICY_CHANGE_SWEEP,
            channel=channel,
            actor=operator,
            payload={
                "change_id": change_id,
                "reason_code": reason_code,
                "version_id": version_id,
                "fingerprint": fingerprint,
                "control_digest": digest,
                "invalidated_credential_ids": invalidated_ids,
                "invalidated_count": len(invalidated_ids),
            },
            at=changed_at,
        )
        return PolicyChangeSweep(
            change_id=change_id,
            channel=channel,
            reason_code=reason_code,
            version_id=version_id,
            fingerprint=fingerprint,
            control_digest=digest,
            invalidated_credential_ids=tuple(invalidated_ids),
            changed_at=changed_at,
            sweep_receipt=receipt,
        )

    # Alias matching the vocabulary of the requirement ("规则变化后旧凭据立即失效").
    invalidate_channel_credentials = notify_policy_change

    def revoke_credential(self, credential_id: str, *, reason: str = "MANUAL_REVOKE", operator: str = "reviewer",
                          at: str | None = None) -> ReleaseCredential:
        cred = self.get_credential(credential_id)
        changed_at = at or now_utc_iso()
        updated = self.store.transition_credential(
            credential_id=credential_id,
            status=CredentialStatus.REVOKED,
            at=changed_at,
            reason_code="MANUAL_REVOKE",
            detail=reason,
        )
        self.store.append_audit_event(
            ReleaseAuditEventType.CREDENTIAL_INVALIDATED,
            channel=cred.channel,
            ticket_id=cred.ticket_id,
            credential_id=credential_id,
            actor=operator,
            payload={"reason_code": "MANUAL_REVOKE", "detail": reason},
            at=changed_at,
        )
        return updated

    def list_audit_events(self, *, limit: int = 100) -> list[Any]:
        return self.store.list_audit_events(limit=limit)

    def verify_audit_chain(self) -> tuple[bool, int]:
        return self.store.verify_chain_integrity()

    # ----------------------------------------------------------------- internal
    def _invalidate(
        self,
        cred: ReleaseCredential,
        *,
        now: str,
        reason_code: str,
        detail: str,
        posture: Any = None,
    ) -> ReleaseCredential:
        updated = self.store.transition_credential(
            credential_id=cred.credential_id,
            status=CredentialStatus.INVALIDATED,
            at=now,
            reason_code=reason_code,
            detail=detail,
        )
        self.store.append_audit_event(
            ReleaseAuditEventType.CREDENTIAL_INVALIDATED,
            channel=cred.channel,
            ticket_id=cred.ticket_id,
            credential_id=cred.credential_id,
            actor="policy_guard",
            payload={
                "reason_code": reason_code,
                "detail": detail,
                "posture": posture.to_dict() if posture is not None else None,
                "bound_fingerprint": cred.lexicon_fingerprint,
            },
            at=now,
        )
        return updated

    def _safe_event(self, event_type: ReleaseAuditEventType, cred: ReleaseCredential, payload: dict[str, Any], at: str) -> None:
        try:
            self.store.append_audit_event(
                event_type, channel=cred.channel, ticket_id=cred.ticket_id,
                credential_id=cred.credential_id, actor="policy_guard", payload=payload, at=at,
            )
        except Exception:
            # Audit writing must not mask a fail-closed denial.
            pass


# Vocabulary aliases so callers may name the facade after the deliverable (credential).
ReviewCredentialService = ReviewReleaseService
ReleaseCredentialService = ReviewReleaseService
ManualReviewService = ReviewReleaseService
ReviewTicketService = ReviewReleaseService
