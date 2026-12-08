from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

CANONICAL_GRADE_RANKS: dict[str, int] = {
    "SEMI_G5_10PPT": 4,
    "SEMI_G4_100PPT": 3,
    "SEMI_G3_1PPB": 2,
    "SEMI_G2_10PPB": 1,
}

#: Sentinel tier for readings that fail every configured cleanliness tier.
#: It never participates in the canonical tier inverted indexes, so such
#: slots are effectively withheld from every grade query.
BELOW_MIN_GRADE_TIER = "SEMI_BELOW_G2_NON_COMPLIANT"

CANONICAL_CHEM_SERVICES: tuple[str, ...] = (
    "UPW",
    "EL_HF",
    "EL_NH4OH",
    "EL_H2O2",
    "EL_H2SO4",
    "EL_HCL",
    "PGMEA",
)

ALLOWED_DISS_VALVES: frozenset[str] = frozenset(
    {"DISS_632", "DISS_634", "DISS_636", "DISS_638", "DISS_720"}
)

ALLOWED_CONTAINER_TYPES: frozenset[str] = frozenset(
    {"PFA_DRUM_200L", "PFA_TOTE_1000L", "ISO_TANK_20KL"}
)

UNIT_TO_PPT_SCALE: dict[str, Decimal] = {
    "ppt": Decimal("1"),
    "ppb": Decimal("1000"),
    "ppm": Decimal("1000000"),
}


@dataclass(frozen=True, slots=True)
class SlotDeltaRecord:
    slot_id: str
    tanker_id: str
    container_type: str
    chemical_service: str
    purity_grade: str
    diss_valve: str
    berth_hub: str
    window_start: str
    window_end: str
    ion_value: str | int | float
    ion_unit: str
    total_ions_value: str | int | float
    total_ions_unit: str
    n2_blanket_kpa: float
    dew_point_c: float
    particle_005um: int
    capacity_liters: int
    cycle_count: int
    telemetry_tags: tuple[str, ...] = ()
    delta_seq: int = 1
    op_kind: str = "UPSERT"
    #: "FULL" for a complete original/full inspection report,
    #: "PARTIAL_RECHECK" for a re-inspection correcting a single criterion.
    report_kind: str = "FULL"
    #: Optional structured corrections for partial re-inspections.
    corrections: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> SlotDeltaRecord:
        tags_raw = raw.get("telemetry_tags") or ()
        tags = tuple(str(item).strip() for item in tags_raw if str(item).strip())
        report_kind = str(
            raw.get("report_kind")
            or raw.get("inspection_kind")
            or raw.get("report_type")
            or "FULL"
        ).strip().upper().replace("-", "_") or "FULL"
        corrections = raw.get("corrections")
        if not isinstance(corrections, dict):
            corrections = {}
        return cls(
            slot_id=str(raw.get("slot_id", "")).strip(),
            tanker_id=str(raw.get("tanker_id", "")).strip(),
            container_type=str(raw.get("container_type", "")).strip(),
            chemical_service=str(raw.get("chemical_service", "")).strip(),
            purity_grade=str(raw.get("purity_grade", "")).strip(),
            diss_valve=str(raw.get("diss_valve", "")).strip(),
            berth_hub=str(raw.get("berth_hub", "")).strip(),
            window_start=str(raw.get("window_start", "")).strip(),
            window_end=str(raw.get("window_end", "")).strip(),
            ion_value=raw.get("ion_value", ""),
            ion_unit=str(raw.get("ion_unit", "")).strip(),
            total_ions_value=raw.get("total_ions_value", ""),
            total_ions_unit=str(raw.get("total_ions_unit", "")).strip(),
            n2_blanket_kpa=float(raw.get("n2_blanket_kpa", 0.0)),
            dew_point_c=float(raw.get("dew_point_c", -60.0)),
            particle_005um=int(raw.get("particle_005um", 0)),
            capacity_liters=int(raw.get("capacity_liters", 200)),
            cycle_count=int(raw.get("cycle_count", 0)),
            telemetry_tags=tags,
            delta_seq=int(raw.get("delta_seq", raw.get("revision", raw.get("report_revision", 1)))),
            op_kind=str(raw.get("op_kind", "UPSERT")).strip().upper() or "UPSERT",
            report_kind=report_kind,
            corrections=dict(corrections),
        )


