from __future__ import annotations

import math
from typing import Sequence

from clean_barrel_index.drum_purity_scorer.contracts import (
    BatchScoreReport,
    RequestScoreResult,
    ScoredTankerCandidate,
    TankerFeatureRow,
    WelfordStats,
)
from clean_barrel_index.fill_berth_search.contracts import FusedBerthCandidate


def welford_reduce(values: Sequence[float], *, eps: float = 1e-8) -> WelfordStats:
    """Single-pass Welford variance reduction immune to catastrophic cancellation and zero-variance div0."""
    n = len(values)
    if n == 0:
        return WelfordStats(count=0, mean=0.0, variance=0.0, std_dev=math.sqrt(eps), is_zero_variance=True)

    mean = 0.0
    m2 = 0.0
    for idx, raw in enumerate(values, start=1):
        val = float(raw)
        if math.isnan(val) or math.isinf(val):
            raise ValueError(f"NON_FINITE_FEATURE_VALUE: {raw}")
        delta = val - mean
        mean += delta / idx
        delta2 = val - mean
        m2 += delta * delta2

    variance = max(0.0, m2 / n)
    is_zero = variance <= 1e-12
    std_dev = math.sqrt(variance + eps)
    return WelfordStats(
        count=n,
        mean=mean,
        variance=variance,
        std_dev=std_dev,
        is_zero_variance=is_zero,
    )


def welford_zscore_normalize(values: Sequence[float], *, eps: float = 1e-8) -> tuple[list[float], WelfordStats]:
    stats = welford_reduce(values, eps=eps)
    if not values:
        return [], stats
    if stats.is_zero_variance:
        return [0.0 for _ in values], stats
    zscores = [(float(v) - stats.mean) / stats.std_dev for v in values]
    return zscores, stats


def shifted_softmax(logits: Sequence[float]) -> list[float]:
    if not logits:
        return []
    peak = max(logits)
    exps = [math.exp(max(-700.0, min(0.0, val - peak))) for val in logits]
    denom = sum(exps)
    if denom <= 0.0 or math.isnan(denom):
        uniform = 1.0 / len(logits)
        return [uniform for _ in logits]
    return [val / denom for val in exps]


class DrumPurityScorerService:
    """Batch-invariant tanker purity scorer using per-request masked Welford standardization."""

    def __init__(self, *, eps: float = 1e-8) -> None:
        self._eps = eps

    def score_single_request(
        self,
        candidates: Sequence[TankerFeatureRow],
        *,
        request_index: int = 0,
    ) -> RequestScoreResult:
        valid_rows = [row for row in candidates if not row.is_pad]
        padded_count = len(candidates) - len(valid_rows)
        if not valid_rows:
            return RequestScoreResult(
                request_index=request_index,
                valid_count=0,
                padded_count=padded_count,
                scored=(),
                feature_stats={},
            )

        ion_vals = [row.single_ion_ppt for row in valid_rows]
        total_vals = [row.total_ions_ppt for row in valid_rows]
        n2_vals = [row.n2_blanket_kpa for row in valid_rows]
        part_vals = [row.particle_005um for row in valid_rows]
        rrf_vals = [row.rrf_prior for row in valid_rows]

        ion_z, ion_stats = welford_zscore_normalize(ion_vals, eps=self._eps)
        total_z, total_stats = welford_zscore_normalize(total_vals, eps=self._eps)
        n2_z, n2_stats = welford_zscore_normalize(n2_vals, eps=self._eps)
        part_z, part_stats = welford_zscore_normalize(part_vals, eps=self._eps)
        rrf_z, rrf_stats = welford_zscore_normalize(rrf_vals, eps=self._eps)

        logits: list[float] = []
        for idx, row in enumerate(valid_rows):
            # Lower metal ions & particles and higher N2 blanket & RRF prior yield higher purity logit.
            logit = (
                -0.42 * ion_z[idx]
                - 0.23 * total_z[idx]
                + 0.20 * n2_z[idx]
                - 0.15 * part_z[idx]
                + 0.35 * rrf_z[idx]
                + 2.5 * row.rrf_prior
            )
            logits.append(logit)

        probs = shifted_softmax(logits)
        ranked_items: list[ScoredTankerCandidate] = []
        order = sorted(
            range(len(valid_rows)),
            key=lambda i: (-logits[i], valid_rows[i].slot_id),
        )
        for rank_idx, orig_idx in enumerate(order, start=1):
            row = valid_rows[orig_idx]
            ranked_items.append(
                ScoredTankerCandidate(
                    slot_id=row.slot_id,
                    tanker_id=row.tanker_id,
                    purity_logit=round(logits[orig_idx], 10),
                    readiness_prob=round(probs[orig_idx], 10),
                    ion_zscore=round(ion_z[orig_idx], 10),
                    n2_zscore=round(n2_z[orig_idx], 10),
                    particle_zscore=round(part_z[orig_idx], 10),
                    rank=rank_idx,
                )
            )

        return RequestScoreResult(
            request_index=request_index,
            valid_count=len(valid_rows),
            padded_count=padded_count,
            scored=tuple(ranked_items),
            feature_stats={
                "single_ion_ppt": ion_stats,
                "total_ions_ppt": total_stats,
                "n2_blanket_kpa": n2_stats,
                "particle_005um": part_stats,
                "rrf_prior": rrf_stats,
            },
        )

    def score_batch(self, requests: Sequence[Sequence[TankerFeatureRow]]) -> BatchScoreReport:
        results = [
            self.score_single_request(req_rows, request_index=idx)
            for idx, req_rows in enumerate(requests)
        ]
        return BatchScoreReport(batch_size=len(requests), results=results)

    def score_search_candidates(self, candidates: Sequence[FusedBerthCandidate]) -> RequestScoreResult:
        rows = [
            TankerFeatureRow(
                slot_id=c.slot_id,
                tanker_id=c.tanker_id,
                single_ion_ppt=c.single_ion_ppt,
                total_ions_ppt=c.total_ions_ppt,
                n2_blanket_kpa=c.n2_blanket_kpa,
                particle_005um=float(c.particle_005um),
                rrf_prior=c.rrf_score,
                is_pad=False,
            )
            for c in candidates
        ]
        return self.score_single_request(rows, request_index=0)
