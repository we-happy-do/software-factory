"""L3 Agent runner registry and factory."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from factory.runner.base import AgentRunner, RunnerError
from factory.runner.paseo import PaseoRunner

RunnerFactory = Callable[..., AgentRunner]

_RUNNER_REGISTRY: dict[str, RunnerFactory] = {}


def register_runner(kind: str, factory_fn: RunnerFactory) -> None:
    """Register a custom AgentRunner factory (primarily for test stubs or extensions)."""
    key = kind.strip().lower()
    if not key:
        raise ValueError("runner kind must be non-empty")
    _RUNNER_REGISTRY[key] = factory_fn


def unregister_runner(kind: str) -> None:
    """Remove a previously registered custom AgentRunner factory if present."""
    _RUNNER_REGISTRY.pop(kind.strip().lower(), None)


def create_runner(kind: str = "paseo", **kwargs: Any) -> AgentRunner:
    """Instantiate an AgentRunner by kind (defaults to PaseoRunner)."""
    key = kind.strip().lower()
    if key in _RUNNER_REGISTRY:
        return _RUNNER_REGISTRY[key](**kwargs)
    if key == "paseo":
        return PaseoRunner(**kwargs)
    raise RunnerError(f"Unsupported runner kind: {kind!r}", code="UNSUPPORTED_RUNNER")


__all__ = [
    "AgentRunner",
    "PaseoRunner",
    "RunnerError",
    "RunnerFactory",
    "create_runner",
    "register_runner",
    "unregister_runner",
]
