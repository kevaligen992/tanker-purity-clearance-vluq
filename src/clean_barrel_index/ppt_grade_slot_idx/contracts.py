from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class SlotPostingEntry:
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
    segment_id: str
    #: Grade declared on the inbound report (may differ from the assessed
    #: ``purity_tier`` after exact limit grading / policy re-grading).
    declared_tier: str = ""
    grade_decision: str = ""


@dataclass(frozen=True, slots=True)
class InvertedQuerySpec:
    purity_tier: str
    chemical_service: str
    diss_valve: str
    berth_hub: str = ""
    strict_tier: bool = False
    window_start_ts: int | None = None
    window_end_ts: int | None = None
    limit: int = 20

    def cache_signature(self) -> str:
        return (
            f"{self.purity_tier}|{self.chemical_service}|{self.diss_valve}|"
            f"{self.berth_hub}|{int(self.strict_tier)}|"
            f"{self.window_start_ts}|{self.window_end_ts}|{self.limit}"
        )


@dataclass(frozen=True, slots=True)
class SegmentSnapshot:
    epoch_id: str
    config_hash: str
    segment_digest: str
    slot_records: dict[str, SlotPostingEntry]
    tier_index: dict[str, tuple[str, ...]]
    diss_index: dict[str, tuple[str, ...]]
    chem_index: dict[str, tuple[str, ...]]
    hub_index: dict[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class SegmentMergeReport:
    epoch_id: str
    merged_segments: int
    active_slots: int
    tombstoned_removals: int
    segment_digest: str


@dataclass(slots=True)
class IndexCacheStats:
    config_hash: str
    epoch_id: str
    hits: int = 0
    misses: int = 0
    invalidations: int = 0
    cached_entries: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "epoch_id": self.epoch_id,
            "hits": self.hits,
            "misses": self.misses,
            "invalidations": self.invalidations,
            "cached_entries": self.cached_entries,
        }
