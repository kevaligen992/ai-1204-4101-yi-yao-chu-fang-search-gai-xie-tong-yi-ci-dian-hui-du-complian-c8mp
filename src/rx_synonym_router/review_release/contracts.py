"""Public contracts for manual review tickets, adjudicated release credentials, and audit receipts (M8).

The module closes the loop between the ``DEFER_OOD_REVIEW`` rewrite entry and subsequent
search results: a pharmacist review decision is turned into a *reusable* release credential
whose coverage layer (exact term / verified alias set / pinned generic group) is decided by
the system with machine-readable basis, and every lifecycle transition is persisted in a
SHA-256 chained audit ledger.

Hard invariants enforced across the module:

* A credential can only release the OOD/unconfirmed door; it never downgrades an already
  effective BLOCK / Rx / channel-restriction control (live tightening guard).
* A credential is bound to the lexicon fingerprint and control digest at issuance; any
  policy/rule change durably invalidates it.
* Rollback never reactivates an invalidated credential (status/tombstone is append-only).
* One review ticket yields at most one credential (``release_credentials.ticket_id`` UNIQUE
  plus idempotent replay).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from rx_synonym_router.core import RouterError


class ReviewTicketNotFoundError(RouterError):
    """Raised when a review ticket id does not exist in the review ledger."""

    code = "REVIEW_TICKET_NOT_FOUND"


class ReviewCredentialNotFoundError(RouterError):
    """Raised when a release credential id does not exist."""

    code = "REVIEW_CREDENTIAL_NOT_FOUND"


class ReviewDecisionError(RouterError):
    """Raised when a review decision payload is structurally invalid."""

    code = "REVIEW_DECISION_INVALID"


class ReviewTicketStatus(str, Enum):
    """Lifecycle status of a manual review ticket (复核单)."""

    OPEN = "OPEN"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ReviewDecision(str, Enum):
    """Pharmacist / operator conclusion submitted for a review ticket."""

    APPROVE_RELEASE = "APPROVE_RELEASE"
    REJECT = "REJECT"


class ReleaseScopeLayer(str, Enum):
    """Coverage layer adjudicated by the system (not chosen unilaterally by the reviewer)."""

    TERM_EXACT = "TERM_EXACT"
    ALIAS_SET = "ALIAS_SET"
    GENERIC_GROUP = "GENERIC_GROUP"

    @property
    def rank(self) -> int:
        """Breadth ordering: exact surface < explicit verified aliases < pinned generic group."""
        return {"TERM_EXACT": 1, "ALIAS_SET": 2, "GENERIC_GROUP": 3}[self.value]

    @property
    def label_zh(self) -> str:
        return {
            "TERM_EXACT": "原词精确层",
            "ALIAS_SET": "已核实别名集层",
            "GENERIC_GROUP": "通用名组层",
        }[self.value]


class CredentialStatus(str, Enum):
    """Durable credential lifecycle state. INVALIDATED/REVOKED are terminal and never revived."""

    ACTIVE = "ACTIVE"
    INVALIDATED = "INVALIDATED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


class ReleaseAuditEventType(str, Enum):
    """Event types written to the M8 tamper-evident release audit chain."""

    TICKET_CREATED = "TICKET_CREATED"
    TICKET_DECISION_RECORDED = "TICKET_DECISION_RECORDED"
    CREDENTIAL_ISSUED = "CREDENTIAL_ISSUED"
    CREDENTIAL_ISSUANCE_BLOCKED = "CREDENTIAL_ISSUANCE_BLOCKED"
    CREDENTIAL_REUSED = "CREDENTIAL_REUSED"
    CREDENTIAL_DENIED = "CREDENTIAL_DENIED"
    CREDENTIAL_INVALIDATED = "CREDENTIAL_INVALIDATED"
    POLICY_CHANGE_SWEEP = "POLICY_CHANGE_SWEEP"


# Machine-readable adjudication / denial reason codes (the "依据" backbone).
BASIS_REQUESTED_LAYER = "REQUESTED_LAYER"
BASIS_DEFAULT_TERM_EXACT = "DEFAULT_TERM_EXACT"
BASIS_LAYER_GRANTED = "LAYER_GRANTED"
BASIS_GENERIC_ATTESTATION_PRESENT = "GENERIC_ATTESTATION_PRESENT"
BASIS_GENERIC_ATTESTATION_MISSING = "GENERIC_ATTESTATION_MISSING"
BASIS_GROUP_RESOLVED_FROM_LEDGER = "GROUP_RESOLVED_FROM_LEDGER"
BASIS_GROUP_BUILT_FROM_REVIEW_CLUSTER = "GROUP_BUILT_FROM_REVIEW_CLUSTER"
BASIS_GROUP_UNRESOLVED = "GROUP_UNRESOLVED"
BASIS_GROUP_CLASS_PERMISSIVE = "GROUP_CLASS_PERMISSIVE"
BASIS_GROUP_CLASS_TOO_STRICT = "GROUP_CLASS_TOO_STRICT"
BASIS_POLICY_GROUP_SCOPE_DISABLED = "POLICY_GROUP_SCOPE_DISABLED"
BASIS_RISK_CLASS_NOT_ALLOWED = "RISK_CLASS_NOT_ALLOWED"
BASIS_VERIFIED_ALIASES_PRESENT = "VERIFIED_ALIASES_PRESENT"
BASIS_NO_VERIFIED_ALIASES = "NO_VERIFIED_ALIASES"
BASIS_CONTROL_POSTURE_PERMISSIVE = "CONTROL_POSTURE_PERMISSIVE"
BASIS_CONTROL_TIGHTENED = "CONTROL_TIGHTENED"
BASIS_MEMBERSHIP_DIGEST_PINNED = "MEMBERSHIP_DIGEST_PINNED"
BASIS_DOWNGRADED_SAFER_LAYER = "DOWNGRADED_SAFER_LAYER"

DENY_CREDENTIAL_INACTIVE = "CREDENTIAL_INACTIVE"
DENY_CREDENTIAL_EXPIRED = "CREDENTIAL_EXPIRED"
DENY_TERM_NOT_COVERED = "TERM_NOT_COVERED"
DENY_POLICY_VERSION_CHANGED = "POLICY_VERSION_CHANGED"
DENY_CONTROL_TIGHTENED = "CONTROL_TIGHTENED"
DENY_GROUP_MEMBERSHIP_DRIFT = "GROUP_MEMBERSHIP_DRIFT"


@dataclass(frozen=True)
class ReviewReleasePolicy:
    """Runtime policy for scope adjudication and credential lifetime (``configs/rx_policy.json``)."""

    enabled: bool = True
    default_scope_layer: str = ReleaseScopeLayer.TERM_EXACT.value
    allow_generic_group_scope: bool = True
    generic_scope_allowed_risk_classes: tuple[str, ...] = ("OTC_A", "OTC_B")
    credential_ttl_hours: float = 0.0  # 0 disables time expiry; policy changes still invalidate.
    record_usage_receipts: bool = True
    auto_create_tickets_on_defer: bool = True

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "ReviewReleasePolicy":
        if not raw:
            return cls()
        classes = raw.get("generic_scope_allowed_risk_classes", ("OTC_A", "OTC_B"))
        if isinstance(classes, str):
            classes = [c.strip() for c in classes.split(",") if c.strip()]
        return cls(
            enabled=bool(raw.get("enabled", True)),
            default_scope_layer=str(raw.get("default_scope_layer", ReleaseScopeLayer.TERM_EXACT.value)),
            allow_generic_group_scope=bool(raw.get("allow_generic_group_scope", True)),
            generic_scope_allowed_risk_classes=tuple(str(c).upper() for c in classes),
            credential_ttl_hours=float(raw.get("credential_ttl_hours", 0.0) or 0.0),
            record_usage_receipts=bool(raw.get("record_usage_receipts", True)),
            auto_create_tickets_on_defer=bool(raw.get("auto_create_tickets_on_defer", True)),
        )


@dataclass(frozen=True)
class CoverageTerm:
    """A single surface covered by a credential with its normalization key and provenance."""

    term: str
    key: str
    source: str  # review_subject | reviewer_verified | pinned_group_member | review_attested_group

    def to_dict(self) -> dict[str, Any]:
        return {"term": self.term, "key": self.key, "source": self.source}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CoverageTerm":
        return cls(term=str(raw["term"]), key=str(raw["key"]), source=str(raw.get("source", "")))


@dataclass(frozen=True)
class AdjudicationBasis:
    """One deterministic reason-code entry explaining the system's coverage decision."""

    code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "detail": self.detail}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AdjudicationBasis":
        return cls(code=str(raw["code"]), detail=str(raw.get("detail", "")))


