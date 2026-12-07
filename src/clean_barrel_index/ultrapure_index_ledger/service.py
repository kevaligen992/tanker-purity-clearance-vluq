from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any

from clean_barrel_index.ultrapure_index_ledger.contracts import (
    LedgerChainEntry,
    LedgerExportResult,
    LedgerVerifyReport,
)

_GENESIS_HASH = "0" * 64


def _compute_entry_hash(
    *,
    seq_no: int,
    event_kind: str,
    epoch_id: str,
    epoch_version: int,
    config_hash: str,
    actor: str,
    reason: str,
    payload: dict[str, Any],
    prev_hash: str,
    recorded_ts: int,
) -> str:
    canonical = json.dumps(
        {
            "seq_no": seq_no,
            "event_kind": event_kind,
            "epoch_id": epoch_id,
            "epoch_version": epoch_version,
            "config_hash": config_hash,
            "actor": actor,
            "reason": reason,
            "payload": payload,
            "prev_hash": prev_hash,
            "recorded_ts": recorded_ts,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class UltrapureIndexLedgerService:
    """SHA-256 hash-chained publish/rollback ledger with config_hash cache and atomic fsync export."""

    def __init__(self, initial_epoch: str = "epoch-000", initial_config_hash: str = "init") -> None:
        self._lock = threading.RLock()
        self._entries: list[LedgerChainEntry] = []
        self._epoch_id = initial_epoch
        self._config_hash = initial_config_hash
        self._summary_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._invalidations = 0

    def append_event(
        self,
        *,
        event_kind: str,
        epoch_id: str,
        epoch_version: int,
        config_hash: str,
        actor: str,
        reason: str,
        payload: dict[str, Any] | None = None,
        recorded_ts: int | None = None,
    ) -> LedgerChainEntry:
        with self._lock:
            seq_no = len(self._entries) + 1
            prev_hash = self._entries[-1].entry_hash if self._entries else _GENESIS_HASH
            ts = int(time.time()) if recorded_ts is None else int(recorded_ts)
            clean_payload = dict(payload or {})
            entry_hash = _compute_entry_hash(
                seq_no=seq_no,
                event_kind=event_kind,
                epoch_id=epoch_id,
                epoch_version=epoch_version,
                config_hash=config_hash,
                actor=actor,
                reason=reason,
                payload=clean_payload,
                prev_hash=prev_hash,
                recorded_ts=ts,
            )
            entry = LedgerChainEntry(
                seq_no=seq_no,
                event_kind=event_kind,
                epoch_id=epoch_id,
                epoch_version=epoch_version,
                config_hash=config_hash,
                actor=actor,
                reason=reason,
                payload=clean_payload,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                recorded_ts=ts,
            )
            self._entries.append(entry)
            self._epoch_id = epoch_id
            self._config_hash = config_hash
            self._summary_cache.clear()
            return entry

    def load_entries(self, entries: list[LedgerChainEntry]) -> None:
        with self._lock:
            self._entries = list(entries)
            if self._entries:
                self._epoch_id = self._entries[-1].epoch_id
                self._config_hash = self._entries[-1].config_hash
            self._summary_cache.clear()

    def invalidate_for_config(self, epoch_id: str, config_hash: str) -> int:
        with self._lock:
            dropped = len(self._summary_cache)
            self._summary_cache.clear()
            self._epoch_id = epoch_id
            self._config_hash = config_hash
            self._invalidations += 1
            return dropped

    def verify_chain(self) -> LedgerVerifyReport:
        with self._lock:
            expected_prev = _GENESIS_HASH
            for idx, entry in enumerate(self._entries, start=1):
                if entry.seq_no != idx or entry.prev_hash != expected_prev:
                    return LedgerVerifyReport(
                        valid=False,
                        total_entries=len(self._entries),
                        head_hash=self._entries[-1].entry_hash if self._entries else _GENESIS_HASH,
                        broken_at_seq=entry.seq_no,
                        reason_code="PREV_HASH_MISMATCH",
                    )
                recomputed = _compute_entry_hash(
                    seq_no=entry.seq_no,
                    event_kind=entry.event_kind,
                    epoch_id=entry.epoch_id,
                    epoch_version=entry.epoch_version,
                    config_hash=entry.config_hash,
                    actor=entry.actor,
                    reason=entry.reason,
                    payload=entry.payload,
                    prev_hash=entry.prev_hash,
                    recorded_ts=entry.recorded_ts,
                )
                if recomputed != entry.entry_hash:
                    return LedgerVerifyReport(
                        valid=False,
                        total_entries=len(self._entries),
                        head_hash=self._entries[-1].entry_hash if self._entries else _GENESIS_HASH,
                        broken_at_seq=entry.seq_no,
                        reason_code="ENTRY_HASH_TAMPERED",
                    )
                expected_prev = entry.entry_hash
            return LedgerVerifyReport(
                valid=True,
                total_entries=len(self._entries),
                head_hash=expected_prev,
                broken_at_seq=None,
                reason_code="CHAIN_VALID",
            )

    def summarize(self) -> dict[str, Any]:
        with self._lock:
            ck = (self._config_hash, self._epoch_id)
            if ck in self._summary_cache:
                self._cache_hits += 1
                cached = dict(self._summary_cache[ck])
                cached["cache_hit"] = True
                cached["cache_hits"] = self._cache_hits
                cached["cache_misses"] = self._cache_misses
                cached["invalidations"] = self._invalidations
                return cached

            self._cache_misses += 1
            verify = self.verify_chain()
            summary = {
                "epoch_id": self._epoch_id,
                "config_hash": self._config_hash,
                "entry_count": len(self._entries),
                "head_hash": verify.head_hash,
                "chain_valid": verify.valid,
                "event_kinds": sorted({e.event_kind for e in self._entries}),
                "cache_hit": False,
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "invalidations": self._invalidations,
            }
            self._summary_cache[ck] = dict(summary)
            return summary

    def entries(self) -> list[LedgerChainEntry]:
        with self._lock:
            return list(self._entries)

    def export_json_atomic(self, target_path: str | Path) -> LedgerExportResult:
        path = Path(target_path)
        with self._lock:
            verify = self.verify_chain()
            doc = {
                "epoch_id": self._epoch_id,
                "config_hash": self._config_hash,
                "head_hash": verify.head_hash,
                "chain_valid": verify.valid,
                "entries": [entry.to_dict() for entry in self._entries],
            }
            payload_json = json.dumps(doc, indent=2, ensure_ascii=False)
            entry_count = len(self._entries)
            cfg_hash = self._config_hash

        tmp_file_path: str | None = None
        try:
            parent_dir = path.parent
            if parent_dir.exists() and not parent_dir.is_dir():
                raise NotADirectoryError(f"parent path is not a directory: {parent_dir}")
            parent_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(parent_dir),
                prefix=".ledger-",
                suffix=".tmp",
                delete=False,
            ) as tmp_fh:
                tmp_file_path = tmp_fh.name
                tmp_fh.write(payload_json)
                tmp_fh.flush()
                os.fsync(tmp_fh.fileno())
            os.replace(tmp_file_path, str(path))
            return LedgerExportResult(
                status="EXPORT_OK_ATOMIC",
                degraded=False,
                target_path=str(path),
                entry_count=entry_count,
                head_hash=verify.head_hash,
                config_hash=cfg_hash,
                payload_json=payload_json,
                error_detail="",
            )
        except (OSError, NotADirectoryError, PermissionError) as exc:
            if tmp_file_path and os.path.exists(tmp_file_path):
                try:
                    os.unlink(tmp_file_path)
                except OSError:
                    pass
            return LedgerExportResult(
                status="EXPORT_DEGRADED_MEMORY_FALLBACK",
                degraded=True,
                target_path=str(path),
                entry_count=entry_count,
                head_hash=verify.head_hash,
                config_hash=cfg_hash,
                payload_json=payload_json,
                error_detail=str(exc),
            )
