"""Pure stdlib HTTP JSON API and dispatch layer for the pharmaceutical synonym router."""

from __future__ import annotations

import argparse
import json
import os
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from rx_synonym_router import __version__
from rx_synonym_router.core import (
    LexiconDatabase,
    LexiconOverlapError,
    LexiconVersionNotFoundError,
    QueryValidationError,
    RouterError,
    load_rx_policy,
)
from rx_synonym_router.review_release.contracts import (
    ReviewCredentialNotFoundError,
    ReviewDecisionError,
    ReviewTicketNotFoundError,
)
from rx_synonym_router.rewrite_audit_log.service import RewriteAuditOrchestrator

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness, WAL mode, and active dictionary count"},
    {"method": "GET", "path": "/routes", "summary": "List available JSON API endpoints"},
    {"method": "POST", "path": "/api/rewrite", "summary": "Execute query rewrite, compliance gate, and audit"},
    {"method": "POST", "path": "/api/lexicon/publish", "summary": "Publish a versioned synonym & compliance dictionary"},
    {"method": "POST", "path": "/api/lexicon/rollback", "summary": "Roll back a channel to a prior dictionary version"},
    {"method": "GET", "path": "/api/audit", "summary": "Query persisted rewrite audit receipts and hash chain status"},
    {"method": "POST", "path": "/api/review/tickets", "summary": "Create a manual-review ticket for an unconfirmable drug term"},
    {"method": "GET", "path": "/api/review/tickets", "summary": "List review tickets with optional status/channel filters"},
    {"method": "POST", "path": "/api/review/tickets/{ticket_id}/decision", "summary": "Submit review decision; system adjudicates scope and mints one credential"},
    {"method": "GET", "path": "/api/review/credentials", "summary": "List reusable release credentials with status filters"},
    {"method": "GET", "path": "/api/review/credentials/{credential_id}", "summary": "Fetch a single release credential and its hash"},
    {"method": "POST", "path": "/api/review/verify", "summary": "Verify whether a term is covered by a valid release credential"},
    {"method": "GET", "path": "/api/review/audit", "summary": "Query M8 release credential audit chain and verify integrity"},
    {"method": "POST", "path": "/api/review/policy-change", "summary": "Notify a rule/policy tightening and durably sweep stale credentials"},
)


class RouterAppContext:
    """Thread-safe runtime container backing HTTP handlers and in-process dispatch."""

    def __init__(
        self,
        db_path: str | Path,
        manifest_dir: str | Path | None = None,
        *,
        auto_seed_baseline: bool = True,
    ) -> None:
        self.db = LexiconDatabase(db_path=db_path, manifest_dir=manifest_dir)
        self.policy = load_rx_policy()
        self.orchestrator = RewriteAuditOrchestrator(db=self.db, policy=self.policy)
        if auto_seed_baseline and not self.orchestrator.lexicon.list_versions():
            baseline = Path(__file__).resolve().parents[2] / "sample_data" / "lexicon_v1_baseline.json"
            if baseline.is_file():
                self.orchestrator.publish_lexicon_file(baseline)