@dataclass(frozen=True)
class ControlRuleMatch:
    """A current effective control rule governing (part of) a credential's coverage scope."""

    rule_id: str
    term: str
    action: str
    priority: int
    matched_via: str
    notice_code: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "term": self.term,
            "action": self.action,
            "priority": self.priority,
            "matched_via": self.matched_via,
            "notice_code": self.notice_code,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ControlPosture:
    """Strictest currently-effective regulatory posture over a coverage set."""

    strictest_action: str
    strictest_priority: int
    ceiling_action: str
    tightened: bool
    matches: tuple[ControlRuleMatch, ...] = ()
    implicit_class: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "strictest_action": self.strictest_action,
            "strictest_priority": self.strictest_priority,
            "ceiling_action": self.ceiling_action,
            "tightened": self.tightened,
            "implicit_class": self.implicit_class,
            "matches": [m.to_dict() for m in self.matches],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ControlPosture":
        return cls(
            strictest_action=str(raw.get("strictest_action", "ALLOW_OTC")),
            strictest_priority=int(raw.get("strictest_priority", 10)),
            ceiling_action=str(raw.get("ceiling_action", "ALLOW_OTC")),
            tightened=bool(raw.get("tightened", False)),
            matches=tuple(ControlRuleMatch(**m) for m in raw.get("matches", [])),
            implicit_class=str(raw.get("implicit_class", "")),
        )


