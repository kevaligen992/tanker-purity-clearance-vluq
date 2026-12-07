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

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> SlotDeltaRecord:
        tags_raw = raw.get("telemetry_tags") or ()
        tags = tuple(str(item).strip() for item in tags_raw if str(item).strip())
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
            delta_seq=int(raw.get("delta_seq", 1)),
            op_kind=str(raw.get("op_kind", "UPSERT")).strip().upper() or "UPSERT",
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
        }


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
