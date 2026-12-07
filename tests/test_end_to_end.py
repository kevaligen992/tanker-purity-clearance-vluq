from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from clean_barrel_index.cli import dispatch_cli
from clean_barrel_index.pipeline import CleanBarrelPipeline
from clean_barrel_index.server import create_server


class TestEndToEnd(unittest.TestCase):
    def test_cli_demo_and_degraded_with_blocker_file(self) -> None:
        code, demo_out = dispatch_cli(["demo"])
        self.assertEqual(code, 0)
        self.assertEqual(demo_out["status"], "DEMO_OK")
        self.assertGreaterEqual(demo_out["leach_revocation"]["revoked_count"], 1)
        self.assertTrue(demo_out["rollback"]["accepted"])
        self.assertTrue(demo_out["ledger_summary"]["chain_valid"])

        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            code_deg, deg_out = dispatch_cli(["degraded", "--blocker-path", str(blocker)])
            self.assertEqual(code_deg, 0)
            self.assertEqual(deg_out["status"], "DEGRADED_VERIFIED")
            self.assertTrue(deg_out["wal_degraded_mode"])
            self.assertTrue(deg_out["export_degraded"])
            self.assertTrue(deg_out["stale_version_rejected"])
            self.assertTrue(deg_out["zero_variance_scoring_finite"])

    def test_cli_search_epoch_and_eval_subcommands(self) -> None:
        c1, s_out = dispatch_cli(["search", "--grade", "G5", "--chemical", "HF-49-EL", "--diss", "DISS_632"])
        self.assertEqual(c1, 0)
        self.assertGreaterEqual(len(s_out["candidates"]), 1)

        c2, ep_out = dispatch_cli(["epoch", "--action", "status"])
        self.assertEqual(c2, 0)
        self.assertEqual(ep_out["status"], "OK")

        c3, ev_out = dispatch_cli(["eval", "--k", "5"])
        self.assertEqual(c3, 0)
        self.assertEqual(ev_out["status"], "EVAL_OK")
        self.assertEqual(ev_out["summary"]["total_queries"], 4)

    def test_http_server_health_routes_and_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = CleanBarrelPipeline(db_path=Path(tmp) / "srv.sqlite", export_dir=Path(tmp) / "exp")
            httpd, _ = create_server(host="127.0.0.1", port=0, pipeline=pipe)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                    routes = json.loads(resp.read().decode("utf-8"))
                    self.assertGreaterEqual(len(routes["routes"]), 10)

                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/berths/search",
                    data=json.dumps({"grade": "G5", "chemical": "HF-49-EL", "diss_valve": "DISS_632"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    search_res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(search_res["canonical_grade"], "SEMI_G5_10PPT")
                    self.assertGreaterEqual(len(search_res["candidates"]), 1)
            finally:
                httpd.shutdown()
                httpd.server_close()
                pipe.close()

    def test_http_server_400_on_invalid_input_and_409_on_stale_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = CleanBarrelPipeline(db_path=Path(tmp) / "srv2.sqlite", export_dir=Path(tmp) / "exp2")
            httpd, _ = create_server(host="127.0.0.1", port=0, pipeline=pipe)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/berths/search",
                    data=b"{not-json",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx_bad.exception.code, 400)

                stale_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/epoch/advance",
                    data=json.dumps({"target_epoch_id": "ep-stale", "expected_version": 0}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_stale:
                    urllib.request.urlopen(stale_req, timeout=3)
                self.assertEqual(ctx_stale.exception.code, 409)
            finally:
                httpd.shutdown()
                httpd.server_close()
                pipe.close()

    def test_pipeline_revoke_and_rollback_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = CleanBarrelPipeline(db_path=Path(tmp) / "e2e.sqlite", export_dir=Path(tmp) / "exp")
            try:
                res = pipe.run_demo()
                before_ids = [c["slot_id"] for c in res["search_before_revoke"]["candidates"]]
                after_ids = [c["slot_id"] for c in res["search_after_revoke"]["candidates"]]
                self.assertIn("SLT-HF-006", before_ids)
                self.assertNotIn("SLT-HF-006", after_ids)
                self.assertTrue(res["rollback"]["accepted"])
                self.assertTrue(Path(res["ledger_export"]["target_path"]).is_file())
            finally:
                pipe.close()

    def test_http_server_purity_score_and_eval_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = CleanBarrelPipeline(db_path=Path(tmp) / "srv3.sqlite", export_dir=Path(tmp) / "exp3")
            httpd, _ = create_server(host="127.0.0.1", port=0, pipeline=pipe)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                score_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/purity/score",
                    data=json.dumps(
                        {
                            "requests": [
                                [
                                    {
                                        "slot_id": "S1",
                                        "single_ion_ppt": 100000.1,
                                        "total_ions_ppt": 200000.2,
                                        "n2_blanket_kpa": 40.0,
                                        "particle_005um": 5.0,
                                        "rrf_prior": 0.03,
                                    },
                                    {"is_pad": True},
                                ]
                            ]
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(score_req, timeout=3) as resp:
                    scored = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(scored["results"][0]["valid_count"], 1)
                    self.assertEqual(scored["results"][0]["padded_count"], 1)

                eval_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/eval/run",
                    data=json.dumps(
                        {
                            "k": 5,
                            "queries": [
                                {"query_id": "Q1", "predicted_slot_ids": ["S1"], "relevant_slot_ids": ["S1"]},
                                {"query_id": "Q2", "predicted_slot_ids": [], "relevant_slot_ids": ["S1"]},
                            ],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(eval_req, timeout=3) as resp:
                    ev = json.loads(resp.read().decode("utf-8"))
                    self.assertAlmostEqual(ev["mean_mrr"], 0.5, places=6)
            finally:
                httpd.shutdown()
                httpd.server_close()
                pipe.close()


if __name__ == "__main__":
    unittest.main()