@dataclass(frozen=True)
class ReviewGroupEvidence:
    """Pinned generic-name group evidence used by the adjudicator (M4 group or reviewer cluster)."""

    group_id: str
    canonical_generic: str
    members: tuple[str, ...]
    atc_code: str = ""
    otc_class: str = "UNKNOWN"

    @classmethod
    def from_group(cls, group: Any) -> "ReviewGroupEvidence":
        """Adapt an M4 ``CanonicalGenericGroup`` (duck-typed) into M8 evidence."""
        return cls(
            group_id=str(getattr(group, "group_id")),
            canonical_generic=str(getattr(group, "canonical_generic")),
            members=tuple(str(m) for m in getattr(group, "members")),
            atc_code=str(getattr(group, "atc_code", "")),
            otc_class=str(getattr(group, "otc_class", "UNKNOWN")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "canonical_generic": self.canonical_generic,
            "members": list(self.members),
            "atc_code": self.atc_code,
            "otc_class": self.otc_class,
        }


@dataclass(frozen=True)
class ScopeAdjudication:
    """System-ruled coverage layer plus the full basis trail (the answer to '覆盖到哪一层、依据是什么')."""

    decision: str
    requested_layer: str
    granted_layer: str | None
    issuable: bool
    canonical_generic: str
    risk_class: str
    atc_code: str
    group_id: str
    group_digest: str
    coverage: tuple[CoverageTerm, ...]
    basis: tuple[AdjudicationBasis, ...]
    rationale: str
    control_posture: ControlPosture | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "requested_layer": self.requested_layer,
            "granted_layer": self.granted_layer,
            "issuable": self.issuable,
            "canonical_generic": self.canonical_generic,
            "risk_class": self.risk_class,
            "atc_code": self.atc_code,
            "group_id": self.group_id,
            "group_digest": self.group_digest,
            "coverage": [c.to_dict() for c in self.coverage],
            "coverage_count": len(self.coverage),
            "basis": [b.to_dict() for b in self.basis],
            "rationale": self.rationale,
            "control_posture": self.control_posture.to_dict() if self.control_posture else None,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ScopeAdjudication":
        return cls(
            decision=str(raw.get("decision", ReviewDecision.APPROVE_RELEASE.value)),
            requested_layer=str(raw.get("requested_layer", ReleaseScopeLayer.TERM_EXACT.value)),
            granted_layer=raw.get("granted_layer"),
            issuable=bool(raw.get("issuable", False)),
            canonical_generic=str(raw.get("canonical_generic", "")),
            risk_class=str(raw.get("risk_class", "UNKNOWN")),
            atc_code=str(raw.get("atc_code", "")),
            group_id=str(raw.get("group_id", "")),
            group_digest=str(raw.get("group_digest", "")),
            coverage=tuple(CoverageTerm.from_dict(c) for c in raw.get("coverage", [])),
            basis=tuple(AdjudicationBasis.from_dict(b) for b in raw.get("basis", [])),
            rationale=str(raw.get("rationale", "")),
            control_posture=ControlPosture.from_dict(raw["control_posture"])
            if raw.get("control_posture")
            else None,
        )


@dataclass(frozen=True)
class ReviewTicket:
    """Persistent manual review ticket (复核单) for one unconfirmable drug surface."""

    ticket_id: str
    channel: str
    subject_term: str
    term_key: str
    status: ReviewTicketStatus
    idempotency_key: str = ""
    request_id: str = ""
    user_id: str = ""
    raw_query: str = ""
    context: dict[str, Any] = field(default_factory=dict)
    basis: dict[str, Any] = field(default_factory=dict)
    decision: str = ""
    reviewer: str = ""
    decision_payload: dict[str, Any] = field(default_factory=dict)
    decision_digest: str = ""
    created_at: str = ""
    updated_at: str = ""
    reviewed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "idempotency_key": self.idempotency_key,
            "request_id": self.request_id,
            "user_id": self.user_id,
            "channel": self.channel,
            "subject_term": self.subject_term,
            "term_key": self.term_key,
            "raw_query": self.raw_query,
            "context": dict(self.context),
            "basis": dict(self.basis),
            "status": self.status.value,
            "decision": self.decision,
            "reviewer": self.reviewer,
            "decision_payload": dict(self.decision_payload),
            "decision_digest": self.decision_digest,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "reviewed_at": self.reviewed_at,
        }


