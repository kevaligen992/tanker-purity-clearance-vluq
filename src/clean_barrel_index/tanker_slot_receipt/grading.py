"""Exact Decimal cleanliness grading against effective policy limits.

The decision path never compares binary floats against limits: readings are
kept as exact Decimal strings produced by the intake conversion (60-digit
scaling) and policy limits are parsed as Decimal.  A reading that is only a
fraction of an ULP above a limit therefore stays "over limit" instead of
rounding onto the limit and being judged compliant.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable

from clean_barrel_index.leach_abort_revoker.contracts import DEFAULT_TIER_THRESHOLDS_PPT
from clean_barrel_index.tanker_delta_intake.contracts import CANONICAL_GRADE_RANKS
from clean_barrel_index.tanker_slot_receipt.contracts import (
    BELOW_MIN_GRADE_TIER,
    CRITERION_KEYS,
    CRITERION_SPECS,
    DECISION_ASSESSED,
    DECISION_BELOW_MIN,
    DECISION_CONFIRMED,
    DECISION_DOWNGRADED,
    DECISION_UPGRADED,
    GRADE_TIER_ORDER,
    RELEASED_AT_ASSESSED,
    RELEASED_AT_DECLARED,
    WITHHELD_BELOW_MIN,
    CriterionCheck,
    GradeAssessment,
    TierEvaluation,
)

_DECIMAL_ZERO = Decimal("0")


def to_decimal_exact(value: Any) -> Decimal:
    """Convert a reading (Decimal/str/int/float) to an exact Decimal.

    Floats are routed through their shortest ``str`` repr so the value the
    caller intended (as serialized by JSON) is preserved rather than the
    binary approximation.
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(str(value).strip().replace(",", ""))


