from __future__ import annotations

import json
import threading
import tempfile
import unittest
import urllib.request
from pathlib import Path

from clean_barrel_index.pipeline import CleanBarrelPipeline
from clean_barrel_index.server import create_server
from clean_barrel_index.tanker_epoch_vault.contracts import (
    EpochRollbackRequest,
    EpochSwitchRequest,
)
from clean_barrel_index.tanker_slot_receipt.contracts import (
    REPORT_PARTIAL_RECHECK,
)
from clean_barrel_index.tanker_slot_receipt.service import (
    STATUS_APPLIED,
    STATUS_IDEMPOTENT_REPLAY,
    STATUS_STALE_LATE,
)
from clean_barrel_index.tanker_slot_receipt.grading import CleanlinessGradingEngine
from decimal import Decimal


SLOT_ID = "SLT-RCP-001"


def full_original(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "slot_id": SLOT_ID,
        "tanker_id": "PFA-ISO-777",
        "container_type": "ISO_TANK_20KL",
        "chemical_service": "EL_HF",
        "purity_grade": "G5",
        "diss_valve": "DISS_632",
        "berth_hub": "FAB12-BAY-A1",
        "window_start": "2026-12-07T08:00:00Z",
        "window_end": "2026-12-07T12:00:00Z",
        "ion_value": "9.6",
        "ion_unit": "ppt",
        "total_ions_value": "34.2",
        "total_ions_unit": "ppt",
        "n2_blanket_kpa": 42.0,
        "dew_point_c": -70.0,
        "particle_005um": 14,
        "capacity_liters": 20000,
        "cycle_count": 3,
        "telemetry_tags": ["n2_blanket_ok", "inline_icp_ms"],
        "delta_seq": 1,
        "report_kind": "FULL",
    }
    record.update(overrides)
    return record


def sparse_recheck(
    *,
    slot_id: str = SLOT_ID,
    seq: int = 2,
    ion_value: str = "10.0000000000000005",
    ion_unit: str = "ppt",
) -> dict[str, object]:
    """A partial re-inspection correcting exactly the single-ion criterion."""
    return {
        "slot_id": slot_id,
        "tanker_id": "PFA-ISO-777",
        "delta_seq": seq,
        "report_kind": REPORT_PARTIAL_RECHECK,
        "ion_value": ion_value,
        "ion_unit": ion_unit,
    }


