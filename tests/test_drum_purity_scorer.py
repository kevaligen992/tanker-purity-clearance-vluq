from __future__ import annotations

import math
import unittest

from clean_barrel_index.drum_purity_scorer.contracts import TankerFeatureRow
from clean_barrel_index.drum_purity_scorer.service import (
    DrumPurityScorerService,
    shifted_softmax,
    welford_reduce,
    welford_zscore_normalize,
)


class TestDrumPurityScorer(unittest.TestCase):
    def test_welford_large_offset_and_zero_variance_stability(self) -> None:
        # Large baseline offset 1e5 with small 1e-3 perturbations: naive E[x^2]-E[x]^2 loses precision.
        vals = [100000.0 + 0.001, 100000.0 + 0.002, 100000.0 + 0.003]
        stats = welford_reduce(vals, eps=1e-8)
        self.assertAlmostEqual(stats.mean, 100000.002, places=9)
        expected_var = (2.0 * (0.001 ** 2)) / 3.0
        self.assertAlmostEqual(stats.variance, expected_var, places=12)
        self.assertFalse(stats.is_zero_variance)

        z_vals, _ = welford_zscore_normalize(vals, eps=1e-8)
        self.assertTrue(all(math.isfinite(z) for z in z_vals))
        self.assertAlmostEqual(z_vals[1], 0.0, places=7)
        self.assertAlmostEqual(z_vals[0], -z_vals[2], places=7)

        # Extreme baseline offset 1e9 + tiny 1e-2 perturbations: naive E[x^2]-E[x]^2 yields negative variance.
        extreme_vals = [1e9 + 0.01, 1e9 + 0.02, 1e9 + 0.03]
        ext_stats = welford_reduce(extreme_vals, eps=1e-8)
        self.assertGreater(ext_stats.variance, 0.0)
        self.assertTrue(math.isfinite(ext_stats.std_dev))

        # Constant zero-variance row must not produce NaN or ZeroDivisionError.
        const_vals = [42.5, 42.5, 42.5, 42.5]
        z_const, const_stats = welford_zscore_normalize(const_vals, eps=1e-8)
        self.assertTrue(const_stats.is_zero_variance)
        self.assertEqual(z_const, [0.0, 0.0, 0.0, 0.0])

    def test_batch_1_equals_mixed_length_padded_batch_8(self) -> None:
        scorer = DrumPurityScorerService(eps=1e-8)
        target_req = [
            TankerFeatureRow("S1", "T1", 4.1, 14.0, 42.0, 4.0, 0.032),
            TankerFeatureRow("S2", "T2", 7.8, 25.0, 38.5, 8.0, 0.028),
            TankerFeatureRow("S3", "T3", 9.5, 31.0, 35.0, 12.0, 0.021),
        ]
        batch_1 = scorer.score_batch([target_req])

        # Build a mixed-length batch of 8 requests padded with PAD rows to length 6.
        other_reqs = [
            [TankerFeatureRow("A1", "TA1", 5.0, 15.0, 40.0, 5.0, 0.03)],
            [
                TankerFeatureRow("B1", "TB1", 3.0, 10.0, 44.0, 2.0, 0.034),
                TankerFeatureRow("B2", "TB2", 6.0, 20.0, 39.0, 6.0, 0.029),
            ],
            [
                TankerFeatureRow("C1", "TC1", 100000.0, 200000.0, 40.0, 5.0, 0.025),
                TankerFeatureRow("C2", "TC2", 100000.0, 200000.0, 40.0, 5.0, 0.025),
            ],
            target_req,  # Placed at index 3 inside mixed batch=8
            [TankerFeatureRow("D1", "TD1", 8.0, 22.0, 37.0, 7.0, 0.02)],
            [
                TankerFeatureRow("E1", "TE1", 2.0, 8.0, 45.0, 1.0, 0.035),
                TankerFeatureRow("E2", "TE2", 4.0, 12.0, 41.0, 3.0, 0.031),
                TankerFeatureRow("E3", "TE3", 6.0, 18.0, 39.0, 5.0, 0.027),
                TankerFeatureRow("E4", "TE4", 9.0, 27.0, 36.0, 9.0, 0.022),
            ],
            [TankerFeatureRow("F1", "TF1", 5.5, 16.0, 40.0, 4.0, 0.03)],
            [
                TankerFeatureRow("G1", "TG1", 4.2, 13.0, 42.0, 4.0, 0.03),
                TankerFeatureRow("G2", "TG2", 7.2, 21.0, 38.0, 6.0, 0.025),
            ],
        ]
        padded_batch_8 = [
            req + [TankerFeatureRow.pad_row() for _ in range(6 - len(req))]
            for req in other_reqs
        ]
        batch_8 = scorer.score_batch(padded_batch_8)

        single_res = batch_1.results[0]
        mixed_res = batch_8.results[3]
        self.assertEqual(single_res.valid_count, 3)
        self.assertEqual(mixed_res.valid_count, 3)
        self.assertEqual(mixed_res.padded_count, 3)

        for c1, c2 in zip(single_res.scored, mixed_res.scored):
            self.assertEqual(c1.slot_id, c2.slot_id)
            self.assertEqual(c1.rank, c2.rank)
            self.assertLess(abs(c1.purity_logit - c2.purity_logit), 1e-12)
            self.assertLess(abs(c1.readiness_prob - c2.readiness_prob), 1e-12)

    def test_shifted_softmax_extreme_logits_finite_and_sum_to_one(self) -> None:
        probs = shifted_softmax([500.0, 498.0, -500.0])
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertGreater(probs[0], probs[1])
        self.assertAlmostEqual(probs[2], 0.0, places=9)

    def test_all_pad_request_returns_empty_scored(self) -> None:
        scorer = DrumPurityScorerService()
        res = scorer.score_single_request([TankerFeatureRow.pad_row(), TankerFeatureRow.pad_row()])
        self.assertEqual(res.valid_count, 0)
        self.assertEqual(res.padded_count, 2)
        self.assertEqual(res.scored, ())

    def test_non_finite_feature_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            welford_reduce([1.0, float("nan"), 2.0])

    def test_purity_ranking_prefers_lower_ion_and_higher_n2(self) -> None:
        scorer = DrumPurityScorerService()
        res = scorer.score_single_request(
            [
                TankerFeatureRow("DIRTY", "T-D", 9.9, 34.0, 30.0, 14.0, 0.02),
                TankerFeatureRow("CLEAN", "T-C", 2.1, 8.0, 44.0, 2.0, 0.03),
            ]
        )
        self.assertEqual(res.scored[0].slot_id, "CLEAN")
        self.assertGreater(res.scored[0].readiness_prob, res.scored[1].readiness_prob)


if __name__ == "__main__":
    unittest.main()
