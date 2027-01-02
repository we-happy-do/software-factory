"""L3 pure JSON parsing and runner-config validation helpers for PaseoRunner."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from factory.models import RepoConfig


def _extract_str_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_agent_id(payload: Any) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    direct = _extract_str_field(payload, ("id", "agentId", "agent_id"))
    if direct:
        return direct
    for nested_key in ("agent", "data"):
        nested = payload.get(nested_key)
        if isinstance(nested, Mapping):
            found = _extract_str_field(nested, ("id", "agentId", "agent_id"))
            if found:
                return found
    return None


def _extract_exit_code(payload: Mapping[str, Any], default: int | None) -> int | None:
    for container in (payload, payload.get("agent"), payload.get("data")):
        if not isinstance(container, Mapping):
            continue
        for key in ("exitCode", "exit_code"):
            val = container.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                return val
    return default


def _extract_status_text(payload: Mapping[str, Any]) -> str | None:
    for container in (payload, payload.get("agent"), payload.get("data")):
        if not isinstance(container, Mapping):
            continue
        if container.get("timedOut") is True or container.get("timed_out") is True:
            return "timeout"
        raw_status = _extract_str_field(container, ("status", "state"))
        if raw_status:
            return raw_status.lower()
    return None


def _format_log_entry(entry: Any) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, Mapping):
        for key in ("text", "message", "content", "summary"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                prefix = entry.get("type") or entry.get("event") or entry.get("level")
                return f"[{prefix}] {val}" if isinstance(prefix, str) and prefix.strip() else val
        return json.dumps(dict(entry), ensure_ascii=False)
    return str(entry)


def _format_logs_output(stdout: str) -> str:
    stripped = stdout.strip()
    if not stripped:
        return ""
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return stripped
    if isinstance(parsed, str):
        return parsed
    if isinstance(parsed, list):
        return "\n".join(_format_log_entry(item) for item in parsed)
    if isinstance(parsed, Mapping):
        for key in ("logs", "entries", "events", "items"):
            seq = parsed.get(key)
            if isinstance(seq, list):
                return "\n".join(_format_log_entry(item) for item in seq)
        for key in ("text", "output"):
            val = parsed.get(key)
            if isinstance(val, str):
                return val
        return json.dumps(dict(parsed), ensure_ascii=False)
    return stripped


def parse_options(raw: Any, *, lower: bool = False) -> set[str]:
    """Parse comma-delimited string or list of option names into a normalized set."""
    seq = raw.split(",") if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
    return {(s.lower() if lower else s) for x in seq if isinstance(x, str) and (s := x.strip())}


def evaluate_daemon_status_payload(payload: dict[str, Any]) -> tuple[bool, str]:
    """Evaluate a parsed daemon status JSON payload for reachability and health."""
    local_daemon = str(payload.get("localDaemon") or "").strip().lower()
    connected = str(payload.get("connectedDaemon") or "").strip().lower()
    listen = str(payload.get("listen") or "").strip()
    providers = payload.get("providers")
    avail_count = (
        sum(1 for p in providers if isinstance(p, dict) and p.get("available") is True)
        if isinstance(providers, list)
        else 0
    )

    if connected == "reachable":
        mode = "running" if local_daemon == "running" else "reachable"
        return True, f"paseo daemon {mode} ({listen or 'remote'}, available_providers={avail_count})"
    if local_daemon == "running" and not connected:
        return True, f"paseo daemon running ({listen or 'local'}, available_providers={avail_count})"
    return (
        False,
        f"paseo daemon unhealthy (localDaemon={local_daemon or 'unknown'}, connectedDaemon={connected or 'unknown'})",
    )


_PASEO_MODE_LABEL_ALIASES: dict[tuple[str, str], str] = {
    ("codex", "default permissions"): "auto",
}


def _mode_label_to_id(provider: str, raw_label: str) -> str:
    stripped = raw_label.strip()
    alias = _PASEO_MODE_LABEL_ALIASES.get((provider.lower(), stripped.lower()))
    if alias is not None:
        return alias
    if "://" in stripped:
        return stripped
    if any(ch.isspace() or ch.isupper() for ch in stripped):
        return re.sub(r"[\s_]+", "-", stripped.lower())
    return stripped


def _parse_provider_mode_ids(provider: str, entry: Mapping[str, Any]) -> set[str] | None:
    if "modeIds" in entry and entry.get("modeIds") is not None:
        return parse_options(entry.get("modeIds"), lower=False)
    if "modes" not in entry or entry.get("modes") is None:
        return None
    raw_modes = entry.get("modes")
    if isinstance(raw_modes, list):
        has_display_label = any(isinstance(item, str) and any(ch.isspace() for ch in item.strip()) for item in raw_modes)
        ids: set[str] = set()
        for item in raw_modes:
            if isinstance(item, Mapping):
                mid = _extract_str_field(item, ("id", "mode"))
                if mid:
                    ids.add(mid)
            elif isinstance(item, str) and (s := item.strip()):
                ids.add(_mode_label_to_id(provider, s) if has_display_label else s)
        if has_display_label and ids:
            default_mode = _extract_str_field(entry, ("defaultMode", "default_mode"))
            if default_mode and not any(ch.isspace() for ch in default_mode):
                ids.add(default_mode)
        return ids
    if isinstance(raw_modes, str):
        labels = [s for part in raw_modes.split(",") if (s := part.strip())]
        if not labels:
            return set()
        ids = {_mode_label_to_id(provider, label) for label in labels}
        default_mode = _extract_str_field(entry, ("defaultMode", "default_mode"))
        if default_mode and not any(ch.isspace() for ch in default_mode):
            ids.add(default_mode)
        return ids
    return None


def _format_mode_issue(label: str, mode: str, prov: str, allowed_modes: set[str]) -> str:
    if not allowed_modes:
        return f"{label}: invalid mode {mode!r} for provider {prov!r} (provider supports no explicit modes)"
    available = ", ".join(sorted(allowed_modes))
    return f"{label}: invalid mode {mode!r} for provider {prov!r} (available mode IDs: {available})"


def parse_provider_inventory(raw_providers: list[dict[str, Any]]) -> dict[str, tuple[str, set[str] | None]]:
    """Normalize raw provider entries into `{provider_name: (status, allowed_mode_ids)}`."""
    providers: dict[str, tuple[str, set[str] | None]] = {}
    for entry in raw_providers:
        name = str(entry.get("provider") or entry.get("id") or "").strip()
        if name:
            st = str(entry.get("status") or ("available" if entry.get("available") is True else "")).strip().lower()
            providers[name] = (st, _parse_provider_mode_ids(name, entry))
    return providers


def collect_runner_config_targets(
    repo_configs: list[RepoConfig],
    providers: dict[str, tuple[str, set[str] | None]],
) -> tuple[
    set[str],
    list[tuple[str, str, str, str | None, str | None, str | None]],
    list[str],
]:
    """Collect effective per-stage runner specs, available referenced providers, and provider-level issues."""
    issues: list[str] = []
    referenced: set[str] = set()
    effective_specs: list[tuple[str, str, str, str | None, str | None, str | None]] = []
    for repo in repo_configs:
        rcfg = repo.runner
        referenced.add(rcfg.default_provider)
        effective_specs.append(
            (
                repo.name,
                "default",
                rcfg.default_provider,
                rcfg.default_model,
                rcfg.default_thinking,
                rcfg.provider_modes.get(rcfg.default_provider),
            )
        )
        for stage in rcfg.configured_stages():
            resolved = rcfg.resolve_stage(stage)
            referenced.add(resolved.provider)
            effective_specs.append(
                (
                    repo.name,
                    stage,
                    resolved.provider,
                    resolved.model,
                    resolved.thinking,
                    resolved.mode,
                )
            )
        for prov, mode in rcfg.provider_modes.items():
            info = providers.get(prov)
            if info and info[0] == "available" and info[1] is not None and mode not in info[1]:
                issues.append(_format_mode_issue(f"{repo.name}.provider_modes[{prov!r}]", mode, prov, info[1]))

    available_refs: set[str] = set()
    for prov in sorted(referenced):
        info = providers.get(prov)
        if info is None:
            issues.append(f"unknown provider {prov!r}")
        elif info[0] != "available":
            issues.append(f"provider {prov!r} is {info[0] or 'unavailable'}")
        else:
            available_refs.add(prov)

    return available_refs, effective_specs, issues


def validate_runner_models(
    effective_specs: list[tuple[str, str, str, str | None, str | None, str | None]],
    providers: dict[str, tuple[str, set[str] | None]],
    available_refs: set[str],
    models_cache: dict[str, list[dict[str, Any]] | None],
) -> list[str]:
    """Validate effective modes, models, and thinking options against provider inventories."""
    issues: list[str] = []
    for repo_name, stage, prov, model, thinking, mode in effective_specs:
        if prov not in available_refs:
            continue
        allowed_modes = providers[prov][1]
        if mode is not None and allowed_modes is not None and mode not in allowed_modes:
            issues.append(_format_mode_issue(f"{repo_name}.{stage}", mode, prov, allowed_modes))
        model_items = models_cache.get(prov)
        if model_items is None:
            continue
        if model:
            matched = next((m for m in model_items if m.get("id") == model or m.get("model") == model), None)
            if matched is None:
                issues.append(f"{repo_name}.{stage}: unknown model {model!r} for provider {prov!r}")
            elif thinking:
                t_opts = parse_options(matched.get("thinkingOptionIds")) or parse_options(
                    matched.get("thinkingOptions")
                )
                if thinking not in t_opts:
                    issues.append(f"{repo_name}.{stage}: invalid thinking {thinking!r} for model {model!r}")
        elif thinking:
            union = {
                opt
                for m in model_items
                for opt in (
                    parse_options(m.get("thinkingOptionIds")) or parse_options(m.get("thinkingOptions"))
                )
            }
            if thinking not in union:
                issues.append(f"{repo_name}.{stage}: invalid thinking {thinking!r} for provider {prov!r}")
    return issues


_PERMANENT_AGENT_CREATE_MARKERS: tuple[str, ...] = (
    "timed out",
    "timeout",
    "deadline exceeded",
    "unknown provider",
    "invalid provider",
    "provider not found",
    "unknown model",
    "invalid model",
    "model not found",
    "invalid mode",
    "invalid thinking",
    "unauthorized",
    "forbidden",
    "permission denied",
    "authentication failed",
    "invalid api key",
    "cwd does not exist",
    "directory does not exist",
    "no such file or directory",
    "econnrefused",
    "enoent",
    "not running",
    "cannot connect",
    "failed to connect",
)


def _extract_error_from_mapping(obj: Mapping[str, Any]) -> tuple[str, str] | None:
    nested = obj.get("error")
    containers: tuple[Mapping[str, Any], ...] = (nested, obj) if isinstance(nested, Mapping) else (obj,)
    for container in containers:
        code = _extract_str_field(container, ("code",))
        if code is not None:
            message = _extract_str_field(container, ("message", "detail", "error")) or ""
            return code, message
    return None


def _extract_error_from_stream(stream: str) -> tuple[str, str] | None:
    stripped = stream.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, Mapping):
        found = _extract_error_from_mapping(parsed)
        if found is not None:
            return found
    decoder = json.JSONDecoder()
    idx = 0
    while (brace_idx := stripped.find("{", idx)) != -1:
        try:
            obj, end_idx = decoder.raw_decode(stripped, brace_idx)
        except json.JSONDecodeError:
            idx = brace_idx + 1
            continue
        if isinstance(obj, Mapping):
            found = _extract_error_from_mapping(obj)
            if found is not None:
                return found
        idx = max(end_idx, brace_idx + 1)
    return None


def extract_paseo_error_info(stdout: str, stderr: str) -> tuple[str | None, str]:
    """Extract structured error code and message from Paseo CLI stderr/stdout."""
    for stream in (stderr, stdout):
        found = _extract_error_from_stream(stream)
        if found is not None:
            return found
    return None, ""


def is_config_rejection(stdout: str, stderr: str) -> bool:
    """Require one unambiguous creation error, without a competing receipt."""
    if bool(stdout.strip()) == bool(stderr.strip()):
        return False
    try:
        payload = json.loads(stdout.strip() or stderr.strip())
    except ValueError:
        return False
    if not isinstance(payload, dict) or set(payload) != {"error"}:
        return False
    error = payload["error"]
    return (
        isinstance(error, dict) and set(error) == {"code", "message"}
        and error["code"] == "AGENT_CREATE_FAILED"
        and isinstance(error["message"], str)
        and bool(re.fullmatch(
            r"(?:(?:unknown|invalid) (?:model|provider)|invalid (?:mode|thinking))[: ]+[-\w./:]+",
            error["message"], re.IGNORECASE,
        ))
    )


def is_retryable_launch_failure(returncode: int, stdout: str, stderr: str) -> bool:
    """Return True only for deterministic transient AGENT_CREATE_FAILED launch failures."""
    if isinstance(returncode, bool) or not isinstance(returncode, int) or returncode == 0:
        return False
    code, message = extract_paseo_error_info(stdout, stderr)
    if code is None or code.strip().upper() != "AGENT_CREATE_FAILED":
        return False
    combined = f"{message}\n{stderr}\n{stdout}".lower()
    return not any(marker in combined for marker in _PERMANENT_AGENT_CREATE_MARKERS)


_TRANSIENT_WAIT_MARKERS: tuple[str, ...] = ("transport closed", "code 1006", "connection reset")
_WAIT_EOF_RE = re.compile(r"\beof\b")
_QUOTA_429_RE = re.compile(r"\b429\b")
_QUOTA_KEYWORD_RE = re.compile(r"\b(?:allowance|quota|rate[-_ ]?limit(?:ed|_exceeded)?)\b", re.IGNORECASE)


def is_retryable_wait_failure(returncode: int, stdout: str, stderr: str) -> bool:
    """Return True only for transient WAIT_FAILED transport disconnect errors."""
    if isinstance(returncode, bool) or not isinstance(returncode, int) or returncode == 0:
        return False
    code, message = extract_paseo_error_info(stdout, stderr)
    if code is None or code.strip().upper() != "WAIT_FAILED":
        return False
    combined = f"{message}\n{stderr}\n{stdout}".lower()
    return any(m in combined for m in _TRANSIENT_WAIT_MARKERS) or bool(_WAIT_EOF_RE.search(combined))


def detect_provider_quota_error(log_text: str) -> str | None:
    """Return the latest concise 429 quota/rate-limit error line from agent tail logs, if any."""
    if not log_text or not log_text.strip():
        return None
    for raw_line in reversed(log_text.splitlines()):
        line = " ".join(raw_line.split())
        if line and _QUOTA_429_RE.search(line) and _QUOTA_KEYWORD_RE.search(line):
            return line if len(line) <= 240 else f"{line[:237]}..."
    return None


def provider_launch_lock_filename(
    provider: str,
    *,
    host: str | None = None,
    home: str | None = None,
) -> str:
    """Build a normalized, traversal-safe SHA-256 lock filename for `(host, home, provider)`."""
    norm_provider = provider.strip().lower()
    if not norm_provider:
        raise ValueError("provider must be non-empty")
    norm_host = (host or "").strip().lower()
    norm_home_raw = (home or "").strip().replace("\\", "/")
    norm_home = norm_home_raw.rstrip("/") or ("/" if norm_home_raw else "")
    target_key = json.dumps([norm_host, norm_home, norm_provider], separators=(",", ":"))
    digest = hashlib.sha256(target_key.encode("utf-8")).hexdigest()[:16]
    sanitized = re.sub(r"[^a-z0-9._-]+", "-", norm_provider)
    sanitized = re.sub(r"\.{2,}", "-", sanitized)
    slug = sanitized.strip(".-")[:32].strip(".-") or "provider"
    return f"paseo-launch-{slug}-{digest}.lock"


def normalize_launch_retry_params(
    launch_max_retries: int,
    launch_retry_delays: Sequence[float],
) -> tuple[int, tuple[float, ...]]:
    """Validate and normalize launch retry count and backoff delay sequence."""
    if (
        isinstance(launch_max_retries, bool)
        or not isinstance(launch_max_retries, int)
        or launch_max_retries < 0
    ):
        raise ValueError("launch_max_retries must be a non-negative integer")
    if isinstance(launch_retry_delays, (str, bytes, bytearray)) or not isinstance(
        launch_retry_delays, Sequence
    ):
        raise ValueError("launch_retry_delays must be a sequence of non-negative finite numbers")
    delays: list[float] = []
    for delay in launch_retry_delays:
        if (
            isinstance(delay, bool)
            or not isinstance(delay, (int, float))
            or not math.isfinite(delay)
            or delay < 0
        ):
            raise ValueError("launch_retry_delays entries must be non-negative finite numbers")
        delays.append(float(delay))
    return launch_max_retries, tuple(delays)


def build_paseo_launch_env(
    base_env: Mapping[str, str],
    origin_agent_id: str | None,
) -> dict[str, str]:
    """Build an isolated subprocess env for `paseo run` with origin agent binding."""
    env = dict(base_env)
    env.pop("PASEO_WORKSPACE_ID", None)
    if isinstance(origin_agent_id, str) and (cleaned := origin_agent_id.strip()):
        env["PASEO_AGENT_ID"] = cleaned
    else:
        env.pop("PASEO_AGENT_ID", None)
    return env
