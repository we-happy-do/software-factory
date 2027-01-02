"""L3 PaseoRunner adapter — the sole module permitted to invoke the `paseo` CLI."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from factory.cmd_runner import CancellableCommand
from factory.models import AgentLaunchSpec, AgentStatus, RepoConfig
from factory.paseo_locks import exclusive_lock
from factory.runner import paseo_payloads as payloads
from factory.runner.base import RunnerError
from factory.runner.paseo_helpers import (
    _extract_agent_id,
    _extract_exit_code,
    _extract_status_text,
    _format_logs_output,
    build_paseo_launch_env,
    collect_runner_config_targets,
    is_config_rejection,
    is_retryable_launch_failure,
    is_retryable_wait_failure,
    normalize_launch_retry_params,
    parse_provider_inventory,
    provider_launch_lock_filename,
    validate_runner_models,
)

progress_command: ContextVar[CancellableCommand | None] = ContextVar("progress_command", default=None)
DEFAULT_LAUNCH_MAX_RETRIES: int = 2
DEFAULT_LAUNCH_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0)
LAUNCH_LOCK_DIR_ENV: str = "FACTORY_PASEO_LOCK_DIR"
VALID_SEND_BEHAVIORS: frozenset[str] = frozenset({"queue", "steer", "interrupt"})


class PaseoRunner:
    """AgentRunner implementation backed by the local/remote `paseo` CLI."""

    def __init__(
        self,
        *,
        binary: str = "paseo",
        host: str | None = None,
        home: str | None = None,
        launch_lock_dir: Path | str | None = None,
        launch_lock_enabled: bool = True,
        launch_max_retries: int = DEFAULT_LAUNCH_MAX_RETRIES,
        launch_retry_delays: Sequence[float] = DEFAULT_LAUNCH_RETRY_DELAYS,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not isinstance(launch_lock_enabled, bool):
            raise ValueError("launch_lock_enabled must be a bool")
        resolved_lock_dir: Path | None
        if launch_lock_dir is None:
            resolved_lock_dir = None
        elif isinstance(launch_lock_dir, Path):
            if not str(launch_lock_dir).strip():
                raise ValueError("launch_lock_dir must be a non-empty path")
            resolved_lock_dir = launch_lock_dir
        elif isinstance(launch_lock_dir, str):
            if not launch_lock_dir.strip():
                raise ValueError("launch_lock_dir must be a non-empty path")
            resolved_lock_dir = Path(launch_lock_dir.strip())
        else:
            raise ValueError("launch_lock_dir must be a Path, str, or None")
        if not callable(sleep_fn):
            raise ValueError("sleep_fn must be callable")
        max_retries, retry_delays = normalize_launch_retry_params(
            launch_max_retries, launch_retry_delays
        )
        self._supported_target: tuple[str, str] | None = None
        self.creation_identity: tuple[str, str | None] | None = None
        self.binary = binary
        self.host = host
        self.home = home
        self.launch_lock_dir = resolved_lock_dir
        self.launch_lock_enabled = launch_lock_enabled
        self.launch_max_retries = max_retries
        self.launch_retry_delays = retry_delays
        self.sleep_fn = sleep_fn

    def _resolve_launch_lock_dir(self) -> Path:
        if self.launch_lock_dir is not None:
            return self.launch_lock_dir.expanduser()
        env_dir = os.environ.get(LAUNCH_LOCK_DIR_ENV, "").strip()
        if env_dir:
            return Path(env_dir).expanduser()
        return Path.home() / ".config" / "software-factory" / "locks"

    @contextlib.contextmanager
    def _provider_launch_lock(self, provider: str) -> Iterator[None]:
        if not self.launch_lock_enabled:
            yield
            return
        eff_host, eff_home = self._target()
        lock_dir = self._resolve_launch_lock_dir()
        lock_path = lock_dir / provider_launch_lock_filename(provider, host=eff_host, home=eff_home)
        try:
            with exclusive_lock(lock_path):
                yield
        except OSError as exc:
            raise RunnerError(
                f"paseo run failed to acquire provider launch lock ({lock_path}): {exc}",
                code="RUNNER_UNAVAILABLE",
            ) from exc

    def _target(self) -> tuple[str | None, str | None]:
        eff_host = (self.host or "").strip() or os.environ.get("PASEO_HOST", "").strip() or None
        eff_home_raw = (self.home or "").strip() or os.environ.get("PASEO_HOME", "").strip() or None
        eff_home = os.path.normpath(str(Path(eff_home_raw).expanduser())) if eff_home_raw else None
        return eff_host, eff_home

    def target_key(self, *, registration: bool = False) -> str:
        # An explicit selector suppresses both environment selectors in the CLI.
        host, home = (self.host, self.home) if self.host or self.home else self._target()
        if host and home:
            raise payloads.unsupported("ambiguous daemon selectors")
        # Only registration shares aliases. Persist the original selector for ownership.
        normalize = os.path.realpath if registration else os.path.abspath
        target = ("host", host) if host else ("home", normalize(Path(home or "~/.paseo").expanduser()))
        return hashlib.sha256(json.dumps(target).encode()).hexdigest()

    def check_workspace_support(self) -> None:
        key = (self.binary, self.target_key())
        if self._supported_target == key:
            return
        for command, options in payloads.WORKSPACE_COMMANDS.items():
            proc = self._run_cli([*command.split(), "--help"], context=command, timeout=15)
            available = set(re.findall(r"--[a-z][a-z-]*", proc.stdout))
            if proc.returncode or not (options | {"--json"}) <= available:
                raise payloads.unsupported(command)
        self._supported_target = key

    def _workspace_command(self, *args: str) -> str:
        proc = self._run_cli([*args, "--json"], context=args[0], timeout=30)
        if proc.returncode or proc.stderr.strip():
            raise RunnerError(f"Paseo {args[0]} operation failed", code="RUNNER_UNAVAILABLE")
        return proc.stdout

    def list_projects(self) -> list[payloads.Project]:
        return payloads.inventory(self._workspace_command("project", "ls"), payloads.project)

    def create_project(self, root: Path) -> str:
        self.check_workspace_support()
        raw = self._workspace_command("project", "create", str(root))
        return payloads.project(payloads.receipt(raw)).id

    def list_workspaces(self) -> list[payloads.Workspace]:
        raw = self._workspace_command("workspace", "ls", "--background")
        return payloads.inventory(raw, payloads.workspace)

    def create_workspace(self, project_id: str, path: Path, title: str) -> str:
        self.check_workspace_support()
        raw = self._workspace_command(
            "workspace", "create", "--isolation", "local", "--project", payloads.identifier(project_id),
            "--path", str(path), "--title", title, "--no-background",
        )
        ws = payloads.workspace(payloads.receipt(raw))
        self.creation_identity = (ws.id, ws.server_id)
        return ws.id

    def list_agents(self) -> list[payloads.Agent]:
        raw = self._workspace_command("ls", "--global", "--all")
        home = str(Path.home())
        return payloads.inventory(raw, lambda row: payloads.agent(row, home))

    def archive_workspace(self, workspace_id: str, *, preflight: Callable[[], None] | None = None) -> None:
        self.check_workspace_support()
        # Opaque IDs have no fixed length. Never let the CLI resolve a prefix.
        if not any(ws.id == workspace_id and not ws.background for ws in self.list_workspaces()):
            raise payloads.unsupported("visible workspace ID")
        if preflight:
            preflight()
        raw = self._workspace_command("workspace", "archive", payloads.identifier(workspace_id))
        payloads.confirm_archive(raw, workspace_id)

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
        env = build_paseo_launch_env(os.environ, None)
        try:
            if context == "send" and (command := progress_command.get()) is not None:
                return command.run(cmd, timeout, env=env, cwd=Path.home())
            return subprocess.run(
                cmd,
                env=env,
                cwd=Path.home(),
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

    def _require_ok(self, proc: subprocess.CompletedProcess[str], *, context: str) -> None:
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or "no stderr"
            raise RunnerError(
                f"paseo {context} failed (rc={proc.returncode}): {detail}",
                code="RUNNER_UNAVAILABLE",
            )

    def launch(self, spec: AgentLaunchSpec, *, before_attempt: Callable[[], str | None] | None = None) -> str:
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
        if spec.workspace_id is None:
            subargs.extend(["--cwd", spec.cwd])
        else:
            subargs.extend(["--workspace", payloads.identifier(spec.workspace_id)])
        subargs.extend(["--title", spec.title])
        for key in sorted(spec.labels):
            subargs.extend(["--label", f"{key}={spec.labels[key]}"])
        subargs.append("--json")
        cmd = [*self._build_cmd(subargs), "--", spec.prompt]
        launch_env = build_paseo_launch_env(os.environ, spec.origin_agent_id)
        for attempt in range(1, self.launch_max_retries + 2):
            with self._provider_launch_lock(spec.provider):
                if before_attempt and (existing := before_attempt()) is not None:
                    return existing
                try:
                    proc = subprocess.run(
                        cmd,
                        env=launch_env,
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

            if proc.returncode == 0:
                payload = payloads.parse_json_dict(proc.stdout, context="run")
                if spec.workspace_id and payload.get("cwd", spec.cwd) != spec.cwd:
                    raise RunnerError("Unexpected launch cwd", code="PASEO_DISPATCH_UNCERTAIN")
                agent_id = _extract_agent_id(payload)
                if not agent_id:
                    raise RunnerError(
                        f"paseo run JSON missing agent id: {payload!r}",
                        code="RUNNER_UNAVAILABLE",
                    )
                return agent_id

            retryable = is_retryable_launch_failure(proc.returncode, proc.stdout, proc.stderr)
            if attempt <= self.launch_max_retries and retryable:
                delay = (
                    self.launch_retry_delays[min(attempt - 1, len(self.launch_retry_delays) - 1)]
                    if self.launch_retry_delays
                    else 0.0
                )
                self.sleep_fn(delay)
                continue

            if spec.workspace_id and (
                retryable or is_config_rejection(proc.stdout, proc.stderr)
                or re.fullmatch(r"Error: parent agent '[^']+' not found on daemon", proc.stderr.strip())
            ):
                raise RunnerError("Paseo rejected launch", code="PASEO_LAUNCH_REJECTED")
            if attempt == 1:
                self._require_ok(proc, context="run")
            detail = (proc.stderr or proc.stdout or "").strip() or "no stderr"
            raise RunnerError(
                f"paseo run failed after {attempt} attempts (rc={proc.returncode}): {detail}",
                code="RUNNER_UNAVAILABLE",
            )

        raise RunnerError("paseo run failed unexpectedly", code="RUNNER_UNAVAILABLE")

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        """Wait for a Paseo agent to settle, converting wait timeouts to status='timeout'."""
        subproc_timeout = timeout_sec + 30 if timeout_sec > 0 else None
        for attempt in range(2):
            try:
                proc = self._run_cli(
                    ["wait", agent_id, "--timeout", str(timeout_sec), "--json"],
                    context="wait", timeout=subproc_timeout, allow_timeout=True,
                )
            except subprocess.TimeoutExpired:
                return AgentStatus(
                    agent_id=agent_id, status="timeout", exit_code=None,
                    raw={"timeout_sec": timeout_sec, "reason": "subprocess_timeout"},
                )
            if proc.returncode == 0:
                break
            if timed_out := payloads.wait_timeout(agent_id, proc.returncode, proc.stdout, proc.stderr):
                return timed_out
            if attempt == 0 and is_retryable_wait_failure(proc.returncode, proc.stdout, proc.stderr):
                self.sleep_fn(2.0)
                continue
            self._require_ok(proc, context="wait")

        payload = payloads.parse_json_dict(proc.stdout, context="wait")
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
        payload = payloads.receipt(self._workspace_command("inspect", agent_id))
        if "Status" in payload and payload.setdefault("status", payload["Status"]) != payload["Status"]:
            raise payloads.unsupported("inspect status")
        if "Id" in payload:
            payload.setdefault("id", payload["Id"])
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
        if proc.stderr.strip():
            raise payloads.unsupported("stop confirmation")

    def archive(self, agent_id: str) -> None:
        """Archive a completed Paseo agent session."""
        proc = self._run_cli(["archive", agent_id], context="archive", timeout=30)
        self._require_ok(proc, context="archive")

    def send_message(self, agent_id: str, message: str, *, behavior: str = "queue") -> None:
        """Send an asynchronous prompt message to an existing Paseo agent session."""
        for name, value in (("agent_id", agent_id), ("message", message)):
            if not isinstance(value, str) or not value.strip():
                raise RunnerError(f"send_message requires a non-empty {name}", code="INVALID_SEND_ARGS")
        if behavior not in VALID_SEND_BEHAVIORS:
            raise RunnerError(
                f"Invalid send_message behavior {behavior!r}; expected one of {sorted(VALID_SEND_BEHAVIORS)}",
                code="INVALID_SEND_ARGS",
            )
        proc = self._run_cli(
            ["send", agent_id.strip(), "--behavior", behavior, "--no-wait", "--prompt", message],
            context="send",
            timeout=15,
        )
        self._require_ok(proc, context="send")

    def rename_workspace(self, workspace_id: str, title: str) -> None:
        """Rename an existing Paseo workspace."""
        for label, value in (("workspace_id", workspace_id), ("title", title)):
            if not isinstance(value, str) or not value.strip():
                raise RunnerError(f"rename_workspace requires a non-empty {label}", code="INVALID_RENAME_ARGS")
        proc = self._run_cli(
            ["workspace", "rename", payloads.identifier(workspace_id.strip()), title.strip(), "--json"],
            context="workspace rename",
            timeout=15,
        )
        self._require_ok(proc, context="workspace rename")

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

        return payloads.daemon_health(proc.stdout)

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
        return payloads.json_list(proc.stdout, context, list_keys)

    def check_runner_configs(self, repo_configs: list[RepoConfig]) -> tuple[bool, str]:
        """Cross-check RepoConfig runner providers, modes, models, and thinking against Paseo."""
        raw_providers, err = self._run_json_list(
            ["provider", "ls", "--json"], context="provider ls", list_keys=("providers", "data", "items")
        )
        if err is not None or raw_providers is None:
            return False, err or "paseo provider ls failed"

        providers = parse_provider_inventory(raw_providers)
        available_refs, effective_specs, issues = collect_runner_config_targets(repo_configs, providers)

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

        issues.extend(validate_runner_models(effective_specs, providers, available_refs, models_cache))

        if issues:
            return False, "; ".join(issues)
        return True, f"Validated {len(repo_configs)} repo runner configs against paseo"
