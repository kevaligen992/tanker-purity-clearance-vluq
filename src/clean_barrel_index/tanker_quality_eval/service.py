from __future__ import annotations

import math
from typing import Iterable

from clean_barrel_index.tanker_quality_eval.contracts import (
    EvalBucketStatus,
    EvalQueryCase,
    QualityEvalSummary,
    QueryMetricRow,
)


def _dedup_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _compute_dcg(ranked_ids: list[str], relevant: set[str], k: int) -> float:
    dcg = 0.0
    for rank_pos, item_id in enumerate(ranked_ids[:k], start=1):
        if item_id in relevant:
            dcg += 1.0 / math.log2(rank_pos + 1.0)
    return dcg


class TankerQualityEvalService:
    """Offline retrieval quality evaluator with explicit empty/all-negative bucket accounting."""

    def evaluate_case(self, case: EvalQueryCase, *, k: int = 5) -> QueryMetricRow:
        eff_k = max(1, int(k))
        rel_set = set(case.relevant_slot_ids)
        revoked_set = set(case.revoked_slot_ids)
        preds = _dedup_preserve_order(case.predicted_slot_ids)[:eff_k]
        revoked_leaks = sum(1 for sid in preds if sid in revoked_set)

        if not rel_set:
            if case.candidate_pool_ids or revoked_set:
                return QueryMetricRow(
                    query_id=case.query_id,
                    status=EvalBucketStatus.ALL_NEGATIVE_BUCKET,
                    mrr=0.0,
                    ndcg_at_k=0.0,
                    recall_at_k=0.0,
                    revoked_leaks=revoked_leaks,
                )
            return QueryMetricRow(
                query_id=case.query_id,
                status=EvalBucketStatus.EMPTY_RELEVANT_SET,
                mrr=0.0,
                ndcg_at_k=0.0,
                recall_at_k=0.0,
                revoked_leaks=revoked_leaks,
            )

        if not preds:
            return QueryMetricRow(
                query_id=case.query_id,
                status=EvalBucketStatus.EMPTY_PREDICTIONS,
                mrr=0.0,
                ndcg_at_k=0.0,
                recall_at_k=0.0,
                revoked_leaks=0,
            )

        mrr = 0.0
        for rank_pos, sid in enumerate(preds, start=1):
            if sid in rel_set:
                mrr = 1.0 / rank_pos
                break

        dcg = _compute_dcg(preds, rel_set, eff_k)
        ideal_hits = min(len(rel_set), eff_k)
        idcg = sum(1.0 / math.log2(rank_pos + 1.0) for rank_pos in range(1, ideal_hits + 1))
        ndcg = (dcg / idcg) if idcg > 0.0 else 0.0

        hits_at_k = sum(1 for sid in preds if sid in rel_set)
        recall = hits_at_k / len(rel_set)

        return QueryMetricRow(
            query_id=case.query_id,
            status=EvalBucketStatus.OK,
            mrr=round(mrr, 6),
            ndcg_at_k=round(ndcg, 6),
            recall_at_k=round(recall, 6),
            revoked_leaks=revoked_leaks,
        )

    def evaluate_suite(
        self,
        cases: Iterable[EvalQueryCase | dict],
        *,
        k: int = 5,
    ) -> QualityEvalSummary:
        eff_k = max(1, int(k))
        rows: list[QueryMetricRow] = []
        empty_rel = 0
        empty_pred = 0
        all_neg = 0
        leak_total = 0

        for item in cases:
            case = item if isinstance(item, EvalQueryCase) else EvalQueryCase.from_mapping(item)
            row = self.evaluate_case(case, k=eff_k)
            rows.append(row)
            leak_total += row.revoked_leaks
            if row.status == EvalBucketStatus.EMPTY_RELEVANT_SET:
                empty_rel += 1
            elif row.status == EvalBucketStatus.EMPTY_PREDICTIONS:
                empty_pred += 1
            elif row.status == EvalBucketStatus.ALL_NEGATIVE_BUCKET:
                all_neg += 1

        # Valid denominator excludes queries without any relevant ground-truth (EMPTY_RELEVANT_SET / ALL_NEGATIVE_BUCKET)
        # while keeping EMPTY_PREDICTIONS in the retrieval-quality denominator.
        scorable = [
            row
            for row in rows
            if row.status in (EvalBucketStatus.OK, EvalBucketStatus.EMPTY_PREDICTIONS)
        ]
        denom = len(scorable)
        mean_mrr = round(sum(r.mrr for r in scorable) / denom, 6) if denom > 0 else 0.0
        mean_ndcg = round(sum(r.ndcg_at_k for r in scorable) / denom, 6) if denom > 0 else 0.0
        mean_recall = round(sum(r.recall_at_k for r in scorable) / denom, 6) if denom > 0 else 0.0

        return QualityEvalSummary(
            k=eff_k,
            total_queries=len(rows),
            valid_queries=denom,
            mean_mrr=mean_mrr,
            mean_ndcg_at_k=mean_ndcg,
            mean_recall_at_k=mean_recall,
            empty_relevant_count=empty_rel,
            empty_predictions_count=empty_pred,
            all_negative_bucket_count=all_neg,
            revoked_leak_total=leak_total,
            per_query=rows,
        )
