from __future__ import annotations

import random
import unittest

from clean_barrel_index.tanker_delta_intake.contracts import SlotDeltaRecord
from clean_barrel_index.tanker_delta_intake.service import (
    DisjointAliasFolder,
    TankerDeltaIntakeService,
    parse_utc_timestamp,
)


def _sample_record(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "slot_id": "SLT-T1",
        "tanker_id": "PFA-ISO-101",
        "container_type": "ISO_TANK_20KL",
        "chemical_service": "EL_HF",
        "purity_grade": "G5",
        "diss_valve": "DISS_632",
        "berth_hub": "FAB12-BAY-A1",
        "window_start": "2026-12-06T08:00:00Z",
        "window_end": "2026-12-06T12:00:00Z",
        "ion_value": "4.5",
        "ion_unit": "ppt",
        "total_ions_value": "16.0",
        "total_ions_unit": "ppt",
        "n2_blanket_kpa": 40.0,
        "dew_point_c": -70.0,
        "particle_005um": 5,
        "capacity_liters": 20000,
        "cycle_count": 8,
        "telemetry_tags": ["n2_blanket_ok", "iso_frame"],
        "delta_seq": 1,
    }
    base.update(overrides)
    return base


class TestTankerDeltaIntake(unittest.TestCase):
    def test_alias_folding_order_invariant(self) -> None:
        pairs = [
            ("SEMI_G5_10PPT", "G5"),
            ("G5", "SEMI-G5"),
            ("SEMI-G5", "10PPT-GRADE5"),
            ("10PPT-GRADE5", "5N_ULTRAPURE"),
            ("SEMI_G4_100PPT", "G4"),
            ("G4", "SEMI-G4"),
        ]
        svc_forward = TankerDeltaIntakeService(grade_alias_pairs=pairs)
        rng = random.Random(7508)
        shuffled = [(b, a) if idx % 2 else (a, b) for idx, (a, b) in enumerate(pairs)]
        rng.shuffle(shuffled)
        svc_shuffled = TankerDeltaIntakeService(grade_alias_pairs=shuffled)

        for alias in ("g5", "SEMI-G5", "10ppt-grade5", "5N_ULTRAPURE", "SEMI_G5_10PPT"):
            self.assertEqual(svc_forward.canonicalize_grade(alias), "SEMI_G5_10PPT")
            self.assertEqual(svc_shuffled.canonicalize_grade(alias), "SEMI_G5_10PPT")

        records = [
            _sample_record(slot_id="S-A", purity_grade="5N_ULTRAPURE", delta_seq=1),
            _sample_record(slot_id="S-B", purity_grade="10PPT-GRADE5", delta_seq=2),
            _sample_record(slot_id="S-C", purity_grade="G5", delta_seq=3),
        ]
        out_fwd = svc_forward.ingest_batch(records)
        out_rev = svc_shuffled.ingest_batch(list(reversed(records)))
        self.assertEqual(
            {s.slot_id: s.purity_tier for s in out_fwd.accepted},
            {s.slot_id: s.purity_tier for s in out_rev.accepted},
        )

    def test_ppb_ppm_to_ppt_precision_conversion(self) -> None:
        svc = TankerDeltaIntakeService(
            grade_alias_pairs=[("SEMI_G5_10PPT", "G5")],
            chemical_alias_pairs=[("EL_HF", "HF-49-EL")],
        )
        out = svc.ingest_batch(
            [
                _sample_record(
                    slot_id="S-PPB",
                    chemical_service="HF-49-EL",
                    ion_value="0.0075",
                    ion_unit="ppb",
                    total_ions_value="0.024",
                    total_ions_unit="ppb",
                )
            ]
        )
        self.assertEqual(len(out.accepted), 1)
        self.assertAlmostEqual(out.accepted[0].single_ion_ppt, 7.5, places=9)
        self.assertAlmostEqual(out.accepted[0].total_ions_ppt, 24.0, places=9)
        self.assertEqual(out.accepted[0].chemical_service, "EL_HF")

    def test_malformed_and_negative_ppt_rejected(self) -> None:
        svc = TankerDeltaIntakeService(grade_alias_pairs=[("SEMI_G5_10PPT", "G5")])
        dirty = [
            _sample_record(slot_id="BAD-TXT", ion_value="NaN_trace"),
            _sample_record(slot_id="BAD-NEG", ion_value="-1.25", ion_unit="ppb"),
            _sample_record(slot_id="BAD-UNIT", ion_unit="ug_per_l"),
            _sample_record(slot_id="BAD-INF", ion_value=float("inf")),
        ]
        out = svc.ingest_batch(dirty)
        self.assertEqual(len(out.accepted), 0)
        self.assertEqual(len(out.rejected), 4)
        codes = {r.slot_id: r.reason_code for r in out.rejected}
        self.assertEqual(codes["BAD-TXT"], "MALFORMED_PPT_VALUE")
        self.assertEqual(codes["BAD-NEG"], "NEGATIVE_ION_CONCENTRATION")
        self.assertEqual(codes["BAD-UNIT"], "UNKNOWN_PURITY_UNIT")
        self.assertEqual(codes["BAD-INF"], "MALFORMED_PPT_VALUE")

    def test_utc_timezone_normalization_and_window_order_validation(self) -> None:
        self.assertEqual(
            parse_utc_timestamp("2026-12-06T08:00:00Z"),
            parse_utc_timestamp("2026-12-06T16:00:00+08:00"),
        )
        svc = TankerDeltaIntakeService(grade_alias_pairs=[("SEMI_G5_10PPT", "G5")])
        out = svc.ingest_batch(
            [
                _sample_record(
                    slot_id="BAD-WIN",
                    window_start="2026-12-06T12:00:00Z",
                    window_end="2026-12-06T12:00:00Z",
                )
            ]
        )
        self.assertEqual(len(out.rejected), 1)
        self.assertEqual(out.rejected[0].reason_code, "INVALID_UTC_WINDOW")

    def test_sequence_watermark_idempotent_deduplication(self) -> None:
        svc = TankerDeltaIntakeService(grade_alias_pairs=[("SEMI_G5_10PPT", "G5")])
        first = svc.ingest_batch(
            [
                _sample_record(slot_id="S-DUP", delta_seq=5, ion_value="8.0"),
                _sample_record(slot_id="S-DUP", delta_seq=3, ion_value="9.0"),
            ]
        )
        self.assertEqual(len(first.accepted), 1)
        self.assertEqual(first.accepted[0].delta_seq, 5)
        self.assertEqual(len(first.dedup_skipped), 1)

        second = svc.ingest_batch([_sample_record(slot_id="S-DUP", delta_seq=5)])
        self.assertEqual(len(second.accepted), 0)
        self.assertEqual(len(second.dedup_skipped), 1)

    def test_disjoint_alias_folder_and_invalid_diss_valve(self) -> None:
        folder = DisjointAliasFolder(["SEMI_G5_10PPT", "SEMI_G4_100PPT"])
        folder.union("G5-ALIAS", "SEMI_G5_10PPT")
        self.assertEqual(folder.resolve("g5-alias"), "SEMI_G5_10PPT")

        svc = TankerDeltaIntakeService(grade_alias_pairs=[("SEMI_G5_10PPT", "G5")])
        rec = SlotDeltaRecord.from_mapping(_sample_record(slot_id="BAD-DISS", diss_valve="DISS_999"))
        norm, err = svc.validate_and_normalize(rec)
        self.assertIsNone(norm)
        assert err is not None
        self.assertEqual(err.reason_code, "INVALID_DISS_VALVE")


if __name__ == "__main__":
    unittest.main()
