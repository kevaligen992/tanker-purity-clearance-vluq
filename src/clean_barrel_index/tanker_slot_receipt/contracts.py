from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from clean_barrel_index.tanker_delta_intake.contracts import CANONICAL_GRADE_RANKS

#: Cleanliness tiers ordered from highest cleanliness (strictest limits) to lowest.
GRADE_TIER_ORDER: tuple[str, ...] = (
    "SEMI_G5_10PPT",
    "SEMI_G4_100PPT",
    "SEMI_G3_1PPB",
    "SEMI_G2_10PPB",
)

#: Sentinel for measurements that fail even the loosest configured tier.
BELOW_MIN_GRADE_TIER = "SEMI_BELOW_G2_NON_COMPLIANT"

#: Grading decision codes.
DECISION_CONFIRMED = "CONFIRMED"          # assessed tier == declared tier
DECISION_DOWNGRADED = "DOWNGRADED"        # measurements only support a lower tier
DECISION_UPGRADED = "UPGRADED"            # measurements support a higher tier than declared
DECISION_ASSESSED = "ASSESSED"            # no usable declared tier
DECISION_BELOW_MIN = "BELOW_MIN_GRADE"    # fails every tier

#: Release decisions.
RELEASED_AT_DECLARED = "RELEASED_AT_DECLARED_TIER"
RELEASED_AT_ASSESSED = "RELEASED_AT_ASSESSED_TIER"
WITHHELD_BELOW_MIN = "WITHHELD_BELOW_MIN_GRADE"

#: Report kinds.
REPORT_FULL = "FULL"
REPORT_PARTIAL_RECHECK = "PARTIAL_RECHECK"

REPORT_KIND_ALIASES: dict[str, str] = {
    "FULL": REPORT_FULL,
    "ORIGINAL": REPORT_FULL,
    "ORIGINAL_INSPECTION": REPORT_FULL,
    "FULL_REPORT": REPORT_FULL,
    "FULL_INSPECTION": REPORT_FULL,
    "COMPLETE": REPORT_FULL,
    "PARTIAL": REPORT_PARTIAL_RECHECK,
    "PARTIAL_RECHECK": REPORT_PARTIAL_RECHECK,
    "PARTIAL_REINSPECTION": REPORT_PARTIAL_RECHECK,
    "RECHECK": REPORT_PARTIAL_RECHECK,
    "RE_INSPECTION": REPORT_PARTIAL_RECHECK,
    "REINSPECTION": REPORT_PARTIAL_RECHECK,
}

#: Grading criteria keys mapped to policy limit fields and Chinese labels.
CRITERION_SPECS: tuple[tuple[str, str, str], ...] = (
    ("single_ion", "max_single_ion_ppt", "单离子金属浓度(ppt)"),
    ("total_ions", "max_total_ions_ppt", "总金属离子浓度(ppt)"),
    ("particle", "max_particle_005um", "0.005μm颗粒数"),
)
CRITERION_KEYS: tuple[str, ...] = tuple(key for key, _, _ in CRITERION_SPECS)


def normalize_report_kind(raw_kind: str | None) -> str:
    if not raw_kind:
        return REPORT_FULL
    token = str(raw_kind).strip().upper().replace("-", "_").replace(" ", "_")
    return REPORT_KIND_ALIASES.get(token, REPORT_FULL)


@dataclass(frozen=True, slots=True)
class CriterionCheck:
    """One exact criterion comparison against a tier limit."""

    key: str
    label: str
    actual_text: str
    limit_text: str
    actual: float
    limit: float
    passed: bool
    delta_text: str  # actual - limit (Decimal string); negative/zero means within limit

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "actual_text": self.actual_text,
            "limit_text": self.limit_text,
            "actual_ppt_or_count": self.actual,
            "limit": self.limit,
            "passed": self.passed,
            "delta_text": self.delta_text,
            "comparison": "DECIMAL_EXACT",
        }


@dataclass(frozen=True, slots=True)
class TierEvaluation:
    tier: str
    rank: int
    passed: bool
    failed_criteria: tuple[str, ...]
    checks: tuple[CriterionCheck, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "rank": self.rank,
            "passed": self.passed,
            "failed_criteria": list(self.failed_criteria),
            "checks": [c.to_dict() for c in self.checks],
        }


