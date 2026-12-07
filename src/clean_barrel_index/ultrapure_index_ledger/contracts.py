from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class LedgerChainEntry:
    seq_no: int
    event_kind: str
    epoch_id: str
    epoch_version: int
    config_hash: str
    actor: str
    reason: str
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    recorded_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "event_kind": self.event_kind,
            "epoch_id": self.epoch_id,
            "epoch_version": self.epoch_version,
            "config_hash": self.config_hash,
            "actor": self.actor,
            "reason": self.reason,
            "payload": dict(self.payload),
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "recorded_ts": self.recorded_ts,
        }


@dataclass(frozen=True, slots=True)
class LedgerVerifyReport:
    valid: bool
    total_entries: int
    head_hash: str
    broken_at_seq: int | None = None
    reason_code: str = "CHAIN_VALID"

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "total_entries": self.total_entries,
            "head_hash": self.head_hash,
            "broken_at_seq": self.broken_at_seq,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True, slots=True)
class LedgerExportResult:
    status: str
    degraded: bool
    target_path: str
    entry_count: int
    head_hash: str
    config_hash: str
    payload_json: str
    error_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "degraded": self.degraded,
            "target_path": self.target_path,
            "entry_count": self.entry_count,
            "head_hash": self.head_hash,
            "config_hash": self.config_hash,
            "error_detail": self.error_detail,
        }
