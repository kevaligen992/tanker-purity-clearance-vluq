from __future__ import annotations

import unittest

from clean_barrel_index.fill_berth_search.contracts import BerthSearchQuery
from clean_barrel_index.fill_berth_search.service import FillBerthSearchService
from clean_barrel_index.leach_abort_revoker.contracts import LeachExceedanceAlert
from clean_barrel_index.leach_abort_revoker.service import LeachAbortRevokerService
from clean_barrel_index.ppt_grade_slot_idx.service import PptGradeSlotIndexService
from clean_barrel_index.tanker_delta_intake.contracts import NormalizedTankerSlot
from clean_barrel_index.tanker_delta_intake.service import parse_utc_timestamp


def _make_slot(
    slot_id: str,
    tanker_id: str,
    *,
    cap: int,
    ion_ppt: float,
    tags: tuple[str, ...],
    n2_kpa: float = 40.0,
    dew_c: float = -70.0,
    particle: int = 5,
) -> NormalizedTankerSlot:
    return NormalizedTankerSlot(
        slot_id=slot_id,
        tanker_id=tanker_id,
        container_type="ISO_TANK_20KL" if cap >= 20000 else "PFA_DRUM_200L",
        chemical_service="EL_HF",
        purity_tier="SEMI_G5_10PPT",
        purity_rank=4,
        diss_valve="DISS_632",
        berth_hub="FAB12-BAY-A1",
        start_ts=parse_utc_timestamp("2026-12-06T08:00:00Z"),
        end_ts=parse_utc_timestamp("2026-12-06T12:00:00Z"),
        single_ion_ppt=ion_ppt,
        total_ions_ppt=ion_ppt * 3.0,
        n2_blanket_kpa=n2_kpa,
        dew_point_c=dew_c,
        particle_005um=particle,
        capacity_liters=cap,
        cycle_count=10,
        telemetry_tags=tags,
        delta_seq=1,
    )


class TestFillBerthSearch(unittest.TestCase):
    def _build_services(self) -> tuple[PptGradeSlotIndexService, LeachAbortRevokerService, FillBerthSearchService]:
        idx = PptGradeSlotIndexService("ep-1", "cfg-1")
        idx.stage_delta_slots(
            [
                _make_slot(
                    "S-ISO-1",
                    "PFA-ISO-901",
                    cap=20000,
                    ion_ppt=4.0,
                    tags=("n2_blanket_ok", "inline_icp_ms", "orbital_weld"),
                ),
                _make_slot(
                    "S-DRM-2",
                    "PFA-DRM-204",
                    cap=200,
                    ion_ppt=5.5,
                    tags=("n2_blanket_ok", "pfa_virgin_liner", "low_particle"),
                ),
                _make_slot(
                    "S-DRM-3",
                    "PFA-DRM-220",
                    cap=200,
                    ion_ppt=8.2,
                    tags=("n2_blanket_ok",),
                    n2_kpa=32.0,
                    dew_c=-60.0,
                    particle=12,
                ),
            ]
        )
        idx.merge_segments_atomic("ep-1", "cfg-1")
        rev = LeachAbortRevokerService(initial_epoch="ep-1")
        search = FillBerthSearchService(idx, rev, initial_epoch="ep-1", initial_config_hash="cfg-1")
        return idx, rev, search

    def test_rrf_rank_fusion_scale_invariance_1000x(self) -> None:
        _, _, search = self._build_services()
        q_base = BerthSearchQuery(
            purity_tier="SEMI_G5_10PPT",
            chemical_service="EL_HF",
            diss_valve="DISS_632",
            berth_hub="FAB12-BAY-A1",
            desired_tags=("n2_blanket_ok", "inline_icp_ms", "low_particle"),
            inverted_scale=1.0,
            telemetry_scale=1.0,
        )
        q_scaled = BerthSearchQuery(
            purity_tier="SEMI_G5_10PPT",
            chemical_service="EL_HF",
            diss_valve="DISS_632",
            berth_hub="FAB12-BAY-A1",
            desired_tags=("n2_blanket_ok", "inline_icp_ms", "low_particle"),
            inverted_scale=1000.0,
            telemetry_scale=0.001,
        )
        res_base = search.search(q_base)
        res_scaled = search.search(q_scaled)

        self.assertEqual(
            [c.slot_id for c in res_base.candidates],
            [c.slot_id for c in res_scaled.candidates],
        )
        for c1, c2 in zip(res_base.candidates, res_scaled.candidates):
            self.assertAlmostEqual(c1.rrf_score, c2.rrf_score, places=10)

    def test_revoked_tanker_excluded_from_search(self) -> None:
        _, rev, search = self._build_services()
        t08 = parse_utc_timestamp("2026-12-06T08:00:00Z")
        t12 = parse_utc_timestamp("2026-12-06T12:00:00Z")
        rev.evaluate_alert(
            LeachExceedanceAlert(
                alert_id="ALR-SEARCH",
                tanker_id="PFA-DRM-220",
                purity_tier="SEMI_G5_10PPT",
                start_ts=t08,
                end_ts=t12,
                ion_readings_ppt={"Na": 14.0},
            )
        )
        res = search.search(
            BerthSearchQuery(
                purity_tier="SEMI_G5_10PPT",
                chemical_service="EL_HF",
                diss_valve="DISS_632",
                window_start_ts=t08,
                window_end_ts=t12,
            )
        )
        self.assertEqual(res.revoked_filtered_ids, ["S-DRM-3"])
        self.assertNotIn("S-DRM-3", [c.slot_id for c in res.candidates])

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        _, _, search = self._build_services()
        q = BerthSearchQuery("SEMI_G5_10PPT", "EL_HF", "DISS_632")
        first = search.search(q)
        second = search.search(q)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        dropped = search.invalidate_for_config("ep-2", "cfg-2")
        self.assertEqual(dropped, 1)
        third = search.search(q)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.epoch_id, "ep-2")

    def test_empty_result_when_all_candidates_revoked(self) -> None:
        _, rev, search = self._build_services()
        t08 = parse_utc_timestamp("2026-12-06T08:00:00Z")
        t12 = parse_utc_timestamp("2026-12-06T12:00:00Z")
        for tid in ("PFA-ISO-901", "PFA-DRM-204", "PFA-DRM-220"):
            rev.evaluate_alert(
                LeachExceedanceAlert(
                    alert_id=f"ALR-{tid}",
                    tanker_id=tid,
                    purity_tier="SEMI_G5_10PPT",
                    start_ts=t08,
                    end_ts=t12,
                    ion_readings_ppt={"Cu": 18.0},
                )
            )
        res = search.search(BerthSearchQuery("SEMI_G5_10PPT", "EL_HF", "DISS_632"))
        self.assertEqual(res.candidates, [])
        self.assertEqual(len(res.revoked_filtered_ids), 3)

    def test_invalid_search_window_rejected(self) -> None:
        _, _, search = self._build_services()
        with self.assertRaises(ValueError):
            search.search(
                BerthSearchQuery(
                    purity_tier="SEMI_G5_10PPT",
                    chemical_service="EL_HF",
                    diss_valve="DISS_632",
                    window_start_ts=2000,
                    window_end_ts=1000,
                )
            )

    def test_top_k_truncation_and_deterministic_order(self) -> None:
        _, _, search = self._build_services()
        res = search.search(BerthSearchQuery("SEMI_G5_10PPT", "EL_HF", "DISS_632", top_k=2))
        self.assertEqual(len(res.candidates), 2)
        self.assertGreaterEqual(res.candidates[0].rrf_score, res.candidates[1].rrf_score)


if __name__ == "__main__":
    unittest.main()
