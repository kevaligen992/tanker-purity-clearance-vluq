"""Slot inbound receipts with exact cleanliness grading and revision fencing.

Responsibilities
----------------
* Turn inbound delta records (full original inspections and partial
  re-inspections correcting a single criterion) into immutable receipts that
  carry the assessed cleanliness grade against the *currently effective*
  policy limits.
* Merge a partial recheck onto the latest authoritative full/merged state,
  keeping per-criterion evidence provenance so the release basis is auditable.
* Enforce a durable per-slot revision fence backed by the SQLite WAL store:
  a late original record (older revision) or a retried record (same revision)
  can never replace a grade already corrected by a re-inspection, including
  across service restarts.
* Re-grade every persisted slot when limits are switched or rolled back and
  re-stage the assessed tiers into the inverted index.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import json
import threading
import time
from typing import Any, Callable, Iterable

from clean_barrel_index.tanker_delta_intake.contracts import (
    NormalizedTankerSlot,
    SlotDeltaRecord,
)
from clean_barrel_index.tanker_delta_intake.contracts import IntakeRejectedItem
from clean_barrel_index.tanker_slot_receipt.contracts import (
    BELOW_MIN_GRADE_TIER,
    CRITERION_KEYS,
    REPORT_FULL,
    REPORT_PARTIAL_RECHECK,
    ApplyOutcome,
    GradeAssessment,
    ReceiptBatchResult,
    ReportOrigin,
    SlotReceipt,
    normalize_report_kind,
)
from clean_barrel_index.tanker_slot_receipt.grading import CleanlinessGradingEngine
from clean_barrel_index.tanker_wal_store import TankerWalStore

STATUS_APPLIED = "APPLIED"
STATUS_IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"
STATUS_STALE_LATE = "STALE_LATE_RECORD"
STATUS_REVISION_CONFLICT = "REVISION_CONFLICT"
STATUS_BASELINE_MISSING = "PARTIAL_RECHECK_WITHOUT_BASELINE"

_PARTIAL_CRITERION_ALIASES: dict[str, str] = {
    "single_ion": "single_ion",
    "single": "single_ion",
    "single_ion_ppt": "single_ion",
    "max_single_ion": "single_ion",
    "max_single_ion_ppt": "single_ion",
    "na": "single_ion",
    "total_ions": "total_ions",
    "total": "total_ions",
    "total_ions_ppt": "total_ions",
    "total_metals": "total_ions",
    "particle": "particle",
    "particles": "particle",
    "particle_005um": "particle",
    "particle_005": "particle",
}


def canonical_json_hash(payload: Any) -> str:
    raw = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class PreparedBatch:
    records: list[SlotDeltaRecord] = field(default_factory=list)
    origins: dict[tuple[str, int], ReportOrigin] = field(default_factory=dict)
    pre_rejections: list[IntakeRejectedItem] = field(default_factory=list)


class SlotReceiptService:
    """Persistent receipt ledger + revision fence + policy re-grading."""

    def __init__(
        self,
        wal_store: TankerWalStore,
        *,
        policy_provider: Callable[[], dict[str, Any]],
        grading_engine: CleanlinessGradingEngine | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._wal = wal_store
        self._policy_provider = policy_provider
        self._engine = grading_engine or CleanlinessGradingEngine()
        self._clock = clock
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Record preparation: partial recheck merging
    # ------------------------------------------------------------------
    @staticmethod
    def _raw_mapping(item: dict[str, Any] | SlotDeltaRecord) -> dict[str, Any]:
        if isinstance(item, SlotDeltaRecord):
            return {name: getattr(item, name) for name in SlotDeltaRecord.__dataclass_fields__}
        return dict(item)

    @staticmethod
    def _revision_of(raw: dict[str, Any]) -> int:
        value = raw.get("delta_seq")
        if value is None:
            value = raw.get("revision", raw.get("report_revision", 1))
        try:
            return int(value)
        except (TypeError, ValueError):
            return 1

    @staticmethod
    def _extract_partial_overrides(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Extract corrected criterion patches from a partial recheck payload."""
        patches: dict[str, dict[str, Any]] = {}

        def put_single(value: Any, unit: Any) -> None:
            if value is None:
                return
            if isinstance(value, str) and not value.strip():
                return
            unit_text = str(unit or "ppt").strip() or "ppt"
            patches["single_ion"] = {"ion_value": value, "ion_unit": unit_text}

        def put_total(value: Any, unit: Any) -> None:
            if value is None:
                return
            if isinstance(value, str) and not value.strip():
                return
            unit_text = str(unit or "ppt").strip() or "ppt"
            patches["total_ions"] = {"total_ions_value": value, "total_ions_unit": unit_text}

        def put_particle(value: Any) -> None:
            if value is None:
                return
            patches["particle"] = {"particle_005um": value}

        put_single(raw.get("ion_value"), raw.get("ion_unit"))
        if raw.get("single_ion_value") is not None:
            put_single(raw.get("single_ion_value"), raw.get("single_ion_unit", "ppt"))
        if raw.get("max_single_ion_ppt") is not None:
            put_single(raw.get("max_single_ion_ppt"), "ppt")

        put_total(raw.get("total_ions_value"), raw.get("total_ions_unit"))
        if raw.get("total_ions_ppt") is not None:
            put_total(raw.get("total_ions_ppt"), "ppt")

        if "particle_005um" in raw and raw.get("particle_005um") is not None:
            put_particle(raw.get("particle_005um"))
        elif raw.get("particle") is not None:
            put_particle(raw.get("particle"))

        # Alternative measurement container: {"readings"|"measurements": {...}}.
        readings = raw.get("readings") or raw.get("measurements")
        if isinstance(readings, dict):
            for reading_key, reading_value in readings.items():
                criterion = _PARTIAL_CRITERION_ALIASES.get(str(reading_key).strip().lower())
                if criterion == "single_ion":
                    put_single(reading_value, "ppt")
                elif criterion == "total_ions":
                    put_total(reading_value, "ppt")
                elif criterion == "particle":
                    put_particle(reading_value)

        corrections = raw.get("corrections")
        if isinstance(corrections, dict):
            iterable: Iterable[tuple[str, Any]] = corrections.items()
            for raw_key, spec in iterable:
                criterion = _PARTIAL_CRITERION_ALIASES.get(str(raw_key).strip().lower())
                if criterion is None:
                    continue
                SlotReceiptService._apply_correction_spec(
                    criterion, spec, put_single, put_total, put_particle
                )
        elif isinstance(corrections, list):
            for item in corrections:
                if not isinstance(item, dict):
                    continue
                raw_key = item.get("criterion") or item.get("field") or item.get("key") or item.get("name")
                criterion = _PARTIAL_CRITERION_ALIASES.get(str(raw_key).strip().lower()) if raw_key else None
                if criterion is None:
                    # Maybe the field name itself is the measurement key.
                    for candidate in ("ion_value", "total_ions_value", "particle_005um", "field"):
                        if candidate in item and candidate != "field":
                            criterion = {
                                "ion_value": "single_ion",
                                "total_ions_value": "total_ions",
                                "particle_005um": "particle",
                            }[candidate]
                            break
                if criterion is None:
                    continue
                spec = {
                    "value": item.get("value", item.get("actual", item.get("ion_value"))),
                    "unit": item.get("unit", item.get("ion_unit", "ppt")),
                    "particle_005um": item.get("particle_005um", item.get("count")),
                }
                SlotReceiptService._apply_correction_spec(
                    criterion, spec, put_single, put_total, put_particle
                )
        return patches

    @staticmethod
    def _apply_correction_spec(
        criterion: str,
        spec: Any,
        put_single: Callable[[Any, Any], None],
        put_total: Callable[[Any, Any], None],
        put_particle: Callable[[Any], None],
    ) -> None:
        if isinstance(spec, dict):
            value = spec.get("value", spec.get("actual", spec.get("ion_value")))
            unit = spec.get("unit", spec.get("ion_unit", "ppt"))
            particle_value = spec.get("particle_005um", spec.get("count"))
        else:
            value = spec
            unit = "ppt"
            particle_value = spec
        if criterion == "single_ion":
            put_single(value, unit)
        elif criterion == "total_ions":
            put_total(value, unit)
        else:
            put_particle(particle_value if isinstance(spec, dict) else spec)

    def prepare_records(self, records: Iterable[dict[str, Any] | SlotDeltaRecord]) -> PreparedBatch:
        prepared = PreparedBatch()
        for item in records:
            raw = self._raw_mapping(item)
            slot_id = str(raw.get("slot_id", "")).strip()
            revision = self._revision_of(raw)
            kind = normalize_report_kind(
                raw.get("report_kind")
                or raw.get("inspection_kind")
                or raw.get("inspection_type")
                or raw.get("report_type")
                or raw.get("kind")
                or raw.get("op_kind")
            )
            raw_hash = canonical_json_hash(raw)

            if kind == REPORT_PARTIAL_RECHECK:
                patches = self._extract_partial_overrides(raw)
                agg_row = self._wal.get_slot_aggregate(slot_id) if slot_id else None
                agg_doc = agg_row["aggregate"] if agg_row is not None else None
                if agg_doc is None:
                    prepared.pre_rejections.append(
                        IntakeRejectedItem(
                            slot_id=slot_id,
                            tanker_id=str(raw.get("tanker_id", "")).strip(),
                            delta_seq=revision,
                            reason_code=STATUS_BASELINE_MISSING,
                            detail=(
                                "partial recheck corrects one criterion but no full original "
                                "inspection receipt exists for this slot; wait for the full "
                                "report or ingest the original inspection first"
                            ),
                        )
                    )
                    continue

                base_raw = dict(agg_doc.get("effective_raw") or {})
                if not base_raw:
                    # Defensive fallback: rebuild a usable raw template from the stored slot.
                    stored_slot = agg_doc.get("slot") or {}
                    base_raw = {
                        key: stored_slot.get(key)
                        for key in (
                            "slot_id", "tanker_id", "container_type", "chemical_service",
                            "purity_grade", "diss_valve", "berth_hub", "window_start",
                            "window_end", "n2_blanket_kpa", "dew_point_c",
                            "particle_005um", "capacity_liters", "cycle_count", "telemetry_tags",
                        )
                    }
                    base_raw["purity_grade"] = stored_slot.get("declared_tier") or stored_slot.get("purity_tier")
                    base_raw["ion_value"] = stored_slot.get("single_ion_ppt_exact") or stored_slot.get("single_ion_ppt")
                    base_raw["ion_unit"] = "ppt"
                    base_raw["total_ions_value"] = (
                        stored_slot.get("total_ions_ppt_exact") or stored_slot.get("total_ions_ppt")
                    )
                    base_raw["total_ions_unit"] = "ppt"
                    start_ts = stored_slot.get("start_ts")
                    end_ts = stored_slot.get("end_ts")
                    if isinstance(start_ts, int) and isinstance(end_ts, int):
                        base_raw["window_start"] = time.strftime(
                            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(start_ts)
                        )
                        base_raw["window_end"] = time.strftime(
                            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(end_ts)
                        )

                merged_raw = dict(base_raw)
                for patch in patches.values():
                    merged_raw.update(patch)
                merged_raw["slot_id"] = slot_id
                merged_raw["delta_seq"] = revision
                merged_raw["report_kind"] = REPORT_PARTIAL_RECHECK
                merged_raw.setdefault("op_kind", "UPSERT")

                rec = SlotDeltaRecord.from_mapping(merged_raw)
                origin = ReportOrigin(
                    slot_id=slot_id,
                    revision=revision,
                    report_kind=REPORT_PARTIAL_RECHECK,
                    provided_criteria=tuple(patches.keys()),
                    raw_hash=raw_hash,
                    raw=raw,
                    merged_raw=merged_raw,
                )
            else:
                rec = SlotDeltaRecord.from_mapping(raw)
                origin = ReportOrigin(
                    slot_id=slot_id,
                    revision=revision,
                    report_kind=REPORT_FULL,
                    provided_criteria=CRITERION_KEYS,
                    raw_hash=raw_hash,
                    raw=raw,
                    merged_raw=dict(raw),
                )

            prepared.records.append(rec)
            prepared.origins[(slot_id, revision)] = origin
        return prepared

    # ------------------------------------------------------------------
    # Applying accepted normalized slots through the durable revision fence
    # ------------------------------------------------------------------
    def _policy(self, policy: dict[str, Any] | None) -> dict[str, Any]:
        return policy if policy is not None else self._policy_provider()

    def _idempotency_key(self, slot_id: str, revision: int, raw_hash: str) -> str:
        return f"{slot_id}|{revision}|{raw_hash[:24]}"

    def _persist_receipt(self, receipt: SlotReceipt, content_hash: str) -> None:
        payload = json.dumps(
            receipt.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        self._wal.insert_slot_receipt(
            receipt_id=receipt.receipt_id,
            slot_id=receipt.slot_id,
            revision=receipt.revision,
            report_kind=receipt.report_kind,
            idempotency_key=receipt.idempotency_key,
            status_code=receipt.status_code,
            content_hash=content_hash,
            receipt_json=payload,
            recorded_ts=receipt.recorded_ts,
        )

    @staticmethod
    def _enriched_stage_slot(slot: NormalizedTankerSlot, assessment: Any) -> NormalizedTankerSlot:
        assessed_tier = assessment.assessed_tier or BELOW_MIN_GRADE_TIER
        return replace(
            slot,
            purity_tier=assessed_tier,
            purity_rank=assessment.assessed_rank,
            declared_tier=slot.declared_tier or slot.purity_tier,
            grade_decision=assessment.grade_decision,
        )

    def _build_event_receipt(
        self,
        slot: NormalizedTankerSlot,
        origin: ReportOrigin,
        policy: dict[str, Any],
        limits: dict[str, Any],
        *,
        status_code: str,
        detail: str,
        now: int,
        sources: dict[str, dict[str, Any]],
    ) -> SlotReceipt:
        assessment = self._engine.assess_slot(
            slot, policy=policy, limits=limits, sources=sources
        )
        key = self._idempotency_key(slot.slot_id, slot.delta_seq, origin.raw_hash)
        receipt_id = "RCP-" + hashlib.sha256(
            f"{key}|{status_code}|{now}".encode("utf-8")
        ).hexdigest()[:16]
        return SlotReceipt(
            receipt_id=receipt_id,
            slot_id=slot.slot_id,
            tanker_id=slot.tanker_id,
            revision=slot.delta_seq,
            report_kind=origin.report_kind,
            idempotency_key=key,
            status_code=status_code,
            recorded_ts=now,
            declared_tier=slot.declared_tier or slot.purity_tier,
            assessed_tier=assessment.assessed_tier,
            release_status=assessment.release_status,
            release_tier=assessment.release_tier,
            grade_decision=assessment.grade_decision,
            assessment=assessment,
            criteria_provenance=dict(sources),
            merged_from_prior_report=origin.report_kind == REPORT_PARTIAL_RECHECK,
            detail=detail,
        )

    def apply_slot(
        self,
        slot: NormalizedTankerSlot,
        origin: ReportOrigin | None = None,
        *,
        policy: dict[str, Any] | None = None,
        config_hash: str = "",
    ) -> ApplyOutcome:
        # Resolve the effective policy BEFORE taking the receipt lock so the
        # lock ordering never nests receipt -> epoch-vault locks.
        effective_policy = self._policy(policy)
        limits = self._engine.effective_limits(effective_policy)
        with self._lock:
            policy = effective_policy
            if origin is None:
                origin = ReportOrigin(
                    slot_id=slot.slot_id,
                    revision=slot.delta_seq,
                    report_kind=slot.report_kind or REPORT_FULL,
                    provided_criteria=CRITERION_KEYS,
                    raw_hash=canonical_json_hash(slot.to_dict()),
                    raw=slot.to_dict(),
                    merged_raw=slot.to_dict(),
                )

            key = self._idempotency_key(slot.slot_id, slot.delta_seq, origin.raw_hash)
            existing = self._wal.get_slot_receipt_by_key(slot.slot_id, key)
            agg_row = self._wal.get_slot_aggregate(slot.slot_id)
            agg_doc = agg_row["aggregate"] if agg_row is not None else None
            now = int(self._clock())

            # 1) Late original / older revision: never revert the applied grade.
            if agg_doc is not None and slot.delta_seq < int(agg_doc["latest_revision"]):
                sources = dict(agg_doc.get("criteria_source") or {})
                receipt = self._build_event_receipt(
                    slot,
                    origin,
                    policy,
                    limits,
                    status_code=STATUS_STALE_LATE,
                    detail=(
                        f"late-arriving report revision {slot.delta_seq} is older than the "
                        f"applied revision {agg_doc['latest_revision']}; the recheck-corrected "
                        f"grade remains authoritative and the search index is unchanged"
                    ),
                    now=now,
                    sources=sources,
                )
                self._persist_receipt(receipt, origin.raw_hash)
                return ApplyOutcome(receipt=receipt, stage_slot=None, status_code=STATUS_STALE_LATE)

            # 2) Same revision: identical redelivery is an idempotent replay;
            #    conflicting payload at the same revision is refused.
            if agg_doc is not None and slot.delta_seq == int(agg_doc["latest_revision"]):
                if origin.raw_hash == agg_doc.get("applied_content_hash") or existing is not None:
                    if existing is not None:
                        receipt = SlotReceipt.from_dict(existing["receipt"])
                    else:
                        sources = dict(agg_doc.get("criteria_source") or {})
                        receipt = self._build_event_receipt(
                            slot,
                            origin,
                            policy,
                            limits,
                            status_code=STATUS_APPLIED,
                            detail="replayed revision reconstructed from persisted receipt",
                            now=now,
                            sources=sources,
                        )
                        self._persist_receipt(receipt, origin.raw_hash)
                    stage_slot = self._stage_slot_from_aggregate(agg_doc, policy)
                    return ApplyOutcome(
                        receipt=receipt,
                        stage_slot=stage_slot,
                        status_code=STATUS_IDEMPOTENT_REPLAY,
                    )
                receipt = self._build_event_receipt(
                    slot,
                    origin,
                    policy,
                    limits,
                    status_code=STATUS_REVISION_CONFLICT,
                    detail=(
                        f"revision {slot.delta_seq} already applied with different content; "
                        "a higher revision is required to correct the grade"
                    ),
                    now=now,
                    sources=dict(agg_doc.get("criteria_source") or {}),
                )
                self._persist_receipt(receipt, origin.raw_hash)
                return ApplyOutcome(receipt=receipt, stage_slot=None, status_code=STATUS_REVISION_CONFLICT)

            # 3) Newer revision (or first report for the slot): apply.
            if origin.report_kind == REPORT_PARTIAL_RECHECK and agg_doc is not None:
                sources: dict[str, dict[str, Any]] = {
                    key_name: dict(src)
                    for key_name, src in (agg_doc.get("criteria_source") or {}).items()
                }
                for criterion in origin.provided_criteria:
                    sources[criterion] = {
                        "revision": slot.delta_seq,
                        "report_kind": REPORT_PARTIAL_RECHECK,
                    }
                merged_from_prior = True
            else:
                sources = {
                    criterion: {
                        "revision": slot.delta_seq,
                        "report_kind": origin.report_kind,
                    }
                    for criterion in CRITERION_KEYS
                }
                merged_from_prior = origin.report_kind == REPORT_PARTIAL_RECHECK

            assessment = self._engine.assess_slot(
                slot,
                policy=policy,
                limits=limits,
                config_hash=config_hash,
                sources=sources,
            )
            receipt_id = "RCP-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
            receipt = SlotReceipt(
                receipt_id=receipt_id,
                slot_id=slot.slot_id,
                tanker_id=slot.tanker_id,
                revision=slot.delta_seq,
                report_kind=origin.report_kind,
                idempotency_key=key,
                status_code=STATUS_APPLIED,
                recorded_ts=now,
                declared_tier=slot.declared_tier or slot.purity_tier,
                assessed_tier=assessment.assessed_tier,
                release_status=assessment.release_status,
                release_tier=assessment.release_tier,
                grade_decision=assessment.grade_decision,
                assessment=assessment,
                criteria_provenance=sources,
                merged_from_prior_report=merged_from_prior,
                detail="",
            )
            self._persist_receipt(receipt, origin.raw_hash)

            aggregate_doc = {
                "slot": slot.to_dict(),
                "effective_raw": origin.merged_raw or origin.raw,
                "readings": {
                    "single_ion_ppt": slot.single_ion_ppt_exact
                    or format(slot.single_ion_ppt, "g"),
                    "total_ions_ppt": slot.total_ions_ppt_exact
                    or format(slot.total_ions_ppt, "g"),
                    "particle_005um": slot.particle_005um,
                },
                "criteria_source": sources,
                "declared_tier": slot.declared_tier or slot.purity_tier,
                "latest_revision": slot.delta_seq,
                "applied_content_hash": origin.raw_hash,
                "latest_receipt_id": receipt_id,
            }
            self._wal.upsert_slot_aggregate(
                slot_id=slot.slot_id,
                latest_revision=slot.delta_seq,
                latest_receipt_id=receipt_id,
                applied_content_hash=origin.raw_hash,
                aggregate_json=json.dumps(
                    aggregate_doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ),
                updated_ts=now,
            )
            return ApplyOutcome(
                receipt=receipt,
                stage_slot=self._enriched_stage_slot(slot, assessment),
                status_code=STATUS_APPLIED,
            )

    def apply_accepted(
        self,
        slots: Iterable[NormalizedTankerSlot],
        origins: dict[tuple[str, int], ReportOrigin] | None = None,
        *,
        policy: dict[str, Any] | None = None,
        config_hash: str = "",
    ) -> ReceiptBatchResult:
        result = ReceiptBatchResult()
        origins = origins or {}
        for slot in slots:
            origin = origins.get((slot.slot_id, slot.delta_seq))
            outcome = self.apply_slot(
                slot, origin, policy=policy, config_hash=config_hash
            )
            result.outcomes.append(outcome)
            if outcome.receipt is not None:
                result.receipts.append(outcome.receipt)
            if outcome.stage_slot is not None:
                result.stage_slots.append(outcome.stage_slot)
        return result

    def _assess_aggregate(
        self, agg_doc: dict[str, Any], policy: dict[str, Any]
    ) -> GradeAssessment:
        stored = agg_doc.get("slot") or {}
        readings = agg_doc.get("readings") or {}
        return self._engine.assess(
            single_ion_ppt=readings.get(
                "single_ion_ppt",
                stored.get("single_ion_ppt_exact") or stored.get("single_ion_ppt", 0.0),
            ),
            total_ions_ppt=readings.get(
                "total_ions_ppt",
                stored.get("total_ions_ppt_exact") or stored.get("total_ions_ppt", 0.0),
            ),
            particle_005um=readings.get("particle_005um", stored.get("particle_005um", 0)),
            policy=policy,
            declared_tier=agg_doc.get("declared_tier") or stored.get("declared_tier")
            or stored.get("purity_tier"),
            sources=agg_doc.get("criteria_source"),
        )

    def _stage_slot_from_aggregate(
        self, agg_doc: dict[str, Any], policy: dict[str, Any]
    ) -> NormalizedTankerSlot:
        base = NormalizedTankerSlot.from_dict(agg_doc["slot"])
        assessment = self._assess_aggregate(agg_doc, policy)
        return self._enriched_stage_slot(base, assessment)

    # ------------------------------------------------------------------
    # Policy changes and restart recovery
    # ------------------------------------------------------------------
    def apply_policy(
        self,
        policy: dict[str, Any] | None = None,
        *,
        stage_index: Any | None = None,
        epoch_id: str = "",
    ) -> list[NormalizedTankerSlot]:
        """Re-grade every persisted slot under ``policy`` and optionally re-stage.

        The returned slots carry the assessed tier for the effective limits and
        are ready to be fed to ``PptGradeSlotIndexService.stage_delta_slots``
        before the atomic segment merge of an epoch transition.
        """
        effective_policy = self._policy(policy)
        with self._lock:
            staged: list[NormalizedTankerSlot] = []
            for row in self._wal.list_slot_aggregates():
                agg_doc = row["aggregate"]
                base = NormalizedTankerSlot.from_dict(agg_doc["slot"])
                assessment = self._assess_aggregate(agg_doc, effective_policy)
                staged.append(self._enriched_stage_slot(base, assessment))
            if stage_index is not None and staged:
                stage_index.stage_delta_slots(
                    staged, segment_id=f"policy-regrade-{epoch_id or 'current'}"
                )
            return staged

    def restore_into_index(
        self,
        index_service: Any,
        *,
        epoch_id: str = "",
        config_hash: str = "",
    ) -> int:
        """Rebuild the in-memory inverted index from persisted receipts.

        Stages the re-graded postings and immediately performs an atomic
        merge so a freshly restarted service serves the corrected grades
        without requiring a new epoch transition or ingest.
        """
        staged = self.apply_policy(stage_index=index_service, epoch_id="restart-restore")
        if staged:
            index_service.merge_segments_atomic(
                epoch_id=epoch_id or None,
                config_hash=config_hash or None,
            )
        return len(staged)

    # ------------------------------------------------------------------
    # Dispatch queries
    # ------------------------------------------------------------------
    def get_slot_view(
        self,
        slot_id: str,
        *,
        epoch_record: Any | None = None,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        row = self._wal.get_slot_aggregate(slot_id)
        if row is None:
            return None
        agg_doc = row["aggregate"]
        effective_policy = self._policy(policy)
        assessment = self._assess_aggregate(agg_doc, effective_policy)
        event_rows = self._wal.list_slot_receipts(slot_id)
        events = [entry["receipt"] for entry in event_rows]
        latest_id = agg_doc.get("latest_receipt_id")
        latest_event = next(
            (event for event in events if event.get("receipt_id") == latest_id),
            events[-1] if events else None,
        )
        epoch_dict = epoch_record.to_dict() if epoch_record is not None else {}
        latest_projection: dict[str, Any] | None = None
        if latest_event is not None:
            latest_projection = dict(latest_event)
            latest_projection["current_grading"] = assessment.to_dict()
            latest_projection["current_assessed_tier"] = assessment.assessed_tier
            latest_projection["current_release_tier"] = assessment.release_tier

        return {
            "found": True,
            "slot_id": slot_id,
            "tanker_id": (agg_doc.get("slot") or {}).get("tanker_id", ""),
            "latest_revision": int(row["latest_revision"]),
            "declared_tier": agg_doc.get("declared_tier")
            or (agg_doc.get("slot") or {}).get("purity_tier"),
            "epoch_id": epoch_dict.get("epoch_id"),
            "epoch_version": epoch_dict.get("epoch_version"),
            "config_hash": epoch_dict.get("config_hash"),
            "policy_version": effective_policy.get("policy_version", ""),
            "grading": assessment.to_dict(),
            "assessed_tier": assessment.assessed_tier,
            "cleanliness_tier": assessment.assessed_tier,
            "graded_tier": assessment.assessed_tier,
            "grade_decision": assessment.grade_decision,
            "released": assessment.released,
            "release_status": assessment.release_status,
            "release_tier": assessment.release_tier,
            "criteria_provenance": agg_doc.get("criteria_source", {}),
            "latest_receipt": latest_projection,
            "receipts": events,
        }

    def list_slot_views(
        self,
        *,
        tanker_id: str | None = None,
        epoch_record: Any | None = None,
    ) -> list[dict[str, Any]]:
        views: list[dict[str, Any]] = []
        for row in self._wal.list_slot_aggregates():
            slot_id = row["slot_id"]
            if tanker_id:
                agg_tanker = (row["aggregate"].get("slot") or {}).get("tanker_id", "")
                if agg_tanker != tanker_id:
                    continue
            view = self.get_slot_view(slot_id, epoch_record=epoch_record)
            if view is not None:
                views.append(view)
        views.sort(key=lambda v: v["slot_id"])
        return views

    def query_slots_batch(self, slot_ids: Iterable[str]) -> list[dict[str, Any]]:
        return [
            view
            for slot_id in dict.fromkeys(str(sid) for sid in slot_ids)
            if (view := self.get_slot_view(slot_id)) is not None
        ]

    def receipt_events(self, slot_id: str) -> list[dict[str, Any]]:
        return [entry["receipt"] for entry in self._wal.list_slot_receipts(slot_id)]
