from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
import math
import re
from typing import Iterable

from clean_barrel_index.tanker_delta_intake.contracts import (
    ALLOWED_CONTAINER_TYPES,
    ALLOWED_DISS_VALVES,
    CANONICAL_CHEM_SERVICES,
    CANONICAL_GRADE_RANKS,
    UNIT_TO_PPT_SCALE,
    IntakeBatchOutcome,
    IntakeRejectedItem,
    NormalizedTankerSlot,
    SlotDeltaRecord,
)

_SCI_OR_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _normalize_alias_token(token: str) -> str:
    cleaned = re.sub(r"[\s\-/]+", "_", token.strip().upper())
    return cleaned


def parse_utc_timestamp(raw_ts: str) -> int:
    text = raw_ts.strip()
    if not text:
        raise ValueError("INVALID_UTC_WINDOW: empty timestamp")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.astimezone(timezone.utc).timestamp())


class DisjointAliasFolder:
    """Order-invariant Union-Find equivalence folder with deterministic canonical representative."""

    def __init__(self, priority_order: Iterable[str]) -> None:
        self._priority: dict[str, int] = {
            _normalize_alias_token(name): idx for idx, name in enumerate(priority_order)
        }
        self._parent: dict[str, str] = {}
        for key in self._priority:
            self._parent[key] = key

    def _better_rep(self, left: str, right: str) -> str:
        l_prio = self._priority.get(left, 10**6)
        r_prio = self._priority.get(right, 10**6)
        if l_prio != r_prio:
            return left if l_prio < r_prio else right
        return left if left <= right else right

    def find(self, token: str) -> str:
        norm = _normalize_alias_token(token)
        if not norm:
            return ""
        if norm not in self._parent:
            self._parent[norm] = norm
        root = norm
        while self._parent[root] != root:
            root = self._parent[root]
        cur = norm
        while self._parent[cur] != root:
            nxt = self._parent[cur]
            self._parent[cur] = root
            cur = nxt
        return root

    def union(self, left_token: str, right_token: str) -> str:
        r_left = self.find(left_token)
        r_right = self.find(right_token)
        if not r_left or not r_right:
            return r_left or r_right
        if r_left == r_right:
            return r_left
        winner = self._better_rep(r_left, r_right)
        loser = r_right if winner == r_left else r_left
        self._parent[loser] = winner
        return winner

    def merge_pairs(self, pairs: Iterable[tuple[str, str] | list[str]]) -> None:
        sorted_pairs = sorted(
            (
                (min(_normalize_alias_token(a), _normalize_alias_token(b)),
                 max(_normalize_alias_token(a), _normalize_alias_token(b)))
                for a, b in pairs
                if a and b
            )
        )
        for left, right in sorted_pairs:
            self.union(left, right)

    def resolve(self, token: str) -> str:
        return self.find(token)


