"""SQLite WAL store for review tickets, release credentials, and the M8 hash-chained audit ledger.

The store owns four tables added to the shared router database via ``CREATE TABLE IF NOT
EXISTS`` (additive to M1..M7 schema). The credential lifecycle is append-friendly: status
transitions to INVALIDATED/EXPIRED/REVOKED are persisted and there is deliberately **no** code
path that flips a terminal credential back to ACTIVE, so a later rollback cannot resurrect an
invalidated release conclusion.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from rx_synonym_router.core import LexiconDatabase, compute_payload_digest, now_utc_iso

from .contracts import (
    CredentialStatus,
    CoverageTerm,
    ReleaseAuditEventType,
    ReleaseAuditReceipt,
    ReleaseCredential,
    ReviewTicket,
    ReviewTicketStatus,
)

GENESIS_RELEASE_CHAIN_HASH = "0" * 64

REVIEW_RELEASE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS review_tickets (
    ticket_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    request_id TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    subject_term TEXT NOT NULL,
    term_key TEXT NOT NULL,
    raw_query TEXT NOT NULL DEFAULT '',
    context_json TEXT NOT NULL DEFAULT '{}',
    basis_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT '',
    decision_json TEXT NOT NULL DEFAULT '{}',
    decision_digest TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reviewed_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_review_tickets_status
    ON review_tickets(status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_review_tickets_channel_term
    ON review_tickets(channel, term_key);

CREATE TABLE IF NOT EXISTS release_credentials (
    credential_id TEXT PRIMARY KEY,
    credential_code TEXT NOT NULL UNIQUE,
    ticket_id TEXT NOT NULL UNIQUE,
    channel TEXT NOT NULL,
    subject_term TEXT NOT NULL,
    term_key TEXT NOT NULL,
    scope_layer TEXT NOT NULL,
    coverage_json TEXT NOT NULL,
    canonical_generic TEXT NOT NULL DEFAULT '',
    risk_class TEXT NOT NULL DEFAULT 'UNKNOWN',
    atc_code TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '',
    group_digest TEXT NOT NULL DEFAULT '',
    ceiling_action TEXT NOT NULL DEFAULT 'ALLOW_OTC',
    lexicon_version_id TEXT NOT NULL DEFAULT '',
    lexicon_fingerprint TEXT NOT NULL DEFAULT '',
    control_digest TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    reviewer TEXT NOT NULL DEFAULT '',
    decision_digest TEXT NOT NULL DEFAULT '',
    credential_hash TEXT NOT NULL,
    use_count INTEGER NOT NULL DEFAULT 0,
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL DEFAULT '',
    invalidated_at TEXT NOT NULL DEFAULT '',
    invalidation_reason_code TEXT NOT NULL DEFAULT '',
    invalidation_detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_credentials_channel_status
    ON release_credentials(channel, status);

CREATE INDEX IF NOT EXISTS idx_credentials_channel_term
    ON release_credentials(channel, term_key);

CREATE TABLE IF NOT EXISTS review_release_audit_receipts (
    audit_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    ticket_id TEXT NOT NULL DEFAULT '',
    credential_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT 'system',
    payload_json TEXT NOT NULL DEFAULT '{}',
    prev_chain_hash TEXT NOT NULL,
    chain_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_release_audit_event
    ON review_release_audit_receipts(event_type, created_at DESC);

CREATE TABLE IF NOT EXISTS review_policy_changes (
    change_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    version_id TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL DEFAULT '',
    control_digest TEXT NOT NULL DEFAULT '',
    reason_code TEXT NOT NULL,
    operator TEXT NOT NULL DEFAULT 'system',
    invalidated_credential_ids_json TEXT NOT NULL DEFAULT '[]',
    changed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_policy_changes_channel
    ON review_policy_changes(channel, changed_at DESC);
"""


def _chain_hash(prev_hash: str, body: dict[str, Any]) -> str:
    return compute_payload_digest({"prev": prev_hash, "body": body})


def _coverage_to_json(coverage: tuple[CoverageTerm, ...]) -> str:
    return json.dumps([c.to_dict() for c in coverage], ensure_ascii=False)