@dataclass(frozen=True)
class ReleaseCredential:
    """Reusable, verifiable release credential (放行凭据) bound to one ticket and one policy basis."""

    credential_id: str
    credential_code: str
    ticket_id: str
    channel: str
    subject_term: str
    term_key: str
    scope_layer: str
    coverage: tuple[CoverageTerm, ...]
    status: CredentialStatus
    canonical_generic: str = ""
    risk_class: str = "UNKNOWN"
    atc_code: str = ""
    group_id: str = ""
    group_digest: str = ""
    ceiling_action: str = "ALLOW_OTC"
    lexicon_version_id: str = ""
    lexicon_fingerprint: str = ""
    control_digest: str = ""
    reviewer: str = ""
    decision_digest: str = ""
    credential_hash: str = ""
    use_count: int = 0
    issued_at: str = ""
    expires_at: str = ""
    invalidated_at: str = ""
    invalidation_reason_code: str = ""
    invalidation_detail: str = ""

    @property
    def coverage_keys(self) -> frozenset[str]:
        return frozenset(c.key for c in self.coverage)

    def to_dict(self) -> dict[str, Any]:
        return {
            "credential_id": self.credential_id,
            "credential_code": self.credential_code,
            "ticket_id": self.ticket_id,
            "channel": self.channel,
            "subject_term": self.subject_term,
            "term_key": self.term_key,
            "scope_layer": self.scope_layer,
            "scope_layer_label": ReleaseScopeLayer(self.scope_layer).label_zh
            if self.scope_layer in ReleaseScopeLayer._value2member_map_
            else self.scope_layer,
            "coverage": [c.to_dict() for c in self.coverage],
            "coverage_count": len(self.coverage),
            "status": self.status.value,
            "canonical_generic": self.canonical_generic,
            "risk_class": self.risk_class,
            "atc_code": self.atc_code,
            "group_id": self.group_id,
            "group_digest": self.group_digest,
            "ceiling_action": self.ceiling_action,
            "lexicon_version_id": self.lexicon_version_id,
            "lexicon_fingerprint": self.lexicon_fingerprint,
            "control_digest": self.control_digest,
            "reviewer": self.reviewer,
            "decision_digest": self.decision_digest,
            "credential_hash": self.credential_hash,
            "use_count": self.use_count,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "invalidated_at": self.invalidated_at,
            "invalidation_reason_code": self.invalidation_reason_code,
            "invalidation_detail": self.invalidation_detail,
        }


