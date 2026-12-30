"""L1 three-layer repository configuration registry and secret-path guard."""

from __future__ import annotations

import copy
import fnmatch
import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from factory.models import (
    DEFAULT_PASEO_NOTIFY_EVENTS,
    VALID_MERGE_METHODS,
    VALID_PASEO_NOTIFY_EVENTS,
    QueueConfig,
    RepoConfig,
)

DEFAULT_EXAMPLE_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "repos.example.json"
DEFAULT_USER_CONFIG_PATH = Path.home() / ".config" / "software-factory" / "repos.json"

_SECRET_SEGMENT_RE = re.compile(
    r"^(?:\.env(?:\.[^/\\]+)?|\.config\.json|.*\.(?:pem|key))$",
    re.IGNORECASE,
)
_SAFE_ENV_TEMPLATE_SUFFIXES: tuple[str, ...] = (".example", ".sample")
_WILDCARD_CHARS = frozenset({"*", "?", "["})
_GLOBAL_ONLY_NEW_QUEUE_KEYS: tuple[str, ...] = (
    "max_concurrent_verifications",
    "pre_verify_merge_wait_sec",
    "group_policies",
)
_POSITIVE_INT_QUEUE_KEYS: tuple[str, ...] = (
    "max_concurrent_runs",
    "max_concurrent_runs_per_repo",
    "max_concurrent_verifications",
    "weight",
)


class ConfigError(ValueError):
    """Raised when repository configuration is missing, malformed, or violates security rules."""


def _is_safe_env_template_basename(basename: str) -> bool:
    lower = basename.lower()
    if lower.startswith(".env.") and any(lower.endswith(sfx) for sfx in _SAFE_ENV_TEMPLATE_SUFFIXES):
        return True
    return any(lower.endswith(f".env{sfx}") for sfx in _SAFE_ENV_TEMPLATE_SUFFIXES)


def _is_env_wildcard_pattern(pattern: str) -> bool:
    lower = pattern.lower()
    return any(ch in lower for ch in _WILDCARD_CHARS) and ".env" in lower


def _matches_forbidden_glob(norm_path: str, parts: list[str], pattern: str) -> bool:
    pat = pattern.replace("\\", "/").strip()
    if not pat:
        return False
    basename = parts[-1]
    if fnmatch.fnmatchcase(norm_path, pat) or fnmatch.fnmatchcase(norm_path.lower(), pat.lower()):
        return True
    if pat.startswith("**/"):
        sub = pat[3:]
        if fnmatch.fnmatchcase(norm_path, sub) or fnmatch.fnmatchcase(norm_path.lower(), sub.lower()):
            return True
        if fnmatch.fnmatchcase(basename, sub) or fnmatch.fnmatchcase(basename.lower(), sub.lower()):
            return True
    if "/" not in pat:
        for seg in parts:
            if fnmatch.fnmatchcase(seg, pat) or fnmatch.fnmatchcase(seg.lower(), pat.lower()):
                return True
    return False


