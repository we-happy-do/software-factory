"""L0 pure concurrency wait-state, metrics, and phase-lock snapshot models."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from factory.model_base import SerializableModel

__all__ = [
    "ConcurrencyMetrics",
    "PhaseLockSnapshot",
    "PhaseWaitState",
]


@dataclass
class PhaseWaitState(SerializableModel):
    kind: str
    started_at: str = ""
    holders: list[str] = field(default_factory=list)
    resource_key: str = ""
    reason: str = ""
    group: str | None = None
    operation: str | None = None


@dataclass
class ConcurrencyMetrics(SerializableModel):
    queued_wait_sec: float = 0.0
    pre_verify_merge_wait_sec: float = 0.0
    pre_verify_merge_waited: bool = False
    pre_verify_merge_wait_reason: str | None = None
    pre_verify_merge_wait_completed: bool = False
    verify_slot_wait_sec: float = 0.0
    merge_lock_wait_sec: float = 0.0
    auto_rebase_count: int = 0
    baseline_reverify_count: int = 0
    baseline_rereview_count: int = 0
    conflict_escalation_count: int = 0
    awaiting_baseline_rereview: bool = False
    counted_event_keys: list[str] = field(default_factory=list)
    group_lock_wait_sec: float = 0.0

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "queued_wait_sec": round(self.queued_wait_sec, 3),
            "pre_verify_merge_wait_sec": round(self.pre_verify_merge_wait_sec, 3),
            "pre_verify_merge_waited": self.pre_verify_merge_waited,
            "pre_verify_merge_wait_reason": self.pre_verify_merge_wait_reason,
            "pre_verify_merge_wait_completed": self.pre_verify_merge_wait_completed,
            "group_lock_wait_sec": round(self.group_lock_wait_sec, 3),
            "verify_slot_wait_sec": round(self.verify_slot_wait_sec, 3),
            "merge_lock_wait_sec": round(self.merge_lock_wait_sec, 3),
            "auto_rebase_count": self.auto_rebase_count,
            "baseline_reverify_count": self.baseline_reverify_count,
            "baseline_rereview_count": self.baseline_rereview_count,
            "conflict_escalation_count": self.conflict_escalation_count,
        }


@dataclass
class PhaseLockSnapshot(SerializableModel):
    verify_limit: int
    verify_active: list[dict[str, Any]] = field(default_factory=list)
    verify_waiting: list[dict[str, Any]] = field(default_factory=list)
    merge_active: list[dict[str, Any]] = field(default_factory=list)
    merge_waiting: list[dict[str, Any]] = field(default_factory=list)
    pre_verify_merge_waiting: list[dict[str, Any]] = field(default_factory=list)
    group_active: list[dict[str, Any]] = field(default_factory=list)
    group_waiting: list[dict[str, Any]] = field(default_factory=list)
