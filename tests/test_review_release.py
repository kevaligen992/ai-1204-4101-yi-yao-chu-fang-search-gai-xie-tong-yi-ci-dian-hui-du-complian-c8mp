"""Tests for M8 review_release: system-adjudicated release credentials, audit receipts,
idempotent ticket submission, control tightening fail-closed invalidation, and rollback
no-resurrection semantics (the feature requested by the review-loop task)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from rx_synonym_router.api import RouterAppContext, dispatch
from rx_synonym_router.cli import main as cli_main
from rx_synonym_router.core import LexiconDatabase, load_rx_policy
from rx_synonym_router.generic_expander.service import GenericExpanderService
from rx_synonym_router.lexicon_release.contracts import SynonymPairRecord
from rx_synonym_router.review_release import (
    CredentialStatus,
    ReviewReleaseService,
    ReviewTicketNotFoundError,
    ReleaseScopeLayer,
)
from rx_synonym_router.review_release.contracts import ReviewDecisionError
from rx_synonym_router.rewrite_audit_log.service import RewriteAuditOrchestrator

SAMPLE_V1 = Path(__file__).resolve().parents[1] / "sample_data" / "lexicon_v1_baseline.json"

OTC_CLUSTER = dict(
    confirmed_canonical="愈创甘油醚",
    confirmed_aliases=["咳舒宁", "愈甘净"],
    risk_class="OTC_A",
)


class ReviewReleaseServiceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_review_m8_")
        self.db = LexiconDatabase(
            Path(self._tmp.name) / "review.db",
            manifest_dir=Path(self._tmp.name) / "manifests",
        )
        self.review = ReviewReleaseService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def open_ticket(self, term: str = "清咳灵糖浆", channel: str = "app_search", **kw):
        return self.review.create_ticket(
            subject_term=term, channel=channel, raw_query=f"{term} 100ml", **kw
        )

    def approve_group(self, ticket_id: str, **overrides):
        payload = dict(
            decision="APPROVE_RELEASE",
            reviewer="pharmacist-7",
            requested_scope="GENERIC_GROUP",
            confirm_generic_group=True,
            at="2026-12-02T10:00:00Z",
            **OTC_CLUSTER,
        )
        payload.update(overrides)
        return self.review.submit_decision(ticket_id, **payload)


class TestScopeAdjudicationAndCredentialCoverage(ReviewReleaseServiceTestBase):
    def test_default_layer_is_exact_term_and_normalization_folds_surface_variants(self) -> None:
        """No scope requested -> system grants TERM_EXACT; only the reviewed key is covered."""
        ticket = self.open_ticket("清咳灵糖浆")
        result = self.review.submit_decision(
            ticket.ticket_id, "APPROVE_RELEASE", reviewer="r", at="2026-12-02T10:00:00Z"
        )
        self.assertEqual(result.adjudication.granted_layer, ReleaseScopeLayer.TERM_EXACT.value)
        self.assertEqual([c.key for c in result.credential.coverage], ["清咳灵糖浆"])
        self.assertIn("DEFAULT_TERM_EXACT", [b.code for b in result.adjudication.basis])

        ok = self.review.check_release(channel="app_search", term="清咳灵 糖浆",
                                       evaluated_at="2026-12-03T09:00:00Z")
        self.assertTrue(ok.allowed, ok.reason_code)
        self.assertEqual(ok.matched_layer, "TERM_EXACT")

        miss = self.review.check_release(channel="app_search", term="咳舒宁",
                                         evaluated_at="2026-12-03T09:00:00Z")
        self.assertFalse(miss.allowed)
        self.assertEqual(miss.reason_code, "TERM_NOT_COVERED")

    def test_alias_set_layer_covers_only_reviewer_verified_aliases(self) -> None:
        """ALIAS_SET grants exactly subject + attested aliases; unverified siblings never inherit."""
        ticket = self.open_ticket("清咳灵")
        result = self.review.submit_decision(
            ticket.ticket_id, "APPROVE_RELEASE", reviewer="r",
            requested_scope="ALIAS_SET", confirmed_aliases=["咳舒宁"],
            risk_class="OTC_A", at="2026-12-02T10:00:00Z",
        )
        self.assertEqual(result.adjudication.granted_layer, ReleaseScopeLayer.ALIAS_SET.value)
        self.assertEqual(
            {c.term for c in result.credential.coverage}, {"清咳灵", "咳舒宁"}
        )
        self.assertTrue(
            self.review.check_release(channel="app_search", term="咳舒宁").allowed
        )
        self.assertFalse(
            self.review.check_release(channel="app_search", term="愈甘净").allowed
        )

    def test_generic_group_attested_cluster_is_pinned_with_basis_and_reusable_by_variants(self) -> None:
        """The headline tradeoff: group breadth with a pinned membership digest and explicit basis."""
        ticket = self.open_ticket("清咳灵糖浆")
        result = self.approve_group(ticket.ticket_id, basis={"lexicon_fingerprint": "fp-v1"})
        adj = result.adjudication
        cred = result.credential

        self.assertEqual(adj.granted_layer, ReleaseScopeLayer.GENERIC_GROUP.value)
        self.assertTrue(adj.issuable)
        self.assertTrue(cred.group_id.startswith("rvgrp-"))
        self.assertTrue(cred.group_digest.startswith("grpdig-"))
        codes = [b.code for b in adj.basis]
        for expected in (
            "REQUESTED_LAYER",
            "GROUP_BUILT_FROM_REVIEW_CLUSTER",
            "MEMBERSHIP_DIGEST_PINNED",
            "CONTROL_POSTURE_PERMISSIVE",
            "LAYER_GRANTED",
        ):
            self.assertIn(expected, codes)
        self.assertIn("系统裁定", adj.rationale)
        self.assertEqual(
            {c.term for c in cred.coverage},
            {"愈创甘油醚", "清咳灵糖浆", "咳舒宁", "愈甘净"},
        )

        for variant in ("清咳灵糖浆", "咳舒宁", "愈甘净", "愈创甘油醚"):
            check = self.review.check_release(
                channel="app_search", term=variant,
                resolution=None, rules=(), evaluated_at="2026-12-03T10:00:00Z",
            )
            self.assertTrue(check.allowed, f"variant {variant} should be covered: {check.reason_code}")
            self.assertEqual(check.credential.credential_id, cred.credential_id)

        # A brand-new alias not present in the pinned cluster is an over-privilege attempt.
        outsider = self.review.check_release(channel="app_search", term="新咳停",
                                             evaluated_at="2026-12-03T10:00:00Z")
        self.assertFalse(outsider.allowed)
        self.assertEqual(outsider.reason_code, "TERM_NOT_COVERED")
        self.assertEqual(self.review.get_credential(cred.credential_id).use_count, 4)

    def test_ledger_equivalence_group_can_be_adjudicated_as_group_layer(self) -> None:
        """When the subject maps to an M4 equivalence class, the pinned ledger group is used."""
        groups = GenericExpanderService().canonicalize_pairs(
            [
                SynonymPairRecord(left="清咳灵", right="咳舒宁", atc_code="R05", otc_class="OTC_A"),
                SynonymPairRecord(left="清咳灵", right="愈创甘油醚", atc_code="R05", otc_class="OTC_A"),
            ]
        )
        group = next(g for g in groups if g.canonical_generic == "清咳灵")
        ticket = self.open_ticket("咳舒宁")
        result = self.review.submit_decision(
            ticket.ticket_id, "APPROVE_RELEASE", reviewer="r",
            requested_scope="GENERIC_GROUP", group=group,
            basis={"lexicon_fingerprint": "fp-ledger", "rules": ()},
            at="2026-12-02T10:00:00Z",
        )
        self.assertEqual(result.adjudication.granted_layer, ReleaseScopeLayer.GENERIC_GROUP.value)
        self.assertEqual(result.credential.group_id, group.group_id)
        self.assertIn("GROUP_RESOLVED_FROM_LEDGER", [b.code for b in result.adjudication.basis])
        self.assertTrue(
            self.review.check_release(channel="app_search", term="愈创甘油醚",
                                      rules=(), evaluated_at="2026-12-03T00:00:00Z").allowed
        )

    def test_group_request_without_identity_evidence_downgrades_to_exact(self) -> None:
        """Requesting the broad layer is not enough: no group and no generic attestation -> exact."""
        ticket = self.open_ticket("神秘止咳丸")
        result = self.review.submit_decision(
            ticket.ticket_id, "APPROVE_RELEASE", reviewer="r",
            requested_scope="GENERIC_GROUP", at="2026-12-02T10:00:00Z",
        )
        self.assertEqual(result.adjudication.granted_layer, ReleaseScopeLayer.TERM_EXACT.value)
        codes = [b.code for b in result.adjudication.basis]
        self.assertIn("GROUP_UNRESOLVED", codes)
        self.assertIn("DOWNGRADED_SAFER_LAYER", codes)

    def test_controlled_identity_is_never_issued_even_at_exact_layer(self) -> None:
        """An RX/control-class identity blocks credential issuance at every layer (no crossing)."""
        ticket = self.open_ticket("某处方药别名")
        result = self.review.submit_decision(
            ticket.ticket_id, "APPROVE_RELEASE", reviewer="r",
            requested_scope="TERM_EXACT", risk_class="RX",
            confirmed_canonical="某处方药通用名",
            rules=[{"rule_id": "R-RX-1", "term": "某处方药通用名", "action": "REQUIRE_RX_VERIFY",
                    "priority": 70, "notice_code": "RX", "reason": "rx"}],
            at="2026-12-02T10:00:00Z",
        )
        self.assertFalse(result.adjudication.issuable)
        self.assertIsNone(result.credential)
        self.assertEqual(result.ticket.status.value, "APPROVED")
        codes = [b.code for b in result.adjudication.basis]
        self.assertIn("CONTROL_TIGHTENED", codes)
        events = self.review.list_audit_events(limit=50)
        self.assertTrue(any(e.event_type.value == "CREDENTIAL_ISSUANCE_BLOCKED" for e in events))
        # No credential means subsequent checks keep the term outside the release path.
        check = self.review.check_release(channel="app_search", term="某处方药别名",
                                          rules=(), evaluated_at="2026-12-03T00:00:00Z")
        self.assertFalse(check.allowed)
        self.assertEqual(check.reason_code, "TERM_NOT_COVERED")

    def test_policy_can_disable_generic_group_scope(self) -> None:
        review = ReviewReleaseService(self.db, policy={"allow_generic_group_scope": False})
        ticket = review.create_ticket(subject_term="清咳灵糖浆")
        result = review.submit_decision(
            ticket.ticket_id, "APPROVE_RELEASE", reviewer="r",
            requested_scope="GENERIC_GROUP", confirm_generic_group=True,
            confirmed_canonical="愈创甘油醚", confirmed_aliases=["咳舒宁"], risk_class="OTC_A",
            at="2026-12-02T10:00:00Z",
        )
        self.assertEqual(result.adjudication.granted_layer, ReleaseScopeLayer.ALIAS_SET.value)
        self.assertIn("POLICY_GROUP_SCOPE_DISABLED", [b.code for b in result.adjudication.basis])


class TestIdempotencyAndLifecycle(ReviewReleaseServiceTestBase):
    def test_duplicate_submission_of_same_ticket_mints_exactly_one_credential(self) -> None:
        ticket = self.open_ticket()
        first = self.approve_group(ticket.ticket_id)
        second = self.approve_group(ticket.ticket_id, at="2026-12-02T11:00:00Z", reviewer="pharmacist-7")
        third = self.review.submit_decision(
            ticket.ticket_id, "REJECT", reviewer="someone-else", at="2026-12-02T12:00:00Z"
        )

        self.assertFalse(first.idempotent_replay)
        self.assertTrue(second.idempotent_replay)
        self.assertEqual(second.credential.credential_id, first.credential.credential_id)
        self.assertTrue(third.idempotent_replay)
        self.assertEqual(third.credential.credential_id, first.credential.credential_id)
        self.assertEqual(len(self.review.list_credentials()), 1)
        issued = [e for e in self.review.list_audit_events(limit=200)
                  if e.event_type.value == "CREDENTIAL_ISSUED"]
        self.assertEqual(len(issued), 1)
        # The ticket keeps the original APPROVE conclusion; a later conflicting submission cannot overwrite it.
        self.assertEqual(third.ticket.status.value, "APPROVED")
        self.assertEqual(third.ticket.decision, "APPROVE_RELEASE")

    def test_reject_decision_creates_no_credential_and_replays(self) -> None:
        ticket = self.open_ticket("可疑词")
        result = self.review.reject_ticket(ticket.ticket_id, reviewer="pharmacist-8", note="非药品")
        self.assertEqual(result.ticket.status.value, "REJECTED")
        self.assertIsNone(result.credential)
        replay = self.review.reject_ticket(ticket.ticket_id)
        self.assertTrue(replay.idempotent_replay)
        self.assertIsNone(replay.credential)
        self.assertEqual(self.review.list_credentials(), [])

    def test_ticket_not_found_and_invalid_decision(self) -> None:
        with self.assertRaises(ReviewTicketNotFoundError):
            self.review.get_ticket("tkt-does-not-exist")
        ticket = self.open_ticket()
        with self.assertRaises(ReviewDecisionError):
            self.review.submit_decision(ticket.ticket_id, "MAYBE", at="2026-12-02T10:00:00Z")

    def test_ttl_expiry_transitions_credential_to_expired(self) -> None:
        review = ReviewReleaseService(self.db, policy={"credential_ttl_hours": 2})
        ticket = review.create_ticket(subject_term="清咳灵")
        result = review.submit_decision(
            ticket.ticket_id, "APPROVE_RELEASE", reviewer="r",
            requested_scope="TERM_EXACT", at="2026-12-02T10:00:00Z",
        )
        self.assertTrue(result.credential.expires_at)
        fresh = review.check_release(channel="app_search", term="清咳灵",
                                     evaluated_at="2026-12-02T11:00:00Z")
        self.assertTrue(fresh.allowed)
        expired = review.check_release(channel="app_search", term="清咳灵",
                                       evaluated_at="2026-12-02T13:01:00Z")
        self.assertFalse(expired.allowed)
        self.assertEqual(expired.reason_code, "CREDENTIAL_EXPIRED")
        self.assertEqual(
            review.get_credential(result.credential.credential_id).status,
            CredentialStatus.EXPIRED,
        )

    def test_policy_change_sweep_invalidates_and_rollback_never_revives(self) -> None:
        ticket = self.open_ticket("清咳灵糖浆")
        result = self.approve_group(ticket.ticket_id, basis={"lexicon_fingerprint": "fp-v1"})
        cid = result.credential.credential_id

        sweep = self.review.notify_policy_change(
            channel="app_search", version_id="lex-v3", fingerprint="fp-v3",
            rules=[{"rule_id": "T1", "term": "清咳灵糖浆", "action": "BLOCK_CONTRABAND",
                    "priority": 100, "notice_code": "N", "reason": "tight"}],
            reason_code="POLICY_RULES_CHANGED", at="2026-12-04T09:00:00Z",
        )
        self.assertEqual(sweep.invalidated_credential_ids, (cid,))
        denied = self.review.check_release(channel="app_search", term="咳舒宁",
                                           evaluated_at="2026-12-04T10:00:00Z")
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason_code, "CREDENTIAL_INVALIDATED")
        self.assertEqual(self.review.get_credential(cid).status, CredentialStatus.INVALIDATED)

        # Simulate rollback restoring the old rule basis: the sweep has nothing ACTIVE to touch,
        # and the tombstone must keep the credential dead.
        rollback_sweep = self.review.notify_policy_change(
            channel="app_search", version_id="lex-v1", fingerprint="fp-v1", rules=(),
            reason_code="LEXICON_ROLLBACK", at="2026-12-05T09:00:00Z",
        )
        self.assertEqual(rollback_sweep.invalidated_credential_ids, ())
        after = self.review.check_release(channel="app_search", term="清咳灵糖浆",
                                         evaluated_at="2026-12-05T10:00:00Z")
        self.assertFalse(after.allowed)
        self.assertEqual(after.reason_code, "CREDENTIAL_INVALIDATED")
        self.assertEqual(self.review.get_credential(cid).status, CredentialStatus.INVALIDATED)

    def test_live_tightening_on_canonical_identity_fails_closed_without_sweep(self) -> None:
        """A rule added against the confirmed generic name invalidates even an exact credential."""
        ticket = self.open_ticket("清咳灵")
        result = self.review.submit_decision(
            ticket.ticket_id, "APPROVE_RELEASE", reviewer="r",
            requested_scope="TERM_EXACT", confirmed_canonical="愈创甘油醚",
            risk_class="OTC_A", basis={"lexicon_fingerprint": "fp-a"},
            at="2026-12-02T10:00:00Z",
        )
        cid = result.credential.credential_id
        check = self.review.check_release(
            channel="app_search", term="清咳灵",
            rules=[{"rule_id": "T2", "term": "愈创甘油醚", "action": "BLOCK_CONTRABAND",
                    "priority": 100, "notice_code": "N", "reason": "generic tightened"}],
            evaluated_at="2026-12-06T00:00:00Z",
        )
        self.assertFalse(check.allowed)
        self.assertEqual(check.reason_code, "CONTROL_TIGHTENED")
        self.assertEqual(self.review.get_credential(cid).status, CredentialStatus.INVALIDATED)

    def test_chain_integrity_and_tamper_detection(self) -> None:
        ticket = self.open_ticket()
        self.approve_group(ticket.ticket_id)
        self.review.check_release(channel="app_search", term="咳舒宁")
        ok, count = self.review.verify_audit_chain()
        self.assertTrue(ok)
        self.assertGreaterEqual(count, 4)

        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE review_release_audit_receipts SET event_type = 'CREDENTIAL_REUSED' WHERE rowid = 1"
            )
        tampered_ok, _ = self.review.verify_audit_chain()
        self.assertFalse(tampered_ok)

    def test_state_survives_new_service_instance_over_same_sqlite(self) -> None:
        ticket = self.open_ticket("持久化词")
        result = self.approve_group(ticket.ticket_id)
        restarted = ReviewReleaseService(self.db.db_path)
        self.assertEqual(restarted.get_ticket(ticket.ticket_id).subject_term, "持久化词")
        self.assertEqual(restarted.get_credential(result.credential.credential_id).status,
                         CredentialStatus.ACTIVE)
        check = restarted.check_release(channel="app_search", term="愈甘净", rules=(),
                                        evaluated_at="2026-12-03T00:00:00Z")
        self.assertTrue(check.allowed)


class TestOrchestratorIntegrationAndHardInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_review_e2e_")
        self.db_path = Path(self._tmp.name) / "router.db"
        self.manifest_dir = Path(self._tmp.name) / "manifests"
        self.db = LexiconDatabase(self.db_path, manifest_dir=self.manifest_dir)
        self.orch = RewriteAuditOrchestrator(self.db, load_rx_policy())
        self.orch.publish_lexicon_file(SAMPLE_V1)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _rewrite(self, query: str, at: str, req: str, user: str = "u-review-test"):
        return self.orch.execute_rewrite(
            raw_query=query, user_id=user, channel="app_search",
            request_id=req, evaluated_at=at,
        )

    def test_full_loop_release_reuse_tightening_and_rollback_no_resurrect(self) -> None:
        # 1) OOD entry enrolls a ticket but does not release.
        o1 = self._rewrite("清咳灵糖浆 100ml", "2026-12-02T09:00:00Z", "req-m8-1")
        self.assertEqual(o1.compliance["action"], "DEFER_OOD_REVIEW")
        self.assertEqual(o1.query_tree["status"], "DEFERRED_OOD")
        block = o1.review_release
        self.assertFalse(block["released"])
        ticket_id = block["review_tickets"][0]["ticket_id"]
        self.assertTrue(ticket_id.startswith("tkt-"))

        # The known TRAP-44 chemical code still defers and gets its own ticket.
        o_ood = self._rewrite("xq9z-8841-alpha-flux-000 !!!", "2026-12-02T09:20:00Z", "req-m8-ood")
        self.assertEqual(o_ood.compliance["action"], "DEFER_OOD_REVIEW")
        self.assertEqual(len(o_ood.review_release["review_tickets"]), 1)

        # 2) Human decision -> system group adjudication -> one credential.
        decision = self.orch.submit_review_decision(
            ticket_id, "APPROVE_RELEASE", reviewer="pharmacist-test",
            requested_scope="GENERIC_GROUP", confirm_generic_group=True,
            confirmed_canonical="愈创甘油醚", confirmed_aliases=["咳舒宁", "愈甘净"],
            risk_class="OTC_A", at="2026-12-02T10:00:00Z",
        )
        self.assertEqual(decision.adjudication.granted_layer, "GENERIC_GROUP")
        cred_id = decision.credential.credential_id

        # 3) The review conclusion now feeds subsequent search results (same term + variant).
        o2 = self._rewrite("清咳灵糖浆 100ml", "2026-12-03T09:00:00Z", "req-m8-2")
        self.assertEqual(o2.compliance["action"], "ALLOW_OTC")
        self.assertEqual(o2.query_tree["status"], "REWRITTEN_OTC")
        self.assertIn("愈创甘油醚", o2.query_tree["dsl"])
        self.assertTrue(o2.review_release["released"])
        self.assertEqual(o2.receipt.event_type.value, "REWRITE_ALLOWED")
        # The M7 lineage still records exactly the six upstream module stages.
        self.assertEqual(
            [s.module_name for s in o2.receipt.lineage],
            ["pharma_tokenizer", "dosage_extractor", "lexicon_release",
             "generic_expander", "rx_compliance_gate", "query_tree_builder"],
        )

        o3 = self._rewrite("咳舒宁 100ml", "2026-12-03T10:00:00Z", "req-m8-3")
        self.assertEqual(o3.compliance["action"], "ALLOW_OTC")
        self.assertEqual(
            o3.review_release["applications"][0]["credential_id"], cred_id
        )

        # 4) An unverified alias in the broad group still interrupts for review.
        o4 = self._rewrite("新咳停糖浆 100ml", "2026-12-03T11:00:00Z", "req-m8-4")
        self.assertEqual(o4.compliance["action"], "DEFER_OOD_REVIEW")
        self.assertFalse(o4.review_release["released"])
        self.assertNotEqual(o4.review_release["review_tickets"][0]["ticket_id"], ticket_id)

        # 5) Effective tightening publish sweeps the credential and the native gate blocks.
        tightening = {
            "version_id": "lex-2026.12.15-v3-tight",
            "channel": "app_search",
            "effective_from": "2026-12-15T00:00:00Z",
            "effective_to": "2026-12-31T00:00:00Z",
            "bucket_start": 0, "bucket_end": 100,
            "release_note": "M8 tightening",
            "synonym_pairs": [],
            "compliance_rules": [{
                "rule_id": "CMP-TIGHT-M8", "term": "清咳灵糖浆",
                "action": "BLOCK_CONTRABAND", "risk_category": "NARCOTIC_CONTROLLED",
                "priority": 100, "notice_code": "ERR_M8_TIGHT", "reason": "tighten",
            }],
        }
        self.orch.publish_lexicon(tightening)
        self.assertEqual(
            self.orch.review_release.get_credential(cred_id).status, CredentialStatus.INVALIDATED
        )
        o5 = self._rewrite("清咳灵糖浆 100ml", "2026-12-16T09:00:00Z", "req-m8-5")
        self.assertEqual(o5.compliance["action"], "BLOCK_CONTRABAND")
        self.assertEqual(o5.query_tree["status"], "BLOCKED_EMPTY")

        # 6) Rollback to v1 reconciles and must not resurrect the invalidated credential.
        _rb, rec = self.orch.rollback_and_reconcile(
            channel="app_search", target_version_id="lex-2026.12.01-v1",
            reason="m8 rollback", operator="test", extend_effective_to="2026-12-31T00:00:00Z",
            replay_timestamp="2026-12-16T09:00:00Z",
        )
        o6 = self._rewrite("清咳灵糖浆 100ml", "2026-12-16T10:00:00Z", "req-m8-6")
        self.assertEqual(o6.compliance["action"], "DEFER_OOD_REVIEW")
        self.assertFalse(o6.review_release["released"])
        self.assertEqual(o6.review_release["checks"][0]["reason_code"], "CREDENTIAL_INVALIDATED")
        self.assertEqual(
            self.orch.review_release.get_credential(cred_id).status, CredentialStatus.INVALIDATED
        )
        # The original ticket remains APPROVED as a historical conclusion but yields no credential.
        self.assertEqual(
            o6.review_release["review_tickets"][0]["ticket_status"], "APPROVED"
        )

        m7_ok, m7_n = self.orch.verify_audit_chain()
        m8_ok, m8_n = self.orch.verify_review_audit_chain()
        self.assertTrue(m7_ok)
        self.assertTrue(m8_ok)
        self.assertGreaterEqual(m7_n, 6)
        self.assertGreater(m8_n, 0)

    def test_blocked_and_rx_queries_never_consult_credentials(self) -> None:
        """Credentials only close the OOD door; hard compliance verdicts are untouched by M8."""
        # Even with an (impossible) credential row covering a contraband surface, the native
        # BLOCK branch is taken before credential lookup.
        blocked = self._rewrite("杜冷丁 哌替啶注射液 100mg", "2026-12-02T09:10:00Z", "req-m8-block")
        self.assertEqual(blocked.compliance["action"], "BLOCK_CONTRABAND")
        self.assertIsNone(blocked.review_release)  # only DEFER_OOD_REVIEW enters M8
        rx = self._rewrite("阿莫西林 0.25g", "2026-12-02T09:12:00Z", "req-m8-rx")
        self.assertEqual(rx.compliance["action"], "REQUIRE_RX_VERIFY")
        self.assertIsNone(rx.review_release)


class TestReviewHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_review_http_")
        self.db_path = Path(self._tmp.name) / "http.db"
        self.ctx = RouterAppContext(self.db_path, manifest_dir=Path(self._tmp.name) / "m")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_review_ticket_decision_verify_audit_flow(self) -> None:
        s, b = dispatch("POST", "/api/review/tickets",
                        {"subject_term": "清咳灵糖浆", "at": "2026-12-02T09:00:00Z"}, None, self.ctx)
        self.assertEqual(s, 201)
        tid = b["ticket"]["ticket_id"]

        s, b = dispatch("POST", f"/api/review/tickets/{tid}/decision", {
            "decision": "APPROVE_RELEASE", "reviewer": "http-test",
            "requested_scope": "GENERIC_GROUP", "confirm_generic_group": True,
            "confirmed_canonical": "愈创甘油醚", "confirmed_aliases": ["咳舒宁"],
            "risk_class": "OTC_A", "at": "2026-12-02T10:00:00Z",
        }, None, self.ctx)
        self.assertEqual(s, 200)
        self.assertEqual(b["adjudication"]["granted_layer"], "GENERIC_GROUP")
        cid = b["credential"]["credential_id"]

        s, b = dispatch("POST", "/api/review/verify",
                        {"term": "咳舒宁", "at": "2026-12-03T10:00:00Z"}, None, self.ctx)
        self.assertEqual(s, 200)
        self.assertTrue(b["allowed"])

        s, b = dispatch("GET", "/api/review/audit", None, {"limit": ["50"]}, self.ctx)
        self.assertEqual(s, 200)
        self.assertTrue(b["chain_verified"])

        s, b = dispatch("GET", f"/api/review/credentials/{cid}", None, None, self.ctx)
        self.assertEqual(s, 200)
        self.assertEqual(b["credential"]["credential_id"], cid)

        s, b = dispatch("POST", "/api/review/tickets/missing/decision",
                        {"decision": "REJECT"}, None, self.ctx)
        self.assertEqual(s, 404)
        self.assertEqual(b["error"], "REVIEW_TICKET_NOT_FOUND")

        s, b = dispatch("GET", "/healthz", None, None, self.ctx)
        self.assertEqual(s, 200)
        self.assertTrue(b["review_release_chain_verified"])
        self.assertGreaterEqual(b["active_release_credentials"], 1)

    def test_cli_review_demo_passes_all_invariants_and_exits_zero(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["review-demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["all_checks_passed"])
        for check, passed in payload["checks"].items():
            self.assertTrue(passed, f"review-demo check failed: {check}")
        self.assertTrue(payload["audit_chains"]["release_ledger"]["verified"])


if __name__ == "__main__":
    unittest.main()
