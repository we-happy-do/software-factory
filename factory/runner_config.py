"""L0 runner configuration and validation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from factory.model_base import (
    SerializableModel,
    _require_mode_id,
    _require_non_empty_str,
    _require_positive_int,
)

RUNNER_MODEL_ROLES: tuple[str, ...] = ("flash", "pro", "cross_validation")
_VALID_MODEL_ROLES: frozenset[str] = frozenset(RUNNER_MODEL_ROLES)
_MODEL_ROLE_FIELDS: frozenset[str] = frozenset({"provider", "model", "thinking"})

STAGE_MODEL_ROLES: dict[str, str] = {
    "local_fixing": "flash",
    "ci_fixing": "flash",
    "implementing": "pro",
    "resolving": "pro",
    "verifying_visual": "cross_validation",
    "reviewing": "cross_validation",
}


@dataclass(frozen=True)
class ResolvedStageRunner:
    provider: str
    model: str | None
    thinking: str | None
    mode: str | None
    timeout_sec: int


@dataclass
class RunnerConfig(SerializableModel):
    type: str = "paseo"
    default_provider: str = "better-paseo-antigravity"
    default_model: str | None = None
    default_thinking: str | None = None
    provider_modes: dict[str, str] = field(default_factory=dict)
    models: dict[str, dict[str, Any]] = field(default_factory=dict)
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
        if not isinstance(self.archive_agent_on_done, bool):
            raise ValueError("RunnerConfig.archive_agent_on_done must be a bool")
        if not isinstance(self.provider_modes, dict):
            raise ValueError("RunnerConfig.provider_modes must be a mapping")
        for provider, mode in self.provider_modes.items():
            _require_non_empty_str(provider, "RunnerConfig.provider_modes key")
            _require_mode_id(mode, f"RunnerConfig.provider_modes[{provider!r}]")
        if not isinstance(self.models, dict):
            raise ValueError("RunnerConfig.models must be a mapping")
        for role_name, role_cfg in self.models.items():
            _require_non_empty_str(role_name, "RunnerConfig.models key")
            if role_name not in _VALID_MODEL_ROLES:
                allowed = ", ".join(RUNNER_MODEL_ROLES)
                raise ValueError(
                    f"RunnerConfig.models[{role_name!r}] is not a supported role (expected one of: {allowed})"
                )
            if not isinstance(role_cfg, dict):
                raise ValueError(
                    f"RunnerConfig.models[{role_name!r}] must be a mapping, got {type(role_cfg).__name__}"
                )
            for key, value in role_cfg.items():
                if key not in _MODEL_ROLE_FIELDS:
                    raise ValueError(
                        f"RunnerConfig.models[{role_name!r}] contains unsupported key {key!r}"
                    )
                if value is not None:
                    _require_non_empty_str(value, f"RunnerConfig.models[{role_name!r}].{key}")
        if not isinstance(self.stage_overrides, dict):
            raise ValueError("RunnerConfig.stage_overrides must be a mapping")
        for stage_name, override in self.stage_overrides.items():
            _require_non_empty_str(stage_name, "RunnerConfig.stage_overrides key")
            if not isinstance(override, dict):
                raise ValueError(
                    f"RunnerConfig.stage_overrides[{stage_name!r}] must be a mapping, got {type(override).__name__}"
                )
            for key in ("provider", "model", "thinking"):
                if key in override and override[key] is not None:
                    _require_non_empty_str(
                        override[key], f"RunnerConfig.stage_overrides[{stage_name!r}].{key}"
                    )
            if "mode" in override and override["mode"] is not None:
                _require_mode_id(
                    override["mode"], f"RunnerConfig.stage_overrides[{stage_name!r}].mode"
                )
            if "timeout_sec" in override and override["timeout_sec"] is not None:
                _require_positive_int(
                    override["timeout_sec"],
                    f"RunnerConfig.stage_overrides[{stage_name!r}].timeout_sec",
                )

    def resolve_stage(
        self,
        stage_key: str,
        *,
        provider_override: str | None = None,
    ) -> ResolvedStageRunner:
        """Resolve effective per-stage runner parameters: stage_overrides > models[role] > default_*."""
        override = self.stage_overrides.get(stage_key)
        ov = override if isinstance(override, dict) else {}
        role_name = STAGE_MODEL_ROLES.get(stage_key)
        role_raw = self.models.get(role_name) if role_name else None
        role = role_raw if isinstance(role_raw, dict) else {}
        run_provider = (
            provider_override.strip()
            if isinstance(provider_override, str) and provider_override.strip()
            else None
        )

        provider = str(
            run_provider or ov.get("provider") or role.get("provider") or self.default_provider
        )
        model = ov.get("model") or role.get("model") or self.default_model
        thinking = ov.get("thinking") or role.get("thinking") or self.default_thinking
        mode = ov.get("mode") or self.provider_modes.get(provider)
        timeout_sec = int(ov.get("timeout_sec") or self.stage_timeout_sec)
        return ResolvedStageRunner(
            provider=provider,
            model=model,
            thinking=thinking,
            mode=mode,
            timeout_sec=timeout_sec,
        )

    def configured_stages(self) -> tuple[str, ...]:
        """Return stage keys affected by non-empty model roles or explicit stage overrides."""
        stages: list[str] = []
        seen: set[str] = set()
        for stage, role_name in STAGE_MODEL_ROLES.items():
            role_cfg = self.models.get(role_name)
            if isinstance(role_cfg, dict) and any(v is not None for v in role_cfg.values()):
                stages.append(stage)
                seen.add(stage)
        for stage in self.stage_overrides:
            if stage not in seen:
                stages.append(stage)
                seen.add(stage)
        return tuple(stages)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunnerConfig:
        cfg = super().from_dict(data)
        cfg.validate()
        return cfg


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
    open_blocking_details: list[dict[str, Any]] = field(default_factory=list)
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
    observed_head_sha: str | None = None
    observed_at: str | None = None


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
    observed_at: str | None = None
