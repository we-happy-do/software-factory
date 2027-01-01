"""L1 controlled subprocess command runner with log capture and safe env template loader."""

from __future__ import annotations

import contextlib
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from factory.repo_registry import ConfigError, validate_template_env_paths

_FACTORY_REPO_ROOT = Path(__file__).resolve().parents[1]
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ACTIVE_PGIDS_LOCK = threading.Lock()
_ACTIVE_PGIDS: set[int] = set()


def _kill_process_group(pgid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pgid, signal.SIGKILL)


def terminate_active_command_groups() -> None:
    """Best-effort kill all active child command process groups started by this worker."""
    with _ACTIVE_PGIDS_LOCK:
        pgids = list(_ACTIVE_PGIDS)
    for pgid in pgids:
        _kill_process_group(pgid)


def _set_pdeathsig() -> None:
    """On Linux, deliver SIGKILL to the child if the parent thread dies."""
    if sys.platform == "linux":
        import ctypes

        pr_set_pdeathsig = 1
        with contextlib.suppress(OSError):
            ctypes.CDLL(None).prctl(pr_set_pdeathsig, signal.SIGKILL, 0, 0, 0)


def _wait_for_leader_exit(proc: subprocess.Popen, timeout: float | None) -> bool:
    """Wait until the process-group leader exits without reaping it when supported.

    Returns True if the leader exited and has not been reaped yet (PGID still pinned),
    or False if the platform fell back to ``proc.wait()``.
    """
    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_open is not None:
        try:
            pidfd = pidfd_open(proc.pid, 0)
        except OSError:
            pidfd = None
        if pidfd is not None:
            try:
                while True:
                    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
                    try:
                        ready, _, _ = select.select([pidfd], [], [], remaining)
                    except InterruptedError:
                        continue
                    if ready:
                        return True
                    raise subprocess.TimeoutExpired(proc.args, timeout if timeout is not None else 0.0)
            finally:
                os.close(pidfd)

    waitid = getattr(os, "waitid", None)
    wnowait = getattr(os, "WNOWAIT", None)
    wnohang = getattr(os, "WNOHANG", None)
    if waitid is not None and wnowait is not None and wnohang is not None:
        delay = 0.001
        while True:
            try:
                info = waitid(os.P_PID, proc.pid, os.WEXITED | wnowait | wnohang)
            except ChildProcessError:
                return False
            if info is not None:
                return True
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(proc.args, timeout if timeout is not None else 0.0)
                time.sleep(min(delay, remaining))
            else:
                time.sleep(delay)
            delay = min(delay * 2, 0.02)

    proc.wait(timeout=timeout)
    return False


