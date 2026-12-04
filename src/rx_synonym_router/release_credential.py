"""Compatibility entry point for the M8 review-release credential subsystem.

The canonical implementation lives in :mod:`rx_synonym_router.review_release`; this module
re-exports its public facade and contracts so callers can import the deliverable under the
``release_credential`` vocabulary used in the task statement.
"""

from __future__ import annotations

from .review_release import (
    CredentialCheckResult,
    CredentialStatus,
    CoverageTerm,
    PolicyChangeSweep,
    ReleaseAuditEventType,
    ReleaseCredential,
    ReleaseScopeLayer,
    ReviewCredentialService,
    ReviewDecision,
    ReviewDecisionError,
    ReviewDecisionResult,
    ReviewGroupEvidence,
    ReviewReleasePolicy,
    ReviewReleaseService,
    ReviewTicket,
    ReviewTicketNotFoundError,
    ReviewTicketStatus,
    ScopeAdjudication,
    ScopeAdjudicator,
    compute_control_digest,
    evaluate_coverage_posture,
    normalize_term_key,
    pin_group_digest,
)
from .review_release.credential_ledger import ReviewReleaseLedgerStore

__all__ = [
    "ReviewReleaseService",
    "ReviewCredentialService",
    "ReviewReleaseLedgerStore",
    "ScopeAdjudicator",
    "ReviewReleasePolicy",
    "ReviewTicket",
    "ReviewTicketStatus",
    "ReviewDecision",
    "ReviewDecisionResult",
    "ReleaseCredential",
    "CredentialStatus",
    "ReleaseScopeLayer",
    "CredentialCheckResult",
    "ScopeAdjudication",
    "ReviewGroupEvidence",
    "CoverageTerm",
    "PolicyChangeSweep",
    "ReleaseAuditEventType",
    "normalize_term_key",
    "evaluate_coverage_posture",
    "compute_control_digest",
    "pin_group_digest",
    "ReviewTicketNotFoundError",
    "ReviewDecisionError",
]
