from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from clean_barrel_index.drum_purity_scorer.contracts import TankerFeatureRow
from clean_barrel_index.drum_purity_scorer.service import DrumPurityScorerService
from clean_barrel_index.fill_berth_search.contracts import BerthSearchQuery
from clean_barrel_index.fill_berth_search.service import FillBerthSearchService
from clean_barrel_index.leach_abort_revoker.service import LeachAbortRevokerService
from clean_barrel_index.ppt_grade_slot_idx.service import PptGradeSlotIndexService
from clean_barrel_index.tanker_delta_intake.service import (
    TankerDeltaIntakeService,
    parse_utc_timestamp,
)
from clean_barrel_index.tanker_epoch_vault.contracts import (
    EpochRollbackRequest,
    EpochSwitchRequest,
)
from clean_barrel_index.tanker_epoch_vault.service import TankerEpochVaultService
from clean_barrel_index.tanker_quality_eval.service import TankerQualityEvalService
from clean_barrel_index.tanker_slot_receipt import (
    CleanlinessGradingEngine,
    SlotReceiptService,
)
from clean_barrel_index.tanker_wal_store import TankerWalStore
from clean_barrel_index.ultrapure_index_ledger.service import UltrapureIndexLedgerService


def resolve_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class CleanBarrelPipeline:
    """Top-level orchestrator wiring all 8 domain services and SQLite WAL state."""

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
        export_dir: str | Path | None = None,
        bootstrap_seed: bool = True,
    ) -> None:
        root = resolve_project_root()
        resolved_policy = Path(policy_path) if policy_path else Path(
            os.environ.get("CLEAN_BARREL_POLICY_PATH", str(root / "configs" / "tanker_policy.json"))
        )
        resolved_seed = Path(seed_path) if seed_path else Path(
            os.environ.get("CLEAN_BARREL_SEED_PATH", str(root / "configs" / "ppt_fleet_seed.json"))
        )
        self.export_dir = Path(export_dir) if export_dir else Path(
            os.environ.get("CLEAN_BARREL_EXPORT_DIR", "/tmp/clean_barrel_exports")
        )
        self.policy: dict[str, Any] = _load_json(resolved_policy) if resolved_policy.is_file() else {}
        self.seed_doc: dict[str, Any] = _load_json(resolved_seed) if resolved_seed.is_file() else {}

        wal_target = db_path if db_path is not None else os.environ.get(
            "CLEAN_BARREL_DB_PATH", "/tmp/clean_barrel_index.sqlite"
        )
        self.wal = TankerWalStore(wal_target, initial_epoch="epoch-init-000", initial_config_hash="init")
        self._restore_effective_policy_from_wal()

        self.intake = TankerDeltaIntakeService(
            grade_alias_pairs=self.policy.get("grade_alias_pairs", ()),
            chemical_alias_pairs=self.policy.get("chemical_alias_pairs", ()),
        )
        self.index = PptGradeSlotIndexService(
            initial_epoch="epoch-init-000",
            initial_config_hash="init",
        )
        self.revoker = LeachAbortRevokerService(
            tier_thresholds=self.policy.get("purity_tier_limits_ppt"),
            initial_epoch="epoch-init-000",
        )
        self.search_svc = FillBerthSearchService(
            index_service=self.index,
            revoker_service=self.revoker,
            initial_epoch="epoch-init-000",
            initial_config_hash="init",
        )
        self.scorer = DrumPurityScorerService(eps=float(self.policy.get("welford_eps", 1e-8)))
        self.ledger = UltrapureIndexLedgerService(
            initial_epoch="epoch-init-000",
            initial_config_hash="init",
        )
        self.vault = TankerEpochVaultService(
            wal_store=self.wal,
            index_service=self.index,
            revoker_service=self.revoker,
            search_service=self.search_svc,
            ledger_service=self.ledger,
            policy=self.policy,
        )
        self.evaluator = TankerQualityEvalService()
        self.sample_dir = root / "sample_data"

        self.grading_engine = CleanlinessGradingEngine()
        self.receipts = SlotReceiptService(
            self.wal,
            policy_provider=self.vault.current_policy,
            grading_engine=self.grading_engine,
        )
        self.vault.attach_slot_registry(self.receipts)
        # Rebuild the inverted tier postings from persisted receipts so a
        # restarted service serves the recheck-corrected assessed grades.
        head_state = self.vault.current_epoch()
        self._restored_slot_count = self.receipts.restore_into_index(
            self.index,
            epoch_id=head_state.epoch_id,
            config_hash=head_state.config_hash,
        )
        # Align the downstream query services' generation labels/caches with
        # the persisted head (the epoch broadcast never ran in this process).
        self.search_svc.invalidate_for_config(head_state.epoch_id, head_state.config_hash)
        self.ledger.invalidate_for_config(head_state.epoch_id, head_state.config_hash)

        if bootstrap_seed and self.seed_doc.get("seed_slots"):
            self._bootstrap_seed_fleet()

    def _restore_effective_policy_from_wal(self) -> None:
        """Adopt the policy JSON frozen in the current epoch snapshot.

        A limit switch/rollback is persisted in ``epoch_snapshots``; after a
        process restart the file policy alone would be stale, so the grading
        engine and epoch vault must start from the last committed policy.
        """
        try:
            head = self.wal.read_head()
            snapshot = self.wal.read_snapshot(head.epoch_id)
        except Exception:
            return
        if not snapshot:
            return
        policy_raw = str(snapshot.get("policy_json") or "")
        if not policy_raw or policy_raw == "{}":
            return
        try:
            restored = json.loads(policy_raw)
        except json.JSONDecodeError:
            return
        if isinstance(restored, dict) and restored.get("purity_tier_limits_ppt"):
            self.policy = restored

    def effective_policy(self) -> dict[str, Any]:
        return self.vault.current_policy()

    def _bootstrap_seed_fleet(self) -> None:
        prepared = self.receipts.prepare_records(self.seed_doc["seed_slots"])
        outcome = self.intake.ingest_batch(prepared.records)
        outcome.rejected.extend(prepared.pre_rejections)
        applied = self.receipts.apply_accepted(
            outcome.accepted, prepared.origins, policy=self.policy
        )
        self.index.stage_delta_slots(applied.stage_slots, segment_id="seed-base")
        head = self.vault.current_epoch()
        seed_epoch = str(self.seed_doc.get("default_epoch_id", "epoch-seed-001"))
        self.vault.advance_epoch(
            EpochSwitchRequest(
                target_epoch_id=seed_epoch,
                expected_version=head.epoch_version,
                actor="bootstrap",
                reason="INITIAL_FLEET_SEED",
            )
        )

    def ingest_deltas(self, records: list[dict[str, Any]], *, publish_epoch_id: str | None = None) -> dict[str, Any]:
        prepared = self.receipts.prepare_records(records)
        outcome = self.intake.ingest_batch(prepared.records)
        outcome.rejected.extend(prepared.pre_rejections)

        policy = self.vault.current_policy()
        apply_result = self.receipts.apply_accepted(
            outcome.accepted,
            prepared.origins,
            policy=policy,
            config_hash=self.vault.current_epoch().config_hash,
        )
        staged = self.index.stage_delta_slots(apply_result.stage_slots, segment_id="delta-stream")
        result: dict[str, Any] = {
            "intake": outcome.summary(),
            "staged_count": staged,
            "receipts": [receipt.to_dict() for receipt in apply_result.receipts],
            "receipt_count": len(apply_result.receipts),
            "receipt_gate": apply_result.status_counts(),
            "applied_slot_ids": [
                outcome_item.receipt.slot_id
                for outcome_item in apply_result.outcomes
                if outcome_item.status_code == "APPLIED" and outcome_item.receipt is not None
            ],
        }
        if publish_epoch_id:
            head = self.vault.current_epoch()
            trans = self.vault.advance_epoch(
                EpochSwitchRequest(
                    target_epoch_id=publish_epoch_id,
                    expected_version=head.epoch_version,
                    actor="delta-ingestor",
                    reason="DELTA_STREAM_PUBLISH",
                )
            )
            result["epoch_transition"] = trans.to_dict()
        else:
            merge_rep = self.index.merge_segments_atomic()
            result["merge_report"] = {
                "epoch_id": merge_rep.epoch_id,
                "active_slots": merge_rep.active_slots,
                "segment_digest": merge_rep.segment_digest,
            }
        return result

    def query_slot_receipt(self, slot_id: str) -> dict[str, Any] | None:
        return self.receipts.get_slot_view(slot_id, epoch_record=self.vault.current_epoch())

    def list_slot_receipts(
        self,
        *,
        slot_id: str | None = None,
        tanker_id: str | None = None,
    ) -> dict[str, Any]:
        epoch = self.vault.current_epoch()
        if slot_id:
            view = self.receipts.get_slot_view(slot_id, epoch_record=epoch)
            return {"count": 1 if view is not None else 0, "slot": view}
        views = self.receipts.list_slot_views(tanker_id=tanker_id, epoch_record=epoch)
        return {
            "count": len(views),
            "epoch_id": epoch.epoch_id,
            "config_hash": epoch.config_hash,
            "receipts": views,
        }

    def query_slot_receipts_batch(self, slot_ids: list[str]) -> dict[str, Any]:
        epoch = self.vault.current_epoch()
        views = self.receipts.query_slots_batch(slot_ids)
        for view in views:
            view["epoch_id"] = epoch.epoch_id
            view["config_hash"] = epoch.config_hash
        return {"count": len(views), "receipts": views}

    def revoke_leach_alerts(
        self,
        alerts: list[dict[str, Any]],
        *,
        epoch_id: str | None = None,
        force_revoke: bool = False,
    ) -> dict[str, Any]:
        tombstones = []
        passed = []
        for raw in alerts:
            tier = self.intake.canonicalize_grade(str(raw.get("purity_grade", "")))
            stone = self.revoker.evaluate_raw_alert(
                raw,
                canonical_tier=tier,
                epoch_id=epoch_id,
                force_revoke=force_revoke,
            )
            if stone is not None:
                tombstones.append(stone.to_dict())
            else:
                passed.append(str(raw.get("alert_id", "")))

        if tombstones:
            head = self.vault.current_epoch()
            target_ep = epoch_id or f"{head.epoch_id}-rev-{head.epoch_version + 1}"
            trans = self.vault.advance_epoch(
                EpochSwitchRequest(
                    target_epoch_id=target_ep,
                    expected_version=head.epoch_version,
                    actor="icpms-revoker",
                    reason="TRACE_METAL_LEACH_REVOCATION",
                )
            )
            transition_dict = trans.to_dict()
        else:
            transition_dict = None
        return {
            "revoked_count": len(tombstones),
            "tombstones": tombstones,
            "routine_passed_alerts": passed,
            "epoch_transition": transition_dict,
        }

    def search_and_score(
        self,
        *,
        grade: str,
        chemical: str,
        diss_valve: str,
        berth_hub: str = "",
        tags: list[str] | tuple[str, ...] = ("n2_blanket_ok",),
        window_start: str | None = None,
        window_end: str | None = None,
        strict_tier: bool = False,
        top_k: int = 10,
    ) -> dict[str, Any]:
        canon_tier = self.intake.canonicalize_grade(grade)
        canon_chem = self.intake.canonicalize_chemical(chemical)
        start_ts = parse_utc_timestamp(window_start) if window_start else None
        end_ts = parse_utc_timestamp(window_end) if window_end else None

        weights = self.policy.get("channel_weights") or {}
        query = BerthSearchQuery(
            purity_tier=canon_tier,
            chemical_service=canon_chem,
            diss_valve=diss_valve.strip(),
            berth_hub=berth_hub.strip(),
            desired_tags=tuple(tags),
            window_start_ts=start_ts,
            window_end_ts=end_ts,
            strict_tier=strict_tier,
            top_k=top_k,
            rrf_k=int(self.policy.get("rrf_k", 60)),
            inverted_weight=float(weights.get("inverted_purity", 1.15)),
            telemetry_weight=float(weights.get("telemetry_sparse", 0.85)),
        )
        search_out = self.search_svc.search(query)
        score_out = self.scorer.score_search_candidates(search_out.candidates)
        return {
            "epoch_id": search_out.epoch_id,
            "config_hash": search_out.config_hash,
            "cache_hit": search_out.cache_hit,
            "canonical_grade": canon_tier,
            "canonical_chemical": canon_chem,
            "revoked_filtered_ids": search_out.revoked_filtered_ids,
            "candidates": [c.to_dict() for c in search_out.candidates],
            "purity_scoring": score_out.to_dict(),
        }

    def run_demo(self) -> dict[str, Any]:
        dirty_doc = _load_json(self.sample_dir / "tanker_delta_stream_dirty.json")
        alerts_doc = _load_json(self.sample_dir / "leach_exceedance_alerts.json")
        eval_doc = _load_json(self.sample_dir / "berth_eval_queries_mixed.json")

        seed_epoch = self.vault.current_epoch().epoch_id
        delta_res = self.ingest_deltas(dirty_doc["records"], publish_epoch_id="epoch-20261206-002")
        before_revoke = self.search_and_score(
            grade="G5",
            chemical="HF-49-EL",
            diss_valve="DISS_632",
            berth_hub="FAB12-BAY-A1",
            window_start="2026-12-06T10:00:00Z",
            window_end="2026-12-06T12:00:00Z",
        )
        revoke_res = self.revoke_leach_alerts(alerts_doc["alerts"], epoch_id="epoch-20261206-003")
        after_revoke = self.search_and_score(
            grade="G5",
            chemical="HF-49-EL",
            diss_valve="DISS_632",
            berth_hub="FAB12-BAY-A1",
            window_start="2026-12-06T10:00:00Z",
            window_end="2026-12-06T12:00:00Z",
        )

        cur = self.vault.current_epoch()
        rollback_res = self.vault.rollback_epoch(
            EpochRollbackRequest(
                target_epoch_id=seed_epoch,
                expected_version=cur.epoch_version,
                actor="demo-runner",
                reason="ROLLBACK_TO_CLEAN_SEED_EPOCH",
            )
        )
        export_res = self.ledger.export_json_atomic(self.export_dir / "demo_ledger.json")
        eval_res = self.evaluator.evaluate_suite(eval_doc["queries"], k=int(eval_doc.get("k", 5)))
        return {
            "status": "DEMO_OK",
            "delta_ingest": delta_res,
            "search_before_revoke": before_revoke,
            "leach_revocation": revoke_res,
            "search_after_revoke": after_revoke,
            "rollback": rollback_res.to_dict(),
            "ledger_summary": self.ledger.summarize(),
            "ledger_export": export_res.to_dict(),
            "quality_eval": eval_res.to_dict(),
        }

    def run_degraded_demo(self, blocker_path: Path | None = None) -> dict[str, Any]:
        dirty_doc = _load_json(self.sample_dir / "tanker_delta_stream_dirty.json")
        intake_res = self.intake.ingest_batch(dirty_doc["records"], respect_seq_watermark=False)

        # Simulate unwritable path blocked by a regular file.
        if blocker_path is None:
            blocker_path = Path("/tmp/clean_barrel_blocker_file")
        blocker_path.parent.mkdir(parents=True, exist_ok=True)
        blocker_path.write_text("regular-file-blocker", encoding="utf-8")

        degraded_wal = TankerWalStore(blocker_path / "nested.sqlite", initial_epoch="epoch-deg-1")
        degraded_export = self.ledger.export_json_atomic(blocker_path / "nested_ledger.json")

        head = self.vault.current_epoch()
        stale_attempt = self.vault.advance_epoch(
            EpochSwitchRequest(
                target_epoch_id="epoch-stale-rejected",
                expected_version=max(0, head.epoch_version - 1),
                actor="stale-client",
                reason="STALE_COMMIT_CHECK",
            )
        )

        # Zero-variance and high-offset Welford numerical safety check.
        const_rows = [
            TankerFeatureRow("S1", "T1", 100000.0, 200000.0, 40.0, 5.0, 0.02),
            TankerFeatureRow("S2", "T2", 100000.0, 200000.0, 40.0, 5.0, 0.02),
        ]
        zero_var_score = self.scorer.score_single_request(const_rows)

        return {
            "status": "DEGRADED_VERIFIED",
            "rejected_dirty_records": intake_res.summary(),
            "wal_degraded_mode": degraded_wal.degraded_mode,
            "wal_degraded_reason": degraded_wal.degraded_reason,
            "export_degraded": degraded_export.degraded,
            "export_status": degraded_export.status,
            "stale_version_rejected": not stale_attempt.accepted,
            "stale_status_code": stale_attempt.status_code,
            "zero_variance_scoring_finite": all(
                item.readiness_prob == 0.5 for item in zero_var_score.scored
            ),
        }

    def close(self) -> None:
        self.wal.close()