def validate_template_env_paths(paths: list[str], forbidden_globs: list[str]) -> None:
    """Validate `command_env_template_files` against path traversal and secret file rules."""
    if not isinstance(paths, list):
        raise ConfigError("command_env_template_files must be a list of relative file paths")

    for raw in paths:
        if not isinstance(raw, str):
            raise ConfigError(f"Template env path must be a string, got {type(raw).__name__}")
        stripped = raw.strip()
        if not stripped or "\x00" in stripped:
            raise ConfigError(f"Invalid empty or null-byte template env path: {raw!r}")

        normalized = stripped.replace("\\", "/")
        if normalized.startswith(("/", "~")) or Path(stripped).is_absolute():
            raise ConfigError(f"Absolute or home-relative template env path forbidden: {raw!r}")

        raw_parts = [p for p in normalized.split("/") if p]
        if not raw_parts:
            raise ConfigError(f"Invalid template env path: {raw!r}")
        if ":" in raw_parts[0]:
            raise ConfigError(f"Drive-qualified template env path forbidden: {raw!r}")
        if any(part == ".." for part in raw_parts):
            raise ConfigError(f"Path traversal forbidden in template env path: {raw!r}")

        parts = [part for part in raw_parts if part != "."]
        if not parts:
            raise ConfigError(f"Invalid template env path: {raw!r}")

        norm_path = "/".join(parts)
        basename = parts[-1]
        safe_template = _is_safe_env_template_basename(basename)

        # Every non-final segment must never be a secret filename/directory;
        # final segment must not match secret patterns unless it is an explicit safe template.
        for idx, seg in enumerate(parts):
            is_last = idx == len(parts) - 1
            if _SECRET_SEGMENT_RE.match(seg):
                if is_last and safe_template:
                    continue
                raise ConfigError(f"Secret file forbidden in command_env_template_files: {raw!r}")

        for pattern in forbidden_globs:
            if not isinstance(pattern, str):
                continue
            if safe_template and _is_env_wildcard_pattern(pattern):
                continue
            if _matches_forbidden_glob(norm_path, parts, pattern):
                raise ConfigError(
                    f"Template env path {raw!r} matches forbidden pattern {pattern!r}"
                )


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _normalize_repo_layer(layer: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten config-file sections (`csr`, `redlines`, `notifications`) into RepoConfig keys."""
    out: dict[str, Any] = {}
    for key, val in layer.items():
        if key in {"csr", "redlines", "notifications"}:
            continue
        out[key] = copy.deepcopy(val)

    csr = layer.get("csr")
    if isinstance(csr, Mapping):
        if "home" in csr and "csr_home" not in out:
            out["csr_home"] = csr["home"]
        if "auto_resolve" in csr and "csr_auto_resolve" not in out:
            out["csr_auto_resolve"] = csr["auto_resolve"]
        if "max_review_rounds" in csr:
            budgets = out.get("budgets")
            if not isinstance(budgets, dict):
                budgets = {}
                out["budgets"] = budgets
            if "max_review_rounds" not in budgets:
                budgets["max_review_rounds"] = csr["max_review_rounds"]

    redlines = layer.get("redlines")
    if isinstance(redlines, Mapping):
        if "ratchet_paths" in redlines and "ratchet_paths" not in out:
            out["ratchet_paths"] = copy.deepcopy(redlines["ratchet_paths"])
        if "forbidden_path_globs" in redlines and "forbidden_path_globs" not in out:
            out["forbidden_path_globs"] = copy.deepcopy(redlines["forbidden_path_globs"])

    notifications = layer.get("notifications")
    if isinstance(notifications, Mapping):
        if "desktop_notify" in notifications and "desktop_notify" not in out:
            out["desktop_notify"] = notifications["desktop_notify"]
        if "paseo_events" in notifications and "paseo_notify_events" not in out:
            out["paseo_notify_events"] = copy.deepcopy(notifications["paseo_events"])
        if "heartbeat_interval_sec" in notifications and "heartbeat_interval_sec" not in out:
            out["heartbeat_interval_sec"] = copy.deepcopy(notifications["heartbeat_interval_sec"])

    return out


def _read_json_config(path: Path, *, required: bool) -> dict[str, Any]:
    if not path.is_file():
        if required:
            raise ConfigError(f"Required configuration file not found: {path}")
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Failed to parse configuration file {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"Configuration file {path} must contain a JSON object")
    return parsed


def _validate_registry_envelope(data: Mapping[str, Any], source: Path) -> None:
    if not data:
        return
    version = data.get("version")
    if version is not None and version != 1:
        raise ConfigError(f"Unsupported config version {version!r} in {source}")
    defaults = data.get("defaults")
    if defaults is not None and not isinstance(defaults, Mapping):
        raise ConfigError(f"'defaults' must be an object in {source}")
    repos = data.get("repos")
    if repos is not None and not isinstance(repos, Mapping):
        raise ConfigError(f"'repos' must be an object in {source}")


def _resolve_repo_entry(
    repo_name_or_root: str | Path,
    merged_repos: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any], Path]:
    if isinstance(repo_name_or_root, str) and repo_name_or_root in merged_repos:
        entry = merged_repos[repo_name_or_root]
        raw_root = entry.get("root")
        if not isinstance(raw_root, str) or not raw_root.strip():
            raise ConfigError(f"Repository {repo_name_or_root!r} is missing a valid 'root' path")
        return repo_name_or_root, entry, Path(raw_root).expanduser().resolve()

    candidate_root = Path(repo_name_or_root).expanduser().resolve()
    for name, entry in merged_repos.items():
        raw_root = entry.get("root")
        if isinstance(raw_root, str) and raw_root.strip():
            entry_root = Path(raw_root).expanduser().resolve()
            if entry_root == candidate_root:
                return name, entry, candidate_root

    if candidate_root.is_dir():
        return candidate_root.name, {"root": str(candidate_root)}, candidate_root

    raise ConfigError(f"Unknown repository or non-existent directory: {repo_name_or_root!r}")


def list_registered_repo_names(
    user_config_path: Path | None = None,
    example_config_path: Path | None = None,
    *, reader: Callable[..., dict[str, Any]] = _read_json_config,
) -> list[str]:
    """Return sorted repository names from user config, falling back to example config."""
    example_path = Path(example_config_path) if example_config_path is not None else DEFAULT_EXAMPLE_CONFIG_PATH
    user_path = Path(user_config_path) if user_config_path is not None else DEFAULT_USER_CONFIG_PATH
    example_raw = reader(example_path, required=True)
    _validate_registry_envelope(example_raw, example_path)
    user_raw = reader(user_path, required=False)
    _validate_registry_envelope(user_raw, user_path)

    user_repos = user_raw.get("repos")
    if user_repos is not None and (user_config_path is not None or bool(user_repos)):
        return sorted(user_repos.keys())

    return sorted((example_raw.get("repos") or {}).keys())


def _reject_misplaced_global_queue_keys(raw_queue: Any, label: str, source: str) -> None:
    if not isinstance(raw_queue, Mapping):
        return
    for key in _GLOBAL_ONLY_NEW_QUEUE_KEYS:
        if key in raw_queue:
            raise ConfigError(
                f"Invalid queue.{key} in {source} for {label!r}: "
                f"{key!r} is global-only and must be configured under defaults.queue"
            )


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
    if "pre_verify_merge_wait_sec" in raw_queue:
        val = raw_queue["pre_verify_merge_wait_sec"]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ConfigError(
                f"Invalid queue.pre_verify_merge_wait_sec for {label!r}: expected int >= 0, got {val!r}"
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
    if "group_policies" in raw_queue:
        policies = raw_queue["group_policies"]
        if not isinstance(policies, Mapping):
            raise ConfigError(f"Invalid queue.group_policies for {label!r}: expected a JSON object")
        for group, scope in policies.items():
            if not isinstance(group, str) or not group or group != group.strip():
                raise ConfigError(
                    f"Invalid queue.group_policies for {label!r}: expected a non-empty group name without surrounding whitespace"
                )
            if not isinstance(scope, str) or scope not in ("run", "operation"):
                raise ConfigError(
                    f"Invalid queue.group_policies for {label!r}: expected 'run' or 'operation' for group {group!r}"
                )
    return raw_queue


def _validate_queue_config(qcfg: QueueConfig, label: str) -> None:
    for int_field in _POSITIVE_INT_QUEUE_KEYS:
        val = getattr(qcfg, int_field)
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise ConfigError(
                f"Invalid queue.{int_field} for {label!r}: expected int >= 1, got {val!r}"
            )
    if (
        isinstance(qcfg.pre_verify_merge_wait_sec, bool)
        or not isinstance(qcfg.pre_verify_merge_wait_sec, int)
        or qcfg.pre_verify_merge_wait_sec < 0
    ):
        raise ConfigError(
            f"Invalid queue.pre_verify_merge_wait_sec for {label!r}: "
            f"expected int >= 0, got {qcfg.pre_verify_merge_wait_sec!r}"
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


def _load_merged_layers(
    user_config_path: Path | None = None,
    example_config_path: Path | None = None,
    *, reader: Callable[..., dict[str, Any]] = _read_json_config,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    example_path = Path(example_config_path) if example_config_path is not None else DEFAULT_EXAMPLE_CONFIG_PATH
    user_path = Path(user_config_path) if user_config_path is not None else DEFAULT_USER_CONFIG_PATH

    example_raw = reader(example_path, required=True)
    _validate_registry_envelope(example_raw, example_path)
    user_raw = reader(user_path, required=False)
    _validate_registry_envelope(user_raw, user_path)

    merged_defaults = _normalize_repo_layer(example_raw.get("defaults") or {})
    if merged_defaults.get("paseo_notify_events") == list(DEFAULT_PASEO_NOTIFY_EVENTS):
        del merged_defaults["paseo_notify_events"]
    if user_raw.get("defaults"):
        merged_defaults = _deep_merge(
            merged_defaults, _normalize_repo_layer(user_raw["defaults"])
        )

    merged_repos: dict[str, dict[str, Any]] = {}
    for layer_raw in (example_raw, user_raw):
        repos_map = layer_raw.get("repos") or {}
        for repo_name, repo_val in repos_map.items():
            if not isinstance(repo_val, Mapping):
                raise ConfigError(f"Repository entry {repo_name!r} must be a JSON object")
            normalized_entry = _normalize_repo_layer(repo_val)
            if repo_name in merged_repos:
                merged_repos[repo_name] = _deep_merge(merged_repos[repo_name], normalized_entry)
            else:
                merged_repos[repo_name] = normalized_entry
    return merged_defaults, merged_repos


def _build_repo_config(
    repo_name: str,
    repo_entry: dict[str, Any],
    repo_root: Path,
    merged_defaults: dict[str, Any],
    defaults_queue: QueueConfig,
    *, reader: Callable[..., dict[str, Any]] = _read_json_config,
) -> RepoConfig:
    _reject_misplaced_global_queue_keys(
        repo_entry.get("queue"), repo_name, f"repos.{repo_name}.queue"
    )
    merged = _deep_merge(merged_defaults, repo_entry)

    repo_override_path = repo_root / ".factory" / "repo.json"
    if repo_override_raw := reader(repo_override_path, required=False):
        _reject_misplaced_global_queue_keys(
            repo_override_raw.get("queue"), repo_name, str(repo_override_path)
        )
        merged = _deep_merge(merged, _normalize_repo_layer(repo_override_raw))
    merged["name"] = str(merged.get("name") or repo_name)
    merged["root"] = str(Path(str(merged.get("root") or repo_root)).expanduser().resolve())
    if isinstance(merged.get("csr_home"), str) and merged["csr_home"].strip():
        merged["csr_home"] = str(Path(merged["csr_home"]).expanduser())
    if "queue" in merged:
        _validate_raw_queue_mapping(merged["queue"], merged["name"])

    try:
        cfg = RepoConfig.from_dict(merged)
        cfg.runner.validate()
        cfg.budgets.validate()
        if cfg.ui_evidence is not None:
            cfg.ui_evidence.validate()
    except (ValueError, TypeError, KeyError) as exc:
        raise ConfigError(f"Invalid RepoConfig for {repo_name!r}: {exc}") from exc
    if not cfg.name.strip() or not cfg.root.strip():
        raise ConfigError("RepoConfig.name and RepoConfig.root must be non-empty")
    if cfg.merge_method not in VALID_MERGE_METHODS:
        raise ConfigError(f"Unsupported merge_method {cfg.merge_method!r} for {cfg.name!r}")
    for ev in cfg.paseo_notify_events:
        if ev not in VALID_PASEO_NOTIFY_EVENTS:
            raise ConfigError(f"Unsupported notifications.paseo_events value {ev!r} for {cfg.name!r}")
    if (
        isinstance(cfg.heartbeat_interval_sec, bool)
        or not isinstance(cfg.heartbeat_interval_sec, int)
        or cfg.heartbeat_interval_sec < 0
    ):
        raise ConfigError(
            f"Invalid notifications.heartbeat_interval_sec for {cfg.name!r}: "
            f"expected int >= 0, got {cfg.heartbeat_interval_sec!r}"
        )
    if "paseo_notify_events" not in merged and cfg.heartbeat_interval_sec == 0:
        cfg.paseo_notify_events.remove("PROGRESS")
    _validate_queue_config(cfg.queue, cfg.name)
    cfg.queue.max_concurrent_runs = defaults_queue.max_concurrent_runs
    cfg.queue.max_concurrent_verifications = defaults_queue.max_concurrent_verifications
    cfg.queue.pre_verify_merge_wait_sec = defaults_queue.pre_verify_merge_wait_sec
    cfg.queue.group_policies = defaults_queue.group_policies.copy()
    validate_template_env_paths(cfg.command_env_template_files, cfg.forbidden_path_globs)
    return cfg


def load_repo_config(
    repo_name_or_root: str | Path,
    user_config_path: Path | None = None,
    example_config_path: Path | None = None,
    *, reader: Callable[..., dict[str, Any]] = _read_json_config,
) -> RepoConfig:
    """Load and validate a RepoConfig via 3-layer deep merge.

    Precedence (lowest -> highest):
    1. `config/repos.example.json` (or `example_config_path`)
    2. `~/.config/software-factory/repos.json` (or `user_config_path`)
    3. `<target_repo>/.factory/repo.json`
    """
    merged_defaults, merged_repos = _load_merged_layers(
        user_config_path=user_config_path,
        example_config_path=example_config_path, reader=reader,
    )
    defaults_queue = _parse_defaults_queue(merged_defaults)
    repo_name, repo_entry, repo_root = _resolve_repo_entry(repo_name_or_root, merged_repos)
    return _build_repo_config(repo_name, repo_entry, repo_root, merged_defaults, defaults_queue, reader=reader)


def load_all_repo_configs(
    user_config_path: Path | None = None,
    example_config_path: Path | None = None,
) -> tuple[QueueConfig, dict[str, RepoConfig]]:
    """Load and validate merged defaults.queue and all registered RepoConfigs."""
    merged_defaults, merged_repos = _load_merged_layers(
        user_config_path=user_config_path,
        example_config_path=example_config_path,
    )
    defaults_queue = _parse_defaults_queue(merged_defaults)

    repo_configs: dict[str, RepoConfig] = {}
    for repo_name in list_registered_repo_names(
        user_config_path=user_config_path,
        example_config_path=example_config_path,
    ):
        resolved_name, repo_entry, repo_root = _resolve_repo_entry(repo_name, merged_repos)
        repo_configs[resolved_name] = _build_repo_config(
            resolved_name, repo_entry, repo_root, merged_defaults, defaults_queue
        )
    return defaults_queue, repo_configs