def _error_response(status: int, code: str, message: str, details: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    return status, {
        "error": code,
        "message": message,
        "details": details or {},
    }


def dispatch(
    method: str,
    path: str,
    body: dict[str, Any] | None,
    query_params: dict[str, list[str]] | None,
    ctx: RouterAppContext,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP route dispatcher returning (status_code, json_payload)."""
    verb = method.upper()
    clean_path = path.rstrip("/") or "/"
    params = query_params or {}
    payload = body if isinstance(body, dict) else {}

    try:
        if verb == "GET" and clean_path == "/healthz":
            versions = ctx.orchestrator.lexicon.list_versions()
            chain_ok, total = ctx.orchestrator.verify_audit_chain()
            review_chain_ok, review_total = ctx.orchestrator.verify_review_audit_chain()
            active_credentials = len(
                ctx.orchestrator.list_release_credentials(status="ACTIVE")
            )
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "rx_synonym_router",
                "version": __version__,
                "journal_mode": ctx.db.get_journal_mode(),
                "registered_lexicon_versions": len(versions),
                "audit_chain_verified": chain_ok,
                "audit_records": total,
                "review_release_chain_verified": review_chain_ok,
                "review_release_audit_records": review_total,
                "active_release_credentials": active_credentials,
            }

        if verb == "GET" and clean_path == "/routes":
            return HTTPStatus.OK, {
                "service": "rx_synonym_router",
                "routes": list(ROUTE_CATALOG),
            }

        if verb == "POST" and clean_path == "/api/rewrite":
            if "query" not in payload:
                return _error_response(HTTPStatus.BAD_REQUEST, "MISSING_FIELD", "Field 'query' is required.")
            outcome = ctx.orchestrator.execute_rewrite(
                raw_query=str(payload["query"]),
                user_id=str(payload.get("user_id", "u-api-guest")),
                channel=str(payload.get("channel", ctx.policy.get("default_channel", "app_search"))),
                request_id=payload.get("request_id"),
                evaluated_at=payload.get("evaluated_at") or payload.get("timestamp") or "2026-12-01T12:00:00Z",
            )
            return HTTPStatus.OK, outcome.to_dict()

        if verb == "POST" and clean_path == "/api/lexicon/publish":
            required_keys = ("version_id", "effective_from", "effective_to")
            missing = [k for k in required_keys if k not in payload]
            if missing:
                return _error_response(
                    HTTPStatus.BAD_REQUEST,
                    "MISSING_FIELD",
                    f"Missing required fields: {', '.join(missing)}",
                )
            published = ctx.orchestrator.publish_lexicon(payload)
            return HTTPStatus.CREATED, {
                "status": "published",
                "lexicon": published.to_dict(),
            }

        if verb == "POST" and clean_path == "/api/lexicon/rollback":
            if "target_version_id" not in payload:
                return _error_response(
                    HTTPStatus.BAD_REQUEST,
                    "MISSING_FIELD",
                    "Field 'target_version_id' is required.",
                )
            rb_receipt, reconciliation = ctx.orchestrator.rollback_and_reconcile(
                channel=str(payload.get("channel", "app_search")),
                target_version_id=str(payload["target_version_id"]),
                reason=str(payload.get("reason", "api_rollback")),
                operator=str(payload.get("operator", "api")),
                extend_effective_to=payload.get("extend_effective_to"),
                replay_timestamp=payload.get("replay_timestamp"),
            )
            return HTTPStatus.OK, {
                "status": "rolled_back",
                "receipt": rb_receipt.to_dict(),
                "reconciliation": reconciliation.to_dict(),
            }

        if verb == "GET" and clean_path == "/api/audit":
            version_id = params.get("version_id", [None])[0]
            action = params.get("action", [None])[0]
            limit_raw = params.get("limit", ["50"])[0]
            try:
                limit = int(limit_raw)
            except ValueError:
                return _error_response(HTTPStatus.BAD_REQUEST, "INVALID_PARAM", "Parameter 'limit' must be an integer.")
            receipts = ctx.orchestrator.list_receipts(
                lexicon_version_id=version_id,
                compliance_action=action,
                limit=limit,
            )
            chain_ok, total = ctx.orchestrator.verify_audit_chain()
            return HTTPStatus.OK, {
                "chain_verified": chain_ok,
                "total_chain_records": total,
                "returned": len(receipts),
                "cache_stats": ctx.orchestrator.expander.cache_stats().to_dict(),
                "versions": [v.to_dict() for v in ctx.orchestrator.lexicon.list_versions()],
                "receipts": [r.to_dict() for r in receipts],
            }

        # ----------------------------------------------------------- M8 review release
        path_parts = [p for p in clean_path.split("/") if p]

        if verb == "POST" and clean_path == "/api/review/tickets":
            if "subject_term" not in payload:
                return _error_response(
                    HTTPStatus.BAD_REQUEST, "MISSING_FIELD", "Field 'subject_term' is required."
                )
            ticket = ctx.orchestrator.create_review_ticket(
                subject_term=str(payload["subject_term"]),
                channel=str(payload.get("channel", ctx.policy.get("default_channel", "app_search"))),
                raw_query=str(payload.get("raw_query", payload.get("query", ""))),
                request_id=str(payload.get("request_id", "")),
                user_id=str(payload.get("user_id", "u-review-api")),
                ticket_id=payload.get("ticket_id"),
                idempotency_key=payload.get("idempotency_key"),
                context=payload.get("context") if isinstance(payload.get("context"), dict) else None,
                basis=payload.get("basis") if isinstance(payload.get("basis"), dict) else None,
                at=payload.get("at") or payload.get("evaluated_at"),
            )
            return HTTPStatus.CREATED, {"status": "created", "ticket": ticket.to_dict()}

        if verb == "GET" and clean_path == "/api/review/tickets":
            status = params.get("status", [None])[0]
            channel = params.get("channel", [None])[0]
            try:
                limit = int(params.get("limit", ["50"])[0])
            except ValueError:
                return _error_response(HTTPStatus.BAD_REQUEST, "INVALID_PARAM", "Parameter 'limit' must be an integer.")
            tickets = ctx.orchestrator.list_review_tickets(status=status, channel=channel, limit=limit)
            return HTTPStatus.OK, {"returned": len(tickets), "tickets": [t.to_dict() for t in tickets]}

        if (
            verb == "POST"
            and len(path_parts) == 5
            and path_parts[0:3] == ["api", "review", "tickets"]
            and path_parts[4] == "decision"
        ):
            ticket_id = path_parts[3]
            if "decision" not in payload:
                return _error_response(
                    HTTPStatus.BAD_REQUEST, "MISSING_FIELD",
                    "Field 'decision' is required (APPROVE_RELEASE or REJECT).",
                )
            aliases = payload.get("confirmed_aliases", [])
            if not isinstance(aliases, list):
                return _error_response(
                    HTTPStatus.BAD_REQUEST, "REVIEW_DECISION_INVALID",
                    "Field 'confirmed_aliases' must be a list of strings.",
                )
            result = ctx.orchestrator.submit_review_decision(
                ticket_id,
                str(payload["decision"]),
                reviewer=str(payload.get("reviewer", "reviewer-api")),
                requested_scope=payload.get("requested_scope"),
                confirm_generic_group=bool(payload.get("confirm_generic_group", False)),
                confirmed_canonical=str(payload.get("confirmed_canonical", "")),
                confirmed_aliases=[str(a) for a in aliases],
                risk_class=str(payload.get("risk_class", "")),
                note=str(payload.get("note", "")),
                at=payload.get("at") or payload.get("decided_at"),
            )
            return HTTPStatus.OK, result.to_dict()

        if verb == "GET" and clean_path == "/api/review/credentials":
            channel = params.get("channel", [None])[0]
            status = params.get("status", [None])[0]
            credentials = ctx.orchestrator.list_release_credentials(channel=channel, status=status)
            return HTTPStatus.OK, {
                "returned": len(credentials),
                "credentials": [c.to_dict() for c in credentials],
            }

        if (
            verb == "GET"
            and len(path_parts) == 4
            and path_parts[:3] == ["api", "review", "credentials"]
        ):
            credential = ctx.orchestrator.review_release.get_credential(path_parts[3])
            return HTTPStatus.OK, {"credential": credential.to_dict()}

        if verb == "POST" and clean_path == "/api/review/verify":
            if "term" not in payload:
                return _error_response(HTTPStatus.BAD_REQUEST, "MISSING_FIELD", "Field 'term' is required.")
            check = ctx.orchestrator.review_verify(
                term=str(payload["term"]),
                channel=str(payload.get("channel", ctx.policy.get("default_channel", "app_search"))),
                evaluated_at=payload.get("at") or payload.get("evaluated_at"),
            )
            return HTTPStatus.OK, check.to_dict()

        if verb == "GET" and clean_path == "/api/review/audit":
            try:
                limit = int(params.get("limit", ["100"])[0])
            except ValueError:
                return _error_response(HTTPStatus.BAD_REQUEST, "INVALID_PARAM", "Parameter 'limit' must be an integer.")
            events = ctx.orchestrator.list_review_audit_events(limit=limit)
            chain_ok, total = ctx.orchestrator.verify_review_audit_chain()
            return HTTPStatus.OK, {
                "chain_verified": chain_ok,
                "total_chain_records": total,
                "returned": len(events),
                "events": [e.to_dict() for e in events],
            }

        if verb == "POST" and clean_path == "/api/review/policy-change":
            sweep = ctx.orchestrator.review_release.notify_policy_change(
                channel=str(payload.get("channel", ctx.policy.get("default_channel", "app_search"))),
                version_id=str(payload.get("version_id", "")),
                fingerprint=str(payload.get("fingerprint", "")),
                rules=payload.get("rules") if isinstance(payload.get("rules"), list) else (),
                reason_code=str(payload.get("reason_code", "POLICY_RULES_CHANGED")),
                operator=str(payload.get("operator", "policy-engine")),
                at=payload.get("at"),
            )
            return HTTPStatus.OK, {"status": "swept", "sweep": sweep.to_dict()}

        return _error_response(HTTPStatus.NOT_FOUND, "ROUTE_NOT_FOUND", f"No route matches {verb} {clean_path}.")
    except LexiconOverlapError as exc:
        return _error_response(HTTPStatus.CONFLICT, exc.code, str(exc), exc.details)
    except LexiconVersionNotFoundError as exc:
        return _error_response(HTTPStatus.NOT_FOUND, exc.code, str(exc), exc.details)
    except ReviewTicketNotFoundError as exc:
        return _error_response(HTTPStatus.NOT_FOUND, exc.code, str(exc), exc.details)
    except ReviewCredentialNotFoundError as exc:
        return _error_response(HTTPStatus.NOT_FOUND, exc.code, str(exc), exc.details)
    except ReviewDecisionError as exc:
        return _error_response(HTTPStatus.BAD_REQUEST, exc.code, str(exc), exc.details)
    except QueryValidationError as exc:
        return _error_response(HTTPStatus.BAD_REQUEST, exc.code, str(exc), exc.details)
    except RouterError as exc:
        return _error_response(HTTPStatus.UNPROCESSABLE_ENTITY, exc.code, str(exc), exc.details)


def make_http_server(host: str, port: int, ctx: RouterAppContext) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to RouterAppContext."""

    class _RouterRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _handle(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            query_params = urllib.parse.parse_qs(parsed.query)
            body_dict: dict[str, Any] | None = None

            if method in ("POST", "PUT", "PATCH"):
                content_len = int(self.headers.get("Content-Length", "0") or "0")
                if content_len > 1_048_576:
                    self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "PAYLOAD_TOO_LARGE"})
                    return
                raw_bytes = self.rfile.read(content_len) if content_len > 0 else b"{}"
                try:
                    decoded = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "INVALID_JSON", "message": f"Malformed JSON body: {exc}"},
                    )
                    return
                if not isinstance(decoded, dict):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "INVALID_JSON", "message": "Request body must be a JSON object."},
                    )
                    return
                body_dict = decoded

            status, response_body = dispatch(method, parsed.path, body_dict, query_params, ctx)
            self._send_json(status, response_body)

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

    return ThreadingHTTPServer((host, port), _RouterRequestHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start rx_synonym_router HTTP API server.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--db",
        default=os.environ.get("RX_ROUTER_DB_PATH", "/tmp/rx_synonym_router.db"),
    )
    parser.add_argument(
        "--manifest-dir",
        default=os.environ.get("RX_ROUTER_MANIFEST_DIR", "/tmp/rx_manifests"),
    )
    args = parser.parse_args(argv)

    ctx = RouterAppContext(db_path=args.db, manifest_dir=args.manifest_dir)
    server = make_http_server(args.host, args.port, ctx)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