class CleanlinessGradingEngine:
    """Grade merged inspection readings against the currently effective limits."""

    def __init__(self, default_limits: dict[str, dict[str, Any]] | None = None) -> None:
        self._default_limits = {
            tier: dict(limits) for tier, limits in (default_limits or DEFAULT_TIER_THRESHOLDS_PPT).items()
        }

    def effective_limits(self, policy: dict[str, Any] | None) -> dict[str, dict[str, Decimal]]:
        raw_limits = (policy or {}).get("purity_tier_limits_ppt") or self._default_limits
        limits: dict[str, dict[str, Decimal]] = {}
        for tier in GRADE_TIER_ORDER:
            tier_limits = raw_limits.get(tier)
            if not isinstance(tier_limits, dict):
                continue
            limits[tier] = {
                field: Decimal(str(tier_limits[field]))
                for _, field, _ in CRITERION_SPECS
                if field in tier_limits
            }
        return limits

    @staticmethod
    def _check_criterion(
        key: str,
        label: str,
        actual: Decimal,
        limit: Decimal,
    ) -> CriterionCheck:
        passed = actual <= limit
        delta = actual - limit
        return CriterionCheck(
            key=key,
            label=label,
            actual_text=str(actual),
            limit_text=str(limit),
            actual=float(actual),
            limit=float(limit),
            passed=passed,
            delta_text=str(delta),
        )

    def assess(
        self,
        *,
        single_ion_ppt: Any,
        total_ions_ppt: Any,
        particle_005um: Any,
        limits: dict[str, dict[str, Decimal]] | None = None,
        policy: dict[str, Any] | None = None,
        declared_tier: str | None = None,
        policy_version: str = "",
        config_hash: str = "",
        provenance_basis: Iterable[str] = (),
        sources: dict[str, dict[str, Any]] | None = None,
    ) -> GradeAssessment:
        effective = limits if limits is not None else self.effective_limits(policy)
        single = to_decimal_exact(single_ion_ppt)
        total = to_decimal_exact(total_ions_ppt)
        particle = to_decimal_exact(particle_005um)
        readings = {
            "single_ion": single,
            "total_ions": total,
            "particle": particle,
        }

        tier_evaluations: list[TierEvaluation] = []
        assessed_tier: str | None = None
        for tier in GRADE_TIER_ORDER:
            tier_limits = effective.get(tier)
            if tier_limits is None:
                continue
            checks = tuple(
                self._check_criterion(key, label, readings[key], tier_limits[field])
                for key, field, label in CRITERION_SPECS
                if field in tier_limits
            )
            failed = tuple(c.key for c in checks if not c.passed)
            passed = not failed and len(checks) == len(CRITERION_SPECS)
            tier_evaluations.append(
                TierEvaluation(
                    tier=tier,
                    rank=CANONICAL_GRADE_RANKS.get(tier, 0),
                    passed=passed,
                    failed_criteria=failed,
                    checks=checks,
                )
            )
            if passed and assessed_tier is None:
                assessed_tier = tier

        declared_canonical = declared_tier if declared_tier in CANONICAL_GRADE_RANKS else None
        declared_rank = CANONICAL_GRADE_RANKS.get(declared_canonical or "", 0)
        assessed_rank = CANONICAL_GRADE_RANKS.get(assessed_tier or "", 0)

        # Identify the nearest stricter gate that blocks a higher grade.
        blocking_tier: str | None = None
        blocking_criterion: str | None = None
        blocking_actual = ""
        blocking_limit = ""
        if assessed_tier is not None:
            idx = GRADE_TIER_ORDER.index(assessed_tier)
            for stricter in GRADE_TIER_ORDER[:idx]:
                ev = next((t for t in tier_evaluations if t.tier == stricter), None)
                if ev is not None and not ev.passed:
                    blocking_tier = stricter
                    blocking_criterion = ev.failed_criteria[0] if ev.failed_criteria else None
                    failing = next(
                        (c for c in ev.checks if c.key == blocking_criterion),
                        None,
                    )
                    if failing is not None:
                        blocking_actual = failing.actual_text
                        blocking_limit = failing.limit_text
                    break
        else:
            loosest = tier_evaluations[-1] if tier_evaluations else None
            if loosest is not None and not loosest.passed:
                blocking_tier = loosest.tier
                blocking_criterion = loosest.failed_criteria[0] if loosest.failed_criteria else None
                failing = next(
                    (c for c in loosest.checks if c.key == blocking_criterion),
                    None,
                )
                if failing is not None:
                    blocking_actual = failing.actual_text
                    blocking_limit = failing.limit_text

        if assessed_tier is None:
            decision = DECISION_BELOW_MIN
            release_status = WITHHELD_BELOW_MIN
            released = False
            release_tier = None
        elif declared_canonical is None:
            decision = DECISION_ASSESSED
            release_status = RELEASED_AT_ASSESSED
            released = True
            release_tier = assessed_tier
        elif assessed_rank == declared_rank:
            decision = DECISION_CONFIRMED
            release_status = RELEASED_AT_DECLARED
            released = True
            release_tier = declared_canonical
        elif assessed_rank < declared_rank:
            decision = DECISION_DOWNGRADED
            release_status = RELEASED_AT_ASSESSED
            released = True
            release_tier = assessed_tier
        else:
            decision = DECISION_UPGRADED
            release_status = RELEASED_AT_ASSESSED
            released = True
            release_tier = assessed_tier

        # Detailed checks shown on the receipt: against the release/assessed
        # tier when one exists, otherwise against the loosest configured tier.
        display_tier = assessed_tier or (tier_evaluations[-1].tier if tier_evaluations else None)
        display_eval = next((t for t in tier_evaluations if t.tier == display_tier), None)
        checks = display_eval.checks if display_eval is not None else ()

        basis: list[str] = ["EXACT_DECIMAL_LIMIT_COMPARISON"]
        for code in provenance_basis:
            if code:
                basis.append(code)
        if sources:
            for key in CRITERION_KEYS:
                src = sources.get(key)
                if src:
                    basis.append(
                        f"EVIDENCE_SOURCE:{key}:rev{src.get('revision', '?')}:"
                        f"{src.get('report_kind', 'FULL')}"
                    )
        if released and release_tier is not None:
            release_eval = next((t for t in tier_evaluations if t.tier == release_tier), None)
            if release_eval is not None:
                for check in release_eval.checks:
                    basis.append(f"CRITERION_PASS:{check.key}@<{release_tier}>")
        if blocking_tier is not None and blocking_criterion is not None:
            basis.append(
                f"STRICTER_TIER_BLOCKED:{blocking_tier}:{blocking_criterion}:"
                f"{blocking_actual}>{blocking_limit}"
            )
        if decision == DECISION_DOWNGRADED:
            basis.append(f"DECLARED_GRADE_NOT_SUPPORTED:{declared_canonical}->{assessed_tier}")
        elif decision == DECISION_UPGRADED:
            basis.append(f"DECLARED_GRADE_CONSERVATIVE:{declared_canonical}->{assessed_tier}")
        elif decision == DECISION_BELOW_MIN:
            basis.append("NO_CONFIGURED_TIER_SUPPORTED")

        return GradeAssessment(
            declared_tier=declared_canonical,
            assessed_tier=assessed_tier,
            assessed_rank=assessed_rank,
            grade_decision=decision,
            release_status=release_status,
            released=released,
            release_tier=release_tier,
            checks=checks,
            tier_evaluation=tuple(tier_evaluations),
            blocking_tier=blocking_tier,
            blocking_criterion=blocking_criterion,
            blocking_actual_text=blocking_actual,
            blocking_limit_text=blocking_limit,
            basis=tuple(basis),
            policy_version=str((policy or {}).get("policy_version", policy_version or "")),
            config_hash=config_hash,
        )

    def assess_slot(
        self,
        slot: Any,
        *,
        policy: dict[str, Any] | None = None,
        limits: dict[str, dict[str, Decimal]] | None = None,
        config_hash: str = "",
        sources: dict[str, dict[str, Any]] | None = None,
    ) -> GradeAssessment:
        single = getattr(slot, "single_ion_ppt_exact", "") or slot.single_ion_ppt
        total = getattr(slot, "total_ions_ppt_exact", "") or slot.total_ions_ppt
        return self.assess(
            single_ion_ppt=single,
            total_ions_ppt=total,
            particle_005um=slot.particle_005um,
            limits=limits,
            policy=policy,
            declared_tier=getattr(slot, "declared_tier", "") or slot.purity_tier,
            config_hash=config_hash,
            sources=sources,
        )


# Re-exported for callers that want the sentinel without importing contracts.
__all__ = [
    "CleanlinessGradingEngine",
    "to_decimal_exact",
    "BELOW_MIN_GRADE_TIER",
    "GRADE_TIER_ORDER",
]
