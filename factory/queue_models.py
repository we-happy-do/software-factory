"""L0 pure domain models and validation errors for the cross-repo DAG queue."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from factory.models import QueueConfig, SerializableModel
from factory.states import State

__all__ = [
    "DependencyBlocker",
    "DispatchPlan",
    "PausedOrFailedBlockerView",
    "QueueConfig",
    "QueueItemView",
    "QueueRegistryEntry",
    "QueueRunSnapshot",
    "QueueStatusSnapshot",
    "QueueValidationError",
]


class QueueValidationError(ValueError):
    """Structured error raised when queue DAG or dispatch validation fails."""

    def __init__(self, message: str, *, code: str = "QUEUE_VALIDATION_ERROR") -> None:
        self.code = code
        super().__init__(message)


@dataclass
class QueueRegistryEntry(SerializableModel):
    run_id: str
    repo_name: str
    run_dir: str
    registered_at: str = ""
    dispatched_pid: int | None = None
    dispatched_at: str | None = None


@dataclass
class QueueRunSnapshot(SerializableModel):
    run_id: str
    repo_name: str
    run_dir: str
    state: State
    depends_on: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    queued_at: str | None = None
    queue_block_reason: str | None = None
    resume_target_state: State | None = None
    weight: int = 1
    concurrency_group: str | None = None
    is_locked: bool = False
    dispatched_pid: int | None = None
    escalation_code: str | None = None
    escalation_reason: str | None = None
    corrupt_error: str | None = None
    repo_identity: str = ""
    repo_identity_resolved: bool = True
    max_concurrent_runs_per_repo: int = 2
    worktree_path: str | None = None
    branch: str | None = None


@dataclass
class DependencyBlocker(SerializableModel):
    run_id: str
    repo: str
    state: str
    code: str
    reason: str
    via_run_id: str | None = None


@dataclass
class QueueItemView(SerializableModel):
    run_id: str
    repo: str
    state: str
    depends_on: list[str]
    weight: int
    concurrency_group: str | None
    eligible: bool
    blocking_reason: str | None
    blocking_runs: list[str]
    root_blockers: list[DependencyBlocker]
    queued_at: str | None
    run_dir: str
    repo_identity: str | None = None


@dataclass
class PausedOrFailedBlockerView(SerializableModel):
    run_id: str
    repo: str
    state: str
    code: str
    reason: str
    affected_runs: list[str]


@dataclass
class QueueStatusSnapshot(SerializableModel):
    max_concurrent_runs: int
    used_weight: int
    running_count: int
    queued_count: int
    blocked_count: int
    running: list[dict[str, Any]]
    queued: list[QueueItemView]
    paused_or_failed_blockers: list[PausedOrFailedBlockerView]
    max_concurrent_runs_per_repo: int = 2
    repo_usage: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class DispatchPlan(SerializableModel):
    status: QueueStatusSnapshot

    @property
    def dispatch_run_ids(self) -> list[str]:
        return [item.run_id for item in self.status.queued if item.eligible]

    @property
    def blocked_reasons(self) -> dict[str, str]:
        return {
            item.run_id: item.blocking_reason
            for item in self.status.queued
            if not item.eligible and item.blocking_reason is not None
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "dispatch_run_ids": self.dispatch_run_ids,
            "blocked_reasons": self.blocked_reasons,
            "status": self.status.to_dict(),
        }