class TestExactDecimalGrading(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = CleanlinessGradingEngine()
        self.policy = json.loads(
            Path(__file__).resolve().parents[1]
            .joinpath("configs", "tanker_policy.json")
            .read_text(encoding="utf-8")
        )
        self.limits = self.engine.effective_limits(self.policy)

    def test_just_over_limit_does_not_round_to_compliant_ppt(self) -> None:
        # The float rounding trap: Decimal is strictly over 10 ppt while
        # float() collapses it onto exactly the limit.
        trap = "10.0000000000000005"
        self.assertTrue(Decimal(trap) > Decimal("10"))
        self.assertEqual(float(Decimal(trap)), 10.0)  # naive float path would pass

        assessment = self.engine.assess(
            single_ion_ppt=trap,
            total_ions_ppt="34.2",
            particle_005um=14,
            limits=self.limits,
            declared_tier="SEMI_G5_10PPT",
        )
        self.assertEqual(assessment.assessed_tier, "SEMI_G4_100PPT")
        self.assertEqual(assessment.grade_decision, "DOWNGRADED")
        self.assertTrue(assessment.released)
        self.assertEqual(assessment.release_tier, "SEMI_G4_100PPT")
        self.assertEqual(assessment.blocking_tier, "SEMI_G5_10PPT")
        self.assertEqual(assessment.blocking_criterion, "single_ion")
        self.assertEqual(assessment.blocking_actual_text, trap)
        self.assertIn("DECIMAL_EXACT", assessment.comparison_mode)
        g5 = next(t for t in assessment.tier_evaluation if t.tier == "SEMI_G5_10PPT")
        self.assertFalse(g5.passed)
        self.assertIn("single_ion", g5.failed_criteria)
        g4 = next(t for t in assessment.tier_evaluation if t.tier == "SEMI_G4_100PPT")
        self.assertTrue(g4.passed)

    def test_ppb_conversion_boundary_keeps_exact_ordering(self) -> None:
        # 0.0100000000000000005 ppb * 1000 = 10.0000000000000005 ppt.
        from clean_barrel_index.tanker_delta_intake.service import TankerDeltaIntakeService

        dec, code, _ = TankerDeltaIntakeService.parse_concentration_decimal(
            "0.0100000000000000005", "ppb"
        )
        self.assertIsNone(code)
        assert dec is not None
        self.assertTrue(dec > Decimal("10.0"))
        assessment = self.engine.assess(
            single_ion_ppt=dec,
            total_ions_ppt=Decimal("180"),
            particle_005um=18,
            limits=self.limits,
            declared_tier="SEMI_G5_10PPT",
        )
        self.assertEqual(assessment.assessed_tier, "SEMI_G4_100PPT")

    def test_exact_limit_equality_is_compliant(self) -> None:
        assessment = self.engine.assess(
            single_ion_ppt="10.0",
            total_ions_ppt="35.0",
            particle_005um=15,
            limits=self.limits,
            declared_tier="SEMI_G5_10PPT",
        )
        self.assertEqual(assessment.assessed_tier, "SEMI_G5_10PPT")
        self.assertEqual(assessment.grade_decision, "CONFIRMED")
        self.assertIsNone(assessment.blocking_tier)
        for check in assessment.checks:
            self.assertTrue(check.passed)

    def test_readings_below_loosest_tier_are_withheld(self) -> None:
        assessment = self.engine.assess(
            single_ion_ppt="999999",
            total_ions_ppt="9999999",
            particle_005um=99999,
            limits=self.limits,
            declared_tier="SEMI_G5_10PPT",
        )
        self.assertIsNone(assessment.assessed_tier)
        self.assertEqual(assessment.grade_decision, "BELOW_MIN_GRADE")
        self.assertFalse(assessment.released)
        self.assertEqual(assessment.release_status, "WITHHELD_BELOW_MIN_GRADE")

    def test_custom_limits_drive_regrading(self) -> None:
        custom = {tier: dict(limits) for tier, limits in self.limits.items()}
        custom["SEMI_G5_10PPT"]["max_single_ion_ppt"] = Decimal("9.0")
        assessment = self.engine.assess(
            single_ion_ppt="9.5",
            total_ions_ppt="20",
            particle_005um=5,
            limits=custom,
            declared_tier="SEMI_G5_10PPT",
        )
        self.assertEqual(assessment.assessed_tier, "SEMI_G4_100PPT")


class TestReceiptScenario(unittest.TestCase):
    def _pipeline(self, tmp: Path, *, bootstrap: bool = False) -> CleanBarrelPipeline:
        return CleanBarrelPipeline(
            db_path=tmp / "receipt.sqlite",
            export_dir=tmp / "exports",
            bootstrap_seed=bootstrap,
        )

    def test_original_receipt_carries_grading_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            pipe = self._pipeline(Path(tmp_dir))
            try:
                res = pipe.ingest_deltas([full_original()])
                self.assertEqual(res["receipt_count"], 1)
                receipt = res["receipts"][0]
                self.assertEqual(receipt["status_code"], STATUS_APPLIED)
                self.assertEqual(receipt["declared_tier"], "SEMI_G5_10PPT")
                self.assertEqual(receipt["assessed_tier"], "SEMI_G5_10PPT")
                self.assertEqual(receipt["grade_decision"], "CONFIRMED")
                self.assertTrue(receipt["released"])
                self.assertIn("assessment", receipt)
                view = pipe.query_slot_receipt(SLOT_ID)
                assert view is not None
                self.assertEqual(view["grading"]["assessed_tier"], "SEMI_G5_10PPT")
                self.assertEqual(view["latest_receipt"]["receipt_id"], receipt["receipt_id"])
            finally:
                pipe.close()

    def test_declared_too_high_truck_fills_lower_grade_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            pipe = self._pipeline(Path(tmp_dir))
            try:
                # Declared G5, but the single ion is 12 ppt: fails G5 (<=10),
                # passes G4 (<=100) together with the other criteria.
                res = pipe.ingest_deltas(
                    [full_original(ion_value="12.0", total_ions_value="28.0", particle_005um=9)]
                )
                receipt = res["receipts"][0]
                self.assertEqual(receipt["grade_decision"], "DOWNGRADED")
                self.assertEqual(receipt["assessed_tier"], "SEMI_G4_100PPT")
                self.assertEqual(receipt["release_tier"], "SEMI_G4_100PPT")

                g4 = pipe.search_and_score(
                    grade="G4", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1",
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                ids = {c["slot_id"]: c for c in g4["candidates"]}
                self.assertIn(SLOT_ID, ids)
                self.assertEqual(ids[SLOT_ID]["purity_tier"], "SEMI_G4_100PPT")
                self.assertEqual(ids[SLOT_ID]["declared_tier"], "SEMI_G5_10PPT")
                self.assertEqual(ids[SLOT_ID]["grade_decision"], "DOWNGRADED")

                strict_g5 = pipe.search_and_score(
                    grade="G5", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1", strict_tier=True,
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertNotIn(SLOT_ID, [c["slot_id"] for c in strict_g5["candidates"]])

                g3 = pipe.search_and_score(
                    grade="G3", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1",
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertIn(SLOT_ID, [c["slot_id"] for c in g3["candidates"]])
            finally:
                pipe.close()

    def test_original_and_sparse_partial_recheck_receipts_make_release_basis_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            pipe = self._pipeline(Path(tmp_dir))
            try:
                r1 = pipe.ingest_deltas([full_original()], publish_epoch_id="ep-original")
                self.assertEqual(r1["receipts"][0]["assessed_tier"], "SEMI_G5_10PPT")

                # Partial recheck corrects ONLY the single-ion item, arriving as
                # ppb whose exact conversion sits just over the G5 10 ppt line.
                r2 = pipe.ingest_deltas(
                    [sparse_recheck(ion_value="0.0100000000000000005", ion_unit="ppb")],
                    publish_epoch_id="ep-recheck",
                )
                gate = r2["receipt_gate"]
                self.assertEqual(gate.get(STATUS_APPLIED), 1)
                recheck = r2["receipts"][0]
                self.assertTrue(recheck["merged_from_prior_report"])
                self.assertEqual(recheck["report_kind"], REPORT_PARTIAL_RECHECK)
                self.assertEqual(recheck["assessed_tier"], "SEMI_G4_100PPT")
                self.assertEqual(recheck["grade_decision"], "DOWNGRADED")
                basis = " | ".join(recheck["assessment"]["basis"])
                self.assertIn("STRICTER_TIER_BLOCKED:SEMI_G5_10PPT:single_ion", basis)
                self.assertIn("10.0000000000000005", basis)
                self.assertIn("EVIDENCE_SOURCE:single_ion:rev2:PARTIAL_RECHECK", basis)
                # The two carried criteria keep their original-report provenance.
                provenance = recheck["criteria_provenance"]
                self.assertEqual(provenance["single_ion"]["revision"], 2)
                self.assertEqual(provenance["single_ion"]["report_kind"], REPORT_PARTIAL_RECHECK)
                self.assertEqual(provenance["total_ions"]["revision"], 1)
                self.assertEqual(provenance["total_ions"]["report_kind"], "FULL")
                self.assertEqual(provenance["particle"]["revision"], 1)
                self.assertEqual(provenance["particle"]["report_kind"], "FULL")

                view = pipe.query_slot_receipt(SLOT_ID)
                assert view is not None
                self.assertEqual(len(view["receipts"]), 2)
                self.assertEqual([e["revision"] for e in view["receipts"]], [1, 2])
                self.assertEqual(view["assessed_tier"], "SEMI_G4_100PPT")

                g4 = pipe.search_and_score(
                    grade="G4", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1",
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertIn(SLOT_ID, [c["slot_id"] for c in g4["candidates"]])
                strict_g5 = pipe.search_and_score(
                    grade="G5", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1", strict_tier=True,
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertNotIn(SLOT_ID, [c["slot_id"] for c in strict_g5["candidates"]])
            finally:
                pipe.close()

    def test_partial_recheck_alternative_markers_and_list_corrections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            pipe = self._pipeline(Path(tmp_dir))
            try:
                pipe.ingest_deltas([full_original()])
                # Marker carried only by op_kind, corrections as a list.
                alt_recheck = {
                    "slot_id": SLOT_ID,
                    "tanker_id": "PFA-ISO-777",
                    "delta_seq": 2,
                    "op_kind": "RECHECK",
                    "corrections": [
                        {"criterion": "single_ion", "value": "0.0100000000000000005", "unit": "ppb"}
                    ],
                }
                res = pipe.ingest_deltas([alt_recheck])
                self.assertEqual(res["intake"]["rejected_count"], 0, res["intake"])
                receipt = res["receipts"][0]
                self.assertEqual(receipt["report_kind"], REPORT_PARTIAL_RECHECK)
                self.assertEqual(receipt["assessed_tier"], "SEMI_G4_100PPT")
                view = pipe.query_slot_receipt(SLOT_ID)
                assert view is not None
                self.assertEqual(len(view["receipts"]), 2)
            finally:
                pipe.close()

    def test_partial_recheck_without_baseline_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            pipe = self._pipeline(Path(tmp_dir))
            try:
                res = pipe.ingest_deltas([sparse_recheck(slot_id="SLT-NO-BASE")])
                self.assertEqual(res["intake"]["accepted_count"], 0)
                self.assertEqual(res["intake"]["rejected_count"], 1)
                self.assertEqual(
                    res["intake"]["rejected"][0]["reason_code"],
                    "PARTIAL_RECHECK_WITHOUT_BASELINE",
                )
                self.assertIsNone(pipe.query_slot_receipt("SLT-NO-BASE"))
            finally:
                pipe.close()

    def test_restart_late_original_and_retry_cannot_revert_recheck_grade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "restart.sqlite"
            export_dir = Path(tmp_dir) / "exports"
            pipe1 = CleanBarrelPipeline(
                db_path=db_path, export_dir=export_dir, bootstrap_seed=False
            )
            try:
                pipe1.ingest_deltas([full_original()])
                pipe1.ingest_deltas([sparse_recheck()])
                view = pipe1.query_slot_receipt(SLOT_ID)
                assert view is not None
                self.assertEqual(view["assessed_tier"], "SEMI_G4_100PPT")
            finally:
                pipe1.close()

            # Restart the service against the same SQLite file.
            pipe2 = CleanBarrelPipeline(
                db_path=db_path, export_dir=export_dir, bootstrap_seed=False
            )
            try:
                # Search works immediately after restart from persisted receipts.
                g4 = pipe2.search_and_score(
                    grade="G4", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1",
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertIn(SLOT_ID, [c["slot_id"] for c in g4["candidates"]])
                view = pipe2.query_slot_receipt(SLOT_ID)
                assert view is not None
                self.assertEqual(view["latest_revision"], 2)
                self.assertEqual(view["assessed_tier"], "SEMI_G4_100PPT")

                # Late-arriving original record (older revision).
                late = pipe2.ingest_deltas([full_original()])
                self.assertEqual(late["receipt_gate"].get(STATUS_STALE_LATE), 1)
                self.assertEqual(late["receipts"][0]["status_code"], STATUS_STALE_LATE)

                # Retry of the applied partial recheck (same revision + payload).
                retry = pipe2.ingest_deltas([sparse_recheck()])
                self.assertEqual(retry["receipt_gate"].get(STATUS_IDEMPOTENT_REPLAY), 1)
                self.assertEqual(retry["receipts"][0]["status_code"], STATUS_APPLIED)

                view_after = pipe2.query_slot_receipt(SLOT_ID)
                assert view_after is not None
                self.assertEqual(view_after["latest_revision"], 2)
                self.assertEqual(view_after["assessed_tier"], "SEMI_G4_100PPT")

                g4_after = pipe2.search_and_score(
                    grade="G4", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1",
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertIn(SLOT_ID, [c["slot_id"] for c in g4_after["candidates"]])
                strict_g5 = pipe2.search_and_score(
                    grade="G5", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1", strict_tier=True,
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertNotIn(SLOT_ID, [c["slot_id"] for c in strict_g5["candidates"]])
            finally:
                pipe2.close()

            # A third restart still sees the recheck-corrected grade.
            pipe3 = CleanBarrelPipeline(
                db_path=db_path, export_dir=export_dir, bootstrap_seed=False
            )
            try:
                view3 = pipe3.query_slot_receipt(SLOT_ID)
                assert view3 is not None
                self.assertEqual(view3["assessed_tier"], "SEMI_G4_100PPT")
                self.assertEqual(view3["latest_revision"], 2)
            finally:
                pipe3.close()

    def test_limit_switch_and_rollback_regrade_existing_receipts_and_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            pipe = self._pipeline(Path(tmp_dir))
            try:
                # 9.5 ppt is G5-compliant under the baseline 10.0 limit.
                pipe.ingest_deltas(
                    [full_original(ion_value="9.5", total_ions_value="20.0", particle_005um=5)],
                    publish_epoch_id="ep-baseline",
                )
                head = pipe.vault.current_epoch()
                self.assertEqual(head.epoch_id, "ep-baseline")

                strict_g5_before = pipe.search_and_score(
                    grade="G5", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1", strict_tier=True,
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertIn(SLOT_ID, [c["slot_id"] for c in strict_g5_before["candidates"]])

                # Tighten only the G5 single-ion limit to 9.0 via deep merge.
                cur = pipe.vault.current_epoch()
                switched = pipe.vault.advance_epoch(
                    EpochSwitchRequest(
                        target_epoch_id="ep-tight-g5",
                        expected_version=cur.epoch_version,
                        actor="policy-admin",
                        reason="LIMIT_TIGHTEN",
                        policy_overrides={
                            "purity_tier_limits_ppt": {
                                "SEMI_G5_10PPT": {"max_single_ion_ppt": 9.0}
                            }
                        },
                    )
                )
                self.assertTrue(switched.accepted, switched.detail)
                self.assertEqual(
                    pipe.revoker.current_tier_limits()["SEMI_G5_10PPT"]["max_single_ion_ppt"],
                    9.0,
                )

                view_tight = pipe.query_slot_receipt(SLOT_ID)
                assert view_tight is not None
                self.assertEqual(view_tight["assessed_tier"], "SEMI_G4_100PPT")
                strict_g5_tight = pipe.search_and_score(
                    grade="G5", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1", strict_tier=True,
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertNotIn(SLOT_ID, [c["slot_id"] for c in strict_g5_tight["candidates"]])
                strict_g4_tight = pipe.search_and_score(
                    grade="G4", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1", strict_tier=True,
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertIn(SLOT_ID, [c["slot_id"] for c in strict_g4_tight["candidates"]])

                # Roll back to the baseline epoch: limits, receipts and search
                # all return to the original G5 grading.
                cur = pipe.vault.current_epoch()
                rolled = pipe.vault.rollback_epoch(
                    EpochRollbackRequest(
                        target_epoch_id="ep-baseline",
                        expected_version=cur.epoch_version,
                        actor="policy-admin",
                        reason="LIMIT_ROLLBACK",
                    )
                )
                self.assertTrue(rolled.accepted, rolled.detail)
                self.assertEqual(
                    pipe.vault.current_policy()["purity_tier_limits_ppt"]["SEMI_G5_10PPT"][
                        "max_single_ion_ppt"
                    ],
                    10.0,
                )
                view_back = pipe.query_slot_receipt(SLOT_ID)
                assert view_back is not None
                self.assertEqual(view_back["assessed_tier"], "SEMI_G5_10PPT")
                strict_g5_back = pipe.search_and_score(
                    grade="G5", chemical="HF-49-EL", diss_valve="DISS_632",
                    berth_hub="FAB12-BAY-A1", strict_tier=True,
                    window_start="2026-12-07T08:00:00Z", window_end="2026-12-07T12:00:00Z",
                )
                self.assertIn(SLOT_ID, [c["slot_id"] for c in strict_g5_back["candidates"]])
            finally:
                pipe.close()


class TestReceiptHttpApi(unittest.TestCase):
    def test_receipt_endpoints_and_recheck_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            pipe = CleanBarrelPipeline(
                db_path=Path(tmp_dir) / "http.sqlite",
                export_dir=Path(tmp_dir) / "exp",
                bootstrap_seed=False,
            )
            httpd, _ = create_server(host="127.0.0.1", port=0, pipeline=pipe)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                def post(path: str, payload: dict) -> dict:
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                def get(path: str) -> dict:
                    with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                first = post("/api/tankers/deltas", {"records": [full_original()]})
                self.assertEqual(first["receipts"][0]["assessed_tier"], "SEMI_G5_10PPT")

                view = get(f"/api/tankers/receipts?slot_id={SLOT_ID}")
                self.assertTrue(view["found"])
                self.assertEqual(view["assessed_tier"], "SEMI_G5_10PPT")

                via_path = get(f"/api/tankers/receipts/{SLOT_ID}")
                self.assertEqual(via_path["slot_id"], SLOT_ID)
                self.assertEqual(len(via_path["receipts"]), 1)

                recheck = post("/api/tankers/rechecks", {"record": sparse_recheck()})
                self.assertEqual(recheck["receipts"][0]["assessed_tier"], "SEMI_G4_100PPT")

                view2 = get(f"/api/tankers/receipts/{SLOT_ID}")
                self.assertEqual(len(view2["receipts"]), 2)
                self.assertEqual(view2["assessed_tier"], "SEMI_G4_100PPT")

                listing = get("/api/tankers/receipts")
                self.assertGreaterEqual(listing["count"], 1)

                batch = post("/api/tankers/receipts/query", {"slot_ids": [SLOT_ID, "MISSING"]})
                self.assertEqual(batch["count"], 1)
                self.assertEqual(batch["receipts"][0]["slot_id"], SLOT_ID)

                routes = get("/routes")
                route_paths = {r["path"] for r in routes["routes"]}
                self.assertIn("/api/tankers/receipts", route_paths)
                self.assertIn("/api/tankers/rechecks", route_paths)
            finally:
                httpd.shutdown()
                httpd.server_close()
                pipe.close()


if __name__ == "__main__":
    unittest.main()
