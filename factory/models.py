"""L0 pure domain models and JSON-safe serialization for software-factory."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from factory.concurrency_models import ConcurrencyMetrics, PhaseWaitState
from factory.model_base import (
    SerializableModel,
    _require_mode_id,
    _require_non_empty_str,
    _require_non_negative_int,
    _require_positive_int,
)
from factory.states import ReverifyOrigin, State, VerifySubstep

VALID_INTAKE_SOURCE_TYPES: frozenset[str] = frozenset(
    {"conversation", "github_issue", "scheduled_audit", "custom"}
)
VALID_RISK_TIERS: frozenset[str] = frozenset({"tier_a", "tier_b"})
VALID_MERGE_METHODS: frozenset[str] = frozenset({"squash", "merge", "rebase"})
DEFAULT_PASEO_NOTIFY_EVENTS = ("WAITING_HUMAN", "ESCALATED", "MERGED", "PROGRESS")
VALID_PASEO_NOTIFY_EVENTS: frozenset[str] = frozenset((*DEFAULT_PASEO_NOTIFY_EVENTS, "PR_OPENED", "HEARTBEAT"))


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


@dataclass
class IntakeOverrides(SerializableModel):
    provider: str | None = None
    csr_review_skill: str | None = None
    csr_resolve_skill: str | None = None
    csr_auto_resolve: bool | None = None
    merge_method: str | None = None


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
    risk_tier: str = "tier_a"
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
        if self.risk_tier not in VALID_RISK_TIERS:
            raise ValueError(f"Unsupported IntakeSpec.risk_tier: {self.risk_tier!r}")
        if not self.design.spec_path.strip():
            raise ValueError("IntakeSpec.design.spec_path must be non-empty")
        if (
            self.overrides.merge_method is not None
            and self.overrides.merge_method not in VALID_MERGE_METHODS
        ):
            raise ValueError(f"Unsupported merge_method: {self.overrides.merge_method!r}")
        if self.overrides.csr_auto_resolve is not None and not isinstance(self.overrides.csr_auto_resolve, bool):
            raise ValueError(
                f"IntakeSpec.overrides.csr_auto_resolve must be a bool or None, got {self.overrides.csr_auto_resolve!r}"
            )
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
    max_review_rounds: int = 3
    max_conflict_review_compensations: int = 3
    max_local_fix_rounds: int = 2
    max_ci_fix_rounds: int = 2
    max_rebase_rounds: int = 2
    ci_poll_interval_sec: int = 20
    ci_timeout_sec: int = 900
    brief_max_bytes: int = 12000

    def validate(self) -> None:
        _require_non_negative_int(
            self.max_conflict_review_compensations,
            "BudgetsConfig.max_conflict_review_compensations",
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BudgetsConfig:
        cfg = super().from_dict(data)
        cfg.validate()
        return cfg


@dataclass
class RunnerConfig(SerializableModel):
    type: str = "paseo"
    default_provider: str = "better-paseo-antigravity"
    default_model: str | None = None
    default_thinking: str | None = None
    provider_modes: dict[str, str] = field(default_factory=dict)
    stage_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    stage_timeout_sec: int = 1800
    archive_agent_on_done: bool = False

    def validate(self) -> None:
        _require_non_empty_str(self.type, "RunnerConfig.type")
        _require_non_empty_str(self.default_provider, "RunnerConfig.default_provider")
        if self.default_model is not None:
            _require_non_empty_str(self.default_model, "RunnerConfig.default_model")
        if self.default_thinking is not None:
            _require_non_empty_str(self.default_thinking, "RunnerConfig.default_thinking")
        _require_positive_int(self.stage_timeout_sec, "RunnerConfig.stage_timeout_sec")
        if not isinstance(self.provider_modes, dict):
            raise ValueError("RunnerConfig.provider_modes must be a mapping")
        for provider, mode in self.provider_modes.items():
            _require_non_empty_str(provider, "RunnerConfig.provider_modes key")
            _require_mode_id(mode, f"RunnerConfig.provider_modes[{provider!r}]")
        if not isinstance(self.stage_overrides, dict):
            raise ValueError("RunnerConfig.stage_overrides must be a mapping")
        for stage_name, override in self.stage_overrides.items():
            _require_non_empty_str(stage_name, "RunnerConfig.stage_overrides key")
            if not isinstance(override, dict):
                raise ValueError(f"RunnerConfig.stage_overrides[{stage_name!r}] must be a mapping, got {type(override).__name__}")
            for key in ("provider", "model", "thinking"):
                if key in override and override[key] is not None:
                    _require_non_empty_str(override[key], f"RunnerConfig.stage_overrides[{stage_name!r}].{key}")
            if "mode" in override and override["mode"] is not None:
                _require_mode_id(override["mode"], f"RunnerConfig.stage_overrides[{stage_name!r}].mode")
            if "timeout_sec" in override and override["timeout_sec"] is not None:
                _require_positive_int(override["timeout_sec"], f"RunnerConfig.stage_overrides[{stage_name!r}].timeout_sec")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunnerConfig:
        cfg = super().from_dict(data)
        cfg.validate()
        return cfg


@dataclass
class UIEvidenceConfig(SerializableModel):
    path_globs: list[str] = field(default_factory=list)
    output_dir: str = "test-results/evidence"
    embed_in_pr_body: bool = False
    upload_strategy: str = "gist_git"
    protocol_version: int | None = None
    supports_retake: bool = False

    def validate(self) -> None:
        for glob in self.path_globs:
            _require_non_empty_str(glob, "ui_evidence.path_globs[]")


_DEFAULT_GROUP_POLICIES = {"heavy-web": "operation"}


@dataclass
class QueueConfig(SerializableModel):
    max_concurrent_runs: int = 6
    max_concurrent_runs_per_repo: int = 2
    max_concurrent_verifications: int = 2
    pre_verify_merge_wait_sec: int = 60
    weight: int = 1
    concurrency_group: str | None = None
    auto_pull_on_merge: bool = True
    state_dir: str | None = None
    group_policies: dict[str, str] = field(default_factory=_DEFAULT_GROUP_POLICIES.copy)


def group_scope(
    group: str | None, policies: Mapping[str, str] | None = None
) -> str | None:
    """Resolve a normalized group name against configured and built-in policies."""
    name = group.strip() if group else ""
    if not name:
        return None
    if policies is not None and name in policies:
        return policies[name]
    return _DEFAULT_GROUP_POLICIES.get(name, "run")


@dataclass
class RepoConfig(SerializableModel):
    name: str
    root: str
    base_branch: str = "main"
    merge_method: str = "squash"
    delete_branch_on_merge: bool = True
    workspace_setup: list[list[str]] = field(default_factory=list)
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
        default_factory=lambda: [".env", ".env.*", "**/.env*", "**/.config.json", "**/*.pem", "**/*.key"]
    )
    desktop_notify: bool = True
    paseo_notify_events: list[str] = field(
        default_factory=lambda: list(DEFAULT_PASEO_NOTIFY_EVENTS)
    )
    heartbeat_interval_sec: int = 300


@dataclass
class BudgetLedger(SerializableModel):
    dev_fix_rounds: int = 0
    review_rounds: int = 0
    local_fix_rounds: int = 0
    ci_fix_rounds: int = 0
    rebase_rounds: int = 0


@dataclass
class PendingConflictReviewCompensation(SerializableModel):
    pr_number: int
    invalidated_head_sha: str
    source: str = "merging_conflict"


@dataclass
class ActiveAgentRef(SerializableModel):
    agent_id: str
    state: State
    substep: VerifySubstep | None = None
    round_num: int = 1
    provider: str = ""
    result_path: str = ""
    launched_at: str = ""
    dispatch_token: str | None = None


@dataclass
class EscalationInfo(SerializableModel):
    code: str
    reason: str
    paused_from_state: State
    evidence_paths: list[str] = field(default_factory=list)
    suggested_actions: list[str] = field(default_factory=list)


@dataclass
class PaseoWorkspace(SerializableModel):
    run_id: str
    target_key: str
    root: str
    path: str
    title: str
    phase: str = "creating"
    project_id: str | None = None
    workspace_id: str | None = None
    receipt_id: str | None = None
    error: str | None = None
    recovery: str | None = None
    archive_status: str = "pending"
    cleanup_head: str | None = None
    cleanup_fingerprint: str | None = None
    agent_ids: list[str] = field(default_factory=list)


@dataclass
class PendingDispatch(SerializableModel):
    token: str
    stage: State
    substep: VerifySubstep | None
    round_num: int
    provider: str
    result_path: str
    receipt_agent_id: str | None = None
    receipt_conflict: str | None = None


@dataclass
class RunState(SerializableModel):
    run_id: str
    repo_name: str
    state: State = State.INTAKE
    schema_version: int = 1
    created_at: str = ""
    updated_at: str = ""
    base_branch: str = "main"
    caller_agent_id: str | None = None
    origin_agent_id: str | None = None
    worktree_path: str | None = None
    branch: str | None = None
    created_worktree_by_factory: bool = False
    commit_message: str | None = None
    verify_substep: VerifySubstep | None = None
    reverify_origin: ReverifyOrigin | None = None
    pr_number: int | None = None
    pr_url: str | None = None
    head_sha: str | None = None
    last_verified_head_sha: str | None = None
    last_verified_tree_sha: str | None = None
    last_stage_tree_fp: str | None = None
    ui_evidence_gist_id: str | None = None
    ui_snapshot: dict[str, str] = field(default_factory=dict)
    last_review_head_sha: str | None = None
    last_review_blocking_fps: list[str] = field(default_factory=list)
    last_review_merge_allowed: bool = False
    allowed_ratchet_fingerprint: str | None = None
    pending_human_decision: str | None = None
    csr_post_push_resolve: dict[str, Any] | None = None
    last_error_summary: str | None = None
    budgets: BudgetLedger = field(default_factory=BudgetLedger)
    extra_budgets: BudgetLedger = field(default_factory=BudgetLedger)
    conflict_review_compensations: int = 0
    pending_conflict_review_compensation: PendingConflictReviewCompensation | None = None
    compensated_review_keys: list[str] = field(default_factory=list)
    active_agent: ActiveAgentRef | None = None
    escalation: EscalationInfo | None = None
    depends_on: list[str] = field(default_factory=list)
    queued_at: str | None = None
    queue_block_reason: str | None = None
    resume_target_state: State | None = None
    phase_wait: PhaseWaitState | None = None
    concurrency_metrics: ConcurrencyMetrics = field(default_factory=ConcurrencyMetrics)
    history: list[dict[str, Any]] = field(default_factory=list)
    ui_scope: dict[str, Any] | None = None
    ui_checkpoint: dict[str, Any] | None = None
    ui_scope_baseline: dict[str, Any] | None = None
    pending_ui_pr_number: int | None = None
    paseo_workspace: PaseoWorkspace | None = None
    pending_dispatch: PendingDispatch | None = None
    worktree_receipt_required: bool = False

    def dispatch_matches(self, stage: State | None) -> bool:
        """Match in-flight work to the stage and its UI checkpoint before resuming."""
        active, pending = self.active_agent, self.pending_dispatch
        if not active and not pending:
            return True
        if active and pending:
            return False
        step = (self.verify_substep or VerifySubstep.AUDIT_AND_WIKI) if stage == State.VERIFYING else None
        if stage == State.REVERIFYING or step == VerifySubstep.CAPTURE_AND_CHECK_UI:
            cp = self.ui_checkpoint or {}
            if cp.get("stage") != stage.value or cp.get("closed"):
                return False
            step = {"reviewing": VerifySubstep.CAPTURE_AND_CHECK_UI,
                    "scope_audit": VerifySubstep.AUDIT_AND_WIKI}.get(cp.get("phase"))
            if not step:
                return False
        if step in {VerifySubstep.COMMIT_AND_VERIFY, VerifySubstep.GATES}:
            return False
        if active:
            return (active.state, active.substep) == (stage, step)
        return (pending.stage, pending.substep) == (stage, step)


@dataclass
class StageResult(SerializableModel):
    status: str
    summary: str = ""
    commit_message: str | None = None
    modified_working_tree: bool = False
    csr_run_dir: str | None = None
    final_json_path: str | None = None
    publish_json_path: str | None = None
    triage_report_path: str | None = None
    csr_post_push_resolve: dict[str, Any] | None = None
    artifacts: list[str] = field(default_factory=list)
    defects: list[str] = field(default_factory=list)
    needs_human_reason: str | None = None
    ui_scope: dict[str, Any] | None = None


@dataclass
class CSRReviewOutcome(SerializableModel):
    head_sha: str
    merge_allowed: bool
    score: int | None = None
    open_blocking_fps: list[str] = field(default_factory=list)
    blocking_count: int = 0
    csr_run_dir: str = ""
    final_json_path: str = ""
    publish_json_path: str | None = None
    summary: str = ""


@dataclass
class CSRResolveOutcome(SerializableModel):
    status: str
    modified_working_tree: bool = False
    triage_report_path: str | None = None
    csr_post_push_resolve: dict[str, Any] | None = None
    summary: str = ""


@dataclass
class PRSnapshot(SerializableModel):
    number: int
    url: str
    state: str
    head_sha: str
    head_branch: str = ""
    base_branch: str = "main"
    is_draft: bool = False
    mergeable: str = "UNKNOWN"
    merge_state_status: str = "UNKNOWN"
    title: str = ""
    body: str = ""


@dataclass
class CIStatus(SerializableModel):
    head_sha: str
    state: str
    total_checks: int = 0
    passed_checks: int = 0
    failed_checks: list[dict[str, Any]] = field(default_factory=list)
    pending_checks: list[str] = field(default_factory=list)
    summary: str = ""


@dataclass
class UploadedAsset(SerializableModel):
    filename: str
    raw_url: str
    commit_sha: str = ""
    gist_id: str = ""


@dataclass
class AgentLaunchSpec(SerializableModel):
    cwd: str
    prompt: str
    title: str
    provider: str
    model: str | None = None
    thinking: str | None = None
    mode: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    timeout_sec: int = 1800
    origin_agent_id: str | None = None
    workspace_id: str | None = None


@dataclass
class AgentStatus(SerializableModel):
    agent_id: str
    status: str
    exit_code: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)
