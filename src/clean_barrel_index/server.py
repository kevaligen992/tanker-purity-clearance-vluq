from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
import sys
from typing import Any
import urllib.parse

from clean_barrel_index.drum_purity_scorer.contracts import TankerFeatureRow
from clean_barrel_index.pipeline import CleanBarrelPipeline
from clean_barrel_index.tanker_epoch_vault.contracts import (
    EpochRollbackRequest,
    EpochSwitchRequest,
)

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "description": "Service health and active epoch status"},
    {"method": "GET", "path": "/routes", "description": "List all available HTTP JSON routes"},
    {"method": "GET", "path": "/api/segments/status", "description": "Inverted segment index and cache stats"},
    {"method": "GET", "path": "/api/epoch/current", "description": "Active epoch generation and config_hash"},
    {"method": "GET", "path": "/api/ledger/entries", "description": "SHA-256 hash-chained ledger entries"},
    {"method": "POST", "path": "/api/tankers/deltas", "description": "Ingest incremental tanker slot deltas with cleanliness grading receipts"},
    {"method": "GET", "path": "/api/tankers/receipts", "description": "Query inbound cleanliness grading receipts (optional slot_id/tanker_id)"},
    {"method": "GET", "path": "/api/tankers/receipts/<slot_id>", "description": "Fetch original and partial-recheck receipts for one slot"},
    {"method": "POST", "path": "/api/tankers/receipts/query", "description": "Batch query current cleanliness grading for slot ids"},
    {"method": "POST", "path": "/api/tankers/rechecks", "description": "Ingest an original or partial re-inspection report and return its receipt"},
    {"method": "POST", "path": "/api/leach/revoke", "description": "Evaluate ICP-MS alerts and issue tombstones"},
    {"method": "POST", "path": "/api/leach/restore", "description": "Restore tombstone snapshot by epoch_id"},
    {"method": "POST", "path": "/api/berths/search", "description": "Multi-signal RRF fill berth retrieval"},
    {"method": "POST", "path": "/api/purity/score", "description": "Batch-invariant Welford purity scoring"},
    {"method": "POST", "path": "/api/epoch/advance", "description": "Optimistic-locked atomic epoch switch"},
    {"method": "POST", "path": "/api/epoch/rollback", "description": "Optimistic-locked atomic epoch rollback"},
    {"method": "POST", "path": "/api/ledger/export", "description": "Atomic temp-file fsync JSON ledger export"},
    {"method": "POST", "path": "/api/eval/run", "description": "Offline MRR/NDCG/Recall quality evaluation"},
)


