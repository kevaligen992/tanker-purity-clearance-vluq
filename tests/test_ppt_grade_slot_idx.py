from __future__ import annotations

import unittest

from clean_barrel_index.ppt_grade_slot_idx.contracts import InvertedQuerySpec
from clean_barrel_index.ppt_grade_slot_idx.service import PptGradeSlotIndexService
from clean_barrel_index.tanker_delta_intake.contracts import NormalizedTankerSlot


def _slot(
    slot_id: str,
    *,
    tier: str = "SEMI_G5_10PPT",
    rank: int = 4,
    chem: str = "EL_HF",
    diss: str = "DISS_632",
    hub: str = "FAB12-BAY-A1",
    cap: int = 20000,
    ion_ppt: float = 4.0,
    seq: int = 1,
    op_kind: str = "UPSERT",
) -> NormalizedTankerSlot:
    return NormalizedTankerSlot(
        slot_id=slot_id,
        tanker_id=f"T-{slot_id}",
        container_type="ISO_TANK_20KL" if cap >= 20000 else "PFA_DRUM_200L",
        chemical_service=chem,
        purity_tier=tier,
        purity_rank=rank,
        diss_valve=diss,
        berth_hub=hub,
        start_ts=1765008000,
        end_ts=1765022400,
        single_ion_ppt=ion_ppt,
        total_ions_ppt=ion_ppt * 3.0,
        n2_blanket_kpa=40.0,
        dew_point_c=-70.0,
        particle_005um=5,
        capacity_liters=cap,
        cycle_count=10,
        telemetry_tags=("n2_blanket_ok",),
        delta_seq=seq,
        op_kind=op_kind,
    )


class TestPptGradeSlotIdx(unittest.TestCase):
    def test_stage_and_atomic_segment_merge(self) -> None:
        idx = PptGradeSlotIndexService(initial_epoch="ep-1", initial_config_hash="cfg-1")
        idx.stage_delta_slots([_slot("S1"), _slot("S2", cap=200)], segment_id="delta-1")
        self.assertEqual(len(idx.all_slots()), 0)
        report = idx.merge_segments_atomic(epoch_id="ep-2", config_hash="cfg-2")
        self.assertEqual(report.active_slots, 2)
        self.assertEqual(report.merged_segments, 1)
        self.assertEqual(len(idx.all_slots()), 2)

    def test_strict_vs_downgrade_tier_matching(self) -> None:
        idx = PptGradeSlotIndexService(initial_epoch="ep-1", initial_config_hash="cfg-1")
        idx.stage_delta_slots(
            [
                _slot("G5-SLOT", tier="SEMI_G5_10PPT", rank=4),
                _slot("G4-SLOT", tier="SEMI_G4_100PPT", rank=3),
            ]
        )
        idx.merge_segments_atomic("ep-1", "cfg-1")

        compat_hits = idx.query_inverted(
            InvertedQuerySpec(
                purity_tier="SEMI_G4_100PPT",
                chemical_service="EL_HF",
                diss_valve="DISS_632",
                strict_tier=False,
            )
        )
        self.assertEqual({e.slot_id for e, _ in compat_hits}, {"G4-SLOT", "G5-SLOT"})

        strict_hits = idx.query_inverted(
            InvertedQuerySpec(
                purity_tier="SEMI_G4_100PPT",
                chemical_service="EL_HF",
                diss_valve="DISS_632",
                strict_tier=True,
            )
        )
        self.assertEqual([e.slot_id for e, _ in strict_hits], ["G4-SLOT"])

    def test_delete_delta_removes_slot_during_merge(self) -> None:
        idx = PptGradeSlotIndexService("ep-1", "cfg-1")
        idx.stage_delta_slots([_slot("S1"), _slot("S2")])
        idx.merge_segments_atomic("ep-1", "cfg-1")
        idx.stage_delta_slots([_slot("S1", op_kind="DELETE", seq=2)])
        rep = idx.merge_segments_atomic("ep-2", "cfg-2")
        self.assertEqual(rep.tombstoned_removals, 1)
        self.assertIsNone(idx.get_slot("S1"))
        self.assertIsNotNone(idx.get_slot("S2"))

    def test_config_hash_cache_hits_and_invalidation(self) -> None:
        idx = PptGradeSlotIndexService("ep-1", "cfg-1")
        idx.stage_delta_slots([_slot("S1")])
        idx.merge_segments_atomic("ep-1", "cfg-1")
        spec = InvertedQuerySpec("SEMI_G5_10PPT", "EL_HF", "DISS_632")
        idx.query_inverted(spec)
        idx.query_inverted(spec)
        stats = idx.status_summary()["cache"]
        self.assertEqual(stats["misses"], 1)
        self.assertEqual(stats["hits"], 1)

        dropped = idx.invalidate_for_config("ep-2", "cfg-2")
        self.assertEqual(dropped, 1)
        idx.query_inverted(spec)
        stats_after = idx.status_summary()["cache"]
        self.assertEqual(stats_after["misses"], 2)
        self.assertEqual(stats_after["invalidations"], 1)

    def test_snapshot_restore_reverts_delta_addition(self) -> None:
        idx = PptGradeSlotIndexService("ep-1", "cfg-1")
        idx.stage_delta_slots([_slot("S1")])
        idx.merge_segments_atomic("ep-1", "cfg-1")
        idx.stage_delta_slots([_slot("S2")])
        idx.merge_segments_atomic("ep-2", "cfg-2")
        self.assertEqual(len(idx.all_slots()), 2)

        ok = idx.restore_epoch_snapshot("ep-1", "cfg-1")
        self.assertTrue(ok)
        self.assertEqual([s.slot_id for s in idx.all_slots()], ["S1"])

    def test_diss_and_chemical_isolation(self) -> None:
        idx = PptGradeSlotIndexService("ep-1", "cfg-1")
        idx.stage_delta_slots(
            [
                _slot("HF-632", chem="EL_HF", diss="DISS_632"),
                _slot("NH-634", chem="EL_NH4OH", diss="DISS_634"),
            ]
        )
        idx.merge_segments_atomic("ep-1", "cfg-1")
        hits = idx.query_inverted(InvertedQuerySpec("SEMI_G5_10PPT", "EL_HF", "DISS_634"))
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
