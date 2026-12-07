from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class EpochRecord:
    epoch_id: str
    epoch_version: int
    config_hash: str
    segment_digest: str
    degraded_mode: bool
    degraded_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "epoch_version": self.epoch_version,
            "config_hash": self.config_hash,
            "segment_digest": self.segment_digest,
            "degraded_mode": self.degraded_mode,
            "degraded_reason": self.degraded_reason,
        }


@dataclass(frozen=True, slots=True)
class EpochSwitchRequest:
    target_epoch_id: str
    expected_version: int
    actor: str = "dispatcher"
    reason: str = "SCHEDULED_GENERATION_SWITCH"
    policy_overrides: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EpochRollbackRequest:
    target_epoch_id: str
    expected_version: int
    actor: str = "dispatcher"
    reason: str = "LEACH_EXCEEDANCE_ROLLBACK"


@dataclass(frozen=True, slots=True)
class InvalidationAck:
    subscriber: str
    dropped_entries: int
    epoch_id: str
    config_hash: str


@dataclass(frozen=True, slots=True)
class EpochTransitionResult:
    accepted: bool
    status_code: str
    epoch: EpochRecord
    invalidations: tuple[InvalidationAck, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "status_code": self.status_code,
            "epoch": self.epoch.to_dict(),
            "invalidations": [
                {
                    "subscriber": ack.subscriber,
                    "dropped_entries": ack.dropped_entries,
                    "epoch_id": ack.epoch_id,
                    "config_hash": ack.config_hash,
                }
                for ack in self.invalidations
            ],
            "detail": self.detail,
        }