class CleanBarrelRequestHandler(BaseHTTPRequestHandler):
    pipeline: CleanBarrelPipeline

    def log_message(self, format: str, *args: object) -> None:
        return

    def _write_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length_raw = self.headers.get("Content-Length", "0")
        try:
            length = int(length_raw)
        except ValueError as exc:
            raise ValueError("invalid Content-Length header") from exc
        if length <= 0:
            raise ValueError("request body must be non-empty JSON object")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"malformed JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query = urllib.parse.parse_qs(parsed_url.query)
        if path == "/healthz":
            epoch = self.pipeline.vault.current_epoch()
            self._write_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "clean_barrel_index",
                    "epoch_id": epoch.epoch_id,
                    "epoch_version": epoch.epoch_version,
                    "config_hash": epoch.config_hash,
                    "degraded_mode": epoch.degraded_mode,
                },
            )
            return

        if path == "/routes":
            self._write_json(HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)})
            return

        if path == "/api/segments/status":
            self._write_json(
                HTTPStatus.OK,
                {
                    "segments": self.pipeline.index.status_summary(),
                    "search_cache": self.pipeline.search_svc.cache_stats(),
                },
            )
            return

        if path == "/api/epoch/current":
            self._write_json(HTTPStatus.OK, {"epoch": self.pipeline.vault.current_epoch().to_dict()})
            return

        if path == "/api/ledger/entries":
            verify = self.pipeline.ledger.verify_chain()
            self._write_json(
                HTTPStatus.OK,
                {
                    "verification": verify.to_dict(),
                    "summary": self.pipeline.ledger.summarize(),
                    "entries": [e.to_dict() for e in self.pipeline.ledger.entries()],
                },
            )
            return

        if path == "/api/tankers/receipts":
            slot_id = (query.get("slot_id") or [None])[0]
            tanker_id = (query.get("tanker_id") or [None])[0]
            if slot_id:
                view = self.pipeline.query_slot_receipt(str(slot_id).strip())
                if view is None:
                    self._write_json(
                        HTTPStatus.OK,
                        {"found": False, "slot_id": slot_id, "receipts": []},
                    )
                else:
                    self._write_json(HTTPStatus.OK, view)
                return
            listing = self.pipeline.list_slot_receipts(tanker_id=tanker_id)
            self._write_json(HTTPStatus.OK, listing)
            return

        if path.startswith("/api/tankers/receipts/"):
            slot_id = urllib.parse.unquote(path[len("/api/tankers/receipts/") :]).strip("/")
            if slot_id and slot_id != "query":
                view = self.pipeline.query_slot_receipt(slot_id)
                if view is None:
                    self._write_json(
                        HTTPStatus.OK,
                        {"found": False, "slot_id": slot_id, "receipts": []},
                    )
                else:
                    self._write_json(HTTPStatus.OK, view)
                return

        self._write_json(HTTPStatus.NOT_FOUND, {"error": "ROUTE_NOT_FOUND", "path": path})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_REQUEST", "detail": str(exc)})
            return

        try:
            if path == "/api/tankers/deltas":
                records = body.get("records")
                if not isinstance(records, list) or not records:
                    raise ValueError("'records' must be a non-empty list")
                pub_epoch = body.get("publish_epoch_id")
                res = self.pipeline.ingest_deltas(records, publish_epoch_id=pub_epoch)
                self._write_json(HTTPStatus.OK, res)
                return

            if path == "/api/tankers/rechecks":
                records = body.get("records")
                if isinstance(records, list) and records:
                    payload_records = records
                elif isinstance(body.get("record"), dict):
                    payload_records = [body["record"]]
                elif body.get("slot_id"):
                    payload_records = [body]
                else:
                    raise ValueError("'record' or non-empty 'records' is required")
                res = self.pipeline.ingest_deltas(payload_records)
                self._write_json(HTTPStatus.OK, res)
                return

            if path == "/api/tankers/receipts/query":
                slot_ids = body.get("slot_ids")
                if slot_ids is None and body.get("slot_id"):
                    slot_ids = [body["slot_id"]]
                if isinstance(slot_ids, str):
                    slot_ids = [slot_ids]
                if not isinstance(slot_ids, list) or not slot_ids:
                    raise ValueError("'slot_ids' must be a non-empty list")
                res = self.pipeline.query_slot_receipts_batch([str(s) for s in slot_ids])
                self._write_json(HTTPStatus.OK, res)
                return

            if path == "/api/leach/revoke":
                alerts = body.get("alerts")
                if not isinstance(alerts, list) or not alerts:
                    raise ValueError("'alerts' must be a non-empty list")
                res = self.pipeline.revoke_leach_alerts(
                    alerts,
                    epoch_id=body.get("epoch_id"),
                    force_revoke=bool(body.get("force_revoke", False)),
                )
                self._write_json(HTTPStatus.OK, res)
                return

            if path == "/api/leach/restore":
                epoch_id = str(body.get("epoch_id", "")).strip()
                if not epoch_id:
                    raise ValueError("'epoch_id' is required")
                snap = self.pipeline.revoker.restore_snapshot(epoch_id)
                self._write_json(
                    HTTPStatus.OK,
                    {"status": "RESTORED", "epoch_id": snap.epoch_id, "tombstones": snap.total_count},
                )
                return

            if path == "/api/berths/search":
                grade = str(body.get("grade", "")).strip()
                chemical = str(body.get("chemical", "")).strip()
                diss_valve = str(body.get("diss_valve", "")).strip()
                if not grade or not chemical or not diss_valve:
                    raise ValueError("'grade', 'chemical', and 'diss_valve' are required")
                top_k = int(body.get("top_k", 10))
                if top_k <= 0:
                    raise ValueError("'top_k' must be positive")
                tags = body.get("tags") or ["n2_blanket_ok"]
                if not isinstance(tags, list):
                    raise ValueError("'tags' must be a list of strings")
                res = self.pipeline.search_and_score(
                    grade=grade,
                    chemical=chemical,
                    diss_valve=diss_valve,
                    berth_hub=str(body.get("berth_hub", "")),
                    tags=[str(t) for t in tags],
                    window_start=body.get("window_start"),
                    window_end=body.get("window_end"),
                    strict_tier=bool(body.get("strict_tier", False)),
                    top_k=top_k,
                )
                self._write_json(HTTPStatus.OK, res)
                return

            if path == "/api/purity/score":
                batches = body.get("requests")
                if not isinstance(batches, list) or not batches:
                    raise ValueError("'requests' must be a non-empty list of candidate lists")
                parsed_batches: list[list[TankerFeatureRow]] = []
                for req in batches:
                    if not isinstance(req, list):
                        raise ValueError("each request item must be a list of feature rows")
                    rows: list[TankerFeatureRow] = []
                    for item in req:
                        if not isinstance(item, dict):
                            raise ValueError("each feature row must be an object")
                        if item.get("is_pad"):
                            rows.append(TankerFeatureRow.pad_row())
                        else:
                            rows.append(
                                TankerFeatureRow(
                                    slot_id=str(item["slot_id"]),
                                    tanker_id=str(item.get("tanker_id", item["slot_id"])),
                                    single_ion_ppt=float(item["single_ion_ppt"]),
                                    total_ions_ppt=float(item["total_ions_ppt"]),
                                    n2_blanket_kpa=float(item["n2_blanket_kpa"]),
                                    particle_005um=float(item["particle_005um"]),
                                    rrf_prior=float(item.get("rrf_prior", 0.0)),
                                    is_pad=False,
                                )
                            )
                    parsed_batches.append(rows)
                report = self.pipeline.scorer.score_batch(parsed_batches)
                self._write_json(HTTPStatus.OK, report.to_dict())
                return

            if path == "/api/epoch/advance":
                target_epoch = str(body.get("target_epoch_id", "")).strip()
                if not target_epoch or "expected_version" not in body:
                    raise ValueError("'target_epoch_id' and 'expected_version' are required")
                out = self.pipeline.vault.advance_epoch(
                    EpochSwitchRequest(
                        target_epoch_id=target_epoch,
                        expected_version=int(body["expected_version"]),
                        actor=str(body.get("actor", "http-api")),
                        reason=str(body.get("reason", "API_EPOCH_ADVANCE")),
                        policy_overrides=dict(body.get("policy_overrides") or {}),
                    )
                )
                code = HTTPStatus.OK if out.accepted else HTTPStatus.CONFLICT
                self._write_json(code, out.to_dict())
                return

            if path == "/api/epoch/rollback":
                target_epoch = str(body.get("target_epoch_id", "")).strip()
                if not target_epoch or "expected_version" not in body:
                    raise ValueError("'target_epoch_id' and 'expected_version' are required")
                out = self.pipeline.vault.rollback_epoch(
                    EpochRollbackRequest(
                        target_epoch_id=target_epoch,
                        expected_version=int(body["expected_version"]),
                        actor=str(body.get("actor", "http-api")),
                        reason=str(body.get("reason", "API_EPOCH_ROLLBACK")),
                    )
                )
                code = HTTPStatus.OK if out.accepted else HTTPStatus.CONFLICT
                self._write_json(code, out.to_dict())
                return

            if path == "/api/ledger/export":
                target = str(body.get("target_path", "")).strip()
                export_path = target or str(self.pipeline.export_dir / "ledger_export.json")
                exp = self.pipeline.ledger.export_json_atomic(export_path)
                self._write_json(HTTPStatus.OK, exp.to_dict())
                return

            if path == "/api/eval/run":
                queries = body.get("queries")
                if not isinstance(queries, list):
                    raise ValueError("'queries' must be a list")
                k_val = int(body.get("k", 5))
                if k_val <= 0:
                    raise ValueError("'k' must be positive")
                summary = self.pipeline.evaluator.evaluate_suite(queries, k=k_val)
                self._write_json(HTTPStatus.OK, summary.to_dict())
                return

            self._write_json(HTTPStatus.NOT_FOUND, {"error": "ROUTE_NOT_FOUND", "path": path})
        except (ValueError, KeyError, TypeError) as exc:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_INPUT", "detail": str(exc)})


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    pipeline: CleanBarrelPipeline | None = None,
) -> tuple[ThreadingHTTPServer, CleanBarrelPipeline]:
    pipe = pipeline or CleanBarrelPipeline()

    class BoundHandler(CleanBarrelRequestHandler):
        pass

    BoundHandler.pipeline = pipe
    httpd = ThreadingHTTPServer((host, port), BoundHandler)
    return httpd, pipe


def main() -> int:
    host = os.environ.get("CLEAN_BARREL_HOST", "0.0.0.0")
    port = int(os.environ.get("CLEAN_BARREL_PORT", "8000"))
    httpd, pipe = create_server(host=host, port=port)

    def _shutdown(_signum: int, _frame: Any) -> None:
        httpd.shutdown()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        pipe.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
