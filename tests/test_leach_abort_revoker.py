from __future__ import annotations

import unittest

from clean_barrel_index.leach_abort_revoker.contracts import LeachExceedanceAlert
from clean_barrel_index.leach_abort_revoker.service import (
    LeachAbortRevokerService,
    half_open_windows_overlap,
)
from clean_barrel_index.tanker_delta_intake.service import parse_utc_timestamp


class TestLeachAbortRevoker(unittest.TestCase):
    def test_half_open_adjacent_windows_not_revoked(self) -> None:
        t06 = parse_utc_timestamp("2026-12-06T06:00:00Z")
        t08 = parse_utc_timestamp("2026-12-06T08:00:00Z")
        t10 = parse_utc_timestamp("2026-12-06T10:00:00Z")
        t12 = parse_utc_timestamp("2026-12-06T12:00:00Z")

        self.assertFalse(half_open_windows_overlap(t06, t08, t08, t10))
        self.assertFalse(half_open_windows_overlap(t10, t12, t08, t10))
        self.assertTrue(half_open_windows_overlap(t08, t10, t08, t10))

        revoker = LeachAbortRevokerService(initial_epoch="ep-1")
        stone = revoker.evaluate_alert(
            LeachExceedanceAlert(
                alert_id="ALR-ADJ",
                tanker_id="PFA-ISO-901",
                purity_tier="SEMI_G5_10PPT",
                start_ts=t08,
                end_ts=t10,
                ion_readings_ppt={"Na": 15.2, "Fe": 4.0},
            )
        )
        self.assertIsNotNone(stone)
        self.assertFalse(revoker.check_window("PFA-ISO-901", t06, t08).revoked)
        self.assertTrue(revoker.check_window("PFA-ISO-901", t08, t10).revoked)
        self.assertFalse(revoker.check_window("PFA-ISO-901", t10, t12).revoked)

    def test_total_ion_exceedance_triggers_tombstone_even_if_single_below_limit(self) -> None:
        t08 = parse_utc_timestamp("2026-12-06T08:00:00Z")
        t10 = parse_utc_timestamp("2026-12-06T10:00:00Z")
        revoker = LeachAbortRevokerService()
        # G5 single limit is 10 ppt, total limit is 35 ppt; 4 ions * 9.5 = 38.0 ppt
        stone = revoker.evaluate_alert(
            LeachExceedanceAlert(
                alert_id="ALR-SUM",
                tanker_id="PFA-DRM-301",
                purity_tier="SEMI_G5_10PPT",
                start_ts=t08,
                end_ts=t10,
                ion_readings_ppt={"Na": 9.5, "K": 9.5, "Fe": 9.5, "Cu": 9.5},
            )
        )
        self.assertIsNotNone(stone)
        assert stone is not None
        self.assertAlmostEqual(stone.total_ions_ppt, 38.0)

    def test_particle_excursion_reason_code(self) -> None:
        t08 = parse_utc_timestamp("2026-12-06T08:00:00Z")
        t10 = parse_utc_timestamp("2026-12-06T10:00:00Z")
        revoker = LeachAbortRevokerService()
        stone = revoker.evaluate_alert(
            LeachExceedanceAlert(
                alert_id="ALR-PART",
                tanker_id="PFA-DRM-302",
                purity_tier="SEMI_G5_10PPT",
                start_ts=t08,
                end_ts=t10,
                ion_readings_ppt={"Na": 2.0},
                particle_005um=40,
            )
        )
        self.assertIsNotNone(stone)
        assert stone is not None
        self.assertEqual(stone.reason_code, "PARTICLE_EXCURSION")

    def test_routine_compliant_alert_not_revoked(self) -> None:
        revoker = LeachAbortRevokerService()
        stone = revoker.evaluate_raw_alert(
            {
                "alert_id": "ALR-OK",
                "tanker_id": "PFA-ISO-101",
                "window_start": "2026-12-06T08:00:00Z",
                "window_end": "2026-12-06T10:00:00Z",
                "ion_readings_ppt": {"Na": 3.0, "Fe": 2.1},
                "particle_005um": 4,
            },
            canonical_tier="SEMI_G5_10PPT",
        )
        self.assertIsNone(stone)

    def test_snapshot_capture_and_rollback_restore(self) -> None:
        t08 = parse_utc_timestamp("2026-12-06T08:00:00Z")
        t10 = parse_utc_timestamp("2026-12-06T10:00:00Z")
        revoker = LeachAbortRevokerService(initial_epoch="ep-clean")
        revoker.capture_snapshot("ep-clean")

        revoker.evaluate_alert(
            LeachExceedanceAlert(
                alert_id="ALR-RB",
                tanker_id="PFA-ISO-901",
                purity_tier="SEMI_G5_10PPT",
                start_ts=t08,
                end_ts=t10,
                ion_readings_ppt={"Fe": 25.0},
            ),
            epoch_id="ep-revoked",
        )
        self.assertTrue(revoker.check_window("PFA-ISO-901", t08, t10).revoked)

        restored = revoker.restore_snapshot("ep-clean")
        self.assertEqual(restored.total_count, 0)
        self.assertFalse(revoker.check_window("PFA-ISO-901", t08, t10).revoked)

    def test_invalid_window_raises_value_error(self) -> None:
        revoker = LeachAbortRevokerService()
        with self.assertRaises(ValueError):
            revoker.check_window("PFA-ISO-1", 200, 100)


if __name__ == "__main__":
    unittest.main()
