from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from clean_barrel_index.ultrapure_index_ledger.contracts import LedgerChainEntry
from clean_barrel_index.ultrapure_index_ledger.service import UltrapureIndexLedgerService


class TestUltrapureIndexLedger(unittest.TestCase):
    def test_hash_chain_append_and_verify(self) -> None:
        ledger = UltrapureIndexLedgerService("ep-1", "cfg-1")
        e1 = ledger.append_event(
            event_kind="EPOCH_ADVANCE",
            epoch_id="ep-1",
            epoch_version=2,
            config_hash="cfg-1",
            actor="tester",
            reason="SEED",
            payload={"active_slots": 4},
            recorded_ts=1765008000,
        )
        e2 = ledger.append_event(
            event_kind="EPOCH_ROLLBACK",
            epoch_id="ep-0",
            epoch_version=3,
            config_hash="cfg-0",
            actor="tester",
            reason="LEACH_ALERT",
            payload={"restored_epoch": "ep-0"},
            recorded_ts=1765008100,
        )
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        report = ledger.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_entries, 2)
        self.assertEqual(report.head_hash, e2.entry_hash)

    def test_tampered_entry_detected_by_verify_chain(self) -> None:
        ledger = UltrapureIndexLedgerService("ep-1", "cfg-1")
        e1 = ledger.append_event(
            event_kind="EPOCH_ADVANCE",
            epoch_id="ep-1",
            epoch_version=2,
            config_hash="cfg-1",
            actor="tester",
            reason="SEED",
            recorded_ts=1765008000,
        )
        tampered = LedgerChainEntry(
            seq_no=e1.seq_no,
            event_kind=e1.event_kind,
            epoch_id=e1.epoch_id,
            epoch_version=e1.epoch_version,
            config_hash=e1.config_hash,
            actor="attacker",
            reason=e1.reason,
            payload=e1.payload,
            prev_hash=e1.prev_hash,
            entry_hash=e1.entry_hash,
            recorded_ts=e1.recorded_ts,
        )
        ledger.load_entries([tampered])
        report = ledger.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.reason_code, "ENTRY_HASH_TAMPERED")
        self.assertEqual(report.broken_at_seq, 1)

    def test_config_hash_summary_cache_and_invalidation(self) -> None:
        ledger = UltrapureIndexLedgerService("ep-1", "cfg-1")
        ledger.append_event(
            event_kind="EPOCH_ADVANCE",
            epoch_id="ep-1",
            epoch_version=2,
            config_hash="cfg-1",
            actor="tester",
            reason="SEED",
        )
        s1 = ledger.summarize()
        s2 = ledger.summarize()
        self.assertFalse(s1["cache_hit"])
        self.assertTrue(s2["cache_hit"])

        dropped = ledger.invalidate_for_config("ep-2", "cfg-2")
        self.assertEqual(dropped, 1)
        s3 = ledger.summarize()
        self.assertFalse(s3["cache_hit"])
        self.assertEqual(s3["config_hash"], "cfg-2")

    def test_atomic_json_export_fsync_replace(self) -> None:
        ledger = UltrapureIndexLedgerService("ep-1", "cfg-1")
        ledger.append_event(
            event_kind="EPOCH_ADVANCE",
            epoch_id="ep-1",
            epoch_version=2,
            config_hash="cfg-1",
            actor="tester",
            reason="SEED",
        )
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "exports" / "ledger.json"
            res = ledger.export_json_atomic(out_file)
            self.assertFalse(res.degraded)
            self.assertEqual(res.status, "EXPORT_OK_ATOMIC")
            self.assertTrue(out_file.is_file())
            parsed = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertTrue(parsed["chain_valid"])
            self.assertEqual(len(parsed["entries"]), 1)

    def test_unwritable_blocker_export_falls_back_to_memory(self) -> None:
        ledger = UltrapureIndexLedgerService("ep-1", "cfg-1")
        ledger.append_event(
            event_kind="EPOCH_ADVANCE",
            epoch_id="ep-1",
            epoch_version=2,
            config_hash="cfg-1",
            actor="tester",
            reason="SEED",
        )
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            res = ledger.export_json_atomic(blocker / "nested.json")
            self.assertTrue(res.degraded)
            self.assertEqual(res.status, "EXPORT_DEGRADED_MEMORY_FALLBACK")
            parsed = json.loads(res.payload_json)
            self.assertEqual(len(parsed["entries"]), 1)

    def test_prev_hash_mismatch_detected(self) -> None:
        ledger = UltrapureIndexLedgerService("ep-1", "cfg-1")
        e1 = ledger.append_event(
            event_kind="EPOCH_ADVANCE",
            epoch_id="ep-1",
            epoch_version=2,
            config_hash="cfg-1",
            actor="tester",
            reason="SEED",
        )
        broken = LedgerChainEntry(
            seq_no=e1.seq_no,
            event_kind=e1.event_kind,
            epoch_id=e1.epoch_id,
            epoch_version=e1.epoch_version,
            config_hash=e1.config_hash,
            actor=e1.actor,
            reason=e1.reason,
            payload=e1.payload,
            prev_hash="f" * 64,
            entry_hash=e1.entry_hash,
            recorded_ts=e1.recorded_ts,
        )
        ledger.load_entries([broken])
        report = ledger.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.reason_code, "PREV_HASH_MISMATCH")


if __name__ == "__main__":
    unittest.main()