@dataclass(frozen=True, slots=True)
class NormalizedTankerSlot:
    slot_id: str
    tanker_id: str
    container_type: str
    chemical_service: str
    purity_tier: str
    purity_rank: int
    diss_valve: str
    berth_hub: str
    start_ts: int
    end_ts: int
    single_ion_ppt: float
    total_ions_ppt: float
    n2_blanket_kpa: float
    dew_point_c: float
    particle_005um: int
    capacity_liters: int
    cycle_count: int
    telemetry_tags: tuple[str, ...]
    delta_seq: int
    op_kind: str = "UPSERT"
    #: Exact Decimal-normalized ppt readings as canonical strings. These are
    #: the authoritative values for limit comparison so float rounding can
    #: never turn a just-over-limit reading into a compliant one.
    single_ion_ppt_exact: str = ""
    total_ions_ppt_exact: str = ""
    report_kind: str = "FULL"
    #: The grade declared by the intake record (canonical). ``purity_tier``
    #: on a staged posting is later replaced by the assessed grade.
    declared_tier: str = ""
    #: Grading decision attached after cleanliness assessment.
    grade_decision: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "tanker_id": self.tanker_id,
            "container_type": self.container_type,
            "chemical_service": self.chemical_service,
            "purity_tier": self.purity_tier,
            "purity_rank": self.purity_rank,
            "diss_valve": self.diss_valve,
            "berth_hub": self.berth_hub,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "single_ion_ppt": self.single_ion_ppt,
            "total_ions_ppt": self.total_ions_ppt,
            "n2_blanket_kpa": self.n2_blanket_kpa,
            "dew_point_c": self.dew_point_c,
            "particle_005um": self.particle_005um,
            "capacity_liters": self.capacity_liters,
            "cycle_count": self.cycle_count,
            "telemetry_tags": list(self.telemetry_tags),
            "delta_seq": self.delta_seq,
            "op_kind": self.op_kind,
            "single_ion_ppt_exact": self.single_ion_ppt_exact,
            "total_ions_ppt_exact": self.total_ions_ppt_exact,
            "report_kind": self.report_kind,
            "declared_tier": self.declared_tier,
            "grade_decision": self.grade_decision,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> NormalizedTankerSlot:
        tags = raw.get("telemetry_tags") or ()
        return cls(
            slot_id=str(raw["slot_id"]),
            tanker_id=str(raw.get("tanker_id", "")),
            container_type=str(raw.get("container_type", "")),
            chemical_service=str(raw.get("chemical_service", "")),
            purity_tier=str(raw.get("purity_tier", "")),
            purity_rank=int(raw.get("purity_rank", 0)),
            diss_valve=str(raw.get("diss_valve", "")),
            berth_hub=str(raw.get("berth_hub", "UNASSIGNED_HUB")),
            start_ts=int(raw["start_ts"]),
            end_ts=int(raw["end_ts"]),
            single_ion_ppt=float(raw.get("single_ion_ppt", 0.0)),
            total_ions_ppt=float(raw.get("total_ions_ppt", 0.0)),
            n2_blanket_kpa=float(raw.get("n2_blanket_kpa", 0.0)),
            dew_point_c=float(raw.get("dew_point_c", -60.0)),
            particle_005um=int(raw.get("particle_005um", 0)),
            capacity_liters=int(raw.get("capacity_liters", 200)),
            cycle_count=int(raw.get("cycle_count", 0)),
            telemetry_tags=tuple(str(t) for t in tags),
            delta_seq=int(raw.get("delta_seq", 1)),
            op_kind=str(raw.get("op_kind", "UPSERT")),
            single_ion_ppt_exact=str(raw.get("single_ion_ppt_exact", "")),
            total_ions_ppt_exact=str(raw.get("total_ions_ppt_exact", "")),
            report_kind=str(raw.get("report_kind", "FULL")),
            declared_tier=str(raw.get("declared_tier", "")),
            grade_decision=str(raw.get("grade_decision", "")),
        )


@dataclass(frozen=True, slots=True)
class IntakeRejectedItem:
    slot_id: str
    tanker_id: str
    delta_seq: int
    reason_code: str
    detail: str


@dataclass(slots=True)
class IntakeBatchOutcome:
    accepted: list[NormalizedTankerSlot] = field(default_factory=list)
    rejected: list[IntakeRejectedItem] = field(default_factory=list)
    dedup_skipped: list[str] = field(default_factory=list)
    canonical_grades_seen: dict[str, str] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "accepted_count": len(self.accepted),
            "rejected_count": len(self.rejected),
            "dedup_skipped_count": len(self.dedup_skipped),
            "rejected": [
                {
                    "slot_id": item.slot_id,
                    "tanker_id": item.tanker_id,
                    "delta_seq": item.delta_seq,
                    "reason_code": item.reason_code,
                    "detail": item.detail,
                }
                for item in self.rejected
            ],
        }