class CancellableCommand:
    """Run a command in its own process group with cancellation and timeout cleanup."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._pgid: int | None = None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            pgid = self._pgid
        if pgid is not None:
            _kill_process_group(pgid)

    def run(
        self, cmd: list[str], timeout: float | None, *, env: Mapping[str, str] | None = None, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        with self._lock:
            if self._cancelled:
                raise InterruptedError("command cancelled before launch")
        with subprocess.Popen(
            cmd,
            env=env,
            cwd=cwd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            preexec_fn=_set_pdeathsig if sys.platform == "linux" else None,
        ) as proc:
            with self._lock:
                if self._cancelled:
                    _kill_process_group(proc.pid)
                    raise InterruptedError("command cancelled during launch")
                self._pgid = proc.pid
            chunks: list[str] = []

            def _drain_stdout() -> None:
                if proc.stdout is not None:
                    with contextlib.suppress(OSError, ValueError):
                        chunks.append(proc.stdout.read())

            reader = threading.Thread(target=_drain_stdout, daemon=True)
            reader.start()
            reaped = False
            try:
                unreaped = _wait_for_leader_exit(proc, timeout)
                with self._lock:
                    self._pgid = None
                if unreaped:
                    _kill_process_group(proc.pid)
                rc = proc.wait()
                reaped = True
                reader.join(timeout=5)
                return subprocess.CompletedProcess(cmd, rc, "", "".join(chunks))
            except subprocess.TimeoutExpired:
                with self._lock:
                    self._pgid = None
                _kill_process_group(proc.pid)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
                    reaped = True
                reader.join(timeout=5)
                raise
            finally:
                with self._lock:
                    self._pgid = None
                if not reaped:
                    _kill_process_group(proc.pid)
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
                reader.join(timeout=5)


@dataclass(frozen=True)
class CommandResult:
    """Structured result for a logged subprocess command."""

    returncode: int
    duration_sec: float
    log_path: Path
    tail: str
    timed_out: bool = False


def _parse_env_template_text(text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        if not _ENV_KEY_RE.match(key):
            continue
        val = raw_val.strip()
        if val and val[0] in {"'", '"'}:
            quote_char = val[0]
            close_idx = -1
            idx = 1
            chars: list[str] = []
            while idx < len(val):
                ch = val[idx]
                if ch == "\\" and quote_char == '"' and idx + 1 < len(val):
                    nxt = val[idx + 1]
                    if nxt in {'"', "\\"}:
                        chars.append(nxt)
                    else:
                        chars.append(ch)
                        chars.append(nxt)
                    idx += 2
                    continue
                if ch == quote_char:
                    close_idx = idx
                    break
                chars.append(ch)
                idx += 1
            if close_idx != -1:
                val = "".join(chars)
            elif " #" in val:
                val = val.split(" #", 1)[0].rstrip()
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        parsed[key] = val
    return parsed


def load_safe_env_template(
    repo_root: Path,
    rel_paths: list[str],
    forbidden_globs: list[str],
) -> dict[str, str]:
    """Load non-secret env template files after strict path, glob, and symlink validation."""
    validate_template_env_paths(rel_paths, forbidden_globs)
    resolved_root = Path(repo_root).resolve()
    env_vars: dict[str, str] = {}

    for rel in rel_paths:
        raw_target = resolved_root / rel
        resolved_target = raw_target.resolve()
        if not resolved_target.is_relative_to(resolved_root):
            raise ConfigError(
                f"Template env path {rel!r} resolves outside repository root: {resolved_target}"
            )
        resolved_rel = resolved_target.relative_to(resolved_root).as_posix()
        validate_template_env_paths([resolved_rel], forbidden_globs)

        if not resolved_target.is_file():
            raise FileNotFoundError(f"Template env file not found: {resolved_target}")

        content = resolved_target.read_text(encoding="utf-8")
        env_vars.update(_parse_env_template_text(content))

    return env_vars


def _read_tail(log_path: Path, tail_lines: int) -> str:
    if tail_lines <= 0 or not log_path.is_file():
        return ""
    text = log_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    return "\n".join(lines[-tail_lines:])


def clean_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    overrides: Mapping[str, str] | None = None,
    *,
    cwd: Path | str | None = None,
) -> dict[str, str]:
    """Copy `base_env` (or `os.environ`), apply `overrides`, and strip `software-factory` from `PYTHONPATH`."""
    env = os.environ.copy() if base_env is None else dict(base_env)
    if overrides:
        env.update(overrides)
    if "PYTHONPATH" in env:
        base_dir: Path | None = None
        if cwd is not None:
            with contextlib.suppress(OSError, RuntimeError):
                base_dir = Path(cwd).expanduser().resolve()
        kept: list[str] = []
        for entry in env["PYTHONPATH"].split(os.pathsep):
            if not entry:
                continue
            try:
                entry_path = Path(entry).expanduser()
                if base_dir is not None and not entry_path.is_absolute():
                    resolved = (base_dir / entry_path).resolve()
                else:
                    resolved = entry_path.resolve()
            except (OSError, RuntimeError):
                kept.append(entry)
                continue
            if resolved != _FACTORY_REPO_ROOT:
                kept.append(entry)
        if kept:
            env["PYTHONPATH"] = os.pathsep.join(kept)
        else:
            env.pop("PYTHONPATH", None)
    return env


def _notify_started(callback: Callable[[int], None], pid: int) -> None:
    with contextlib.suppress(Exception):
        callback(pid)


def run_logged_command(
    cmd: list[str],
    cwd: Path,
    log_path: Path,
    *,
    env_overrides: dict[str, str] | None = None,
    timeout_sec: int = 1800,
    tail_lines: int = 40,
    on_started: Callable[[int], None] | None = None,
) -> CommandResult:
    """Run a command with stdout+stderr redirected to `log_path`, returning exit code and tail."""
    if not cmd:
        raise ValueError("cmd must be a non-empty argument list")
    target_log = Path(log_path)
    target_log.parent.mkdir(parents=True, exist_ok=True)

    env = clean_subprocess_env(overrides=env_overrides, cwd=cwd)

    t0 = time.monotonic()
    timed_out = False
    returncode = 0

    with target_log.open("wb") as log_file:
        proc: subprocess.Popen[bytes] | None = None
        observer = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            deadline = time.monotonic() + timeout_sec
            with _ACTIVE_PGIDS_LOCK:
                _ACTIVE_PGIDS.add(proc.pid)
            if on_started is not None:
                with contextlib.suppress(Exception):
                    thread = threading.Thread(target=_notify_started, args=(on_started, proc.pid))
                    thread.start()
                    observer = thread
            unreaped = _wait_for_leader_exit(proc, max(0.0, deadline - time.monotonic()))
            with _ACTIVE_PGIDS_LOCK:
                _ACTIVE_PGIDS.discard(proc.pid)
            if unreaped:
                _kill_process_group(proc.pid)
            returncode = proc.wait()
        except OSError as exc:
            returncode = 126 if isinstance(exc, PermissionError) else 127
            marker = f"\n[factory:cmd_runner] Failed to execute command {cmd[0]!r}: {exc}\n"
            log_file.write(marker.encode("utf-8"))
            log_file.flush()
        except subprocess.TimeoutExpired:
            timed_out = True
            returncode = 124
            if proc is not None:
                with _ACTIVE_PGIDS_LOCK:
                    _ACTIVE_PGIDS.discard(proc.pid)
                _kill_process_group(proc.pid)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
            marker = f"\n[factory:cmd_runner] Command timed out after {timeout_sec}s\n"
            log_file.write(marker.encode("utf-8"))
            log_file.flush()
        except BaseException:
            if proc is not None and proc.returncode is None:
                with _ACTIVE_PGIDS_LOCK:
                    _ACTIVE_PGIDS.discard(proc.pid)
                _kill_process_group(proc.pid)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
            raise
        finally:
            if proc is not None:
                with _ACTIVE_PGIDS_LOCK:
                    _ACTIVE_PGIDS.discard(proc.pid)
            if observer is not None:
                observer.join()

    elapsed = max(0.0, time.monotonic() - t0)
    tail = _read_tail(target_log, tail_lines)
    return CommandResult(
        returncode=returncode,
        duration_sec=elapsed,
        log_path=target_log,
        tail=tail,
        timed_out=timed_out,
    )
