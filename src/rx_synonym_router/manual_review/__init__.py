"""Compatibility alias package for :mod:`rx_synonym_router.review_release`.

The canonical M8 implementation lives in ``review_release``; this package re-exports its
public API under the ``manual_review`` vocabulary used in the task statement
（“转人工复核 / 复核单”）.
"""

from __future__ import annotations

from ..review_release import *  # noqa: F401,F403
from ..review_release import (  # noqa: F401
    CredentialCheckResult,
    CredentialStatus,
    PolicyChangeSweep,
    ReleaseAuditEventType,
    ReleaseCredential,
    ReleaseScopeLayer,
    ReviewDecision,
    ReviewDecisionError,
    ReviewDecisionResult,
    ReviewReleasePolicy,
    ReviewReleaseService,
    ReviewTicket,
    ReviewTicketNotFoundError,
    ReviewTicketStatus,
    ScopeAdjudication,
    ScopeAdjudicator,
)

__all__ = [
    "ReviewReleaseService",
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
    "PolicyChangeSweep",
    "ReleaseAuditEventType",
    "ReviewTicketNotFoundError",
    "ReviewDecisionError",
]
