"""Compatibility alias package for :mod:`rx_synonym_router.review_release` under the
``review_credential`` vocabulary（“放行凭据”）."""

from __future__ import annotations

from ..review_release import *  # noqa: F401,F403
from ..review_release import (  # noqa: F401
    CredentialCheckResult,
    CredentialStatus,
    ReleaseCredential,
    ReleaseScopeLayer,
    ReviewDecisionResult,
    ReviewReleaseService,
    ReviewTicket,
    ScopeAdjudication,
)

__all__ = [
    "ReviewReleaseService",
    "ScopeAdjudication",
    "ReviewTicket",
    "ReviewDecisionResult",
    "ReleaseCredential",
    "CredentialStatus",
    "ReleaseScopeLayer",
    "CredentialCheckResult",
    "ScopeAdjudication",
]
