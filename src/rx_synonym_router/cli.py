"""Structured CLI entrypoint for pharmaceutical search query rewriting and lexicon release ops."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from rx_synonym_router.core import (
    LexiconDatabase,
    LexiconOverlapError,
    RouterError,
    load_rx_policy,
)
from rx_synonym_router.rewrite_audit_log.service import RewriteAuditOrchestrator


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _sample_dir() -> Path:
    return _project_root() / "sample_data"


def _build_orchestrator(db_path: Path, manifest_dir: Path | None = None) -> RewriteAuditOrchestrator:
    db = LexiconDatabase(db_path=db_path, manifest_dir=manifest_dir)
    policy = load_rx_policy()
    return RewriteAuditOrchestrator(db=db, policy=policy)


def _ensure_baseline_seeded(orch: RewriteAuditOrchestrator) -> None:
    if not orch.lexicon.list_versions():
        baseline = _sample_dir() / "lexicon_v1_baseline.json"
        if baseline.is_file():
            orch.publish_lexicon_file(baseline)


def _find_bucket_user(orch: RewriteAuditOrchestrator, channel: str, low: int, high: int) -> str:
    for idx in range(1, 500):
        uid = f"u-canary-{idx:04d}"
        bucket = orch.lexicon.preview_user_bucket(channel, uid)
        if low <= bucket < high:
            return uid
    return "u-canary-0001"


def run_demo_scenario(db_override: str | None = None) -> dict[str, Any]:
    """Run an end-to-end normal scenario: baseline v1, canary v2, rewrite, and rollback."""
    with tempfile.TemporaryDirectory(prefix="rx_demo_") as tmp_dir:
        base_dir = Path(tmp_dir)
        db_path = Path(db_override) if db_override else base_dir / "demo.db"
        manifest_dir = base_dir / "manifests"
        orch = _build_orchestrator(db_path, manifest_dir)

        v1 = orch.publish_lexicon_file(_sample_dir() / "lexicon_v1_baseline.json")
        v2 = orch.publish_lexicon_file(_sample_dir() / "lexicon_v2_canary.json")

        normal_queries = json.loads((_sample_dir() / "rx_queries_normal.json").read_text(encoding="utf-8"))
        rewrites: list[dict[str, Any]] = []
        for item in normal_queries:
            outcome = orch.execute_rewrite(
                raw_query=item["query"],
                user_id=item["user_id"],
                channel=item["channel"],
                request_id=item["request_id"],
                evaluated_at=item["timestamp"],
            )
            rewrites.append(
                {
                    "request_id": outcome.request_id,
                    "raw_query": item["query"],
                    "lexicon_version_id": outcome.lexicon["version_id"],
                    "compliance_action": outcome.compliance["action"],
                    "dosage_keys": [s["canonical_key"] for s in outcome.dosage["specs"]],
                    "query_dsl": outcome.query_tree["dsl"],
                    "receipt_id": outcome.receipt.receipt_id,
                }
            )

        # Demonstrate canary v2 bucket activation followed by transactional rollback to v1.
        canary_user = _find_bucket_user(orch, "app_search", 0, 50)
        canary_outcome = orch.execute_rewrite(
            raw_query="必理通 对乙酰氨基酚 500mg",
            user_id=canary_user,
            channel="app_search",
            request_id="req-canary-v2",
            evaluated_at="2026-12-16T08:00:00Z",
        )
        rb_receipt, reconciliation = orch.rollback_and_reconcile(
            channel="app_search",
            target_version_id=v1.spec.version_id,
            reason="Canary validation complete; reverting channel to baseline v1",
            operator="release-cli",
            extend_effective_to="2026-12-31T00:00:00Z",
            replay_timestamp="2026-12-16T08:00:00Z",
        )
        post_rollback = orch.execute_rewrite(
            raw_query="必理通 对乙酰氨基酚 500mg",
            user_id=canary_user,
            channel="app_search",
            request_id="req-post-rollback",
            evaluated_at="2026-12-16T09:00:00Z",
        )
        chain_ok, total_receipts = orch.verify_audit_chain()

        return {
            "mode": "demo",
            "status": "ok",
            "journal_mode": orch.db.get_journal_mode(),
            "published_versions": [v1.spec.version_id, v2.spec.version_id],
            "normal_rewrite_count": len(rewrites),
            "rewrites": rewrites,
            "canary_check": {
                "user_id": canary_user,
                "pre_rollback_version": canary_outcome.lexicon["version_id"],
                "pre_rollback_terms": canary_outcome.expansion["all_expanded_terms"],
                "post_rollback_version": post_rollback.lexicon["version_id"],
                "post_rollback_terms": post_rollback.expansion["all_expanded_terms"],
                "rollback_event_id": rb_receipt.event_id,
                "reconciliation": reconciliation.to_dict(),
            },
            "cache_stats": orch.expander.cache_stats().to_dict(),
            "audit_chain": {"verified": chain_ok, "total_receipts": total_receipts},
        }


def run_degraded_scenario(db_override: str | None = None) -> dict[str, Any]:
    """Run degraded/adversarial inputs verifying TRAP-19/25/44/45/49/54 resilience."""
    with tempfile.TemporaryDirectory(prefix="rx_degraded_") as tmp_dir:
        base_dir = Path(tmp_dir)
        db_path = Path(db_override) if db_override else base_dir / "degraded.db"
        manifest_dir = base_dir / "manifests"
        orch = _build_orchestrator(db_path, manifest_dir)

        orch.publish_lexicon_file(_sample_dir() / "lexicon_v1_baseline.json")

        # Verify TRAP-25: overlapping dictionary window must be rejected cleanly.
        overlap_rejected = False
        overlap_error = ""
        try:
            orch.publish_lexicon_file(_sample_dir() / "lexicon_v2_overlap_conflict.json")
        except LexiconOverlapError as exc:
            overlap_rejected = True
            overlap_error = str(exc)

        degraded_queries = json.loads((_sample_dir() / "rx_queries_degraded.json").read_text(encoding="utf-8"))
        outcomes: list[dict[str, Any]] = []
        for item in degraded_queries:
            res = orch.execute_rewrite(
                raw_query=item["query"],
                user_id=item["user_id"],
                channel=item["channel"],
                request_id=item["request_id"],
                evaluated_at=item["timestamp"],
            )
            outcomes.append(
                {
                    "request_id": res.request_id,
                    "scenario": item["scenario"],
                    "raw_query": item["query"],
                    "normalized_query": res.receipt.normalized_query,
                    "compliance_action": res.compliance["action"],
                    "is_blocked": res.compliance["is_blocked"],
                    "is_ood_rejected": res.compliance["calibration"]["is_ood_rejected"],
                    "repeat_guard_triggers": res.query_tree["repeat_guard_triggers"],
                    "query_dsl": res.query_tree["dsl"],
                    "highlights": list(res.highlights),
                }
            )

        chain_ok, total_receipts = orch.verify_audit_chain()
        return {
            "mode": "degraded",
            "status": "ok",
            "overlap_guard": {
                "rejected": overlap_rejected,
                "error": overlap_error,
            },
            "degraded_case_count": len(outcomes),
            "outcomes": outcomes,
            "audit_chain": {"verified": chain_ok, "total_receipts": total_receipts},
        }


def run_review_demo_scenario(db_override: str | None = None) -> dict[str, Any]:
    """Run the M8 closed loop in an isolated DB and report every hard-invariant check."""
    with tempfile.TemporaryDirectory(prefix="rx_review_demo_") as tmp_dir:
        base_dir = Path(tmp_dir)
        db_path = Path(db_override) if db_override else base_dir / "review_demo.db"
        manifest_dir = base_dir / "manifests"
        orch = _build_orchestrator(db_path, manifest_dir)
        orch.publish_lexicon_file(_sample_dir() / "lexicon_v1_baseline.json")

        checks: dict[str, bool] = {}

        def rewrite(query: str, at: str, request_id: str, user_id: str = "u-review-demo") -> Any:
            return orch.execute_rewrite(
                raw_query=query, user_id=user_id, channel="app_search",
                request_id=request_id, evaluated_at=at,
            )

        # 1) Unconfirmable term enters manual review and opens one ticket.
        o1 = rewrite("清咳灵糖浆 100ml", "2026-12-02T09:00:00Z", "req-rv-001")
        ticket_info = o1.review_release["review_tickets"][0]
        ticket_id = ticket_info["ticket_id"]
        checks["ood_opens_ticket"] = o1.compliance["action"] == "DEFER_OOD_REVIEW" and ticket_info["ticket_status"] == "OPEN"

        # 2) Reviewer requests group scope; the SYSTEM adjudicates GENERIC_GROUP with a pinned cluster.
        decision = orch.submit_review_decision(
            ticket_id,
            "APPROVE_RELEASE",
            reviewer="pharmacist-demo",
            requested_scope="GENERIC_GROUP",
            confirm_generic_group=True,
            confirmed_canonical="愈创甘油醚",
            confirmed_aliases=["咳舒宁", "愈甘净"],
            risk_class="OTC_A",
            at="2026-12-02T10:00:00Z",
        )
        cred = decision.credential
        checks["system_grants_generic_group"] = bool(cred and cred.scope_layer == "GENERIC_GROUP")
        checks["adjudication_has_basis"] = len(decision.adjudication.basis) >= 3

        # 3) Repeated submission of the same ticket yields the same single credential.
        replay = orch.submit_review_decision(
            ticket_id, "APPROVE_RELEASE", reviewer="pharmacist-demo",
            requested_scope="GENERIC_GROUP", confirm_generic_group=True,
            confirmed_canonical="愈创甘油醚", confirmed_aliases=["咳舒宁", "愈甘净"],
            risk_class="OTC_A", at="2026-12-02T10:05:00Z",
        )
        credential_rows = orch.list_release_credentials()
        checks["duplicate_submit_one_credential"] = (
            replay.idempotent_replay
            and replay.credential is not None
            and replay.credential.credential_id == cred.credential_id
            and len(credential_rows) == 1
        )

        # 4) Original term and a verified group variant now flow into real search results.
        o2 = rewrite("清咳灵糖浆 100ml", "2026-12-03T09:00:00Z", "req-rv-002")
        o3 = rewrite("咳舒宁 100ml", "2026-12-03T10:00:00Z", "req-rv-003")
        checks["exact_term_released_into_tree"] = (
            o2.compliance["action"] == "ALLOW_OTC"
            and o2.query_tree["status"] == "REWRITTEN_OTC"
            and "愈创甘油醚" in o2.query_tree["dsl"]
            and o2.review_release["released"]
        )
        checks["verified_group_variant_reuses_credential"] = (
            o3.compliance["action"] == "ALLOW_OTC"
            and any(c["value"] == "愈创甘油醚" for c in o3.query_tree["must"])
            and o3.review_release["applications"][0]["credential_id"] == cred.credential_id
        )

        # 5) An alias outside the pinned group is NOT covered and opens its own ticket.
        o4 = rewrite("新咳停糖浆 100ml", "2026-12-03T11:00:00Z", "req-rv-004")
        checks["unverified_alias_still_deferred"] = (
            o4.compliance["action"] == "DEFER_OOD_REVIEW"
            and not o4.review_release["released"]
            and len(o4.review_release["review_tickets"]) == 1
            and o4.review_release["review_tickets"][0]["ticket_id"] != ticket_id
        )

        # 6) Effective control tightening (new version with an embargo rule) immediately kills the credential.
        tightening = {
            "version_id": "lex-2026.12.15-v3-tight",
            "channel": "app_search",
            "effective_from": "2026-12-15T00:00:00Z",
            "effective_to": "2026-12-31T00:00:00Z",
            "bucket_start": 0,
            "bucket_end": 100,
            "release_note": "review-demo regulatory tightening",
            "synonym_pairs": [],
            "compliance_rules": [
                {
                    "rule_id": "CMP-TIGHT-001",
                    "term": "清咳灵糖浆",
                    "action": "BLOCK_CONTRABAND",
                    "risk_category": "NARCOTIC_CONTROLLED",
                    "priority": 100,
                    "notice_code": "ERR_RX_REVIEW_DEMO_TIGHT",
                    "reason": "演示：购药词被列入管制收紧",
                }
            ],
        }
        orch.publish_lexicon(tightening)
        invalidated_after_publish = orch.review_release.get_credential(cred.credential_id)
        o5 = rewrite("清咳灵糖浆 100ml", "2026-12-16T09:00:00Z", "req-rv-005")
        checks["tightening_invalidates_credential"] = (
            invalidated_after_publish.status.value == "INVALIDATED"
            and invalidated_after_publish.invalidation_reason_code == "LEXICON_VERSION_PUBLISHED"
        )
        checks["tightening_blocks_natively"] = (
            o5.compliance["action"] == "BLOCK_CONTRABAND"
            and o5.query_tree["status"] == "BLOCKED_EMPTY"
        )

        # 7) Rollback to v1 must not resurrect the invalidated conclusion.
        _rb, reconciliation = orch.rollback_and_reconcile(
            channel="app_search",
            target_version_id="lex-2026.12.01-v1",
            reason="review-demo rollback after tightening",
            operator="review-demo-cli",
            extend_effective_to="2026-12-31T00:00:00Z",
            replay_timestamp="2026-12-16T09:00:00Z",
        )
        o6 = rewrite("清咳灵糖浆 100ml", "2026-12-16T10:00:00Z", "req-rv-006")
        cred_after_rollback = orch.review_release.get_credential(cred.credential_id)
        checks["rollback_does_not_resurrect"] = (
            cred_after_rollback.status.value == "INVALIDATED"
            and o6.compliance["action"] == "DEFER_OOD_REVIEW"
            and not o6.review_release["released"]
            and o6.review_release["checks"][0]["reason_code"] == "CREDENTIAL_INVALIDATED"
            and o6.review_release["review_tickets"][0]["ticket_status"] == "APPROVED"
        )

        m7_ok, m7_count = orch.verify_audit_chain()
        m8_ok, m8_count = orch.verify_review_audit_chain()
        checks["both_hash_chains_intact"] = m7_ok and m8_ok

        return {
            "mode": "review-demo",
            "status": "ok" if all(checks.values()) else "checks_failed",
            "all_checks_passed": all(checks.values()),
            "checks": checks,
            "ticket_id": ticket_id,
            "credential_id": cred.credential_id,
            "credential_code": cred.credential_code,
            "granted_scope": cred.scope_layer,
            "adjudication_rationale": decision.adjudication.rationale,
            "coverage_terms": [c.term for c in cred.coverage],
            "rewrite_dsl_after_release": o2.query_tree["dsl"],
            "post_rollback_action": o6.compliance["action"],
            "rollback_reconciliation": reconciliation.to_dict(),
            "audit_chains": {
                "rewrite_ledger": {"verified": m7_ok, "records": m7_count},
                "release_ledger": {"verified": m8_ok, "records": m8_count},
            },
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rx-synonym-router",
        description="Pharmaceutical Rx/OTC search query rewrite, lexicon canary, and compliance CLI.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite WAL database path (defaults to RX_ROUTER_DB_PATH or isolated temp DB for demo/degraded).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal end-to-end rewrite, canary v2, and rollback demo.")
    sub.add_parser("degraded", help="Run degraded/dirty queries and overlap conflict stress checks.")
    sub.add_parser(
        "review-demo",
        help="Run the M8 review-ticket -> adjudicated credential -> reuse -> tightening -> rollback no-resurrect loop.",
    )

    p_pub = sub.add_parser("publish", help="Publish a dictionary release JSON file into SQLite WAL.")
    p_pub.add_argument("--file", required=True, help="Path to dictionary version JSON payload.")

    p_rb = sub.add_parser("rollback", help="Roll back a channel to a target dictionary version.")
    p_rb.add_argument("--channel", default="app_search", help="Target search channel.")
    p_rb.add_argument("--target-version", required=True, help="Version ID to restore.")
    p_rb.add_argument("--reason", default="operator_rollback", help="Rollback reason.")
    p_rb.add_argument("--operator", default="cli", help="Operator identity.")
    p_rb.add_argument("--extend-to", default=None, help="Optional extended effective_to UTC timestamp.")

    p_rw = sub.add_parser("rewrite", help="Execute a single patient query rewrite.")
    p_rw.add_argument("--query", required=True, help="Raw patient search query.")
    p_rw.add_argument("--user-id", default="u-cli-001", help="User identifier for canary bucketing.")
    p_rw.add_argument("--channel", default="app_search", help="Search channel.")
    p_rw.add_argument("--at", default="2026-12-01T12:00:00Z", help="Evaluation UTC timestamp.")

    p_aud = sub.add_parser("audit", help="Inspect persisted audit receipts and verify chain integrity.")
    p_aud.add_argument("--version-id", default=None, help="Filter by lexicon_version_id.")
    p_aud.add_argument("--action", default=None, help="Filter by compliance_action.")
    p_aud.add_argument("--limit", type=int, default=20, help="Maximum receipts to display.")

    p_rt = sub.add_parser("review-ticket", help="Create a manual review ticket for an unconfirmable drug term.")
    p_rt.add_argument("--term", required=True, help="Unconfirmable drug surface to review.")
    p_rt.add_argument("--query", default="", help="Original patient query context.")
    p_rt.add_argument("--user-id", default="u-review-cli", help="User identifier.")
    p_rt.add_argument("--channel", default="app_search", help="Search channel.")
    p_rt.add_argument("--ticket-id", default=None, help="Optional deterministic ticket id.")
    p_rt.add_argument("--at", default="2026-12-02T09:00:00Z", help="Evaluation UTC timestamp.")

    p_rd = sub.add_parser("review-decide", help="Submit a review decision and mint the single release credential.")
    p_rd.add_argument("--ticket-id", required=True, help="Review ticket id.")
    p_rd.add_argument("--decision", required=True, choices=["APPROVE_RELEASE", "REJECT"], help="Review conclusion.")
    p_rd.add_argument("--reviewer", default="reviewer-cli", help="Reviewer identity.")
    p_rd.add_argument("--scope", default=None, choices=["TERM_EXACT", "ALIAS_SET", "GENERIC_GROUP"],
                      help="Requested coverage layer (the system adjudicates the granted layer).")
    p_rd.add_argument("--confirm-generic-group", action="store_true", help="Reviewer attests generic-name identity.")
    p_rd.add_argument("--canonical", default="", help="Confirmed canonical/generic name.")
    p_rd.add_argument("--aliases", default="", help="Comma-separated explicitly verified aliases.")
    p_rd.add_argument("--risk-class", default="", help="Attested risk class, e.g. OTC_A / OTC_B / RX.")
    p_rd.add_argument("--note", default="", help="Review note.")
    p_rd.add_argument("--at", default=None, help="Decision UTC timestamp.")

    p_rv = sub.add_parser("review-verify", help="Verify a search term against reusable release credentials.")
    p_rv.add_argument("--term", required=True, help="Search term to check.")
    p_rv.add_argument("--channel", default="app_search", help="Search channel.")
    p_rv.add_argument("--at", default=None, help="Evaluation UTC timestamp.")

    p_ra = sub.add_parser("review-audit", help="Inspect M8 release audit receipts and verify the chain.")
    p_ra.add_argument("--limit", type=int, default=50, help="Maximum events to display.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "demo":
            output = run_demo_scenario(args.db)
        elif args.command == "degraded":
            output = run_degraded_scenario(args.db)
        elif args.command == "review-demo":
            output = run_review_demo_scenario(args.db)
        else:
            db_path = Path(args.db or os.environ.get("RX_ROUTER_DB_PATH", "/tmp/rx_synonym_router.db"))
            orch = _build_orchestrator(db_path)
            if args.command == "publish":
                payload = orch.publish_lexicon_file(args.file)
                output = {"status": "published", "lexicon": payload.to_dict()}
            elif args.command == "rollback":
                rb, rec = orch.rollback_and_reconcile(
                    channel=args.channel,
                    target_version_id=args.target_version,
                    reason=args.reason,
                    operator=args.operator,
                    extend_effective_to=args.extend_to,
                )
                output = {"status": "rolled_back", "receipt": rb.to_dict(), "reconciliation": rec.to_dict()}
            elif args.command == "rewrite":
                _ensure_baseline_seeded(orch)
                outcome = orch.execute_rewrite(
                    raw_query=args.query,
                    user_id=args.user_id,
                    channel=args.channel,
                    evaluated_at=args.at,
                )
                output = outcome.to_dict()
            elif args.command == "audit":
                receipts = orch.list_receipts(
                    lexicon_version_id=args.version_id,
                    compliance_action=args.action,
                    limit=args.limit,
                )
                chain_ok, total = orch.verify_audit_chain()
                output = {
                    "chain_verified": chain_ok,
                    "total_chain_records": total,
                    "returned": len(receipts),
                    "receipts": [r.to_dict() for r in receipts],
                }
            elif args.command == "review-ticket":
                _ensure_baseline_seeded(orch)
                ticket = orch.create_review_ticket(
                    subject_term=args.term,
                    channel=args.channel,
                    raw_query=args.query,
                    user_id=args.user_id,
                    ticket_id=args.ticket_id,
                    at=args.at,
                )
                output = {"status": "created", "ticket": ticket.to_dict()}
            elif args.command == "review-decide":
                _ensure_baseline_seeded(orch)
                aliases = [item.strip() for item in (args.aliases or "").split(",") if item.strip()]
                result = orch.submit_review_decision(
                    args.ticket_id,
                    args.decision,
                    reviewer=args.reviewer,
                    requested_scope=args.scope,
                    confirm_generic_group=args.confirm_generic_group,
                    confirmed_canonical=args.canonical,
                    confirmed_aliases=aliases,
                    risk_class=args.risk_class,
                    note=args.note,
                    at=args.at,
                )
                output = result.to_dict()
            elif args.command == "review-verify":
                _ensure_baseline_seeded(orch)
                check = orch.review_verify(term=args.term, channel=args.channel, evaluated_at=args.at)
                output = check.to_dict()
            elif args.command == "review-audit":
                events = orch.list_review_audit_events(limit=args.limit)
                chain_ok, total = orch.verify_review_audit_chain()
                output = {
                    "chain_verified": chain_ok,
                    "total_chain_records": total,
                    "returned": len(events),
                    "events": [e.to_dict() for e in events],
                }
            else:
                parser.error(f"Unknown command: {args.command}")
                return 2
    except RouterError as exc:
        print(json.dumps({"error": exc.code, "message": str(exc), "details": exc.details}, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(output, ensure_ascii=False, indent=2))
    if args.command == "review-demo" and not output.get("all_checks_passed", False):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
