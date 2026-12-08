from __future__ import annotations

import math
import threading

from clean_barrel_index.fill_berth_search.contracts import (
    BerthSearchOutcome,
    BerthSearchQuery,
    FusedBerthCandidate,
    SignalChannelScore,
)
from clean_barrel_index.leach_abort_revoker.service import LeachAbortRevokerService
from clean_barrel_index.ppt_grade_slot_idx.contracts import InvertedQuerySpec, SlotPostingEntry
from clean_barrel_index.ppt_grade_slot_idx.service import PptGradeSlotIndexService


def _sparse_telemetry_cosine(
    desired_tags: tuple[str, ...],
    entry: SlotPostingEntry,
) -> float:
    q_weights: dict[str, float] = {tag: 1.0 for tag in desired_tags if tag}
    if not q_weights:
        q_weights["n2_blanket_ok"] = 1.0

    d_weights: dict[str, float] = {tag: 1.0 for tag in entry.telemetry_tags if tag}
    if entry.n2_blanket_kpa >= 35.0:
        d_weights["n2_pressure_nominal"] = 0.8
        q_weights.setdefault("n2_pressure_nominal", 0.8)
    if entry.dew_point_c <= -65.0:
        d_weights["ultra_dry_blanket"] = 0.7
        q_weights.setdefault("ultra_dry_blanket", 0.7)

    dot = sum(q_weights[k] * d_weights.get(k, 0.0) for k in q_weights)
    q_norm = math.sqrt(sum(v * v for v in q_weights.values()))
    d_norm = math.sqrt(sum(v * v for v in d_weights.values()))
    if q_norm <= 0.0 or d_norm <= 0.0:
        return 0.0
    cosine = dot / (q_norm * d_norm)
    particle_bonus = max(0.0, 1.0 - min(entry.particle_005um, 100) / 100.0) * 0.2
    return round(cosine + particle_bonus, 6)


