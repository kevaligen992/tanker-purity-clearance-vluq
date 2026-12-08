from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

from clean_barrel_index.leach_abort_revoker.contracts import (
    DEFAULT_TIER_THRESHOLDS_PPT,
    LeachExceedanceAlert,
    RevocationTombstone,
    RevokerSnapshot,
    WindowCheckResult,
)
from clean_barrel_index.tanker_delta_intake.service import parse_utc_timestamp


def half_open_windows_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    """Strict UTC half-open [start, end) overlap predicate: adjacent boundaries never overlap."""
    if start_a >= end_a or start_b >= end_b:
        return False
    return start_a < end_b and start_b < end_a


class LeachAbortRevokerService:
    """Manages trace-metal leaching revocation tombstones and epoch snapshot rollbacks."""

    def __init__(
        self,
        tier_thresholds: dict[str, dict[str, float]] | None = None,
        initial_epoch: str = "epoch-000",
    ) -> None:
        self._lock = threading.RLock()
        self._thresholds = {
            k: dict(v) for k, v in (tier_thresholds or DEFAULT_TIER_THRESHOLDS_PPT).items()
        }
        self._active_epoch = initial_epoch
        self._tombstones: dict[str, list[RevocationTombstone]] = {}
        self._snapshots: dict[str, RevokerSnapshot] = {
            initial_epoch: RevokerSnapshot(epoch_id=initial_epoch, tombstones_by_tanker={}, total_count=0)
        }

    def update_tier_thresholds(self, tier_thresholds: dict[str, dict[str, Any]] | None) -> bool:
        """Replace effective grading thresholds after an epoch switch/rollback.

        Returns True when the threshold set was replaced. Missing/empty input
        leaves the current thresholds untouched.
        """
        if not isinstance(tier_thresholds, dict) or not tier_thresholds:
            return False
        with self._lock:
            self._thresholds = {
                str(tier): {str(field): float(value) for field, value in limits.items()}
                for tier, limits in tier_thresholds.items()
                if isinstance(limits, dict)
            }
        return bool(self._thresholds)

    def current_tier_limits(self) -> dict[str, dict[str, float]]:
        with self._lock:
            return {tier: dict(limits) for tier, limits in self._thresholds.items()}

    def evaluate_alert(
        self,
        alert: LeachExceedanceAlert,
        *,
        epoch_id: str | None = None,
        force_revoke: bool = False,
    ) -> RevocationTombstone | None:
        if alert.start_ts >= alert.end_ts:
            raise ValueError(
                f"INVALID_PURGE_WINDOW: start_ts ({alert.start_ts}) must be strictly less than end_ts ({alert.end_ts})"
            )
        limits = self._thresholds.get(alert.purity_tier)
        if limits is None:
            raise ValueError(f"UNKNOWN_PURITY_TIER: {alert.purity_tier}")

        max_single = alert.max_single_ion_ppt
        total_ions = alert.total_ions_ppt
        exceeded_single = max_single > limits["max_single_ion_ppt"]
        exceeded_total = total_ions > limits["max_total_ions_ppt"]
        exceeded_particle = float(alert.particle_005um) > limits["max_particle_005um"]

        if not (force_revoke or exceeded_single or exceeded_total or exceeded_particle):
            return None

        if exceeded_single or exceeded_total:
            reason = alert.reason_code or "TRACE_METAL_LEACH_EXCEEDED"
        elif exceeded_particle:
            reason = "PARTICLE_EXCURSION"
        else:
            reason = alert.reason_code or "MANUAL_VALVE_ISOLATION"

        with self._lock:
            target_epoch = epoch_id or self._active_epoch
            tombstone_id = hashlib.sha256(
                f"{alert.alert_id}|{alert.tanker_id}|{alert.start_ts}|{alert.end_ts}|{target_epoch}".encode("utf-8")
            ).hexdigest()[:16]
            stone = RevocationTombstone(
                tombstone_id=tombstone_id,
                alert_id=alert.alert_id,
                tanker_id=alert.tanker_id,
                purity_tier=alert.purity_tier,
                start_ts=alert.start_ts,
                end_ts=alert.end_ts,
                max_ion_ppt=round(max_single, 6),
                total_ions_ppt=round(total_ions, 6),
                reason_code=reason,
                epoch_id=target_epoch,
            )
            bucket = self._tombstones.setdefault(alert.tanker_id, [])
            if not any(existing.tombstone_id == stone.tombstone_id for existing in bucket):
                bucket.append(stone)
                bucket.sort(key=lambda t: (t.start_ts, t.end_ts, t.tombstone_id))
            return stone

    def evaluate_raw_alert(
        self,
        raw: dict[str, Any],
        *,
        canonical_tier: str,
        epoch_id: str | None = None,
        force_revoke: bool = False,
    ) -> RevocationTombstone | None:
        start_ts = parse_utc_timestamp(str(raw["window_start"]))
        end_ts = parse_utc_timestamp(str(raw["window_end"]))
        readings = {str(k): float(v) for k, v in (raw.get("ion_readings_ppt") or {}).items()}
        alert = LeachExceedanceAlert(
            alert_id=str(raw.get("alert_id", "ALR-ANON")).strip(),
            tanker_id=str(raw["tanker_id"]).strip(),
            purity_tier=canonical_tier,
            start_ts=start_ts,
            end_ts=end_ts,
            ion_readings_ppt=readings,
            particle_005um=int(raw.get("particle_005um", 0)),
            reason_code=str(raw.get("reason_code", "TRACE_METAL_LEACH_EXCEEDED")).strip(),
        )
        return self.evaluate_alert(alert, epoch_id=epoch_id, force_revoke=force_revoke)

    def check_window(self, tanker_id: str, start_ts: int, end_ts: int) -> WindowCheckResult:
        if start_ts >= end_ts:
            raise ValueError(f"INVALID_FILL_WINDOW: {start_ts} >= {end_ts}")
        with self._lock:
            stones = self._tombstones.get(tanker_id, [])
            matched = tuple(
                stone
                for stone in stones
                if half_open_windows_overlap(stone.start_ts, stone.end_ts, start_ts, end_ts)
            )
            reasons = tuple(sorted({stone.reason_code for stone in matched}))
            return WindowCheckResult(
                tanker_id=tanker_id,
                query_start_ts=start_ts,
                query_end_ts=end_ts,
                revoked=bool(matched),
                matched_tombstones=matched,
                reason_codes=reasons,
            )

    def capture_snapshot(self, epoch_id: str) -> RevokerSnapshot:
        with self._lock:
            frozen = {k: tuple(v) for k, v in sorted(self._tombstones.items()) if v}
            total = sum(len(v) for v in frozen.values())
            snap = RevokerSnapshot(epoch_id=epoch_id, tombstones_by_tanker=frozen, total_count=total)
            self._snapshots[epoch_id] = snap
            self._active_epoch = epoch_id
            return snap

    def restore_snapshot(self, epoch_id: str) -> RevokerSnapshot:
        with self._lock:
            snap = self._snapshots.get(epoch_id)
            if snap is None:
                raise KeyError(f"REVOKER_SNAPSHOT_NOT_FOUND: {epoch_id}")
            self._tombstones = {k: list(v) for k, v in snap.tombstones_by_tanker.items()}
            self._active_epoch = epoch_id
            return snap

    def restore_from_serialized(self, epoch_id: str, payload_json: str) -> RevokerSnapshot:
        raw_items = json.loads(payload_json)
        with self._lock:
            rebuilt: dict[str, list[RevocationTombstone]] = {}
            for item in raw_items:
                stone = RevocationTombstone(
                    tombstone_id=str(item["tombstone_id"]),
                    alert_id=str(item["alert_id"]),
                    tanker_id=str(item["tanker_id"]),
                    purity_tier=str(item["purity_tier"]),
                    start_ts=int(item["start_ts"]),
                    end_ts=int(item["end_ts"]),
                    max_ion_ppt=float(item["max_ion_ppt"]),
                    total_ions_ppt=float(item["total_ions_ppt"]),
                    reason_code=str(item["reason_code"]),
                    epoch_id=str(item["epoch_id"]),
                )
                rebuilt.setdefault(stone.tanker_id, []).append(stone)
            self._tombstones = rebuilt
            self._active_epoch = epoch_id
            return self.capture_snapshot(epoch_id)

    def serialize_tombstones(self) -> str:
        with self._lock:
            flat = [
                stone.to_dict()
                for tanker_id in sorted(self._tombstones.keys())
                for stone in self._tombstones[tanker_id]
            ]
            return json.dumps(flat, separators=(",", ":"), ensure_ascii=False)

    def active_tombstones(self) -> list[RevocationTombstone]:
        with self._lock:
            return [
                stone
                for tanker_id in sorted(self._tombstones.keys())
                for stone in self._tombstones[tanker_id]
            ]
