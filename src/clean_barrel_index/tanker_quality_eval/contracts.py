from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class EvalBucketStatus:
    OK = "OK"
    EMPTY_RELEVANT_SET = "EMPTY_RELEVANT_SET"
    EMPTY_PREDICTIONS = "EMPTY_PREDICTIONS"
    ALL_NEGATIVE_BUCKET = "ALL_NEGATIVE_BUCKET"


@dataclass(frozen=True, slots=True)
class EvalQueryCase:
    query_id: str
    predicted_slot_ids: tuple[str, ...]
    relevant_slot_ids: tuple[str, ...]
    revoked_slot_ids: tuple[str, ...] = ()
    candidate_pool_ids: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> EvalQueryCase:
        return cls(
            query_id=str(raw.get("query_id", "")).strip(),
            predicted_slot_ids=tuple(str(x) for x in (raw.get("predicted_slot_ids") or ())),
            relevant_slot_ids=tuple(str(x) for x in (raw.get("relevant_slot_ids") or ())),
            revoked_slot_ids=tuple(str(x) for x in (raw.get("revoked_slot_ids") or ())),
            candidate_pool_ids=tuple(str(x) for x in (raw.get("candidate_pool_ids") or ())),
        )


@dataclass(frozen=True, slots=True)
class QueryMetricRow:
    query_id: str
    status: str
    mrr: float
    ndcg_at_k: float
    recall_at_k: float
    revoked_leaks: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "status": self.status,
            "mrr": self.mrr,
            "ndcg_at_k": self.ndcg_at_k,
            "recall_at_k": self.recall_at_k,
            "revoked_leaks": self.revoked_leaks,
        }


@dataclass(slots=True)
class QualityEvalSummary:
    k: int
    total_queries: int
    valid_queries: int
    mean_mrr: float
    mean_ndcg_at_k: float
    mean_recall_at_k: float
    empty_relevant_count: int
    empty_predictions_count: int
    all_negative_bucket_count: int
    revoked_leak_total: int
    per_query: list[QueryMetricRow] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "total_queries": self.total_queries,
            "valid_queries": self.valid_queries,
            "mean_mrr": self.mean_mrr,
            "mean_ndcg_at_k": self.mean_ndcg_at_k,
            "mean_recall_at_k": self.mean_recall_at_k,
            "empty_relevant_count": self.empty_relevant_count,
            "empty_predictions_count": self.empty_predictions_count,
            "all_negative_bucket_count": self.all_negative_bucket_count,
            "revoked_leak_total": self.revoked_leak_total,
            "per_query": [row.to_dict() for row in self.per_query],
        }