@dataclass(frozen=True)
class ReleaseAuditReceipt:
    """Single chained audit receipt (审计回执) in the M8 release ledger."""

    audit_id: str
    event_type: ReleaseAuditEventType
    channel: str
    payload: dict[str, Any]
    prev_chain_hash: str
    chain_hash: str
    created_at: str
    ticket_id: str = ""
    credential_id: str = ""
    actor: str = "system"

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "event_type": self.event_type.value,
            "ticket_id": self.ticket_id,
            "credential_id": self.credential_id,
            "channel": self.channel,
            "actor": self.actor,
            "payload": dict(self.payload),
            "prev_chain_hash": self.prev_chain_hash,
            "chain_hash": self.chain_hash,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class CredentialCheckResult:
    """Outcome of presenting a search term against the reusable credential store."""

    allowed: bool
    reason_code: str
    reason: str
    channel: str
    term: str
    term_key: str
    credential: ReleaseCredential | None = None
    matched_layer: str = ""
    matched_key: str = ""
    posture: ControlPosture | None = None
    audit_receipt: ReleaseAuditReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "channel": self.channel,
            "term": self.term,
            "term_key": self.term_key,
            "matched_layer": self.matched_layer,
            "matched_key": self.matched_key,
            "credential": self.credential.to_dict() if self.credential else None,
            "control_posture": self.posture.to_dict() if self.posture else None,
            "audit_receipt": self.audit_receipt.to_dict() if self.audit_receipt else None,
        }


@dataclass(frozen=True)
class ReviewDecisionResult:
    """Result of submitting a review decision: ticket state, optional single credential, adjudication."""

    ticket: ReviewTicket
    adjudication: ScopeAdjudication
    credential: ReleaseCredential | None
    idempotent_replay: bool = False
    audit_receipts: tuple[ReleaseAuditReceipt, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket": self.ticket.to_dict(),
            "adjudication": self.adjudication.to_dict(),
            "credential": self.credential.to_dict() if self.credential else None,
            "credential_id": self.credential.credential_id if self.credential else None,
            "idempotent_replay": self.idempotent_replay,
            "audit_receipts": [r.to_dict() for r in self.audit_receipts],
        }


@dataclass(frozen=True)
class PolicyChangeSweep:
    """Result of a policy/lexicon change sweep that durably invalidates stale credentials."""

    change_id: str
    channel: str
    reason_code: str
    version_id: str
    fingerprint: str
    control_digest: str
    invalidated_credential_ids: tuple[str, ...]
    changed_at: str
    sweep_receipt: ReleaseAuditReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "channel": self.channel,
            "reason_code": self.reason_code,
            "version_id": self.version_id,
            "fingerprint": self.fingerprint,
            "control_digest": self.control_digest,
            "invalidated_count": len(self.invalidated_credential_ids),
            "invalidated_credential_ids": list(self.invalidated_credential_ids),
            "changed_at": self.changed_at,
            "sweep_receipt": self.sweep_receipt.to_dict() if self.sweep_receipt else None,
        }
