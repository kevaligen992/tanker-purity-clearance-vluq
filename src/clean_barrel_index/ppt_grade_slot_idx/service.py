from __future__ import annotations

import hashlib
import json
import math
import threading
from typing import Iterable

from clean_barrel_index.ppt_grade_slot_idx.contracts import (
    IndexCacheStats,
    InvertedQuerySpec,
    SegmentMergeReport,
    SegmentSnapshot,
    SlotPostingEntry,
)
from clean_barrel_index.tanker_delta_intake.contracts import (
    CANONICAL_GRADE_RANKS,
    NormalizedTankerSlot,
)


def _compute_segment_digest(records: dict[str, SlotPostingEntry]) -> str:
    payload = [
        (
            slot_id,
            entry.tanker_id,
            entry.purity_tier,
            entry.diss_valve,
            entry.chemical_service,
            entry.start_ts,
            entry.end_ts,
            entry.delta_seq,
        )
        for slot_id, entry in sorted(records.items())
    ]
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _build_inverted_maps(
    records: dict[str, SlotPostingEntry],
) -> tuple[
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
]:
    tier_map: dict[str, list[str]] = {}
    diss_map: dict[str, list[str]] = {}
    chem_map: dict[str, list[str]] = {}
    hub_map: dict[str, list[str]] = {}
    for slot_id in sorted(records.keys()):
        rec = records[slot_id]
        tier_map.setdefault(rec.purity_tier, []).append(slot_id)
        diss_map.setdefault(rec.diss_valve, []).append(slot_id)
        chem_map.setdefault(rec.chemical_service, []).append(slot_id)
        hub_map.setdefault(rec.berth_hub, []).append(slot_id)
    return (
        {k: tuple(v) for k, v in tier_map.items()},
        {k: tuple(v) for k, v in diss_map.items()},
        {k: tuple(v) for k, v in chem_map.items()},
        {k: tuple(v) for k, v in hub_map.items()},
    )


