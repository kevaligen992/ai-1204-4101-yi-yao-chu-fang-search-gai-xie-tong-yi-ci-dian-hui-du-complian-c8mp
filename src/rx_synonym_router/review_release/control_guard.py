"""Live control-tightening guard for release credentials.

The credential layer only confirms *identity recognition* for terms that were deferred to
manual review. It must never override an already-effective regulatory control. This module
re-evaluates the **current** versioned compliance rules against a credential's pinned
coverage set at every verification and at issuance, using the same matching vocabulary as
M5 (surface exact / canonical / synonym / substring) plus the canonical-group ``otc_class``
implicit embargo ladder.

A credential whose coverage now touches a rule stricter than the credential's OTC ceiling
fails closed; the service layer then records a durable invalidation so rollback cannot revive
it.
"""

from __future__ import annotations

import unicodedata
from typing import Any, Iterable, Sequence

from rx_synonym_router.core import compute_payload_digest
from rx_synonym_router.rx_compliance_gate.contracts import ComplianceAction, CompliancePolicy

from .contracts import ControlRuleMatch, ControlPosture, CoverageTerm

# Action severity ranking (mirrors CompliancePolicy.action_priority defaults).
_DEFAULT_PRIORITY = CompliancePolicy().action_priority

# Canonical-group otc_class -> implicit control posture (same ladder as M5 embargo evaluator).
IMPLICIT_CLASS_POSTURE: dict[str, tuple[str, int, str]] = {
    "NARCOTIC": (ComplianceAction.BLOCK_CONTRABAND.value, 99, "ERR_RX_IMPLICIT_NARCOTIC"),
    "PSYCHOTROPIC_1": (ComplianceAction.BLOCK_CONTRABAND.value, 97, "ERR_RX_IMPLICIT_PSY1"),
    "PSYCHOTROPIC_2": (ComplianceAction.BLOCK_CONTRABAND.value, 94, "ERR_RX_IMPLICIT_PSY2"),
    "RX": (ComplianceAction.REQUIRE_RX_VERIFY.value, 68, "REQ_RX_IMPLICIT_VERIFY"),
}


def normalize_term_key(term: str) -> str:
    """Deterministic matching key: NFKC fold, strip whitespace/control chars, ASCII lower, compact spaces.

    Kept intentionally close to ``generic_expander.canonical_union._normalize_term_key``
    (``strip().lower()``) while additionally folding full-width/compatibility surfaces so
    credential coverage matches the tokenizer's normalized residuals.
    """
    text = unicodedata.normalize("NFKC", str(term or ""))
    folded = "".join(ch for ch in text if not unicodedata.category(ch).startswith("C"))
    return "".join(folded.split()).lower()


def _field(record: Any, name: str, default: Any = "") -> Any:
    """Read a rule record from either a dataclass/object or a JSON mapping."""
    if isinstance(record, dict):
        return record.get(name, default)
    return getattr(record, name, default)


def _rule_canonical(rule: Any) -> dict[str, Any]:
    return {
        "rule_id": str(_field(rule, "rule_id", "")),
        "term": str(_field(rule, "term", "")),
        "action": str(_field(rule, "action", "")),
        "risk_category": str(_field(rule, "risk_category", "")),
        "priority": int(_field(rule, "priority", 0) or 0),
        "notice_code": str(_field(rule, "notice_code", "")),
        "reason": str(_field(rule, "reason", "")),
    }


def compute_control_digest(
    *,
    lexicon_fingerprint: str,
    rules: Iterable[Any] = (),
) -> str:
    """Digest the exact effective compliance rule set bound to a credential at issuance.

    Two credentials issued under rule sets with different terms/actions/priorities get
    different digests even if the lexicon fingerprint itself is unchanged.
    """
    canonical_rules = sorted((_rule_canonical(r) for r in rules), key=lambda r: (r["rule_id"], r["term"]))
    return compute_payload_digest({"lexicon_fingerprint": lexicon_fingerprint, "rules": canonical_rules})


