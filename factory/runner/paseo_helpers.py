"""L3 pure JSON parsing and runner-config validation helpers for PaseoRunner."""

from __future__ import annotations

import json
from collections.abc import Mapping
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


def parse_provider_inventory(raw_providers: list[dict[str, Any]]) -> dict[str, tuple[str, set[str]]]:
    """Normalize raw provider entries into `{provider_name: (status, allowed_modes)}`."""
    providers: dict[str, tuple[str, set[str]]] = {}
    for entry in raw_providers:
        name = str(entry.get("provider") or entry.get("id") or "").strip()
        if name:
            st = str(entry.get("status") or ("available" if entry.get("available") is True else "")).strip().lower()
            providers[name] = (st, parse_options(entry.get("modes"), lower=True))
    return providers


def collect_runner_config_targets(
    repo_configs: list[RepoConfig],
    providers: dict[str, tuple[str, set[str]]],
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
        for stage, ov in rcfg.stage_overrides.items():
            prov = str(ov.get("provider") or rcfg.default_provider)
            referenced.add(prov)
            effective_specs.append(
                (
                    repo.name,
                    stage,
                    prov,
                    ov.get("model") or rcfg.default_model,
                    ov.get("thinking") or rcfg.default_thinking,
                    ov.get("mode") or rcfg.provider_modes.get(prov),
                )
            )
        for prov, mode in rcfg.provider_modes.items():
            info = providers.get(prov)
            if info and info[0] == "available" and info[1] and mode.strip().lower() not in info[1]:
                issues.append(f"{repo.name}.provider_modes[{prov!r}]: invalid mode {mode!r}")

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
    providers: dict[str, tuple[str, set[str]]],
    available_refs: set[str],
    models_cache: dict[str, list[dict[str, Any]] | None],
) -> list[str]:
    """Validate effective modes, models, and thinking options against provider inventories."""
    issues: list[str] = []
    for repo_name, stage, prov, model, thinking, mode in effective_specs:
        if prov not in available_refs:
            continue
        allowed_modes = providers[prov][1]
        if mode and allowed_modes and mode.strip().lower() not in allowed_modes:
            issues.append(f"{repo_name}.{stage}: invalid mode {mode!r} for provider {prov!r}")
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
