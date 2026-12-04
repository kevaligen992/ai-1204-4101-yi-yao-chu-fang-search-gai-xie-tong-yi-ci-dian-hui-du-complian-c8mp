"""M8 review_release — manual-review tickets, system-adjudicated reusable release credentials,
and a SHA-256 chained audit receipt ledger.

Public entry points::

    from rx_synonym_router.review_release import ReviewReleaseService
    service = ReviewReleaseService(db)
    ticket = service.create_ticket(subject_term="清咳灵", channel="app_search")
    result = service.submit_decision(ticket.ticket_id, "APPROVE_RELEASE", ...)
    check = service.check_release(channel="app_search", term="咳舒宁", resolution=resolution)
"""

from .contracts import (
    AdjudicationBasis,
    CoverageTerm,
    CredentialCheckResult,
    CredentialStatus,
    ControlPosture,
    ControlRuleMatch,
    PolicyChangeSweep,
    ReleaseAuditEventType,
    ReleaseCredential,
    ReleaseScopeLayer,
    ReviewCredentialNotFoundError,
    ReviewDecision,
    ReviewDecisionError,
    ReviewDecisionResult,
    ReviewGroupEvidence,
    ReviewReleasePolicy,
    ReviewTicket,
    ReviewTicketNotFoundError,
    ReviewTicketStatus,
    ScopeAdjudication,
)
from .control_guard import compute_control_digest, evaluate_coverage_posture, normalize_term_key
from .credential_ledger import ReviewReleaseLedgerStore
from .scope_adjudicator import ScopeAdjudicator, pin_group_digest
from .service import ReviewReleaseService

# Naming aliases for alternative vocabularies used by callers/tests.
ReleaseScope = ReleaseScopeLayer
CredentialScopeLayer = ReleaseScopeLayer
ReviewReleaseStore = ReviewReleaseLedgerStore
CredentialStore = ReviewReleaseLedgerStore
ReviewCredentialService = ReviewReleaseService
ReleaseCredentialService = ReviewReleaseService
ManualReviewService = ReviewReleaseService
ReviewTicketService = ReviewReleaseService
CredentialLedgerStore = ReviewReleaseLedgerStore
ReleaseCredentialStore = ReviewReleaseLedgerStore

# Method-level aliases on the facade.
ReviewReleaseService.create_review_ticket = ReviewReleaseService.create_ticket  # type: ignore[attr-defined]
ReviewReleaseService.submit_review_decision = ReviewReleaseService.submit_decision  # type: ignore[attr-defined]
ReviewReleaseService.submit_review = ReviewReleaseService.submit_decision  # type: ignore[attr-defined]
ReviewReleaseService.verify_term = ReviewReleaseService.check_release  # type: ignore[attr-defined]
ReviewReleaseService.evaluate_release = ReviewReleaseService.check_release  # type: ignore[attr-defined]
ReviewReleaseService.invalidate_on_policy_change = ReviewReleaseService.notify_policy_change  # type: ignore[attr-defined]

__all__ = [
    # facade / core
    "ReviewReleaseService",
    "ReviewCredentialService",
    "ReleaseCredentialService",
    "ManualReviewService",
    "ReviewTicketService",
    "ReviewReleaseLedgerStore",
    "ReviewReleaseStore",
    "CredentialLedgerStore",
    "ReleaseCredentialStore",
    "CredentialStore",
    "ScopeAdjudicator",
    "ReviewReleasePolicy",
    # contracts
    "ReviewTicket",
    "ReviewTicketStatus",
    "ReviewDecision",
    "ReviewDecisionResult",
    "ReleaseCredential",
    "CredentialStatus",
    "ReleaseScopeLayer",
    "ReleaseScope",
    "CredentialScopeLayer",
    "CredentialCheckResult",
    "ScopeAdjudication",
    "ReviewGroupEvidence",
    "CoverageTerm",
    "AdjudicationBasis",
    "ControlPosture",
    "ControlRuleMatch",
    "PolicyChangeSweep",
    "ReleaseAuditEventType",
    # helpers
    "normalize_term_key",
    "evaluate_coverage_posture",
    "compute_control_digest",
    "pin_group_digest",
    # errors
    "ReviewTicketNotFoundError",
    "ReviewCredentialNotFoundError",
    "ReviewDecisionError",
]
