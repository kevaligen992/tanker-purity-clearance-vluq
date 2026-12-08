from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class BerthSearchQuery:
    purity_tier: str
    chemical_service: str
    diss_valve: str
    berth_hub: str = ""
    desired_tags: tuple[str, ...] = ("n2_blanket_ok",)
    window_start_ts: int | None = None
    window_end_ts: int | None = None
    strict_tier: bool = False
    top_k: int = 10
    rrf_k: int = 60
    inverted_weight: float = 1.15
    telemetry_weight: float = 0.85
    inverted_scale: float = 1.0
    telemetry_scale: float = 1.0

    def cache_key(self) -> str:
        tags_key = ",".join(sorted(self.desired_tags))
        return (
            f"{self.purity_tier}|{self.chemical_service}|{self.diss_valve}|{self.berth_hub}|"
            f"{tags_key}|{self.window_start_ts}|{self.window_end_ts}|"
            f"{int(self.strict_tier)}|{self.top_k}|{self.rrf_k}|"
            f"{self.inverted_weight:.4f}|{self.telemetry_weight:.4f}"
        )


@dataclass(frozen=True, slots=True)
class SignalChannelScore:
    channel_name: str
    raw_score: float
    rank: int
    rrf_contribution: float


@dataclass(frozen=True, slots=True)
class FusedBerthCandidate:
    slot_id: str
    tanker_id: str
    purity_tier: str
    chemical_service: str
    diss_valve: str
    berth_hub: str
    start_ts: int
    end_ts: int
    rrf_score: float
    inverted_raw: float
    telemetry_raw: float
    channels: tuple[SignalChannelScore, ...]
    single_ion_ppt: float
    total_ions_ppt: float
    n2_blanket_kpa: float
    dew_point_c: float
    particle_005um: int
    capacity_liters: int
    cycle_count: int
    declared_tier: str = ""
    grade_decision: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "tanker_id": self.tanker_id,
            "purity_tier": self.purity_tier,
            "assessed_tier": self.purity_tier,
            "declared_tier": self.declared_tier or self.purity_tier,
            "grade_decision": self.grade_decision,
            "chemical_service": self.chemical_service,
            "diss_valve": self.diss_valve,
            "berth_hub": self.berth_hub,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "rrf_score": self.rrf_score,
            "inverted_raw": self.inverted_raw,
            "telemetry_raw": self.telemetry_raw,
            "single_ion_ppt": self.single_ion_ppt,
            "total_ions_ppt": self.total_ions_ppt,
            "n2_blanket_kpa": self.n2_blanket_kpa,
            "dew_point_c": self.dew_point_c,
            "particle_005um": self.particle_005um,
            "capacity_liters": self.capacity_liters,
            "cycle_count": self.cycle_count,
        }


@dataclass(slots=True)
class BerthSearchOutcome:
    epoch_id: str
    config_hash: str
    cache_hit: bool
    candidates: list[FusedBerthCandidate] = field(default_factory=list)
    revoked_filtered_ids: list[str] = field(default_factory=list)
    cache_hits_total: int = 0
    cache_misses_total: int = 0
    invalidations_total: int = 0
