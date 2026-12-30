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
        if not isinstance(self.archive_agent_on_done, bool):
            raise ValueError("RunnerConfig.archive_agent_on_done must be a bool")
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
