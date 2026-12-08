from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any


@dataclass(frozen=True, slots=True)
class WalEpochState:
    epoch_id: str
    epoch_version: int
    config_hash: str
    segment_digest: str
    tombstone_json: str
    updated_ts: int
    degraded_mode: bool
    degraded_reason: str


@dataclass(frozen=True, slots=True)
class WalCommitOutcome:
    committed: bool
    status_code: str
    state: WalEpochState
    detail: str = ""


class TankerWalStore:
    """SQLite WAL state store with BEGIN IMMEDIATE optimistic version lock and memory fallback."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        initial_epoch: str = "epoch-000",
        initial_config_hash: str = "init",
    ) -> None:
        self._lock = threading.RLock()
        self._requested_path = str(db_path)
        self._degraded_mode = False
        self._degraded_reason = ""
        self._conn = self._open_connection(db_path)
        self._init_schema(initial_epoch=initial_epoch, initial_config_hash=initial_config_hash)

    def _open_connection(self, db_path: str | Path) -> sqlite3.Connection:
        raw = str(db_path)
        if raw == ":memory:":
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        target = Path(raw)
        try:
            parent = target.parent
            if parent.exists() and not parent.is_dir():
                raise NotADirectoryError(f"parent path is blocked by regular file: {parent}")
            parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(target), timeout=5.0, check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            return conn
        except (sqlite3.Error, OSError, NotADirectoryError, PermissionError) as exc:
            self._degraded_mode = True
            self._degraded_reason = f"SQLITE_PATH_UNWRITABLE_MEMORY_FALLBACK: {exc}"
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn

    def _init_schema(self, *, initial_epoch: str, initial_config_hash: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS epoch_head (
                    lock_id INTEGER PRIMARY KEY CHECK (lock_id = 1),
                    epoch_id TEXT NOT NULL,
                    epoch_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    segment_digest TEXT NOT NULL,
                    tombstone_json TEXT NOT NULL,
                    updated_ts INTEGER NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS epoch_snapshots (
                    epoch_id TEXT PRIMARY KEY,
                    epoch_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    segment_digest TEXT NOT NULL,
                    tombstone_json TEXT NOT NULL,
                    policy_json TEXT NOT NULL,
                    created_ts INTEGER NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger_events (
                    seq_no INTEGER PRIMARY KEY,
                    event_kind TEXT NOT NULL,
                    epoch_id TEXT NOT NULL,
                    epoch_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    recorded_ts INTEGER NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS slot_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    slot_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    report_kind TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    status_code TEXT NOT NULL,
                    content_hash TEXT NOT NULL DEFAULT '',
                    receipt_json TEXT NOT NULL,
                    recorded_ts INTEGER NOT NULL
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_slot_receipts_slot ON slot_receipts(slot_id);"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS slot_aggregates (
                    slot_id TEXT PRIMARY KEY,
                    latest_revision INTEGER NOT NULL,
                    latest_receipt_id TEXT NOT NULL,
                    applied_content_hash TEXT NOT NULL DEFAULT '',
                    aggregate_json TEXT NOT NULL,
                    updated_ts INTEGER NOT NULL
                );
                """
            )
            row = self._conn.execute("SELECT epoch_id FROM epoch_head WHERE lock_id = 1;").fetchone()
            if row is None:
                now_ts = int(time.time())
                self._conn.execute(
                    """
                    INSERT INTO epoch_head (
                        lock_id, epoch_id, epoch_version, config_hash,
                        segment_digest, tombstone_json, updated_ts
                    ) VALUES (1, ?, 1, ?, '', '[]', ?);
                    """,
                    (initial_epoch, initial_config_hash, now_ts),
                )
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO epoch_snapshots (
                        epoch_id, epoch_version, config_hash, segment_digest,
                        tombstone_json, policy_json, created_ts
                    ) VALUES (?, 1, ?, '', '[]', '{}', ?);
                    """,
                    (initial_epoch, initial_config_hash, now_ts),
                )

    @property
    def degraded_mode(self) -> bool:
        return self._degraded_mode

    @property
    def degraded_reason(self) -> str:
        return self._degraded_reason

    @property
    def requested_path(self) -> str:
        return self._requested_path

    def read_head(self) -> WalEpochState:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT epoch_id, epoch_version, config_hash, segment_digest, tombstone_json, updated_ts
                FROM epoch_head WHERE lock_id = 1;
                """
            ).fetchone()
            assert row is not None
            return WalEpochState(
                epoch_id=str(row["epoch_id"]),
                epoch_version=int(row["epoch_version"]),
                config_hash=str(row["config_hash"]),
                segment_digest=str(row["segment_digest"]),
                tombstone_json=str(row["tombstone_json"]),
                updated_ts=int(row["updated_ts"]),
                degraded_mode=self._degraded_mode,
                degraded_reason=self._degraded_reason,
            )

    def read_snapshot(self, epoch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT epoch_id, epoch_version, config_hash, segment_digest,
                       tombstone_json, policy_json, created_ts
                FROM epoch_snapshots WHERE epoch_id = ?;
                """,
                (epoch_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "epoch_id": str(row["epoch_id"]),
                "epoch_version": int(row["epoch_version"]),
                "config_hash": str(row["config_hash"]),
                "segment_digest": str(row["segment_digest"]),
                "tombstone_json": str(row["tombstone_json"]),
                "policy_json": str(row["policy_json"]),
                "created_ts": int(row["created_ts"]),
            }

    def commit_epoch_transition(
        self,
        *,
        expected_version: int,
        target_epoch_id: str,
        new_config_hash: str,
        segment_digest: str,
        tombstone_json: str,
        policy_json: str = "{}",
        save_snapshot: bool = True,
    ) -> WalCommitOutcome:
        with self._lock:
            now_ts = int(time.time())
            try:
                self._conn.execute("BEGIN IMMEDIATE;")
                cur_row = self._conn.execute(
                    """
                    SELECT epoch_id, epoch_version, config_hash, segment_digest, tombstone_json, updated_ts
                    FROM epoch_head WHERE lock_id = 1;
                    """
                ).fetchone()
                assert cur_row is not None
                actual_version = int(cur_row["epoch_version"])
                if actual_version != expected_version:
                    self._conn.execute("ROLLBACK;")
                    state = WalEpochState(
                        epoch_id=str(cur_row["epoch_id"]),
                        epoch_version=actual_version,
                        config_hash=str(cur_row["config_hash"]),
                        segment_digest=str(cur_row["segment_digest"]),
                        tombstone_json=str(cur_row["tombstone_json"]),
                        updated_ts=int(cur_row["updated_ts"]),
                        degraded_mode=self._degraded_mode,
                        degraded_reason=self._degraded_reason,
                    )
                    return WalCommitOutcome(
                        committed=False,
                        status_code="STALE_EPOCH_CONFLICT",
                        state=state,
                        detail=f"expected_version={expected_version} != current_version={actual_version}",
                    )

                next_version = actual_version + 1
                cur = self._conn.execute(
                    """
                    UPDATE epoch_head
                    SET epoch_id = ?, epoch_version = ?, config_hash = ?,
                        segment_digest = ?, tombstone_json = ?, updated_ts = ?
                    WHERE lock_id = 1 AND epoch_version = ?;
                    """,
                    (
                        target_epoch_id,
                        next_version,
                        new_config_hash,
                        segment_digest,
                        tombstone_json,
                        now_ts,
                        expected_version,
                    ),
                )
                if cur.rowcount != 1:
                    self._conn.execute("ROLLBACK;")
                    return WalCommitOutcome(
                        committed=False,
                        status_code="STALE_EPOCH_CONFLICT",
                        state=self.read_head(),
                        detail="optimistic update rowcount != 1",
                    )

                if save_snapshot:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO epoch_snapshots (
                            epoch_id, epoch_version, config_hash, segment_digest,
                            tombstone_json, policy_json, created_ts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            target_epoch_id,
                            next_version,
                            new_config_hash,
                            segment_digest,
                            tombstone_json,
                            policy_json,
                            now_ts,
                        ),
                    )
                self._conn.execute("COMMIT;")
            except sqlite3.Error as exc:
                try:
                    self._conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                return WalCommitOutcome(
                    committed=False,
                    status_code="WAL_COMMIT_FAILED",
                    state=self.read_head(),
                    detail=str(exc),
                )

            return WalCommitOutcome(
                committed=True,
                status_code="EPOCH_COMMITTED",
                state=self.read_head(),
                detail="",
            )

    def persist_ledger_entry(
        self,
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
        entry_hash: str,
        recorded_ts: int,
    ) -> None:
        with self._lock:
            payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO ledger_events (
                        seq_no, event_kind, epoch_id, epoch_version, config_hash,
                        actor, reason, payload_json, prev_hash, entry_hash, recorded_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        seq_no,
                        event_kind,
                        epoch_id,
                        epoch_version,
                        config_hash,
                        actor,
                        reason,
                        payload_json,
                        prev_hash,
                        entry_hash,
                        recorded_ts,
                    ),
                )
                self._conn.execute("COMMIT;")
            except sqlite3.Error:
                try:
                    self._conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise

    def load_ledger_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq_no, event_kind, epoch_id, epoch_version, config_hash,
                       actor, reason, payload_json, prev_hash, entry_hash, recorded_ts
                FROM ledger_events ORDER BY seq_no ASC;
                """
            ).fetchall()
            return [
                {
                    "seq_no": int(r["seq_no"]),
                    "event_kind": str(r["event_kind"]),
                    "epoch_id": str(r["epoch_id"]),
                    "epoch_version": int(r["epoch_version"]),
                    "config_hash": str(r["config_hash"]),
                    "actor": str(r["actor"]),
                    "reason": str(r["reason"]),
                    "payload": json.loads(str(r["payload_json"])),
                    "prev_hash": str(r["prev_hash"]),
                    "entry_hash": str(r["entry_hash"]),
                    "recorded_ts": int(r["recorded_ts"]),
                }
                for r in rows
            ]

    def insert_slot_receipt(
        self,
        *,
        receipt_id: str,
        slot_id: str,
        revision: int,
        report_kind: str,
        idempotency_key: str,
        status_code: str,
        content_hash: str,
        receipt_json: str,
        recorded_ts: int,
    ) -> bool:
        """Insert a receipt event. Returns False when the idempotency key exists."""
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE;")
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO slot_receipts (
                        receipt_id, slot_id, revision, report_kind, idempotency_key,
                        status_code, content_hash, receipt_json, recorded_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        receipt_id,
                        slot_id,
                        int(revision),
                        report_kind,
                        idempotency_key,
                        status_code,
                        content_hash,
                        receipt_json,
                        int(recorded_ts),
                    ),
                )
                self._conn.execute("COMMIT;")
                return cur.rowcount == 1
            except sqlite3.Error:
                try:
                    self._conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise

    def get_slot_receipt_by_key(self, slot_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT receipt_id, slot_id, revision, report_kind, idempotency_key,
                       status_code, content_hash, receipt_json, recorded_ts
                FROM slot_receipts WHERE slot_id = ? AND idempotency_key = ?;
                """,
                (slot_id, idempotency_key),
            ).fetchone()
            return self._receipt_row_to_dict(row) if row is not None else None

    def list_slot_receipts(self, slot_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if slot_id is None:
                rows = self._conn.execute(
                    """
                    SELECT receipt_id, slot_id, revision, report_kind, idempotency_key,
                           status_code, content_hash, receipt_json, recorded_ts
                    FROM slot_receipts ORDER BY rowid ASC;
                    """
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT receipt_id, slot_id, revision, report_kind, idempotency_key,
                           status_code, content_hash, receipt_json, recorded_ts
                    FROM slot_receipts WHERE slot_id = ? ORDER BY rowid ASC;
                    """,
                    (slot_id,),
                ).fetchall()
            return [self._receipt_row_to_dict(r) for r in rows]

    @staticmethod
    def _receipt_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "receipt_id": str(row["receipt_id"]),
            "slot_id": str(row["slot_id"]),
            "revision": int(row["revision"]),
            "report_kind": str(row["report_kind"]),
            "idempotency_key": str(row["idempotency_key"]),
            "status_code": str(row["status_code"]),
            "content_hash": str(row["content_hash"]),
            "recorded_ts": int(row["recorded_ts"]),
            "receipt": json.loads(str(row["receipt_json"])),
        }

    def upsert_slot_aggregate(
        self,
        *,
        slot_id: str,
        latest_revision: int,
        latest_receipt_id: str,
        applied_content_hash: str,
        aggregate_json: str,
        updated_ts: int,
    ) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT INTO slot_aggregates (
                        slot_id, latest_revision, latest_receipt_id,
                        applied_content_hash, aggregate_json, updated_ts
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(slot_id) DO UPDATE SET
                        latest_revision = excluded.latest_revision,
                        latest_receipt_id = excluded.latest_receipt_id,
                        applied_content_hash = excluded.applied_content_hash,
                        aggregate_json = excluded.aggregate_json,
                        updated_ts = excluded.updated_ts;
                    """,
                    (
                        slot_id,
                        int(latest_revision),
                        latest_receipt_id,
                        applied_content_hash,
                        aggregate_json,
                        int(updated_ts),
                    ),
                )
                self._conn.execute("COMMIT;")
            except sqlite3.Error:
                try:
                    self._conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise

    def get_slot_aggregate(self, slot_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT slot_id, latest_revision, latest_receipt_id,
                       applied_content_hash, aggregate_json, updated_ts
                FROM slot_aggregates WHERE slot_id = ?;
                """,
                (slot_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "slot_id": str(row["slot_id"]),
                "latest_revision": int(row["latest_revision"]),
                "latest_receipt_id": str(row["latest_receipt_id"]),
                "applied_content_hash": str(row["applied_content_hash"]),
                "updated_ts": int(row["updated_ts"]),
                "aggregate": json.loads(str(row["aggregate_json"])),
            }

    def list_slot_aggregates(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT slot_id, latest_revision, latest_receipt_id,
                       applied_content_hash, aggregate_json, updated_ts
                FROM slot_aggregates ORDER BY slot_id ASC;
                """
            ).fetchall()
            return [
                {
                    "slot_id": str(r["slot_id"]),
                    "latest_revision": int(r["latest_revision"]),
                    "latest_receipt_id": str(r["latest_receipt_id"]),
                    "applied_content_hash": str(r["applied_content_hash"]),
                    "updated_ts": int(r["updated_ts"]),
                    "aggregate": json.loads(str(r["aggregate_json"])),
                }
                for r in rows
            ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
