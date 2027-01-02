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
    MANAGEMENT_MODES,
    VALID_MERGE_METHODS,
    VALID_PASEO_NOTIFY_EVENTS,
    WHITEBOARD_THEMES,
    QueueConfig,
    RepoConfig,
)
from factory.registry_queue import (
    ConfigError,
    _parse_defaults_queue,
    _validate_queue_config,
    _validate_raw_queue_mapping,
)

DEFAULT_EXAMPLE_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "repos.example.json"
DEFAULT_USER_CONFIG_PATH = Path.home() / ".config" / "software-factory" / "repos.json"

_SECRET_SEGMENT_RE = re.compile(
    r"^(?:\.env(?:\.[^/\\]+)?|\.config\.json|.*\.(?:pem|key))$",
    re.IGNORECASE,
)
_SAFE_ENV_TEMPLATE_SUFFIXES: tuple[str, ...] = (".example", ".sample")
_WILDCARD_CHARS = frozenset({"*", "?", "["})


def _is_safe_env_template_basename(basename: str) -> bool:
    lower = basename.lower()
    if lower.startswith(".env.") and any(
        lower.endswith(sfx) for sfx in _SAFE_ENV_TEMPLATE_SUFFIXES
    ):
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
        if fnmatch.fnmatchcase(norm_path, sub) or fnmatch.fnmatchcase(
            norm_path.lower(), sub.lower()
        ):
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
    """Flatten config-file sections into RepoConfig keys."""
    out: dict[str, Any] = {}
    for key, val in layer.items():
        if key in {"csr", "redlines", "notifications", "whiteboard"}:
            continue
        out[key] = copy.deepcopy(val)

    whiteboard = layer.get("whiteboard", {})
    if not isinstance(whiteboard, Mapping):
        raise ConfigError("whiteboard must be a JSON object")
    if "theme" in whiteboard:
        if whiteboard["theme"] not in WHITEBOARD_THEMES:
            raise ConfigError("whiteboard.theme must be dark or light")
        out["whiteboard_theme"] = whiteboard["theme"]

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

    runner = layer.get("runner", {})
    if not isinstance(runner, Mapping):
        raise ConfigError("runner must be a JSON object")
    if "archive_agent_on_done" in runner and not isinstance(runner["archive_agent_on_done"], bool):
        raise ConfigError("runner.archive_agent_on_done must be a boolean")
    notifications = layer.get("notifications", {})
    if not isinstance(notifications, Mapping):
        raise ConfigError("notifications must be a JSON object")
    for section in (notifications, out):
        if "management_mode" in section and section["management_mode"] not in MANAGEMENT_MODES:
            raise ConfigError("Invalid management_mode")
    if notifications:
        if "management_mode" in notifications:
            out.setdefault("management_mode", notifications["management_mode"])
        if "desktop_notify" in notifications and "desktop_notify" not in out:
            out["desktop_notify"] = notifications["desktop_notify"]
        if "sync_caller_title" in notifications and "sync_caller_title" not in out:
            out["sync_caller_title"] = notifications["sync_caller_title"]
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
) -> tuple[str, dict[str, Any] | None, Path]:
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
        return candidate_root.name, None, candidate_root

    raise ConfigError(f"Unknown repository or non-existent directory: {repo_name_or_root!r}")


def list_registered_repo_names(
    user_config_path: Path | None = None,
    example_config_path: Path | None = None,
    *,
    reader: Callable[..., dict[str, Any]] = _read_json_config,
) -> list[str]:
    """Return only names available for lookup in the active registry."""
    return sorted(_load_merged_layers(user_config_path, example_config_path, reader=reader)[1])