class FillBerthSearchService:
    """Multi-signal retrieval fusing inverted purity index and sparse telemetry via RRF."""

    def __init__(
        self,
        index_service: PptGradeSlotIndexService,
        revoker_service: LeachAbortRevokerService,
        initial_epoch: str = "epoch-000",
        initial_config_hash: str = "init",
    ) -> None:
        self._lock = threading.RLock()
        self._index = index_service
        self._revoker = revoker_service
        self._epoch_id = initial_epoch
        self._config_hash = initial_config_hash
        self._cache: dict[tuple[str, str, str], BerthSearchOutcome] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    def invalidate_for_config(self, epoch_id: str, config_hash: str) -> int:
        with self._lock:
            dropped = len(self._cache)
            self._cache.clear()
            self._epoch_id = epoch_id
            self._config_hash = config_hash
            self._invalidations += 1
            return dropped

    def search(self, query: BerthSearchQuery) -> BerthSearchOutcome:
        if query.window_start_ts is not None and query.window_end_ts is not None:
            if query.window_start_ts >= query.window_end_ts:
                raise ValueError("INVALID_SEARCH_WINDOW: window_start_ts must be < window_end_ts")

        with self._lock:
            ck = (self._config_hash, self._epoch_id, query.cache_key())
            if ck in self._cache:
                self._hits += 1
                cached = self._cache[ck]
                return BerthSearchOutcome(
                    epoch_id=cached.epoch_id,
                    config_hash=cached.config_hash,
                    cache_hit=True,
                    candidates=list(cached.candidates),
                    revoked_filtered_ids=list(cached.revoked_filtered_ids),
                    cache_hits_total=self._hits,
                    cache_misses_total=self._misses,
                    invalidations_total=self._invalidations,
                )

            self._misses += 1
            inv_spec = InvertedQuerySpec(
                purity_tier=query.purity_tier,
                chemical_service=query.chemical_service,
                diss_valve=query.diss_valve,
                berth_hub=query.berth_hub,
                strict_tier=query.strict_tier,
                window_start_ts=query.window_start_ts,
                window_end_ts=query.window_end_ts,
                limit=max(50, query.top_k * 4),
            )
            inv_hits = self._index.query_inverted(inv_spec)

            eligible: dict[str, SlotPostingEntry] = {}
            inv_raw_by_slot: dict[str, float] = {}
            revoked_ids: list[str] = []

            for entry, raw_inv in inv_hits:
                check_start = query.window_start_ts if query.window_start_ts is not None else entry.start_ts
                check_end = query.window_end_ts if query.window_end_ts is not None else entry.end_ts
                rev_check = self._revoker.check_window(entry.tanker_id, check_start, check_end)
                if rev_check.revoked:
                    revoked_ids.append(entry.slot_id)
                    continue
                eligible[entry.slot_id] = entry
                inv_raw_by_slot[entry.slot_id] = raw_inv * query.inverted_scale

            if not eligible:
                outcome = BerthSearchOutcome(
                    epoch_id=self._epoch_id,
                    config_hash=self._config_hash,
                    cache_hit=False,
                    candidates=[],
                    revoked_filtered_ids=sorted(revoked_ids),
                    cache_hits_total=self._hits,
                    cache_misses_total=self._misses,
                    invalidations_total=self._invalidations,
                )
                self._cache[ck] = outcome
                return outcome

            tel_raw_by_slot: dict[str, float] = {
                slot_id: _sparse_telemetry_cosine(query.desired_tags, entry) * query.telemetry_scale
                for slot_id, entry in eligible.items()
            }

            inv_ranked = sorted(
                eligible.keys(),
                key=lambda sid: (-inv_raw_by_slot[sid], sid),
            )
            tel_ranked = sorted(
                eligible.keys(),
                key=lambda sid: (-tel_raw_by_slot[sid], sid),
            )

            inv_rank_map = {sid: idx + 1 for idx, sid in enumerate(inv_ranked)}
            tel_rank_map = {sid: idx + 1 for idx, sid in enumerate(tel_ranked)}

            k_const = max(1, query.rrf_k)
            fused_list: list[FusedBerthCandidate] = []
            for slot_id, entry in eligible.items():
                r_inv = inv_rank_map[slot_id]
                r_tel = tel_rank_map[slot_id]
                c_inv = query.inverted_weight / (k_const + r_inv)
                c_tel = query.telemetry_weight / (k_const + r_tel)
                rrf_total = round(c_inv + c_tel, 10)
                channels = (
                    SignalChannelScore(
                        channel_name="inverted_purity",
                        raw_score=inv_raw_by_slot[slot_id],
                        rank=r_inv,
                        rrf_contribution=round(c_inv, 10),
                    ),
                    SignalChannelScore(
                        channel_name="telemetry_sparse",
                        raw_score=tel_raw_by_slot[slot_id],
                        rank=r_tel,
                        rrf_contribution=round(c_tel, 10),
                    ),
                )
                fused_list.append(
                    FusedBerthCandidate(
                        slot_id=entry.slot_id,
                        tanker_id=entry.tanker_id,
                        purity_tier=entry.purity_tier,
                        chemical_service=entry.chemical_service,
                        diss_valve=entry.diss_valve,
                        berth_hub=entry.berth_hub,
                        start_ts=entry.start_ts,
                        end_ts=entry.end_ts,
                        rrf_score=rrf_total,
                        inverted_raw=inv_raw_by_slot[slot_id],
                        telemetry_raw=tel_raw_by_slot[slot_id],
                        channels=channels,
                        single_ion_ppt=entry.single_ion_ppt,
                        total_ions_ppt=entry.total_ions_ppt,
                        n2_blanket_kpa=entry.n2_blanket_kpa,
                        dew_point_c=entry.dew_point_c,
                        particle_005um=entry.particle_005um,
                        capacity_liters=entry.capacity_liters,
                        cycle_count=entry.cycle_count,
                        declared_tier=entry.declared_tier or entry.purity_tier,
                        grade_decision=entry.grade_decision,
                    )
                )

            fused_list.sort(key=lambda c: (-c.rrf_score, c.slot_id))
            top_results = fused_list[: max(1, query.top_k)]
            outcome = BerthSearchOutcome(
                epoch_id=self._epoch_id,
                config_hash=self._config_hash,
                cache_hit=False,
                candidates=top_results,
                revoked_filtered_ids=sorted(revoked_ids),
                cache_hits_total=self._hits,
                cache_misses_total=self._misses,
                invalidations_total=self._invalidations,
            )
            self._cache[ck] = outcome
            return outcome

    def cache_stats(self) -> dict[str, object]:
        with self._lock:
            return {
                "epoch_id": self._epoch_id,
                "config_hash": self._config_hash,
                "cached_queries": len(self._cache),
                "hits": self._hits,
                "misses": self._misses,
                "invalidations": self._invalidations,
            }
