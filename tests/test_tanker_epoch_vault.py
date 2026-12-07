from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from clean_barrel_index.fill_berth_search.contracts import BerthSearchQuery
from clean_barrel_index.fill_berth_search.service import FillBerthSearchService
from clean_barrel_index.leach_abort_revoker.contracts import LeachExceedanceAlert
from clean_barrel_index.leach_abort_revoker.service import LeachAbortRevokerService
from clean_barrel_index.ppt_grade_slot_idx.contracts import InvertedQuerySpec
from clean_barrel_index.ppt_grade_slot_idx.service import PptGradeSlotIndexService
from clean_barrel_index.tanker_delta_intake.contracts import NormalizedTankerSlot
from clean_barrel_index.tanker_delta_intake.service import parse_utc_timestamp
from clean_barrel_index.tanker_epoch_vault.contracts import (
    EpochRollbackRequest,
    EpochSwitchRequest,
)
from clean_barrel_index.tanker_epoch_vault.service import (
    TankerEpochVaultService,
    validate_stage_dag,
)
from clean_barrel_index.tanker_wal_store import TankerWalStore
from clean_barrel_index.ultrapure_index_ledger.service import UltrapureIndexLedgerService


def _slot(slot_id: str, tanker_id: str, seq: int = 1) -> NormalizedTankerSlot:
    return NormalizedTankerSlot(
        slot_id=slot_id,
        tanker_id=tanker_id,
        container_type="ISO_TANK_20KL",
        chemical_service="EL_HF",
        purity_tier="SEMI_G5_10PPT",
        purity_rank=4,
        diss_valve="DISS_632",
        berth_hub="FAB12-BAY-A1",
        start_ts=parse_utc_timestamp("2026-12-06T08:00:00Z"),
        end_ts=parse_utc_timestamp("2026-12-06T12:00:00Z"),
        single_ion_ppt=4.0,
        total_ions_ppt=14.0,
        n2_blanket_kpa=40.0,
        dew_point_c=-70.0,
        particle_005um=5,
        capacity_liters=20000,
        cycle_count=10,
        telemetry_tags=("n2_blanket_ok",),
        delta_seq=seq,
    )


