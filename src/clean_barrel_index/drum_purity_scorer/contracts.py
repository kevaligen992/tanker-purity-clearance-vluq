from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class TankerFeatureRow:
    slot_id: str
    tanker_id: str
    single_ion_ppt: float
    total_ions_ppt: float
    n2_blanket_kpa: float
    particle_005um: float
    rrf_prior: float = 0.0
    is_pad: bool = False

    @classmethod
    def pad_row(cls) -> TankerFeatureRow:
        return cls(
            slot_id="__PAD__",
            tanker_id="__PAD__",
            single_ion_ppt=0.0,
            total_ions_ppt=0.0,
            n2_blanket_kpa=0.0,
            particle_005um=0.0,
            rrf_prior=0.0,
            is_pad=True,
        )


@dataclass(frozen=True, slots=True)
class WelfordStats:
    count: int
    mean: float
    variance: float
    std_dev: float
    is_zero_variance: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": self.mean,
            "variance": self.variance,
            "std_dev": self.std_dev,
            "is_zero_variance": self.is_zero_variance,
        }


@dataclass(frozen=True, slots=True)
class ScoredTankerCandidate:
    slot_id: str
    tanker_id: str
    purity_logit: float
    readiness_prob: float
    ion_zscore: float
    n2_zscore: float
    particle_zscore: float
    rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "tanker_id": self.tanker_id,
            "purity_logit": self.purity_logit,
            "readiness_prob": self.readiness_prob,
            "ion_zscore": self.ion_zscore,
            "n2_zscore": self.n2_zscore,
            "particle_zscore": self.particle_zscore,
            "rank": self.rank,
        }


@dataclass(frozen=True, slots=True)
class RequestScoreResult:
    request_index: int
    valid_count: int
    padded_count: int
    scored: tuple[ScoredTankerCandidate, ...]
    feature_stats: dict[str, WelfordStats]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_index": self.request_index,
            "valid_count": self.valid_count,
            "padded_count": self.padded_count,
            "scored": [item.to_dict() for item in self.scored],
            "feature_stats": {k: v.to_dict() for k, v in self.feature_stats.items()},
        }


@dataclass(slots=True)
class BatchScoreReport:
    batch_size: int
    results: list[RequestScoreResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_size": self.batch_size,
            "results": [r.to_dict() for r in self.results],
        }
