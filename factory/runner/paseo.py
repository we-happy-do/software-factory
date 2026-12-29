"""L3 PaseoRunner adapter — the sole module permitted to invoke the `paseo` CLI."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from typing import Any

from factory.models import AgentLaunchSpec, AgentStatus, RepoConfig
from factory.runner.base import RunnerError

_TIMEOUT_MARKERS: tuple[str, ...] = ("timed out", "timeout", "deadline exceeded")
_DAEMON_ERROR_MARKERS: tuple[str, ...] = (
    "econnrefused",
    "enoent",
    "not running",
    "cannot connect",
    "failed to connect",
    "daemon",
)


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


class PaseoRunner:
    """AgentRunner implementation backed by the local/remote `paseo` CLI."""

    def __init__(
        self,
        *,
        binary: str = "paseo",
        host: str | None = None,
        home: str | None = None,
    ) -> None:
        self.binary = binary
        self.host = host
        self.home = home

    def _build_cmd(self, subargs: list[str]) -> list[str]:
        cmd = [self.binary, *subargs]
        if self.host:
            cmd.extend(["--host", self.host])
        if self.home:
            cmd.extend(["--home", self.home])
        return cmd

    def _run_cli(
        self,
        subargs: list[str],
        *,
        context: str,
        timeout: int | None = None,
        allow_timeout: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        cmd = self._build_cmd(subargs)
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            if allow_timeout:
                raise
            raise RunnerError(
                f"paseo {context} timed out after {timeout}s",
                code="RUNNER_UNAVAILABLE",
            ) from exc
        except OSError as exc:
            raise RunnerError(
                f"paseo CLI unavailable during {context}: {exc}",
                code="RUNNER_UNAVAILABLE",
            ) from exc

    def _parse_json_dict(self, stdout: str, *, context: str) -> dict[str, Any]:
        stripped = stdout.strip()
        if not stripped:
            raise RunnerError(
                f"Empty JSON stdout from paseo {context}",
                code="RUNNER_UNAVAILABLE",
            )
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            snippet = stripped[:200]
            raise RunnerError(
                f"Malformed JSON from paseo {context}: {snippet!r}",
                code="RUNNER_UNAVAILABLE",
            ) from exc
        if not isinstance(parsed, dict):
            raise RunnerError(
                f"Expected JSON object from paseo {context}, got {type(parsed).__name__}",
                code="RUNNER_UNAVAILABLE",
            )
        return parsed

    def _require_ok(self, proc: subprocess.CompletedProcess[str], *, context: str) -> None:
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or "no stderr"
            raise RunnerError(
                f"paseo {context} failed (rc={proc.returncode}): {detail}",
                code="RUNNER_UNAVAILABLE",
            )

    def launch(self, spec: AgentLaunchSpec) -> str:
        """Start a top-level Paseo agent session asynchronously and return its agent_id."""
        if (
            not spec.cwd.strip()
            or not spec.provider.strip()
            or not spec.title.strip()
            or not spec.prompt.strip()
        ):
            raise RunnerError(
                "AgentLaunchSpec requires non-empty cwd, provider, title, and prompt",
                code="INVALID_LAUNCH_SPEC",
            )

        subargs = [
            "run",
            "--no-wait",
            "--provider",
            spec.provider,
        ]
        if spec.model:
            subargs.extend(["--model", spec.model])
        if spec.thinking:
            subargs.extend(["--thinking", spec.thinking])
        if spec.mode:
            subargs.extend(["--mode", spec.mode])
        subargs.extend(["--cwd", spec.cwd, "--title", spec.title])
        for key in sorted(spec.labels):
            subargs.extend(["--label", f"{key}={spec.labels[key]}"])
        subargs.append("--json")
        if self.host:
            subargs.extend(["--host", self.host])
        if self.home:
            subargs.extend(["--home", self.home])
        subargs.extend(["--", spec.prompt])

        cmd = [self.binary, *subargs]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RunnerError(
                f"paseo run failed to invoke CLI: {exc}",
                code="RUNNER_UNAVAILABLE",
            ) from exc

        self._require_ok(proc, context="run")
        payload = self._parse_json_dict(proc.stdout, context="run")
        agent_id = _extract_agent_id(payload)
        if not agent_id:
            raise RunnerError(
                f"paseo run JSON missing agent id: {payload!r}",
                code="RUNNER_UNAVAILABLE",
            )
        return agent_id

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        """Wait for a Paseo agent to settle, converting wait timeouts to status='timeout'."""
        subproc_timeout = timeout_sec + 30 if timeout_sec > 0 else None
        try:
            proc = self._run_cli(
                ["wait", agent_id, "--timeout", str(timeout_sec), "--json"],
                context="wait",
                timeout=subproc_timeout,
                allow_timeout=True,
            )
        except subprocess.TimeoutExpired:
            return AgentStatus(
                agent_id=agent_id,
                status="timeout",
                exit_code=None,
                raw={"timeout_sec": timeout_sec, "reason": "subprocess_timeout"},
            )

        if proc.returncode != 0:
            raw_payload: dict[str, Any] = {}
            if proc.stdout.strip():
                try:
                    maybe = json.loads(proc.stdout.strip())
                    if isinstance(maybe, dict):
                        raw_payload = maybe
                except json.JSONDecodeError:
                    raw_payload = {}
            status_from_json = _extract_status_text(raw_payload) if raw_payload else None
            combined_low = f"{proc.stdout}\n{proc.stderr}".lower()
            is_daemon_err = any(m in combined_low for m in _DAEMON_ERROR_MARKERS)
            is_timeout = status_from_json == "timeout" or (
                not is_daemon_err and any(m in combined_low for m in _TIMEOUT_MARKERS)
            )
            if is_timeout:
                return AgentStatus(
                    agent_id=_extract_agent_id(raw_payload) or agent_id,
                    status="timeout",
                    exit_code=proc.returncode,
                    raw=raw_payload or {"stderr": proc.stderr.strip(), "stdout": proc.stdout.strip()},
                )
            self._require_ok(proc, context="wait")

        payload = self._parse_json_dict(proc.stdout, context="wait")
        status_text = _extract_status_text(payload)
        if not status_text:
            raise RunnerError(
                f"paseo wait JSON missing status/state: {payload!r}",
                code="RUNNER_UNAVAILABLE",
            )
        return AgentStatus(
            agent_id=_extract_agent_id(payload) or agent_id,
            status=status_text,
            exit_code=_extract_exit_code(payload, proc.returncode),
            raw=payload,
        )

    def inspect(self, agent_id: str) -> AgentStatus:
        """Inspect an existing Paseo agent session."""
        proc = self._run_cli(["inspect", agent_id, "--json"], context="inspect", timeout=30)
        self._require_ok(proc, context="inspect")
        payload = self._parse_json_dict(proc.stdout, context="inspect")
        status_text = _extract_status_text(payload)
        if not status_text:
            raise RunnerError(
                f"paseo inspect JSON missing status/state: {payload!r}",
                code="RUNNER_UNAVAILABLE",
            )
        return AgentStatus(
            agent_id=_extract_agent_id(payload) or agent_id,
            status=status_text,
            exit_code=_extract_exit_code(payload, None),
            raw=payload,
        )

    def logs(self, agent_id: str, tail: int = 40) -> str:
        """Fetch the tail of the agent's Paseo timeline logs."""
        proc = self._run_cli(
            ["logs", agent_id, "--tail", str(tail), "--json"],
            context="logs",
            timeout=30,
        )
        self._require_ok(proc, context="logs")
        return _format_logs_output(proc.stdout)

    def stop(self, agent_id: str) -> None:
        """Interrupt a running Paseo agent session."""
        proc = self._run_cli(["stop", agent_id], context="stop", timeout=30)
        self._require_ok(proc, context="stop")

    def archive(self, agent_id: str) -> None:
        """Archive a completed Paseo agent session."""
        proc = self._run_cli(["archive", agent_id], context="archive", timeout=30)
        self._require_ok(proc, context="archive")

    def check_daemon_health(self) -> tuple[bool, str]:
        """Verify that the Paseo CLI is installed and its daemon is running/reachable."""
        cmd = self._build_cmd(["status", "--json"])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
        except FileNotFoundError:
            return False, f"{self.binary} CLI not found on PATH"
        except subprocess.TimeoutExpired:
            return False, "paseo status timed out"
        except OSError as exc:
            return False, f"paseo status error: {exc}"

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or "no stderr"
            return False, f"paseo status failed (rc={proc.returncode}): {detail}"

        try:
            payload = json.loads(proc.stdout.strip())
        except json.JSONDecodeError:
            return False, "paseo status returned invalid JSON"
        if not isinstance(payload, dict):
            return False, "paseo status returned non-object JSON"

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

    def _run_json_list(
        self, subargs: list[str], *, context: str, list_keys: tuple[str, ...]
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        try:
            proc = subprocess.run(self._build_cmd(subargs), capture_output=True, text=True, check=False, timeout=15)
        except FileNotFoundError:
            return None, f"{self.binary} CLI not found on PATH"
        except subprocess.TimeoutExpired:
            return None, f"paseo {context} timed out"
        except OSError as exc:
            return None, f"paseo {context} error: {exc}"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or "no stderr"
            return None, f"paseo {context} failed (rc={proc.returncode}): {detail}"
        try:
            parsed = json.loads(proc.stdout.strip())
        except json.JSONDecodeError:
            return None, f"paseo {context} returned invalid JSON"
        items: Any = parsed if isinstance(parsed, list) else (
            next((parsed[k] for k in list_keys if isinstance(parsed.get(k), list)), None)
            if isinstance(parsed, dict)
            else None
        )
        if not isinstance(items, list):
            return None, f"paseo {context} returned unexpected JSON shape"
        return [item for item in items if isinstance(item, dict)], None

    def check_runner_configs(self, repo_configs: list[RepoConfig]) -> tuple[bool, str]:
        """Cross-check RepoConfig runner providers, modes, models, and thinking against Paseo."""
        raw_providers, err = self._run_json_list(
            ["provider", "ls", "--json"], context="provider ls", list_keys=("providers", "data", "items")
        )
        if err is not None or raw_providers is None:
            return False, err or "paseo provider ls failed"

        def _parse_opts(raw: Any, *, lower: bool = False) -> set[str]:
            seq = raw.split(",") if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
            return {(s.lower() if lower else s) for x in seq if isinstance(x, str) and (s := x.strip())}

        providers: dict[str, tuple[str, set[str]]] = {}
        for entry in raw_providers:
            name = str(entry.get("provider") or entry.get("id") or "").strip()
            if name:
                st = str(entry.get("status") or ("available" if entry.get("available") is True else "")).strip().lower()
                providers[name] = (st, _parse_opts(entry.get("modes"), lower=True))

        issues: list[str] = []
        referenced: set[str] = set()
        effective_specs: list[tuple[str, str, str, str | None, str | None, str | None]] = []
        for repo in repo_configs:
            rcfg = repo.runner
            referenced.add(rcfg.default_provider)
            effective_specs.append((repo.name, "default", rcfg.default_provider, rcfg.default_model, rcfg.default_thinking, rcfg.provider_modes.get(rcfg.default_provider)))
            for stage, ov in rcfg.stage_overrides.items():
                prov = str(ov.get("provider") or rcfg.default_provider)
                referenced.add(prov)
                effective_specs.append((repo.name, stage, prov, ov.get("model") or rcfg.default_model, ov.get("thinking") or rcfg.default_thinking, ov.get("mode") or rcfg.provider_modes.get(prov)))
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

        models_cache: dict[str, list[dict[str, Any]] | None] = {}
        for prov in sorted(available_refs):
            items, m_err = self._run_json_list(
                ["provider", "models", prov, "--json"], context=f"provider models {prov}", list_keys=("models", "data", "items")
            )
            if m_err is not None or items is None:
                issues.append(m_err or f"paseo provider models {prov} failed")
                models_cache[prov] = None
            else:
                models_cache[prov] = items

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
                    t_opts = _parse_opts(matched.get("thinkingOptionIds")) or _parse_opts(matched.get("thinkingOptions"))
                    if thinking not in t_opts:
                        issues.append(f"{repo_name}.{stage}: invalid thinking {thinking!r} for model {model!r}")
            elif thinking:
                union = {opt for m in model_items for opt in (_parse_opts(m.get("thinkingOptionIds")) or _parse_opts(m.get("thinkingOptions")))}
                if thinking not in union:
                    issues.append(f"{repo_name}.{stage}: invalid thinking {thinking!r} for provider {prov!r}")

        if issues:
            return False, "; ".join(issues)
        return True, f"Validated {len(repo_configs)} repo runner configs against paseo"