def _action_priority(action: str, policy: CompliancePolicy | None = None) -> int:
    priorities = (policy or CompliancePolicy()).action_priority
    return int(priorities.get(action, _DEFAULT_PRIORITY.get(action, 0)))


def evaluate_coverage_posture(
    *,
    rules: Sequence[Any] = (),
    coverage: Sequence[CoverageTerm] = (),
    group_otc_class: str = "",
    ceiling_action: str = ComplianceAction.ALLOW_OTC.value,
    policy: CompliancePolicy | None = None,
) -> ControlPosture:
    """Match all current rules against every covered surface and resolve the strictest posture.

    ``tightened`` is true when the strictest matched action outranks the credential ceiling
    (default ``ALLOW_OTC`` priority 10), i.e. an effective BLOCK / Rx-verify / channel
    restriction has been introduced for any covered term.
    """
    cov_keys = {c.key for c in coverage if c.key}
    cov_surfaces = [c.term for c in coverage if c.term]
    matches: list[ControlRuleMatch] = []
    seen: set[tuple[str, str]] = set()

    for rule in rules:
        rule_key = normalize_term_key(str(_field(rule, "term", "")))
        if not rule_key:
            continue
        matched_via = ""
        if rule_key in cov_keys:
            matched_via = "coverage_exact"
        else:
            for key, surface in zip((c.key for c in coverage), cov_surfaces):
                if not key:
                    continue
                # Rule term contained in a covered surface (e.g. rule 右美沙芬 inside 氢溴酸右美沙芬)
                # or a covered surface contained in the rule term; require length >= 2 to avoid noise.
                if len(rule_key) >= 2 and (rule_key in key or (len(key) >= 2 and key in rule_key)):
                    matched_via = "coverage_substring"
                    break
        if not matched_via:
            continue
        dedup = (str(_field(rule, "rule_id", "")), rule_key)
        if dedup in seen:
            continue
        seen.add(dedup)
        action = str(_field(rule, "action", ComplianceAction.REQUIRE_RX_VERIFY.value)).strip().upper()
        matches.append(
            ControlRuleMatch(
                rule_id=str(_field(rule, "rule_id", "")),
                term=str(_field(rule, "term", "")),
                action=action,
                priority=int(_field(rule, "priority", 0) or 0),
                matched_via=matched_via,
                notice_code=str(_field(rule, "notice_code", "")),
                reason=str(_field(rule, "reason", "")),
            )
        )

    implicit_class = (group_otc_class or "").strip().upper()
    implicit = IMPLICIT_CLASS_POSTURE.get(implicit_class)
    if implicit is not None:
        action, prio, notice = implicit
        matches.append(
            ControlRuleMatch(
                rule_id=f"IMPLICIT-{implicit_class}-COVERAGE",
                term=implicit_class,
                action=action,
                priority=prio,
                matched_via="group_otc_class",
                notice_code=notice,
                reason="通用名组管制等级隐式生效",
            )
        )

    if not matches:
        return ControlPosture(
            strictest_action=ComplianceAction.ALLOW_OTC.value,
            strictest_priority=_action_priority(ComplianceAction.ALLOW_OTC.value, policy),
            ceiling_action=ceiling_action,
            tightened=False,
            matches=(),
            implicit_class=implicit_class,
        )

    def _rank(m: ControlRuleMatch) -> tuple[int, int, str]:
        return (_action_priority(m.action, policy), int(m.priority), m.rule_id)

    strictest = max(matches, key=_rank)
    ceiling_priority = _action_priority(ceiling_action, policy)
    tightened = _action_priority(strictest.action, policy) > ceiling_priority
    return ControlPosture(
        strictest_action=strictest.action,
        strictest_priority=strictest.priority,
        ceiling_action=ceiling_action,
        tightened=tightened,
        matches=tuple(sorted(matches, key=_rank, reverse=True)),
        implicit_class=implicit_class,
    )
