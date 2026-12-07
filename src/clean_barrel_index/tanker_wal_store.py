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

    def close(self) -> None:
        with self._lock:
            self._conn.close()
