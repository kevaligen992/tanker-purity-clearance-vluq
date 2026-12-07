from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

DEFAULT_TIER_THRESHOLDS_PPT: dict[str, dict[str, float]] = {
    "SEMI_G5_10PPT": {
        "max_single_ion_ppt": 10.0,
        "max_total_ions_ppt": 35.0,
        "max_particle_005um": 15.0,
    },
    "SEMI_G4_100PPT": {
        "max_single_ion_ppt": 100.0,
        "max_total_ions_ppt": 300.0,
        "max_particle_005um": 50.0,
    },
    "SEMI_G3_1PPB": {
        "max_single_ion_ppt": 1000.0,
        "max_total_ions_ppt": 2500.0,
        "max_particle_005um": 200.0,
    },
    "SEMI_G2_10PPB": {
        "max_single_ion_ppt": 10000.0,
        "max_total_ions_ppt": 25000.0,
        "max_particle_005um": 1000.0,
    },
}


@dataclass(frozen=True, slots=True)
class LeachExceedanceAlert:
    alert_id: str
    tanker_id: str
    purity_tier: str
    start_ts: int
    end_ts: int
    ion_readings_ppt: dict[str, float]
    particle_005um: int = 0
    reason_code: str = "TRACE_METAL_LEACH_EXCEEDED"

    @property
    def max_single_ion_ppt(self) -> float:
        return max((float(v) for v in self.ion_readings_ppt.values()), default=0.0)

    @property
    def total_ions_ppt(self) -> float:
        return sum(float(v) for v in self.ion_readings_ppt.values())


@dataclass(frozen=True, slots=True)
class RevocationTombstone:
    tombstone_id: str
    alert_id: str
    tanker_id: str
    purity_tier: str
    start_ts: int
    end_ts: int
    max_ion_ppt: float
    total_ions_ppt: float
    reason_code: str
    epoch_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tombstone_id": self.tombstone_id,
            "alert_id": self.alert_id,
            "tanker_id": self.tanker_id,
            "purity_tier": self.purity_tier,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "max_ion_ppt": self.max_ion_ppt,
            "total_ions_ppt": self.total_ions_ppt,
            "reason_code": self.reason_code,
            "epoch_id": self.epoch_id,
        }


@dataclass(frozen=True, slots=True)
class WindowCheckResult:
    tanker_id: str
    query_start_ts: int
    query_end_ts: int
    revoked: bool
    matched_tombstones: tuple[RevocationTombstone, ...] = ()
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RevokerSnapshot:
    epoch_id: str
    tombstones_by_tanker: dict[str, tuple[RevocationTombstone, ...]] = field(default_factory=dict)
    total_count: int = 0