class PptGradeSlotIndexService:
    """Inverted segment index with atomic copy-on-write merge and config_hash query cache."""

    def __init__(self, initial_epoch: str = "epoch-000", initial_config_hash: str = "init") -> None:
        self._lock = threading.RLock()
        self._active_epoch = initial_epoch
        self._config_hash = initial_config_hash
        self._delta_segments: list[dict[str, SlotPostingEntry]] = []
        self._deleted_slots: set[str] = set()
        self._snapshot = SegmentSnapshot(
            epoch_id=initial_epoch,
            config_hash=initial_config_hash,
            segment_digest=_compute_segment_digest({}),
            slot_records={},
            tier_index={},
            diss_index={},
            chem_index={},
            hub_index={},
        )
        self._history_snapshots: dict[str, SegmentSnapshot] = {initial_epoch: self._snapshot}
        self._query_cache: dict[tuple[str, str, str], list[tuple[SlotPostingEntry, float]]] = {}
        self._cache_stats = IndexCacheStats(config_hash=initial_config_hash, epoch_id=initial_epoch)

    def stage_delta_slots(self, slots: Iterable[NormalizedTankerSlot], segment_id: str = "seg-delta") -> int:
        with self._lock:
            staged: dict[str, SlotPostingEntry] = {}
            count = 0
            for slot in slots:
                if slot.op_kind == "DELETE":
                    self._deleted_slots.add(slot.slot_id)
                    count += 1
                    continue
                self._deleted_slots.discard(slot.slot_id)
                staged[slot.slot_id] = SlotPostingEntry(
                    slot_id=slot.slot_id,
                    tanker_id=slot.tanker_id,
                    container_type=slot.container_type,
                    chemical_service=slot.chemical_service,
                    purity_tier=slot.purity_tier,
                    purity_rank=slot.purity_rank,
                    diss_valve=slot.diss_valve,
                    berth_hub=slot.berth_hub,
                    start_ts=slot.start_ts,
                    end_ts=slot.end_ts,
                    single_ion_ppt=slot.single_ion_ppt,
                    total_ions_ppt=slot.total_ions_ppt,
                    n2_blanket_kpa=slot.n2_blanket_kpa,
                    dew_point_c=slot.dew_point_c,
                    particle_005um=slot.particle_005um,
                    capacity_liters=slot.capacity_liters,
                    cycle_count=slot.cycle_count,
                    telemetry_tags=slot.telemetry_tags,
                    delta_seq=slot.delta_seq,
                    segment_id=segment_id,
                    declared_tier=getattr(slot, "declared_tier", "") or slot.purity_tier,
                    grade_decision=getattr(slot, "grade_decision", ""),
                )
                count += 1
            if staged:
                self._delta_segments.append(staged)
            return count

    def merge_segments_atomic(
        self,
        epoch_id: str | None = None,
        config_hash: str | None = None,
    ) -> SegmentMergeReport:
        with self._lock:
            target_epoch = epoch_id or self._active_epoch
            target_hash = config_hash or self._config_hash
            merged: dict[str, SlotPostingEntry] = dict(self._snapshot.slot_records)
            removed = 0
            for del_id in self._deleted_slots:
                if del_id in merged:
                    del merged[del_id]
                    removed += 1
            seg_count = len(self._delta_segments)
            for seg in self._delta_segments:
                for slot_id, entry in seg.items():
                    if slot_id in self._deleted_slots:
                        continue
                    prev = merged.get(slot_id)
                    if prev is None or entry.delta_seq >= prev.delta_seq:
                        merged[slot_id] = SlotPostingEntry(
                            slot_id=entry.slot_id,
                            tanker_id=entry.tanker_id,
                            container_type=entry.container_type,
                            chemical_service=entry.chemical_service,
                            purity_tier=entry.purity_tier,
                            purity_rank=entry.purity_rank,
                            diss_valve=entry.diss_valve,
                            berth_hub=entry.berth_hub,
                            start_ts=entry.start_ts,
                            end_ts=entry.end_ts,
                            single_ion_ppt=entry.single_ion_ppt,
                            total_ions_ppt=entry.total_ions_ppt,
                            n2_blanket_kpa=entry.n2_blanket_kpa,
                            dew_point_c=entry.dew_point_c,
                            particle_005um=entry.particle_005um,
                            capacity_liters=entry.capacity_liters,
                            cycle_count=entry.cycle_count,
                            telemetry_tags=entry.telemetry_tags,
                            delta_seq=entry.delta_seq,
                            segment_id=f"merged-{target_epoch}",
                            declared_tier=entry.declared_tier or entry.purity_tier,
                            grade_decision=entry.grade_decision,
                        )

            tier_idx, diss_idx, chem_idx, hub_idx = _build_inverted_maps(merged)
            digest = _compute_segment_digest(merged)
            new_snap = SegmentSnapshot(
                epoch_id=target_epoch,
                config_hash=target_hash,
                segment_digest=digest,
                slot_records=merged,
                tier_index=tier_idx,
                diss_index=diss_idx,
                chem_index=chem_idx,
                hub_index=hub_idx,
            )
            self._snapshot = new_snap
            self._history_snapshots[target_epoch] = new_snap
            self._delta_segments.clear()
            self._deleted_slots.clear()
            self._active_epoch = target_epoch
            self._config_hash = target_hash
            self._query_cache.clear()
            self._cache_stats.epoch_id = target_epoch
            self._cache_stats.config_hash = target_hash
            self._cache_stats.cached_entries = 0
            return SegmentMergeReport(
                epoch_id=target_epoch,
                merged_segments=seg_count,
                active_slots=len(merged),
                tombstoned_removals=removed,
                segment_digest=digest,
            )

    def invalidate_for_config(self, epoch_id: str, config_hash: str) -> int:
        with self._lock:
            dropped = len(self._query_cache)
            self._query_cache.clear()
            self._active_epoch = epoch_id
            self._config_hash = config_hash
            self._cache_stats.epoch_id = epoch_id
            self._cache_stats.config_hash = config_hash
            self._cache_stats.invalidations += 1
            self._cache_stats.cached_entries = 0
            return dropped

    def restore_epoch_snapshot(self, epoch_id: str, config_hash: str) -> bool:
        with self._lock:
            snap = self._history_snapshots.get(epoch_id)
            if snap is None:
                return False
            self._snapshot = snap
            self._delta_segments.clear()
            self._deleted_slots.clear()
            self.invalidate_for_config(epoch_id, config_hash)
            return True

    def current_digest(self) -> str:
        with self._lock:
            return self._snapshot.segment_digest

    def get_slot(self, slot_id: str) -> SlotPostingEntry | None:
        with self._lock:
            return self._snapshot.slot_records.get(slot_id)

    def all_slots(self) -> list[SlotPostingEntry]:
        with self._lock:
            return [self._snapshot.slot_records[k] for k in sorted(self._snapshot.slot_records)]

    def query_inverted(self, spec: InvertedQuerySpec) -> list[tuple[SlotPostingEntry, float]]:
        with self._lock:
            cache_key = (self._config_hash, self._active_epoch, spec.cache_signature())
            if cache_key in self._query_cache:
                self._cache_stats.hits += 1
                return list(self._query_cache[cache_key])

            self._cache_stats.misses += 1
            snap = self._snapshot
            req_rank = CANONICAL_GRADE_RANKS.get(spec.purity_tier, 0)

            chem_ids = set(snap.chem_index.get(spec.chemical_service, ()))
            diss_ids = set(snap.diss_index.get(spec.diss_valve, ()))
            candidate_ids = chem_ids & diss_ids

            if spec.strict_tier:
                candidate_ids &= set(snap.tier_index.get(spec.purity_tier, ()))
            else:
                compatible_ids: set[str] = set()
                for tier_name, rank in CANONICAL_GRADE_RANKS.items():
                    if rank >= req_rank:
                        compatible_ids.update(snap.tier_index.get(tier_name, ()))
                candidate_ids &= compatible_ids

            scored: list[tuple[SlotPostingEntry, float]] = []
            for slot_id in sorted(candidate_ids):
                entry = snap.slot_records[slot_id]
                if spec.window_start_ts is not None and spec.window_end_ts is not None:
                    if not (entry.start_ts <= spec.window_start_ts and entry.end_ts >= spec.window_end_ts):
                        if not (entry.start_ts < spec.window_end_ts and spec.window_start_ts < entry.end_ts):
                            continue
                exact_tier_bonus = 24.0 if entry.purity_tier == spec.purity_tier else max(6.0, 18.0 - 3.0 * (entry.purity_rank - req_rank))
                hub_bonus = 18.0 if (spec.berth_hub and entry.berth_hub == spec.berth_hub) else 0.0
                cap_weight = 4.0 * math.log1p(entry.capacity_liters / 200.0)
                purity_headroom = max(0.0, 10.0 - math.log10(max(entry.single_ion_ppt, 0.1)))
                total_score = round(exact_tier_bonus + hub_bonus + cap_weight + purity_headroom, 6)
                scored.append((entry, total_score))

            scored.sort(key=lambda pair: (-pair[1], pair[0].slot_id))
            result = scored[: max(1, spec.limit)]
            self._query_cache[cache_key] = list(result)
            self._cache_stats.cached_entries = len(self._query_cache)
            return result

    def status_summary(self) -> dict[str, object]:
        with self._lock:
            return {
                "epoch_id": self._active_epoch,
                "config_hash": self._config_hash,
                "active_slots": len(self._snapshot.slot_records),
                "pending_delta_segments": len(self._delta_segments),
                "segment_digest": self._snapshot.segment_digest,
                "cache": self._cache_stats.to_dict(),
                "tier_counts": {k: len(v) for k, v in sorted(self._snapshot.tier_index.items())},
            }
