"""System adjudicator for the coverage layer of a manual-review release (the M8 decision core).

The reviewer's requested scope is a *request*, never a grant. The system deterministically
chooses the highest layer that is both evidenced and safe, recording every downgrade with a
machine-readable basis code and a Chinese rationale:

* ``TERM_EXACT``  — only the normalized reviewed surface is covered. Always available; the
  safest fallback when identity evidence is thin.
* ``ALIAS_SET``   — exactly the surfaces the reviewer explicitly verified on this ticket
  (subject + attested aliases). No unverified group member can inherit.
* ``GENERIC_GROUP`` — the whole *pinned* generic-name group (ledger equivalence class or the
  reviewer-attested cluster). Granted only when generic identity is explicitly attested, the
  risk class is in the policy allow-list, and the current control posture over every pinned
  member is no stricter than the OTC ceiling. The membership digest is pinned so later lexicon
  additions (new unverified aliases) change the pin and fail verification.

The cascade ``GENERIC_GROUP -> ALIAS_SET -> TERM_EXACT -> no credential`` guarantees the
release never crosses an effective control tightening.
"""

from __future__ import annotations

import hashlib
from typing import Any, Sequence

from rx_synonym_router.core import compute_payload_digest

from .contracts import (
    AdjudicationBasis,
    CoverageTerm,
    ReviewGroupEvidence,
    ReviewReleasePolicy,
    ReleaseScopeLayer,
    ScopeAdjudication,
)
from .control_guard import evaluate_coverage_posture, normalize_term_key


def pin_group_digest(member_keys: Sequence[str]) -> str:
    """Stable digest of a pinned group's normalized membership (order-independent)."""
    unique = sorted({k for k in member_keys if k})
    return "grpdig-" + hashlib.sha256("|".join(unique).encode("utf-8")).hexdigest()[:16]


def _basis(code: str, detail: str) -> AdjudicationBasis:
    return AdjudicationBasis(code=code, detail=detail)


def _coverage_from_surfaces(surfaces: Sequence[tuple[str, str]]) -> tuple[CoverageTerm, ...]:
    """Build deduplicated coverage terms from ``(display, source)`` pairs, first occurrence wins."""
    out: list[CoverageTerm] = []
    seen: set[str] = set()
    for display, source in surfaces:
        key = normalize_term_key(display)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(CoverageTerm(term=str(display).strip(), key=key, source=source))
    return tuple(out)


