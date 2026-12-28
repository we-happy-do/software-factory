"""L3 PaseoRunner adapter — the sole module permitted to invoke the `paseo` CLI."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from typing import Any

from factory.models import AgentLaunchSpec, AgentStatus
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
