"""L1 queue configuration validation shared by registry loaders."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from factory.models import QueueConfig

_POSITIVE_INT_QUEUE_KEYS: tuple[str, ...] = (
    "max_concurrent_runs",
    "max_concurrent_runs_per_repo",
    "weight",
)


class ConfigError(ValueError):
    """Raised when repository configuration is missing, malformed, or violates security rules."""


def _validate_raw_queue_mapping(raw_queue: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(raw_queue, Mapping):
        raise ConfigError(f"Invalid queue config for {label!r}: 'queue' must be a JSON object")
    for int_field in _POSITIVE_INT_QUEUE_KEYS:
        if int_field in raw_queue:
            val = raw_queue[int_field]
            if isinstance(val, bool) or not isinstance(val, int):
                raise ConfigError(
                    f"Invalid queue.{int_field} for {label!r}: expected int >= 1, got {val!r}"
                )
    if "concurrency_group" in raw_queue and raw_queue["concurrency_group"] is not None:
        val = raw_queue["concurrency_group"]
        if not isinstance(val, str):
            raise ConfigError(
                f"Invalid queue.concurrency_group for {label!r}: expected string or null, got {type(val).__name__}"
            )
    if "auto_pull_on_merge" in raw_queue and not isinstance(raw_queue["auto_pull_on_merge"], bool):
        val = raw_queue["auto_pull_on_merge"]
        raise ConfigError(
            f"Invalid queue.auto_pull_on_merge for {label!r}: expected bool, got {val!r}"
        )
    if "state_dir" in raw_queue and raw_queue["state_dir"] is not None:
        val = raw_queue["state_dir"]
        if not isinstance(val, str):
            raise ConfigError(
                f"Invalid queue.state_dir for {label!r}: expected string or null, got {type(val).__name__}"
            )
    return raw_queue


def _validate_queue_config(qcfg: QueueConfig, label: str) -> None:
    for int_field in _POSITIVE_INT_QUEUE_KEYS:
        val = getattr(qcfg, int_field)
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise ConfigError(
                f"Invalid queue.{int_field} for {label!r}: expected int >= 1, got {val!r}"
            )
    if qcfg.concurrency_group is not None:
        if not isinstance(qcfg.concurrency_group, str) or not qcfg.concurrency_group.strip():
            raise ConfigError(
                f"Invalid queue.concurrency_group for {label!r}: must be a non-empty string or null"
            )
        qcfg.concurrency_group = qcfg.concurrency_group.strip()
    if not isinstance(qcfg.auto_pull_on_merge, bool):
        raise ConfigError(
            f"Invalid queue.auto_pull_on_merge for {label!r}: expected bool, got {qcfg.auto_pull_on_merge!r}"
        )
    if qcfg.state_dir is not None:
        if not isinstance(qcfg.state_dir, str) or not qcfg.state_dir.strip():
            raise ConfigError(
                f"Invalid queue.state_dir for {label!r}: must be a non-empty string or null"
            )
        qcfg.state_dir = str(Path(qcfg.state_dir.strip()).expanduser())


def _parse_defaults_queue(merged_defaults: dict[str, Any]) -> QueueConfig:
    if "queue" in merged_defaults:
        raw_defaults_queue = _validate_raw_queue_mapping(merged_defaults["queue"], "defaults")
        try:
            defaults_queue = QueueConfig.from_dict(raw_defaults_queue)
        except (ValueError, TypeError, KeyError) as exc:
            raise ConfigError(f"Invalid defaults.queue: {exc}") from exc
    else:
        defaults_queue = QueueConfig()
    _validate_queue_config(defaults_queue, "defaults")
    return defaults_queue