class ScopeAdjudicator:
    """Deterministic, side-effect-free coverage-layer ruling."""

    def __init__(self, policy: ReviewReleasePolicy | None = None) -> None:
        self.policy = policy or ReviewReleasePolicy()

    def adjudicate(
        self,
        *,
        decision: str,
        ticket_subject: str,
        requested_scope: str | None,
        confirm_generic_group: bool = False,
        confirmed_canonical: str = "",
        confirmed_aliases: Sequence[str] = (),
        risk_class: str = "",
        group: ReviewGroupEvidence | Any | None = None,
        rules: Sequence[Any] = (),
    ) -> ScopeAdjudication:
        """Rule the granted layer for an APPROVE decision.

        ``group`` may be an M4 ``CanonicalGenericGroup`` or an M8 ``ReviewGroupEvidence``;
        ``rules`` are current versioned compliance rule records (objects or mappings).
        """
        policy = self.policy
        subject_display = str(ticket_subject).strip()
        subject_key = normalize_term_key(subject_display)
        requested = (requested_scope or policy.default_scope_layer or ReleaseScopeLayer.TERM_EXACT.value).strip().upper()
        if requested not in ReleaseScopeLayer._value2member_map_:
            requested = ReleaseScopeLayer.TERM_EXACT.value

        basis: list[AdjudicationBasis] = [
            _basis("REQUESTED_LAYER", f"复核员请求覆盖层 {requested}（请求不直接生效，由系统按证据裁定）")
        ]

        if decision != "APPROVE_RELEASE":
            return ScopeAdjudication(
                decision=decision,
                requested_layer=requested,
                granted_layer=None,
                issuable=False,
                canonical_generic="",
                risk_class="",
                atc_code="",
                group_id="",
                group_digest="",
                coverage=(),
                basis=tuple(basis + [_basis("DECISION_REJECTED", "复核结论为驳回，不签发放行凭据")]),
                rationale="复核驳回：该购药词不予放行，后续搜索继续走人工/拒识路径。",
                control_posture=None,
            )

        # Explicitly reviewer-verified surfaces (the ALIAS_SET block and the safe fallback).
        verified_surfaces: list[tuple[str, str]] = [(subject_display, "review_subject")]
        for alias in confirmed_aliases:
            alias_text = str(alias).strip()
            if alias_text:
                verified_surfaces.append((alias_text, "reviewer_verified"))
        verified_coverage = _coverage_from_surfaces(verified_surfaces)
        verified_keys = {c.key for c in verified_coverage}
        alias_only_count = sum(1 for c in verified_coverage if c.source == "reviewer_verified")

        # Normalize optional ledger group evidence.
        evidence: ReviewGroupEvidence | None = None
        if group is not None:
            evidence = group if isinstance(group, ReviewGroupEvidence) else ReviewGroupEvidence.from_group(group)

        reviewer_canonical = str(confirmed_canonical or "").strip()
        attest_generic = bool(confirm_generic_group or reviewer_canonical)

        # Risk class resolution: explicit reviewer attestation wins, else ledger group class.
        risk = (risk_class or (evidence.otc_class if evidence else "") or "UNKNOWN").strip().upper()
        atc = evidence.atc_code if evidence else ""

        # Build the candidate GENERIC_GROUP membership pin.
        group_coverage: tuple[CoverageTerm, ...] = ()
        group_id = ""
        group_digest = ""
        canonical_generic = reviewer_canonical or (evidence.canonical_generic if evidence else "") or subject_display
        group_source_code = ""

        if requested == ReleaseScopeLayer.GENERIC_GROUP.value:
            if evidence is not None and evidence.members:
                # Ledger equivalence class: pin the exact current membership.
                group_id = evidence.group_id
                group_digest = pin_group_digest([normalize_term_key(m) for m in evidence.members])
                surfaces = [(m, "pinned_group_member") for m in evidence.members]
                # Ensure the reviewed subject itself is inside the pin (review maps subject to this group).
                if subject_key not in {normalize_term_key(m) for m in evidence.members}:
                    surfaces.append((subject_display, "review_subject"))
                group_coverage = _coverage_from_surfaces(surfaces)
                canonical_generic = evidence.canonical_generic or canonical_generic
                if not risk or risk == "UNKNOWN":
                    risk = evidence.otc_class.upper()
                atc = evidence.atc_code
                group_source_code = "GROUP_RESOLVED_FROM_LEDGER"
                basis.append(
                    _basis(
                        group_source_code,
                        f"原词/确认通用名命中当前词典等价类 {group_id}，钉住 {len(evidence.members)} 个成员摘要 {group_digest}",
                    )
                )
            elif attest_generic and reviewer_canonical:
                # Reviewer-attested cluster for a term the current lexicon does not know (OOD loop).
                members: list[str] = [reviewer_canonical, subject_display, *[str(a).strip() for a in confirmed_aliases if str(a).strip()]]
                group_id = "rvgrp-" + hashlib.sha256(
                    ("|".join(sorted({normalize_term_key(m) for m in members}))).encode("utf-8")
                ).hexdigest()[:12]
                group_digest = pin_group_digest([normalize_term_key(m) for m in members])
                group_coverage = _coverage_from_surfaces(
                    [(reviewer_canonical, "review_attested_group"), (subject_display, "review_subject"),
                     *[(str(a).strip(), "reviewer_verified") for a in confirmed_aliases if str(a).strip()]]
                )
                group_source_code = "GROUP_BUILT_FROM_REVIEW_CLUSTER"
                basis.append(
                    _basis(
                        group_source_code,
                        f"当前词典无该等价类，按复核员确认的通用名「{reviewer_canonical}」与 {len(group_coverage)} 个已核实表面构建复核组 {group_id}，摘要 {group_digest}",
                    )
                )
            else:
                basis.append(
                    _basis("GROUP_UNRESOLVED", "请求通用名组层但词典中无对应等价类，且复核员未提供确认通用名/组身份 attestation")
                )

        # ---- Global identity safety gate -----------------------------------------
        # The credential may carry a confirmed canonical identity even at the TERM_EXACT
        # layer (the tree compiles MUST on canonical_generic). Evaluate the CURRENT control
        # posture over the whole reviewed identity (subject + confirmed canonical + verified
        # aliases + pinned ledger members) so a tightening aimed at the generic name cannot be
        # crossed by an exact-surface credential. A stricter-than-OTC identity means NO
        # OTC-release credential at any layer; the compliance gate remains authoritative.
        control_classes = {"NARCOTIC", "PSYCHOTROPIC_1", "PSYCHOTROPIC_2", "RX"}
        identity_surfaces: list[tuple[str, str]] = [(subject_display, "review_subject")]
        if reviewer_canonical:
            identity_surfaces.append((reviewer_canonical, "confirmed_canonical"))
        identity_surfaces.extend(verified_surfaces[1:])
        if evidence is not None and evidence.members:
            identity_surfaces.extend((m, "ledger_group_member") for m in evidence.members)
        identity_coverage = _coverage_from_surfaces(identity_surfaces)
        identity_class = risk if risk in control_classes else (evidence.otc_class.upper() if evidence else "")
        identity_posture = evaluate_coverage_posture(
            rules=rules, coverage=identity_coverage, group_otc_class=identity_class
        )
        if identity_posture.tightened:
            top = identity_posture.matches[0] if identity_posture.matches else None
            basis.append(
                _basis(
                    "CONTROL_TIGHTENED",
                    f"复核身份「{canonical_generic or subject_display}」的当前生效姿态为 {identity_posture.strictest_action}"
                    f"（{top.rule_id if top else 'implicit'}），任何覆盖层都不得跨过管制收紧，系统拒绝签发凭据",
                )
            )
            rationale = (
                f"复核结论虽为通过，但该购药身份已命中已生效管制/处方规则"
                f"（{identity_posture.strictest_action}）；系统裁定不签发放行凭据，"
                "后续搜索由 M5 合规闸门按 BLOCK/Rx 仲裁处理，复核结论不构成越权放行。"
            )
            return ScopeAdjudication(
                decision="APPROVE_RELEASE", requested_layer=requested, granted_layer=None,
                issuable=False, canonical_generic=canonical_generic, risk_class=risk, atc_code=atc,
                group_id=group_id, group_digest=group_digest, coverage=(),
                basis=tuple(basis), rationale=rationale, control_posture=identity_posture,
            )
        basis.append(_basis("CONTROL_POSTURE_PERMISSIVE", "复核身份全集（原词/确认通用名/核实别名/组内成员）均未命中更严当前管制姿态"))

        # ---- Cascade adjudication -------------------------------------------------
        # Level 3: GENERIC_GROUP only if every safety/evidence gate passes and posture is clean.
        if requested == ReleaseScopeLayer.GENERIC_GROUP.value and group_coverage:
            gate_failures: list[str] = []
            if not policy.allow_generic_group_scope:
                gate_failures.append("POLICY_GROUP_SCOPE_DISABLED")
                basis.append(_basis("POLICY_GROUP_SCOPE_DISABLED", "策略配置关闭通用名组放行，系统不得授予组层"))
            if not attest_generic and evidence is None:
                gate_failures.append("GENERIC_ATTESTATION_MISSING")
                basis.append(_basis("GENERIC_ATTESTATION_MISSING", "缺少复核员对通用名身份的明确确认，不能把整组视为已核实"))
            allowed_classes = {c.upper() for c in policy.generic_scope_allowed_risk_classes}
            if risk not in allowed_classes:
                gate_failures.append("RISK_CLASS_NOT_ALLOWED")
                basis.append(
                    _basis(
                        "RISK_CLASS_NOT_ALLOWED",
                        f"组风险等级 {risk or 'UNKNOWN'} 不在组层放行允许集合 {sorted(allowed_classes)} 内（管制/处方类不得组级沿用）",
                    )
                )
            posture = evaluate_coverage_posture(
                rules=rules, coverage=group_coverage, group_otc_class=risk if risk in {"NARCOTIC", "PSYCHOTROPIC_1", "PSYCHOTROPIC_2", "RX"} else (evidence.otc_class if evidence else ""),
            )
            if posture.tightened:
                gate_failures.append("CONTROL_TIGHTENED")
                basis.append(
                    _basis(
                        "CONTROL_TIGHTENED",
                        f"当前生效规则对组内覆盖表面存在更严姿态 {posture.strictest_action}（{posture.matches[0].rule_id if posture.matches else ''}），组层放行不得跨过管制收紧",
                    )
                )
            else:
                basis.append(_basis("CONTROL_POSTURE_PERMISSIVE", "当前生效规则与组内全部钉住成员的仲裁姿态不高于 OTC 放行 ceiling"))
                basis.append(_basis("MEMBERSHIP_DIGEST_PINNED", f"组成员摘要已钉死 {group_digest}；后续词典新增别名导致摘要变化即凭据失效"))

            if not gate_failures:
                basis.append(_basis("LAYER_GRANTED", f"系统裁定授予 {ReleaseScopeLayer.GENERIC_GROUP.value}（{ReleaseScopeLayer.GENERIC_GROUP.label_zh}）"))
                rationale = (
                    f"系统裁定覆盖到「通用名组层」：复核结论确认了通用名身份（{canonical_generic}），"
                    f"组风险等级 {risk} 属于允许的非管制类别，当前已生效管制规则对全部 {len(group_coverage)} 个钉住成员"
                    f"无更严动作；凭据按组摘要 {group_digest} 复用，组内既有商品名/通用名变体无需重审，"
                    f"但组外或后续新加入、未纳入本次钉住集合的别名不会越权沿用。"
                )
                return ScopeAdjudication(
                    decision="APPROVE_RELEASE", requested_layer=requested,
                    granted_layer=ReleaseScopeLayer.GENERIC_GROUP.value, issuable=True,
                    canonical_generic=canonical_generic, risk_class=risk, atc_code=atc,
                    group_id=group_id, group_digest=group_digest, coverage=group_coverage,
                    basis=tuple(basis), rationale=rationale, control_posture=posture,
                )
            basis.append(_basis("DOWNGRADED_SAFER_LAYER", f"通用名组层闸门未通过（{', '.join(gate_failures)}），逐级降级"))

        # Level 2: ALIAS_SET over exactly the reviewer-verified surfaces.
        if requested in (ReleaseScopeLayer.ALIAS_SET.value, ReleaseScopeLayer.GENERIC_GROUP.value):
            alias_posture = evaluate_coverage_posture(
                rules=rules, coverage=verified_coverage,
                group_otc_class=risk if risk in {"NARCOTIC", "PSYCHOTROPIC_1", "PSYCHOTROPIC_2", "RX"} else "",
            )
            if alias_only_count >= 1 and not alias_posture.tightened:
                basis.append(_basis("VERIFIED_ALIASES_PRESENT", f"复核单显式核实了 {alias_only_count} 个别名表面，仅这些表面纳入 ALIAS_SET 覆盖"))
                basis.append(_basis("CONTROL_POSTURE_PERMISSIVE", "已核实别名集未命中更严当前管制规则"))
                basis.append(_basis("LAYER_GRANTED", f"系统裁定授予 {ReleaseScopeLayer.ALIAS_SET.value}（{ReleaseScopeLayer.ALIAS_SET.label_zh}）"))
                rationale = (
                    f"系统裁定覆盖到「已核实别名集层」：仅覆盖本复核单中复核员逐一确认的 {len(verified_coverage)} 个表面"
                    f"（原词 + {alias_only_count} 个核实别名），同组未核实别名不自动继承；"
                    f"当前管制姿态 {alias_posture.strictest_action} 不高于 OTC ceiling。"
                )
                return ScopeAdjudication(
                    decision="APPROVE_RELEASE", requested_layer=requested,
                    granted_layer=ReleaseScopeLayer.ALIAS_SET.value, issuable=True,
                    canonical_generic=reviewer_canonical or subject_display, risk_class=risk or "OTC_GENERAL",
                    atc_code=atc, group_id="", group_digest="", coverage=verified_coverage,
                    basis=tuple(basis), rationale=rationale, control_posture=alias_posture,
                )
            if alias_only_count == 0:
                basis.append(_basis("NO_VERIFIED_ALIASES", "复核未提供额外已核实别名，ALIAS_SET 无超出原词的覆盖集合"))
            if alias_posture.tightened:
                basis.append(_basis("CONTROL_TIGHTENED", f"已核实别名集命中更严管制 {alias_posture.strictest_action}，不得签发别名集凭据"))
            basis.append(_basis("DOWNGRADED_SAFER_LAYER", "降级至原词精确层"))

        # Level 1: TERM_EXACT over the reviewed subject alone.
        exact_coverage = _coverage_from_surfaces([(subject_display, "review_subject")])
        exact_posture = evaluate_coverage_posture(rules=rules, coverage=exact_coverage)
        if exact_posture.tightened:
            basis.append(
                _basis(
                    "CONTROL_TIGHTENED",
                    f"原词「{subject_display}」已被当前生效规则裁定为 {exact_posture.strictest_action}，"
                    "放行凭据不得跨过已生效管制收紧，系统拒绝签发",
                )
            )
            rationale = (
                f"复核虽通过，但原词「{subject_display}」命中已生效管制收紧（{exact_posture.strictest_action}）；"
                "系统裁定不签发放行凭据，搜索链路继续由合规闸门仲裁。"
            )
            return ScopeAdjudication(
                decision="APPROVE_RELEASE", requested_layer=requested, granted_layer=None, issuable=False,
                canonical_generic="", risk_class=risk, atc_code=atc, group_id="", group_digest="",
                coverage=(), basis=tuple(basis), rationale=rationale, control_posture=exact_posture,
            )

        basis.append(_basis("DEFAULT_TERM_EXACT", "无足够证据支持更宽覆盖，按最稳妥的原词精确层放行"))
        basis.append(_basis("CONTROL_POSTURE_PERMISSIVE", "原词未命中任何更严当前管制规则"))
        basis.append(_basis("LAYER_GRANTED", f"系统裁定授予 {ReleaseScopeLayer.TERM_EXACT.value}（{ReleaseScopeLayer.TERM_EXACT.label_zh}）"))
        rationale = (
            f"系统裁定覆盖到「原词精确层」：凭据只对复核原词「{subject_display}」生效，"
            "患者更换商品名/通用名等变体时需重新复核；这是打断最少风险的默认边界，"
            "同时确保同组未核实别名不可能越权沿用。"
        )
        return ScopeAdjudication(
            decision="APPROVE_RELEASE", requested_layer=requested,
            granted_layer=ReleaseScopeLayer.TERM_EXACT.value, issuable=True,
            canonical_generic=reviewer_canonical or subject_display,
            risk_class=risk or "OTC_GENERAL", atc_code=atc,
            group_id=group_id if requested == ReleaseScopeLayer.GENERIC_GROUP.value else "",
            group_digest=group_digest if requested == ReleaseScopeLayer.GENERIC_GROUP.value else "",
            coverage=exact_coverage, basis=tuple(basis), rationale=rationale, control_posture=exact_posture,
        )
