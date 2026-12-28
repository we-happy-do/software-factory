"""L3 SCM adapter registry and factory."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from factory.scm.base import SCMAdapter, SCMError
from factory.scm.github import EvidenceUploadError, GitHubAdapter

SCMFactory = Callable[..., SCMAdapter]

_SCM_REGISTRY: dict[str, SCMFactory] = {}


def register_scm_adapter(kind: str, factory_fn: SCMFactory) -> None:
    """Register a custom SCMAdapter factory (primarily for test stubs or extensions)."""
    key = kind.strip().lower()
    if not key:
        raise ValueError("SCM adapter kind must be non-empty")
    _SCM_REGISTRY[key] = factory_fn


def unregister_scm_adapter(kind: str) -> None:
    """Remove a previously registered custom SCMAdapter factory if present."""
    _SCM_REGISTRY.pop(kind.strip().lower(), None)


def create_scm_adapter(kind: str = "github", **kwargs: Any) -> SCMAdapter:
    """Instantiate an SCMAdapter by kind (defaults to GitHubAdapter)."""
    key = kind.strip().lower()
    if key in _SCM_REGISTRY:
        return _SCM_REGISTRY[key](**kwargs)
    if key == "github":
        return GitHubAdapter(**kwargs)
    raise SCMError(f"Unsupported SCM adapter kind: {kind!r}", code="UNSUPPORTED_SCM")


__all__ = [
    "EvidenceUploadError",
    "GitHubAdapter",
    "SCMAdapter",
    "SCMError",
    "SCMFactory",
    "create_scm_adapter",
    "register_scm_adapter",
    "unregister_scm_adapter",
]