def _load_merged_layers(
    user_config_path: Path | None = None,
    example_config_path: Path | None = None,
    *,
    reader: Callable[..., dict[str, Any]] = _read_json_config,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    example_path = (
        Path(example_config_path)
        if example_config_path is not None
        else DEFAULT_EXAMPLE_CONFIG_PATH
    )
    user_path = Path(user_config_path) if user_config_path is not None else DEFAULT_USER_CONFIG_PATH

    example_raw = reader(example_path, required=True)
    _validate_registry_envelope(example_raw, example_path)
    user_raw = reader(user_path, required=False)
    _validate_registry_envelope(user_raw, user_path)

    merged_defaults = _normalize_repo_layer(example_raw.get("defaults") or {})
    if merged_defaults.get("paseo_notify_events") == list(DEFAULT_PASEO_NOTIFY_EVENTS):
        del merged_defaults["paseo_notify_events"]
    if user_raw.get("defaults"):
        merged_defaults = _deep_merge(merged_defaults, _normalize_repo_layer(user_raw["defaults"]))

    active = user_raw if user_raw or user_path.is_file() else example_raw
    registered = active.get("repos") or {}
    merged_repos: dict[str, dict[str, Any]] = {}
    for layer_raw in (example_raw, user_raw):
        repos_map = layer_raw.get("repos") or {}
        for repo_name, repo_val in repos_map.items():
            if repo_name not in registered:
                continue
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
    repo_root: Path | None,
    merged_defaults: dict[str, Any],
    defaults_queue: QueueConfig,
    *,
    reader: Callable[..., dict[str, Any]] = _read_json_config,
) -> RepoConfig:
    merged = _deep_merge(merged_defaults, repo_entry)

    if repo_root and (
        repo_override_raw := reader(repo_root / ".factory" / "repo.json", required=False)
    ):
        merged = _deep_merge(merged, _normalize_repo_layer(repo_override_raw))
    merged["name"] = str(merged.get("name") or repo_name)
    merged["root"] = str(Path(str(merged.get("root") or repo_root or ".")).expanduser().resolve())
    if isinstance(merged.get("csr_home"), str) and merged["csr_home"].strip():
        merged["csr_home"] = str(Path(merged["csr_home"]).expanduser())
    if "queue" in merged:
        _validate_raw_queue_mapping(merged["queue"], merged["name"])

    try:
        cfg = RepoConfig.from_dict(merged)
        cfg.runner.validate()
        if cfg.ui_evidence is not None:
            cfg.ui_evidence.validate()
    except (ValueError, TypeError, KeyError) as exc:
        raise ConfigError(f"Invalid RepoConfig for {repo_name!r}: {exc}") from exc
    if cfg.whiteboard_theme not in WHITEBOARD_THEMES:
        raise ConfigError("whiteboard.theme must be dark or light")
    if not cfg.name.strip() or not cfg.root.strip():
        raise ConfigError("RepoConfig.name and RepoConfig.root must be non-empty")
    if cfg.merge_method not in VALID_MERGE_METHODS:
        raise ConfigError(f"Unsupported merge_method {cfg.merge_method!r} for {cfg.name!r}")
    for ev in cfg.paseo_notify_events:
        if ev not in VALID_PASEO_NOTIFY_EVENTS:
            raise ConfigError(
                f"Unsupported notifications.paseo_events value {ev!r} for {cfg.name!r}"
            )
    if not isinstance(cfg.sync_caller_title, bool):
        raise ConfigError(
            f"Invalid notifications.sync_caller_title for {cfg.name!r}: "
            f"expected bool, got {cfg.sync_caller_title!r}"
        )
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
    for idx, cmd in enumerate(cfg.post_merge_commands, start=1):
        if not cmd or any(not isinstance(tok, str) or not tok.strip() for tok in cmd):
            raise ConfigError(
                f"Invalid post_merge_commands[{idx - 1}] for {cfg.name!r}: "
                "must be a non-empty list of non-empty strings"
            )
    if not isinstance(cfg.post_merge_prompt, str):
        raise ConfigError(
            f"Invalid post_merge_prompt for {cfg.name!r}: "
            f"expected str, got {type(cfg.post_merge_prompt).__name__}"
        )
    validate_template_env_paths(cfg.command_env_template_files, cfg.forbidden_path_globs)
    return cfg


def standalone_queue(root: Path, user_config_path: Path | None) -> QueueConfig | None:
    """Get queue defaults for a path-only repo without loading unrelated overrides."""
    defaults, repos = _load_merged_layers(user_config_path)
    _, entry, _ = _resolve_repo_entry(root, repos)
    return _parse_defaults_queue(defaults) if entry is None else None


def load_defaults_config(user_config_path: Path) -> RepoConfig:
    """Validate defaults without reading overrides from the caller's working directory."""
    defaults, _ = _load_merged_layers(user_config_path)
    return _build_repo_config("defaults", {}, None, defaults, _parse_defaults_queue(defaults))


def load_repo_config(
    repo_name_or_root: str | Path,
    user_config_path: Path | None = None,
    example_config_path: Path | None = None,
    *,
    reader: Callable[..., dict[str, Any]] = _read_json_config,
    require_commands: bool = False,
) -> RepoConfig:
    """Load and validate a RepoConfig via 3-layer deep merge.

    Precedence (lowest -> highest):
    1. `config/repos.example.json` (or `example_config_path`)
    2. `~/.config/software-factory/repos.json` (or `user_config_path`)
    3. `<target_repo>/.factory/repo.json`
    """
    merged_defaults, merged_repos = _load_merged_layers(
        user_config_path=user_config_path,
        example_config_path=example_config_path,
        reader=reader,
    )
    defaults_queue = _parse_defaults_queue(merged_defaults)
    repo_name, repo_entry, repo_root = _resolve_repo_entry(repo_name_or_root, merged_repos)
    cfg = _build_repo_config(
        repo_name,
        repo_entry or {"root": str(repo_root)},
        repo_root,
        merged_defaults,
        defaults_queue,
        reader=reader,
    )
    if repo_entry is None and not cfg.commands.get("verify"):
        if check := cfg.commands.get("check"):
            cfg.commands["verify"] = check.copy()
        elif require_commands:
            raise ConfigError(
                f"未登记仓库缺少 commands.check 或 commands.verify，请在 {repo_root}/.factory/repo.json "
                '配置项目校验命令，例如 {"commands":{"check":["make","check"],"verify":["make","verify"]}}'
            )
    return cfg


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
    for repo_name in sorted(merged_repos):
        resolved_name, _, repo_root = _resolve_repo_entry(repo_name, merged_repos)
        repo_configs[resolved_name] = _build_repo_config(
            resolved_name, merged_repos[repo_name], repo_root, merged_defaults, defaults_queue
        )
    return defaults_queue, repo_configs
