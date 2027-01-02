"""L0 pure intake and repository configuration models for software-factory."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from factory.model_base import SerializableModel, _require_non_empty_str
from factory.runner_config import RunnerConfig

VALID_INTAKE_SOURCE_TYPES: frozenset[str] = frozenset(
    {"conversation", "github_issue", "scheduled_audit", "custom"}
)
MANAGEMENT_MODES = ("conversation", "project")
VALID_MERGE_METHODS: frozenset[str] = frozenset({"squash", "merge", "rebase"})
WHITEBOARD_THEMES = ("dark", "light")
DEFAULT_PASEO_NOTIFY_EVENTS = ("WAITING_HUMAN", "ESCALATED", "MERGED", "PROGRESS")
VALID_PASEO_NOTIFY_EVENTS: frozenset[str] = frozenset(
    (*DEFAULT_PASEO_NOTIFY_EVENTS, "PR_OPENED", "HEARTBEAT")
)


@dataclass
class IntakeSource(SerializableModel):
    type: str = "conversation"
    ref: str = ""
    author: str = ""
    external_url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class TargetRepoRef(SerializableModel):
    name: str
    root: str
    base_branch: str = "main"


@dataclass
class DesignRef(SerializableModel):
    spec_path: str
    frozen: bool = False
    frozen_by: str | None = None
    frozen_at: str | None = None
    diagram_paths: list[str] = field(default_factory=list)


@dataclass
class IntakeOverrides(SerializableModel):
    provider: str | None = None
    csr_review_skill: str | None = None
    csr_resolve_skill: str | None = None
    csr_auto_resolve: bool | None = None
    merge_method: str | None = None
    management_mode: str | None = None
    archive_agent_on_done: bool | None = None


@dataclass
class IntakeSpec(SerializableModel):
    run_id: str
    created_at: str
    source: IntakeSource
    target_repo: TargetRepoRef
    title: str
    summary: str
    design: DesignRef
    schema_version: int = 1
    ui_touched: bool = False
    acceptance_criteria: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    overrides: IntakeOverrides = field(default_factory=IntakeOverrides)

    def validate(self) -> None:
        if self.schema_version != 1:
            raise ValueError(f"Unsupported IntakeSpec schema_version: {self.schema_version}")
        if not self.run_id.strip():
            raise ValueError("IntakeSpec.run_id must be non-empty")
        if self.source.type not in VALID_INTAKE_SOURCE_TYPES:
            raise ValueError(f"Unsupported IntakeSource.type: {self.source.type!r}")
        if not self.target_repo.name.strip() or not self.target_repo.root.strip():
            raise ValueError("IntakeSpec.target_repo.name and root must be non-empty")
        if not self.title.strip():
            raise ValueError("IntakeSpec.title must be non-empty")
        if not self.design.spec_path.strip():
            raise ValueError("IntakeSpec.design.spec_path must be non-empty")
        if (
            self.overrides.merge_method is not None
            and self.overrides.merge_method not in VALID_MERGE_METHODS
        ):
            raise ValueError(f"Unsupported merge_method: {self.overrides.merge_method!r}")
        if self.overrides.csr_auto_resolve is not None and not isinstance(
            self.overrides.csr_auto_resolve, bool
        ):
            raise ValueError(
                f"IntakeSpec.overrides.csr_auto_resolve must be a bool or None, got {self.overrides.csr_auto_resolve!r}"
            )
        if (
            self.overrides.management_mode is not None
            and self.overrides.management_mode not in MANAGEMENT_MODES
        ):
            raise ValueError("Invalid overrides.management_mode")
        archive = self.overrides.archive_agent_on_done
        if archive is not None and not isinstance(archive, bool):
            raise ValueError("overrides.archive_agent_on_done must be a bool or None")
        for dep in self.depends_on:
            if not isinstance(dep, str) or not dep.strip():
                raise ValueError("IntakeSpec.depends_on entries must be non-empty strings")
            if dep.strip() == self.run_id.strip():
                raise ValueError(f"IntakeSpec.depends_on cannot reference self ({self.run_id!r})")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IntakeSpec:
        spec = super().from_dict(data)
        spec.validate()
        return spec


@dataclass
class BudgetsConfig(SerializableModel):
    max_dev_fix_rounds: int = 2
    max_review_rounds: int = 2
    max_local_fix_rounds: int = 2
    max_ci_fix_rounds: int = 2
    ci_poll_interval_sec: int = 20
    ci_timeout_sec: int = 1800
    brief_max_bytes: int = 12000


@dataclass
class UIEvidenceConfig(SerializableModel):
    path_globs: list[str] = field(default_factory=list)
    embed_in_pr_body: bool = False
    protocol_version: int | None = None
    supports_retake: bool = False

    def validate(self) -> None:
        for glob in self.path_globs:
            _require_non_empty_str(glob, "ui_evidence.path_globs[]")


@dataclass
class QueueConfig(SerializableModel):
    max_concurrent_runs: int = 6
    max_concurrent_runs_per_repo: int = 2
    weight: int = 1
    concurrency_group: str | None = None
    auto_pull_on_merge: bool = True
    state_dir: str | None = None


@dataclass
class RepoConfig(SerializableModel):
    name: str
    root: str
    base_branch: str = "main"
    merge_method: str = "squash"
    delete_branch_on_merge: bool = True
    workspace_setup: list[list[str]] = field(default_factory=list)
    post_merge_commands: list[list[str]] = field(default_factory=list)
    post_merge_prompt: str = ""
    command_env_template_files: list[str] = field(default_factory=list)
    commands: dict[str, list[str] | None] = field(default_factory=dict)
    ui_evidence: UIEvidenceConfig | None = None
    runner: RunnerConfig = field(default_factory=RunnerConfig)
    stage_skills: dict[str, list[str]] = field(default_factory=dict)
    csr_home: str = "~/code/code-swarm-review"
    csr_auto_resolve: bool = True
    budgets: BudgetsConfig = field(default_factory=BudgetsConfig)
    queue: QueueConfig = field(default_factory=QueueConfig)
    ratchet_paths: list[str] = field(default_factory=lambda: ["tests/arch/ratchet-baseline.json"])
    forbidden_path_globs: list[str] = field(
        default_factory=lambda: [
            ".env",
            ".env.*",
            "**/.env*",
            "**/.config.json",
            "**/*.pem",
            "**/*.key",
        ]
    )
    desktop_notify: bool = True
    sync_caller_title: bool = True
    paseo_notify_events: list[str] = field(
        default_factory=lambda: list(DEFAULT_PASEO_NOTIFY_EVENTS)
    )
    heartbeat_interval_sec: int = 300
    management_mode: str = "conversation"
    whiteboard_theme: str = "dark"


def freeze_management(cfg: RepoConfig, overrides: IntakeOverrides) -> tuple[str, bool]:
    mode = (
        overrides.management_mode if overrides.management_mode is not None else cfg.management_mode
    )
    archive = overrides.archive_agent_on_done
    if archive is None:
        archive = cfg.runner.archive_agent_on_done
    if mode not in MANAGEMENT_MODES:
        raise ValueError("Invalid management_mode")
    if not isinstance(archive, bool):
        raise ValueError("archive_agent_on_done must be a bool")
    return mode, archive
