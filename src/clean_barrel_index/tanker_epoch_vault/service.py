from __future__ import annotations

import copy
import hashlib
import json
import threading
from typing import Any

from clean_barrel_index.fill_berth_search.service import FillBerthSearchService
from clean_barrel_index.leach_abort_revoker.service import LeachAbortRevokerService
from clean_barrel_index.ppt_grade_slot_idx.service import PptGradeSlotIndexService
from clean_barrel_index.tanker_epoch_vault.contracts import (
    EpochRecord,
    EpochRollbackRequest,
    EpochSwitchRequest,
    EpochTransitionResult,
    InvalidationAck,
)
from clean_barrel_index.tanker_wal_store import TankerWalStore
from clean_barrel_index.ultrapure_index_ledger.service import UltrapureIndexLedgerService


def compute_config_hash(
    *,
    epoch_id: str,
    policy: dict[str, Any],
    segment_digest: str,
    tombstone_json: str,
) -> str:
    canonical = json.dumps(
        {
            "epoch_id": epoch_id,
            "policy": policy,
            "segment_digest": segment_digest,
            "tombstone_digest": hashlib.sha256(tombstone_json.encode("utf-8")).hexdigest(),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def deep_merge_policy(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge policy overrides.

    Nested mappings (e.g. per-tier limit tables) are merged key by key so a
    switch can tighten a single limit; lists and scalars replace the base.
    """
    merged = copy.deepcopy(base)
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_policy(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def validate_stage_dag(stage_dag: dict[str, list[str]]) -> tuple[bool, list[str]]:
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for dep in sorted(stage_dag.get(node, ())):
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if dep_state == 0:
                cyc = dfs(dep)
                if cyc is not None:
                    return cyc
        stack.pop()
        state[node] = 2
        return None

    for stage_name in sorted(stage_dag.keys()):
        if state.get(stage_name, 0) == 0:
            cycle = dfs(stage_name)
            if cycle is not None:
                return False, cycle
    return True, []


class TankerEpochVaultService:
    """Atomic generation controller with SQLite WAL BEGIN IMMEDIATE lock and downstream invalidation."""

    def __init__(
        self,
        *,
        wal_store: TankerWalStore,
        index_service: PptGradeSlotIndexService,
        revoker_service: LeachAbortRevokerService,
        search_service: FillBerthSearchService,
        ledger_service: UltrapureIndexLedgerService,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._wal = wal_store
        self._index = index_service
        self._revoker = revoker_service
        self._search = search_service
        self._ledger = ledger_service
        self._policy: dict[str, Any] = dict(policy or {})
        self._slot_registry: Any | None = None

    def attach_slot_registry(self, registry: Any) -> None:
        """Attach the slot receipt/grading registry used to re-grade on policy changes."""
        with self._lock:
            self._slot_registry = registry

    def current_policy(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._policy)

    def current_epoch(self) -> EpochRecord:
        head = self._wal.read_head()
        return EpochRecord(
            epoch_id=head.epoch_id,
            epoch_version=head.epoch_version,
            config_hash=head.config_hash,
            segment_digest=head.segment_digest,
            degraded_mode=head.degraded_mode,
            degraded_reason=head.degraded_reason,
        )

    def _broadcast_invalidation(self, epoch_id: str, config_hash: str) -> tuple[InvalidationAck, ...]:
        dropped_idx = self._index.invalidate_for_config(epoch_id, config_hash)
        dropped_search = self._search.invalidate_for_config(epoch_id, config_hash)
        dropped_ledger = self._ledger.invalidate_for_config(epoch_id, config_hash)
        return (
            InvalidationAck("ppt_grade_slot_idx", dropped_idx, epoch_id, config_hash),
            InvalidationAck("fill_berth_search", dropped_search, epoch_id, config_hash),
            InvalidationAck("ultrapure_index_ledger", dropped_ledger, epoch_id, config_hash),
        )

    def advance_epoch(self, request: EpochSwitchRequest) -> EpochTransitionResult:
        with self._lock:
            merged_policy = deep_merge_policy(self._policy, request.policy_overrides)
            stage_dag = merged_policy.get("stage_dag")
            if isinstance(stage_dag, dict):
                ok_dag, cycle = validate_stage_dag(stage_dag)
                if not ok_dag:
                    return EpochTransitionResult(
                        accepted=False,
                        status_code="STAGE_DEPENDENCY_CYCLE",
                        epoch=self.current_epoch(),
                        invalidations=(),
                        detail="cycle detected: " + " -> ".join(cycle),
                    )

            tomb_json = self._revoker.serialize_tombstones()
            pre_digest = self._index.current_digest()
            new_cfg_hash = compute_config_hash(
                epoch_id=request.target_epoch_id,
                policy=merged_policy,
                segment_digest=pre_digest,
                tombstone_json=tomb_json,
            )

            # Check optimistic lock before mutating in-memory segments/snapshots.
            head = self._wal.read_head()
            if head.epoch_version != request.expected_version:
                return EpochTransitionResult(
                    accepted=False,
                    status_code="STALE_EPOCH_CONFLICT",
                    epoch=self.current_epoch(),
                    invalidations=(),
                    detail=f"expected_version={request.expected_version} != current_version={head.epoch_version}",
                )

            # Re-grade every persisted slot under the newly effective limits
            # and re-stage the assessed tiers so the single atomic merge below
            # publishes receipts-derived grades into the inverted index.
            if self._slot_registry is not None:
                self._slot_registry.apply_policy(
                    merged_policy,
                    stage_index=self._index,
                    epoch_id=request.target_epoch_id,
                )

            merge_rep = self._index.merge_segments_atomic(
                epoch_id=request.target_epoch_id,
                config_hash=new_cfg_hash,
            )
            self._revoker.capture_snapshot(request.target_epoch_id)
            tomb_json = self._revoker.serialize_tombstones()
            final_cfg_hash = compute_config_hash(
                epoch_id=request.target_epoch_id,
                policy=merged_policy,
                segment_digest=merge_rep.segment_digest,
                tombstone_json=tomb_json,
            )
            policy_json = json.dumps(merged_policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            commit = self._wal.commit_epoch_transition(
                expected_version=request.expected_version,
                target_epoch_id=request.target_epoch_id,
                new_config_hash=final_cfg_hash,
                segment_digest=merge_rep.segment_digest,
                tombstone_json=tomb_json,
                policy_json=policy_json,
                save_snapshot=True,
            )
            if not commit.committed:
                self._index.restore_epoch_snapshot(head.epoch_id, head.config_hash)
                self._revoker.restore_snapshot(head.epoch_id)
                return EpochTransitionResult(
                    accepted=False,
                    status_code=commit.status_code,
                    epoch=self.current_epoch(),
                    invalidations=(),
                    detail=commit.detail,
                )

            self._policy = merged_policy
            self._revoker.update_tier_thresholds(merged_policy.get("purity_tier_limits_ppt"))
            acks = self._broadcast_invalidation(commit.state.epoch_id, commit.state.config_hash)
            entry = self._ledger.append_event(
                event_kind="EPOCH_ADVANCE",
                epoch_id=commit.state.epoch_id,
                epoch_version=commit.state.epoch_version,
                config_hash=commit.state.config_hash,
                actor=request.actor,
                reason=request.reason,
                payload={
                    "active_slots": merge_rep.active_slots,
                    "segment_digest": merge_rep.segment_digest,
                    "tombstones": len(self._revoker.active_tombstones()),
                },
            )
            self._wal.persist_ledger_entry(
                seq_no=entry.seq_no,
                event_kind=entry.event_kind,
                epoch_id=entry.epoch_id,
                epoch_version=entry.epoch_version,
                config_hash=entry.config_hash,
                actor=entry.actor,
                reason=entry.reason,
                payload=entry.payload,
                prev_hash=entry.prev_hash,
                entry_hash=entry.entry_hash,
                recorded_ts=entry.recorded_ts,
            )
            return EpochTransitionResult(
                accepted=True,
                status_code="EPOCH_SWITCHED",
                epoch=self.current_epoch(),
                invalidations=acks,
            )

    def rollback_epoch(self, request: EpochRollbackRequest) -> EpochTransitionResult:
        with self._lock:
            snap = self._wal.read_snapshot(request.target_epoch_id)
            if snap is None:
                return EpochTransitionResult(
                    accepted=False,
                    status_code="EPOCH_SNAPSHOT_NOT_FOUND",
                    epoch=self.current_epoch(),
                    invalidations=(),
                    detail=f"no snapshot found for '{request.target_epoch_id}'",
                )

            target_cfg_hash = str(snap["config_hash"])
            target_seg_digest = str(snap["segment_digest"])
            target_tomb_json = str(snap["tombstone_json"])
            target_policy_json = str(snap["policy_json"])

            commit = self._wal.commit_epoch_transition(
                expected_version=request.expected_version,
                target_epoch_id=request.target_epoch_id,
                new_config_hash=target_cfg_hash,
                segment_digest=target_seg_digest,
                tombstone_json=target_tomb_json,
                policy_json=target_policy_json,
                save_snapshot=False,
            )
            if not commit.committed:
                return EpochTransitionResult(
                    accepted=False,
                    status_code=commit.status_code,
                    epoch=self.current_epoch(),
                    invalidations=(),
                    detail=commit.detail,
                )

            self._revoker.restore_from_serialized(request.target_epoch_id, target_tomb_json)
            index_snapshot_restored = self._index.restore_epoch_snapshot(
                request.target_epoch_id, target_cfg_hash
            )
            if target_policy_json and target_policy_json != "{}":
                self._policy = json.loads(target_policy_json)

            # Existing slots' receipts and search must reflect the rolled-back
            # limits. When the target index snapshot is still in memory (same
            # process) restoring it is enough; after a restart the in-memory
            # history is empty, so rebuild the tier postings from the
            # persisted receipt aggregates under the restored policy.
            self._revoker.update_tier_thresholds(self._policy.get("purity_tier_limits_ppt"))
            if self._slot_registry is not None:
                if index_snapshot_restored:
                    self._slot_registry.apply_policy(self._policy)
                else:
                    self._slot_registry.apply_policy(
                        self._policy,
                        stage_index=self._index,
                        epoch_id=request.target_epoch_id,
                    )
                    self._index.merge_segments_atomic(
                        epoch_id=request.target_epoch_id,
                        config_hash=target_cfg_hash,
                    )

            acks = self._broadcast_invalidation(commit.state.epoch_id, commit.state.config_hash)
            entry = self._ledger.append_event(
                event_kind="EPOCH_ROLLBACK",
                epoch_id=commit.state.epoch_id,
                epoch_version=commit.state.epoch_version,
                config_hash=commit.state.config_hash,
                actor=request.actor,
                reason=request.reason,
                payload={
                    "restored_epoch": request.target_epoch_id,
                    "segment_digest": target_seg_digest,
                    "tombstones": len(self._revoker.active_tombstones()),
                },
            )
            self._wal.persist_ledger_entry(
                seq_no=entry.seq_no,
                event_kind=entry.event_kind,
                epoch_id=entry.epoch_id,
                epoch_version=entry.epoch_version,
                config_hash=entry.config_hash,
                actor=entry.actor,
                reason=entry.reason,
                payload=entry.payload,
                prev_hash=entry.prev_hash,
                entry_hash=entry.entry_hash,
                recorded_ts=entry.recorded_ts,
            )
            return EpochTransitionResult(
                accepted=True,
                status_code="EPOCH_ROLLED_BACK",
                epoch=self.current_epoch(),
                invalidations=acks,
            )