@dataclass(frozen=True, slots=True)
class GradeAssessment:
    """Result of grading exact measurements against the effective policy limits."""

    declared_tier: str | None
    assessed_tier: str | None
    assessed_rank: int
    grade_decision: str
    release_status: str
    released: bool
    release_tier: str | None
    checks: tuple[CriterionCheck, ...]
    tier_evaluation: tuple[TierEvaluation, ...]
    blocking_tier: str | None
    blocking_criterion: str | None
    blocking_actual_text: str
    blocking_limit_text: str
    basis: tuple[str, ...]
    comparison_mode: str = "DECIMAL_EXACT"
    policy_version: str = ""
    config_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "declared_tier": self.declared_tier,
            "assessed_tier": self.assessed_tier,
            "assessed_rank": self.assessed_rank,
            "grade_decision": self.grade_decision,
            "release_status": self.release_status,
            "released": self.released,
            "release_tier": self.release_tier,
            "checks": [c.to_dict() for c in self.checks],
            "tier_evaluation": [t.to_dict() for t in self.tier_evaluation],
            "blocking_tier": self.blocking_tier,
            "blocking_criterion": self.blocking_criterion,
            "blocking_actual_text": self.blocking_actual_text,
            "blocking_limit_text": self.blocking_limit_text,
            "basis": list(self.basis),
            "comparison_mode": self.comparison_mode,
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True, slots=True)
class ReportOrigin:
    """Provenance of one inbound report event."""

    slot_id: str
    revision: int
    report_kind: str
    provided_criteria: tuple[str, ...]
    raw_hash: str
    raw: dict[str, Any]
    merged_raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SlotReceipt:
    """Immutable inbound receipt carrying the cleanliness grading result."""

    receipt_id: str
    slot_id: str
    tanker_id: str
    revision: int
    report_kind: str
    idempotency_key: str
    status_code: str
    recorded_ts: int
    declared_tier: str | None
    assessed_tier: str | None
    release_status: str
    release_tier: str | None
    grade_decision: str
    assessment: GradeAssessment
    criteria_provenance: dict[str, dict[str, Any]]
    merged_from_prior_report: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "slot_id": self.slot_id,
            "tanker_id": self.tanker_id,
            "delta_seq": self.revision,
            "revision": self.revision,
            "report_kind": self.report_kind,
            "idempotency_key": self.idempotency_key,
            "status_code": self.status_code,
            "recorded_ts": self.recorded_ts,
            "declared_tier": self.declared_tier,
            "assessed_tier": self.assessed_tier,
            "cleanliness_tier": self.assessed_tier,
            "graded_tier": self.assessed_tier,
            "grade_decision": self.grade_decision,
            "release_status": self.release_status,
            "release_tier": self.release_tier,
            "released": self.release_status != WITHHELD_BELOW_MIN,
            "assessment": self.assessment.to_dict(),
            "grading": self.assessment.to_dict(),
            "criteria_provenance": self.criteria_provenance,
            "merged_from_prior_report": self.merged_from_prior_report,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SlotReceipt:
        assessment_raw = raw.get("assessment") or raw.get("grading") or {}
        checks = tuple(
            CriterionCheck(
                key=str(c["key"]),
                label=str(c.get("label", "")),
                actual_text=str(c.get("actual_text", "")),
                limit_text=str(c.get("limit_text", "")),
                actual=float(c.get("actual_ppt_or_count", c.get("actual", 0.0))),
                limit=float(c.get("limit", 0.0)),
                passed=bool(c.get("passed", False)),
                delta_text=str(c.get("delta_text", "")),
            )
            for c in assessment_raw.get("checks", [])
        )
        tier_eval = tuple(
            TierEvaluation(
                tier=str(t["tier"]),
                rank=int(t.get("rank", CANONICAL_GRADE_RANKS.get(str(t["tier"]), 0))),
                passed=bool(t.get("passed", False)),
                failed_criteria=tuple(t.get("failed_criteria", ())),
                checks=tuple(
                    CriterionCheck(
                        key=str(c["key"]),
                        label=str(c.get("label", "")),
                        actual_text=str(c.get("actual_text", "")),
                        limit_text=str(c.get("limit_text", "")),
                        actual=float(c.get("actual_ppt_or_count", c.get("actual", 0.0))),
                        limit=float(c.get("limit", 0.0)),
                        passed=bool(c.get("passed", False)),
                        delta_text=str(c.get("delta_text", "")),
                    )
                    for c in t.get("checks", [])
                ),
            )
            for t in assessment_raw.get("tier_evaluation", [])
        )
        assessment = GradeAssessment(
            declared_tier=assessment_raw.get("declared_tier"),
            assessed_tier=assessment_raw.get("assessed_tier"),
            assessed_rank=int(assessment_raw.get("assessed_rank", 0)),
            grade_decision=str(assessment_raw.get("grade_decision", "")),
            release_status=str(assessment_raw.get("release_status", "")),
            released=bool(assessment_raw.get("released", False)),
            release_tier=assessment_raw.get("release_tier"),
            checks=checks,
            tier_evaluation=tier_eval,
            blocking_tier=assessment_raw.get("blocking_tier"),
            blocking_criterion=assessment_raw.get("blocking_criterion"),
            blocking_actual_text=str(assessment_raw.get("blocking_actual_text", "")),
            blocking_limit_text=str(assessment_raw.get("blocking_limit_text", "")),
            basis=tuple(assessment_raw.get("basis", ())),
            comparison_mode=str(assessment_raw.get("comparison_mode", "DECIMAL_EXACT")),
            policy_version=str(assessment_raw.get("policy_version", "")),
            config_hash=str(assessment_raw.get("config_hash", "")),
        )
        return cls(
            receipt_id=str(raw["receipt_id"]),
            slot_id=str(raw["slot_id"]),
            tanker_id=str(raw.get("tanker_id", "")),
            revision=int(raw.get("revision", raw.get("delta_seq", 1))),
            report_kind=str(raw.get("report_kind", REPORT_FULL)),
            idempotency_key=str(raw.get("idempotency_key", "")),
            status_code=str(raw.get("status_code", "")),
            recorded_ts=int(raw.get("recorded_ts", 0)),
            declared_tier=raw.get("declared_tier"),
            assessed_tier=raw.get("assessed_tier"),
            release_status=str(raw.get("release_status", "")),
            release_tier=raw.get("release_tier"),
            grade_decision=str(raw.get("grade_decision", "")),
            assessment=assessment,
            criteria_provenance=dict(raw.get("criteria_provenance", {})),
            merged_from_prior_report=bool(raw.get("merged_from_prior_report", False)),
            detail=str(raw.get("detail", "")),
        )


@dataclass(slots=True)
class ApplyOutcome:
    receipt: SlotReceipt | None
    stage_slot: Any | None
    status_code: str


@dataclass(slots=True)
class ReceiptBatchResult:
    receipts: list[SlotReceipt] = field(default_factory=list)
    stage_slots: list[Any] = field(default_factory=list)
    outcomes: list[ApplyOutcome] = field(default_factory=list)

    def status_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for outcome in self.outcomes:
            counts[outcome.status_code] = counts.get(outcome.status_code, 0) + 1
        return counts
