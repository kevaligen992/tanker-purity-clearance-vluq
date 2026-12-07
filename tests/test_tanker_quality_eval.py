from __future__ import annotations

import unittest

from clean_barrel_index.tanker_quality_eval.contracts import (
    EvalBucketStatus,
    EvalQueryCase,
)
from clean_barrel_index.tanker_quality_eval.service import TankerQualityEvalService


class TestTankerQualityEval(unittest.TestCase):
    def test_empty_relevant_empty_pred_and_all_negative_bucket(self) -> None:
        svc = TankerQualityEvalService()
        summary = svc.evaluate_suite(
            [
                EvalQueryCase("Q-OK", ("S1", "S2", "S3"), ("S1", "S3")),
                EvalQueryCase("Q-EMPTY-REL", ("S1",), ()),
                EvalQueryCase("Q-EMPTY-PRED", (), ("S2",)),
                EvalQueryCase(
                    "Q-ALL-NEG",
                    ("S-REV",),
                    (),
                    revoked_slot_ids=("S-REV",),
                    candidate_pool_ids=("S-REV", "S-BAD"),
                ),
            ],
            k=5,
        )
        self.assertEqual(summary.total_queries, 4)
        self.assertEqual(summary.valid_queries, 2)  # Q-OK and Q-EMPTY-PRED
        self.assertEqual(summary.empty_relevant_count, 1)
        self.assertEqual(summary.empty_predictions_count, 1)
        self.assertEqual(summary.all_negative_bucket_count, 1)
        self.assertEqual(summary.revoked_leak_total, 1)
        statuses = {r.query_id: r.status for r in summary.per_query}
        self.assertEqual(statuses["Q-OK"], EvalBucketStatus.OK)
        self.assertEqual(statuses["Q-EMPTY-REL"], EvalBucketStatus.EMPTY_RELEVANT_SET)
        self.assertEqual(statuses["Q-EMPTY-PRED"], EvalBucketStatus.EMPTY_PREDICTIONS)
        self.assertEqual(statuses["Q-ALL-NEG"], EvalBucketStatus.ALL_NEGATIVE_BUCKET)

    def test_exact_mrr_ndcg_recall_math(self) -> None:
        svc = TankerQualityEvalService()
        row = svc.evaluate_case(
            EvalQueryCase("Q1", ("S-MISS", "S-HIT1", "S-HIT2"), ("S-HIT1", "S-HIT2")),
            k=3,
        )
        self.assertEqual(row.status, EvalBucketStatus.OK)
        self.assertAlmostEqual(row.mrr, 0.5, places=6)
        self.assertAlmostEqual(row.recall_at_k, 1.0, places=6)
        self.assertGreater(row.ndcg_at_k, 0.6)
        self.assertLess(row.ndcg_at_k, 1.0)

    def test_duplicate_predictions_do_not_inflate_recall(self) -> None:
        svc = TankerQualityEvalService()
        row = svc.evaluate_case(
            EvalQueryCase("Q-DUP", ("S1", "S1", "S1"), ("S1", "S2")),
            k=3,
        )
        self.assertAlmostEqual(row.recall_at_k, 0.5, places=6)

    def test_all_empty_suite_zero_division_safe(self) -> None:
        svc = TankerQualityEvalService()
        summary = svc.evaluate_suite([], k=0)
        self.assertEqual(summary.k, 1)
        self.assertEqual(summary.valid_queries, 0)
        self.assertEqual(summary.mean_mrr, 0.0)
        self.assertEqual(summary.mean_ndcg_at_k, 0.0)
        self.assertEqual(summary.mean_recall_at_k, 0.0)

    def test_only_empty_relevant_queries_safe_zero_denominator(self) -> None:
        svc = TankerQualityEvalService()
        summary = svc.evaluate_suite(
            [EvalQueryCase("Q-E1", ("S1",), ()), EvalQueryCase("Q-E2", (), ())],
            k=5,
        )
        self.assertEqual(summary.valid_queries, 0)
        self.assertEqual(summary.empty_relevant_count, 2)
        self.assertEqual(summary.mean_mrr, 0.0)

    def test_revoked_leak_detection_in_predictions(self) -> None:
        svc = TankerQualityEvalService()
        row = svc.evaluate_case(
            EvalQueryCase("Q-LEAK", ("S1", "S-REV1", "S-REV2"), ("S1",), revoked_slot_ids=("S-REV1", "S-REV2")),
            k=5,
        )
        self.assertEqual(row.revoked_leaks, 2)


if __name__ == "__main__":
    unittest.main()