class TankerDeltaIntakeService:
    """Validates, normalizes, folds aliases, and deduplicates tanker slot delta streams."""

    def __init__(
        self,
        grade_alias_pairs: Iterable[tuple[str, str] | list[str]] = (),
        chemical_alias_pairs: Iterable[tuple[str, str] | list[str]] = (),
    ) -> None:
        grade_priority = sorted(
            CANONICAL_GRADE_RANKS.keys(),
            key=lambda g: (-CANONICAL_GRADE_RANKS[g], g),
        )
        self._grade_folder = DisjointAliasFolder(grade_priority)
        self._grade_folder.merge_pairs(grade_alias_pairs)

        self._chem_folder = DisjointAliasFolder(CANONICAL_CHEM_SERVICES)
        self._chem_folder.merge_pairs(chemical_alias_pairs)

        self._seen_seq_by_slot: dict[str, int] = {}

    def register_grade_aliases(self, pairs: Iterable[tuple[str, str] | list[str]]) -> None:
        self._grade_folder.merge_pairs(pairs)

    def register_chemical_aliases(self, pairs: Iterable[tuple[str, str] | list[str]]) -> None:
        self._chem_folder.merge_pairs(pairs)

    def canonicalize_grade(self, raw_grade: str) -> str:
        return self._grade_folder.resolve(raw_grade)

    def canonicalize_chemical(self, raw_chemical: str) -> str:
        return self._chem_folder.resolve(raw_chemical)

    @staticmethod
    def parse_concentration_decimal(
        raw_value: str | int | float, raw_unit: str
    ) -> tuple[Decimal | None, str | None, str]:
        """Parse and unit-convert a concentration to exact Decimal ppt.

        The scaling is performed at 60-digit precision so that values lying
        within a few ULPs of a tier limit keep their exact ordering; callers
        that grade against limits must compare this Decimal rather than the
        float wrapper returned by :meth:`convert_to_ppt`.
        """
        unit = raw_unit.strip().lower()
        if unit not in UNIT_TO_PPT_SCALE:
            return None, "UNKNOWN_PURITY_UNIT", f"unsupported purity unit '{raw_unit}'"
        if isinstance(raw_value, bool):
            return None, "MALFORMED_PPT_VALUE", "boolean value is not valid ion concentration"
        if isinstance(raw_value, float) and (math.isnan(raw_value) or math.isinf(raw_value)):
            return None, "MALFORMED_PPT_VALUE", "non-finite float concentration"
        text = str(raw_value).strip().replace(",", "")
        if not text or not _SCI_OR_NUM_RE.match(text):
            return None, "MALFORMED_PPT_VALUE", f"malformed concentration value '{raw_value}'"
        try:
            dec_val = Decimal(text)
        except InvalidOperation:
            return None, "MALFORMED_PPT_VALUE", f"decimal parse failure for '{raw_value}'"
        if not dec_val.is_finite():
            return None, "MALFORMED_PPT_VALUE", f"non-finite decimal '{raw_value}'"
        if dec_val < Decimal("0"):
            return None, "NEGATIVE_ION_CONCENTRATION", f"negative concentration {text}"
        with localcontext() as ctx:
            ctx.prec = 60
            scaled = dec_val * UNIT_TO_PPT_SCALE[unit]
        return scaled, None, ""

    @classmethod
    def convert_to_ppt(
        cls, raw_value: str | int | float, raw_unit: str
    ) -> tuple[float | None, str | None, str]:
        scaled, err_code, err_detail = cls.parse_concentration_decimal(raw_value, raw_unit)
        if err_code is not None or scaled is None:
            return None, err_code, err_detail
        return float(scaled), None, ""

    def validate_and_normalize(self, record: SlotDeltaRecord) -> tuple[NormalizedTankerSlot | None, IntakeRejectedItem | None]:
        if not record.slot_id or not record.tanker_id:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code="MISSING_VESSEL_ID",
                detail="slot_id and tanker_id must be non-empty",
            )
        if record.container_type not in ALLOWED_CONTAINER_TYPES:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code="INVALID_CONTAINER_TYPE",
                detail=f"unsupported container_type '{record.container_type}'",
            )
        if record.diss_valve not in ALLOWED_DISS_VALVES:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code="INVALID_DISS_VALVE",
                detail=f"unsupported diss_valve '{record.diss_valve}'",
            )

        tier = self.canonicalize_grade(record.purity_grade)
        if tier not in CANONICAL_GRADE_RANKS:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code="UNKNOWN_PURITY_TIER",
                detail=f"unrecognized purity grade '{record.purity_grade}'",
            )

        chem = self.canonicalize_chemical(record.chemical_service)
        if chem not in CANONICAL_CHEM_SERVICES:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code="UNKNOWN_CHEMICAL_SERVICE",
                detail=f"unrecognized chemical service '{record.chemical_service}'",
            )

        try:
            start_ts = parse_utc_timestamp(record.window_start)
            end_ts = parse_utc_timestamp(record.window_end)
        except ValueError as exc:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code="INVALID_UTC_WINDOW",
                detail=str(exc),
            )
        if start_ts >= end_ts:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code="INVALID_UTC_WINDOW",
                detail=f"window_start ({start_ts}) must be strictly before window_end ({end_ts})",
            )

        single_dec, err_code, err_detail = self.parse_concentration_decimal(
            record.ion_value, record.ion_unit
        )
        if err_code is not None or single_dec is None:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code=err_code or "MALFORMED_PPT_VALUE",
                detail=err_detail,
            )
        single_ppt = float(single_dec)

        total_dec, err_total_code, err_total_detail = self.parse_concentration_decimal(
            record.total_ions_value, record.total_ions_unit
        )
        if err_total_code is not None or total_dec is None:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code=err_total_code or "MALFORMED_PPT_VALUE",
                detail=err_total_detail,
            )
        total_ppt = float(total_dec)

        if math.isnan(record.n2_blanket_kpa) or math.isinf(record.n2_blanket_kpa) or record.n2_blanket_kpa < 0.0:
            return None, IntakeRejectedItem(
                slot_id=record.slot_id,
                tanker_id=record.tanker_id,
                delta_seq=record.delta_seq,
                reason_code="INVALID_N2_BLANKET",
                detail="n2_blanket_kpa must be finite and non-negative",
            )

        normalized = NormalizedTankerSlot(
            slot_id=record.slot_id,
            tanker_id=record.tanker_id,
            container_type=record.container_type,
            chemical_service=chem,
            purity_tier=tier,
            purity_rank=CANONICAL_GRADE_RANKS[tier],
            diss_valve=record.diss_valve,
            berth_hub=record.berth_hub or "UNASSIGNED_HUB",
            start_ts=start_ts,
            end_ts=end_ts,
            single_ion_ppt=single_ppt,
            total_ions_ppt=total_ppt,
            n2_blanket_kpa=float(record.n2_blanket_kpa),
            dew_point_c=float(record.dew_point_c),
            particle_005um=max(0, record.particle_005um),
            capacity_liters=max(1, record.capacity_liters),
            cycle_count=max(0, record.cycle_count),
            telemetry_tags=tuple(sorted(set(record.telemetry_tags))),
            delta_seq=record.delta_seq,
            op_kind=record.op_kind,
            single_ion_ppt_exact=str(single_dec),
            total_ions_ppt_exact=str(total_dec),
            report_kind=record.report_kind,
            declared_tier=tier,
        )
        return normalized, None

    def ingest_batch(
        self,
        records: Iterable[SlotDeltaRecord | dict],
        *,
        respect_seq_watermark: bool = True,
    ) -> IntakeBatchOutcome:
        outcome = IntakeBatchOutcome()
        pending_by_slot: dict[str, NormalizedTankerSlot] = {}

        for item in records:
            rec = item if isinstance(item, SlotDeltaRecord) else SlotDeltaRecord.from_mapping(item)
            norm, rejected = self.validate_and_normalize(rec)
            if rejected is not None or norm is None:
                if rejected is not None:
                    outcome.rejected.append(rejected)
                continue

            outcome.canonical_grades_seen[rec.purity_grade] = norm.purity_tier
            if respect_seq_watermark:
                prev_hwm = self._seen_seq_by_slot.get(norm.slot_id, -1)
                if norm.delta_seq <= prev_hwm:
                    outcome.dedup_skipped.append(f"{norm.slot_id}@{norm.delta_seq}")
                    continue
                existing = pending_by_slot.get(norm.slot_id)
                if existing is not None and norm.delta_seq <= existing.delta_seq:
                    outcome.dedup_skipped.append(f"{norm.slot_id}@{norm.delta_seq}")
                    continue

            pending_by_slot[norm.slot_id] = norm

        for slot_id in sorted(pending_by_slot.keys()):
            slot_obj = pending_by_slot[slot_id]
            if respect_seq_watermark:
                self._seen_seq_by_slot[slot_id] = slot_obj.delta_seq
            outcome.accepted.append(slot_obj)
        return outcome

    def reset_watermarks(self) -> None:
        self._seen_seq_by_slot.clear()