class TestTankerEpochVault(unittest.TestCase):
    def _build_vault(
        self, db_path: str | Path = ":memory:"
    ) -> tuple[
        TankerWalStore,
        PptGradeSlotIndexService,
        LeachAbortRevokerService,
        FillBerthSearchService,
        UltrapureIndexLedgerService,
        TankerEpochVaultService,
    ]:
        wal = TankerWalStore(db_path, initial_epoch="epoch-000", initial_config_hash="init")
        idx = PptGradeSlotIndexService("epoch-000", "init")
        rev = LeachAbortRevokerService(initial_epoch="epoch-000")
        search = FillBerthSearchService(idx, rev, "epoch-000", "init")
        ledger = UltrapureIndexLedgerService("epoch-000", "init")
        vault = TankerEpochVaultService(
            wal_store=wal,
            index_service=idx,
            revoker_service=rev,
            search_service=search,
            ledger_service=ledger,
            policy={"rrf_k": 60},
        )
        return wal, idx, rev, search, ledger, vault

    def test_stale_expected_version_rejected(self) -> None:
        wal, idx, _, _, _, vault = self._build_vault()
        try:
            idx.stage_delta_slots([_slot("S1", "T1")])
            ok = vault.advance_epoch(EpochSwitchRequest("epoch-1", expected_version=1))
            self.assertTrue(ok.accepted)
            self.assertEqual(ok.epoch.epoch_version, 2)

            stale = vault.advance_epoch(EpochSwitchRequest("epoch-stale", expected_version=1))
            self.assertFalse(stale.accepted)
            self.assertEqual(stale.status_code, "STALE_EPOCH_CONFLICT")
            self.assertEqual(vault.current_epoch().epoch_id, "epoch-1")
            self.assertEqual(vault.current_epoch().epoch_version, 2)
        finally:
            wal.close()

    def test_epoch_switch_and_rollback_broadcasts_invalidation(self) -> None:
        wal, idx, rev, search, ledger, vault = self._build_vault()
        try:
            idx.stage_delta_slots([_slot("S1", "T1"), _slot("S2", "T2")])
            ep1 = vault.advance_epoch(EpochSwitchRequest("epoch-clean", expected_version=1))
            self.assertTrue(ep1.accepted)
            cfg1 = ep1.epoch.config_hash

            # Warm caches in all 3 downstream services.
            idx.query_inverted(InvertedQuerySpec("SEMI_G5_10PPT", "EL_HF", "DISS_632"))
            s_clean = search.search(BerthSearchQuery("SEMI_G5_10PPT", "EL_HF", "DISS_632"))
            self.assertEqual([c.slot_id for c in s_clean.candidates], ["S1", "S2"])
            l_clean = ledger.summarize()
            self.assertEqual(l_clean["config_hash"], cfg1)

            # Revoke T2 and switch to epoch-revoked.
            t08 = parse_utc_timestamp("2026-12-06T08:00:00Z")
            t12 = parse_utc_timestamp("2026-12-06T12:00:00Z")
            rev.evaluate_alert(
                LeachExceedanceAlert("ALR-1", "T2", "SEMI_G5_10PPT", t08, t12, {"Na": 25.0})
            )
            ep2 = vault.advance_epoch(
                EpochSwitchRequest("epoch-revoked", expected_version=ep1.epoch.epoch_version)
            )
            self.assertTrue(ep2.accepted)
            self.assertNotEqual(ep2.epoch.config_hash, cfg1)
            self.assertEqual({a.subscriber for a in ep2.invalidations}, {
                "ppt_grade_slot_idx",
                "fill_berth_search",
                "ultrapure_index_ledger",
            })

            s_rev = search.search(BerthSearchQuery("SEMI_G5_10PPT", "EL_HF", "DISS_632"))
            self.assertFalse(s_rev.cache_hit)
            self.assertEqual([c.slot_id for c in s_rev.candidates], ["S1"])

            # Rollback to epoch-clean must restore T2 and broadcast invalidation.
            rb = vault.rollback_epoch(
                EpochRollbackRequest("epoch-clean", expected_version=ep2.epoch.epoch_version)
            )
            self.assertTrue(rb.accepted)
            self.assertEqual(rb.status_code, "EPOCH_ROLLED_BACK")
            self.assertEqual(rb.epoch.config_hash, cfg1)
            s_restored = search.search(BerthSearchQuery("SEMI_G5_10PPT", "EL_HF", "DISS_632"))
            self.assertFalse(s_restored.cache_hit)
            self.assertEqual([c.slot_id for c in s_restored.candidates], ["S1", "S2"])
            self.assertEqual(ledger.summarize()["config_hash"], cfg1)
        finally:
            wal.close()

    def test_cyclic_stage_dag_rejected(self) -> None:
        ok, cyc = validate_stage_dag({"a": ["b"], "b": ["a"]})
        self.assertFalse(ok)
        self.assertTrue(len(cyc) >= 2)

        wal, _, _, _, _, vault = self._build_vault()
        try:
            res = vault.advance_epoch(
                EpochSwitchRequest(
                    target_epoch_id="epoch-bad-dag",
                    expected_version=1,
                    policy_overrides={"stage_dag": {"s1": ["s2"], "s2": ["s1"]}},
                )
            )
            self.assertFalse(res.accepted)
            self.assertEqual(res.status_code, "STAGE_DEPENDENCY_CYCLE")
        finally:
            wal.close()

    def test_wal_persists_across_disk_sqlite_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "vault.sqlite"
            wal, idx, _, _, _, vault = self._build_vault(db_file)
            idx.stage_delta_slots([_slot("S1", "T1")])
            res = vault.advance_epoch(EpochSwitchRequest("epoch-disk", expected_version=1))
            self.assertTrue(res.accepted)
            self.assertFalse(wal.degraded_mode)
            wal.close()

            reopened = TankerWalStore(db_file)
            head = reopened.read_head()
            self.assertEqual(head.epoch_id, "epoch-disk")
            self.assertEqual(head.epoch_version, 2)
            self.assertEqual(len(reopened.load_ledger_rows()), 1)
            reopened.close()

    def test_unwritable_blocker_file_falls_back_to_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("file-blocker", encoding="utf-8")
            wal, idx, _, _, _, vault = self._build_vault(blocker / "nested.sqlite")
            try:
                self.assertTrue(wal.degraded_mode)
                self.assertIn("UNWRITABLE_MEMORY_FALLBACK", wal.degraded_reason)
                idx.stage_delta_slots([_slot("S1", "T1")])
                res = vault.advance_epoch(EpochSwitchRequest("epoch-mem", expected_version=1))
                self.assertTrue(res.accepted)
                self.assertTrue(res.epoch.degraded_mode)
            finally:
                wal.close()

    def test_rollback_missing_snapshot_returns_not_found(self) -> None:
        wal, _, _, _, _, vault = self._build_vault()
        try:
            res = vault.rollback_epoch(EpochRollbackRequest("epoch-unknown", expected_version=1))
            self.assertFalse(res.accepted)
            self.assertEqual(res.status_code, "EPOCH_SNAPSHOT_NOT_FOUND")
        finally:
            wal.close()


if __name__ == "__main__":
    unittest.main()