def _row_to_ticket(row: sqlite3.Row) -> ReviewTicket:
    return ReviewTicket(
        ticket_id=str(row["ticket_id"]),
        idempotency_key=str(row["idempotency_key"] or ""),
        request_id=str(row["request_id"]),
        user_id=str(row["user_id"]),
        channel=str(row["channel"]),
        subject_term=str(row["subject_term"]),
        term_key=str(row["term_key"]),
        raw_query=str(row["raw_query"]),
        context=json.loads(str(row["context_json"] or "{}")),
        basis=json.loads(str(row["basis_json"] or "{}")),
        status=ReviewTicketStatus(str(row["status"])),
        decision=str(row["decision"]),
        reviewer=str(row["reviewer"]),
        decision_payload=json.loads(str(row["decision_json"] or "{}")),
        decision_digest=str(row["decision_digest"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        reviewed_at=str(row["reviewed_at"]),
    )


def _row_to_credential(row: sqlite3.Row) -> ReleaseCredential:
    coverage = tuple(CoverageTerm.from_dict(item) for item in json.loads(str(row["coverage_json"] or "[]")))
    return ReleaseCredential(
        credential_id=str(row["credential_id"]),
        credential_code=str(row["credential_code"]),
        ticket_id=str(row["ticket_id"]),
        channel=str(row["channel"]),
        subject_term=str(row["subject_term"]),
        term_key=str(row["term_key"]),
        scope_layer=str(row["scope_layer"]),
        coverage=coverage,
        status=CredentialStatus(str(row["status"])),
        canonical_generic=str(row["canonical_generic"]),
        risk_class=str(row["risk_class"]),
        atc_code=str(row["atc_code"]),
        group_id=str(row["group_id"]),
        group_digest=str(row["group_digest"]),
        ceiling_action=str(row["ceiling_action"]),
        lexicon_version_id=str(row["lexicon_version_id"]),
        lexicon_fingerprint=str(row["lexicon_fingerprint"]),
        control_digest=str(row["control_digest"]),
        reviewer=str(row["reviewer"]),
        decision_digest=str(row["decision_digest"]),
        credential_hash=str(row["credential_hash"]),
        use_count=int(row["use_count"]),
        issued_at=str(row["issued_at"]),
        expires_at=str(row["expires_at"]),
        invalidated_at=str(row["invalidated_at"]),
        invalidation_reason_code=str(row["invalidation_reason_code"]),
        invalidation_detail=str(row["invalidation_detail"]),
    )


def _row_to_audit(row: sqlite3.Row) -> ReleaseAuditReceipt:
    return ReleaseAuditReceipt(
        audit_id=str(row["audit_id"]),
        event_type=ReleaseAuditEventType(str(row["event_type"])),
        ticket_id=str(row["ticket_id"]),
        credential_id=str(row["credential_id"]),
        channel=str(row["channel"]),
        actor=str(row["actor"]),
        payload=json.loads(str(row["payload_json"] or "{}")),
        prev_chain_hash=str(row["prev_chain_hash"]),
        chain_hash=str(row["chain_hash"]),
        created_at=str(row["created_at"]),
    )


class ReviewReleaseLedgerStore:
    """Append-friendly SQLite store and SHA-256 chain for the M8 review-release lifecycle."""

    def __init__(self, db: LexiconDatabase) -> None:
        self.db = db
        with self.db.transaction() as conn:
            conn.executescript(REVIEW_RELEASE_SCHEMA_SQL)

    # ---------------------------------------------------------------- tickets
    def insert_ticket(self, ticket: ReviewTicket) -> ReviewTicket:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO review_tickets (
                    ticket_id, idempotency_key, request_id, user_id, channel,
                    subject_term, term_key, raw_query, context_json, basis_json,
                    status, decision, reviewer, decision_json, decision_digest,
                    created_at, updated_at, reviewed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket.ticket_id,
                    ticket.idempotency_key or None,
                    ticket.request_id,
                    ticket.user_id,
                    ticket.channel,
                    ticket.subject_term,
                    ticket.term_key,
                    ticket.raw_query,
                    json.dumps(ticket.context, ensure_ascii=False),
                    json.dumps(ticket.basis, ensure_ascii=False),
                    ticket.status.value,
                    ticket.decision,
                    ticket.reviewer,
                    json.dumps(ticket.decision_payload, ensure_ascii=False),
                    ticket.decision_digest,
                    ticket.created_at,
                    ticket.updated_at,
                    ticket.reviewed_at,
                ),
            )
        return ticket

    def get_ticket(self, ticket_id: str) -> ReviewTicket | None:
        with self.db.read_only() as conn:
            row = conn.execute("SELECT * FROM review_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            return _row_to_ticket(row) if row else None

    def get_ticket_by_idempotency_key(self, idempotency_key: str) -> ReviewTicket | None:
        if not idempotency_key:
            return None
        with self.db.read_only() as conn:
            row = conn.execute(
                "SELECT * FROM review_tickets WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return _row_to_ticket(row) if row else None

    def find_open_ticket(self, channel: str, term_key: str) -> ReviewTicket | None:
        """Find the most recent OPEN ticket for a channel+normalized term (pipeline dedup)."""
        with self.db.read_only() as conn:
            row = conn.execute(
                """
                SELECT * FROM review_tickets
                WHERE channel = ? AND term_key = ? AND status = 'OPEN'
                ORDER BY rowid DESC LIMIT 1
                """,
                (channel, term_key),
            ).fetchone()
            return _row_to_ticket(row) if row else None

    def list_tickets(
        self,
        *,
        status: str | None = None,
        channel: str | None = None,
        limit: int = 50,
    ) -> list[ReviewTicket]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status.upper())
        if channel:
            clauses.append("channel = ?")
            params.append(channel)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 500)))
        with self.db.read_only() as conn:
            rows = conn.execute(
                f"SELECT * FROM review_tickets {where} ORDER BY rowid DESC LIMIT ?", params
            ).fetchall()
            return [_row_to_ticket(r) for r in rows]

    def mark_ticket_decided(
        self,
        *,
        ticket_id: str,
        status: ReviewTicketStatus,
        decision: str,
        reviewer: str,
        decision_payload: dict[str, Any],
        decision_digest: str,
        reviewed_at: str,
    ) -> ReviewTicket:
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE review_tickets
                SET status = ?, decision = ?, reviewer = ?, decision_json = ?,
                    decision_digest = ?, reviewed_at = ?, updated_at = ?
                WHERE ticket_id = ?
                """,
                (
                    status.value,
                    decision,
                    reviewer,
                    json.dumps(decision_payload, ensure_ascii=False),
                    decision_digest,
                    reviewed_at,
                    reviewed_at,
                    ticket_id,
                ),
            )
            row = conn.execute("SELECT * FROM review_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            return _row_to_ticket(row)

    # ------------------------------------------------------------- credentials
    def insert_credential(self, credential: ReleaseCredential) -> ReleaseCredential:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO release_credentials (
                    credential_id, credential_code, ticket_id, channel, subject_term, term_key,
                    scope_layer, coverage_json, canonical_generic, risk_class, atc_code,
                    group_id, group_digest, ceiling_action, lexicon_version_id,
                    lexicon_fingerprint, control_digest, status, reviewer, decision_digest,
                    credential_hash, use_count, issued_at, expires_at, invalidated_at,
                    invalidation_reason_code, invalidation_detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    credential.credential_id,
                    credential.credential_code,
                    credential.ticket_id,
                    credential.channel,
                    credential.subject_term,
                    credential.term_key,
                    credential.scope_layer,
                    _coverage_to_json(credential.coverage),
                    credential.canonical_generic,
                    credential.risk_class,
                    credential.atc_code,
                    credential.group_id,
                    credential.group_digest,
                    credential.ceiling_action,
                    credential.lexicon_version_id,
                    credential.lexicon_fingerprint,
                    credential.control_digest,
                    credential.status.value,
                    credential.reviewer,
                    credential.decision_digest,
                    credential.credential_hash,
                    credential.use_count,
                    credential.issued_at,
                    credential.expires_at,
                    credential.invalidated_at,
                    credential.invalidation_reason_code,
                    credential.invalidation_detail,
                ),
            )
        return credential

    def get_credential(self, credential_id: str) -> ReleaseCredential | None:
        with self.db.read_only() as conn:
            row = conn.execute(
                "SELECT * FROM release_credentials WHERE credential_id = ?", (credential_id,)
            ).fetchone()
            return _row_to_credential(row) if row else None

    def get_credential_by_ticket(self, ticket_id: str) -> ReleaseCredential | None:
        with self.db.read_only() as conn:
            row = conn.execute(
                "SELECT * FROM release_credentials WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
            return _row_to_credential(row) if row else None

    def list_credentials(self, *, channel: str | None = None, status: str | None = None) -> list[ReleaseCredential]:
        clauses: list[str] = []
        params: list[Any] = []
        if channel:
            clauses.append("channel = ?")
            params.append(channel)
        if status:
            clauses.append("status = ?")
            params.append(status.upper())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read_only() as conn:
            rows = conn.execute(
                f"SELECT * FROM release_credentials {where} ORDER BY rowid ASC", params
            ).fetchall()
            return [_row_to_credential(r) for r in rows]

    def transition_credential(
        self,
        *,
        credential_id: str,
        status: CredentialStatus,
        at: str,
        reason_code: str = "",
        detail: str = "",
    ) -> ReleaseCredential:
        """Persist a terminal/lifecycle transition. Never changes an INVALIDATED/REVOKED row back."""
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT status FROM release_credentials WHERE credential_id = ?", (credential_id,)
            ).fetchone()
            if row is None:
                raise KeyError(credential_id)
            current = str(row["status"])
            # Terminal tombstone protection at the storage layer.
            if current in (CredentialStatus.INVALIDATED.value, CredentialStatus.REVOKED.value):
                return _row_to_credential(
                    conn.execute(
                        "SELECT * FROM release_credentials WHERE credential_id = ?", (credential_id,)
                    ).fetchone()
                )
            conn.execute(
                """
                UPDATE release_credentials
                SET status = ?, invalidated_at = ?, invalidation_reason_code = ?, invalidation_detail = ?
                WHERE credential_id = ?
                """,
                (status.value, at if status == CredentialStatus.INVALIDATED else "", reason_code, detail, credential_id),
            )
            return _row_to_credential(
                conn.execute(
                    "SELECT * FROM release_credentials WHERE credential_id = ?", (credential_id,)
                ).fetchone()
            )

    def increment_use_count(self, credential_id: str) -> ReleaseCredential:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE release_credentials SET use_count = use_count + 1 WHERE credential_id = ?",
                (credential_id,),
            )
            return _row_to_credential(
                conn.execute(
                    "SELECT * FROM release_credentials WHERE credential_id = ?", (credential_id,)
                ).fetchone()
            )

    # ------------------------------------------------------------- audit chain
    def append_audit_event(
        self,
        event_type: ReleaseAuditEventType,
        *,
        channel: str,
        payload: dict[str, Any],
        ticket_id: str = "",
        credential_id: str = "",
        actor: str = "system",
        at: str | None = None,
    ) -> ReleaseAuditReceipt:
        """Append a chained release-audit receipt (SHA-256 over prev hash + canonical body)."""
        audit_id = f"rra-{uuid.uuid4().hex[:14]}"
        created_at = at or now_utc_iso()
        with self.db.transaction() as conn:
            prev_row = conn.execute(
                "SELECT chain_hash FROM review_release_audit_receipts ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(prev_row["chain_hash"]) if prev_row else GENESIS_RELEASE_CHAIN_HASH
            body = {
                "audit_id": audit_id,
                "event_type": event_type.value,
                "ticket_id": ticket_id,
                "credential_id": credential_id,
                "channel": channel,
                "actor": actor,
                "payload": payload,
                "created_at": created_at,
            }
            chain_hash = _chain_hash(prev_hash, body)
            conn.execute(
                """
                INSERT INTO review_release_audit_receipts (
                    audit_id, event_type, ticket_id, credential_id, channel, actor,
                    payload_json, prev_chain_hash, chain_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    event_type.value,
                    ticket_id,
                    credential_id,
                    channel,
                    actor,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    prev_hash,
                    chain_hash,
                    created_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM review_release_audit_receipts WHERE audit_id = ?", (audit_id,)
            ).fetchone()
            return _row_to_audit(row)

    def list_audit_events(self, *, limit: int = 100) -> list[ReleaseAuditReceipt]:
        with self.db.read_only() as conn:
            rows = conn.execute(
                "SELECT * FROM review_release_audit_receipts ORDER BY rowid DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
            return [_row_to_audit(r) for r in rows]

    def verify_chain_integrity(self) -> tuple[bool, int]:
        """Recompute the M8 hash chain to detect tampering or broken linkage."""
        with self.db.read_only() as conn:
            rows = conn.execute(
                "SELECT * FROM review_release_audit_receipts ORDER BY rowid ASC"
            ).fetchall()
        expected_prev = GENESIS_RELEASE_CHAIN_HASH
        for row in rows:
            if str(row["prev_chain_hash"]) != expected_prev:
                return False, len(rows)
            payload = json.loads(str(row["payload_json"] or "{}"))
            body = {
                "audit_id": str(row["audit_id"]),
                "event_type": str(row["event_type"]),
                "ticket_id": str(row["ticket_id"]),
                "credential_id": str(row["credential_id"]),
                "channel": str(row["channel"]),
                "actor": str(row["actor"]),
                "payload": payload,
                "created_at": str(row["created_at"]),
            }
            if _chain_hash(expected_prev, body) != str(row["chain_hash"]):
                return False, len(rows)
            expected_prev = str(row["chain_hash"])
        return True, len(rows)

    # --------------------------------------------------------- policy change log
    def insert_policy_change(
        self,
        *,
        change_id: str,
        channel: str,
        version_id: str,
        fingerprint: str,
        control_digest: str,
        reason_code: str,
        operator: str,
        invalidated_credential_ids: tuple[str, ...],
        changed_at: str,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO review_policy_changes (
                    change_id, channel, version_id, fingerprint, control_digest,
                    reason_code, operator, invalidated_credential_ids_json, changed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    change_id,
                    channel,
                    version_id,
                    fingerprint,
                    control_digest,
                    reason_code,
                    operator,
                    json.dumps(list(invalidated_credential_ids), ensure_ascii=False),
                    changed_at,
                ),
            )

    def list_policy_changes(self, channel: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM review_policy_changes"
        params: list[Any] = []
        if channel:
            sql += " WHERE channel = ?"
            params.append(channel)
        sql += " ORDER BY rowid DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self.db.read_only() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [dict(r) for r in rows]


# Vocabulary aliases.
CredentialLedgerStore = ReviewReleaseLedgerStore
ReleaseCredentialStore = ReviewReleaseLedgerStore
