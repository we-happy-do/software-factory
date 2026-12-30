"""L1 controlled subprocess command runner with log capture and safe env template loader."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from factory.repo_registry import ConfigError, validate_template_env_paths

_FACTORY_REPO_ROOT = Path(__file__).resolve().parents[1]
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ACTIVE_PGIDS_LOCK = threading.Lock()
_ACTIVE_PGIDS: set[int] = set()
_ACTIVE_GUARD_WRITERS: set[BinaryIO] = set()


def _kill_process_group(pgid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pgid, signal.SIGKILL)


def terminate_active_command_groups() -> None:
    """Best-effort kill all active child command process groups started by this worker."""
    with _ACTIVE_PGIDS_LOCK:
        pgids = list(_ACTIVE_PGIDS)
        writers = list(_ACTIVE_GUARD_WRITERS)
    for writer in writers:
        writer.close()
    for pgid in pgids:
        _kill_process_group(pgid)


class CancellableCommand:
    """A single sender whose guard outlives worker crashes and reaps the CLI group."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._writer: BinaryIO | None = None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._writer is not None:
                self._writer.close()

    def run(
        self, cmd: list[str], timeout: float | None, *, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        script = Path(__file__).resolve().with_name("command_guard.py")
        limit = str(timeout) if timeout is not None else "inf"
        read_fd, write_fd = os.pipe()
        # Only this worker owns the writer. A crash closes it even without finally.
        with (
            os.fdopen(read_fd, "rb") as reader,
            os.fdopen(write_fd, "wb", buffering=0) as writer,
            subprocess.Popen(
                [sys.executable, "-I", "-S", str(script), str(read_fd), "--gated", limit, *cmd],
                env=env, pass_fds=(read_fd,), start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ) as guard,
        ):
            reader.close()
            try:
                # Popen stays outside the lock. A late guard sees EOF instead of permission.
                with self._lock:
                    if self._cancelled:
                        raise InterruptedError("command cancelled before launch")
                    self._writer = writer
                    writer.write(b"1")
                status, output = guard.communicate()
                if status.strip() == "timeout":
                    raise subprocess.TimeoutExpired(cmd, timeout)
                rc = int(status) if status.strip() else guard.returncode
                return subprocess.CompletedProcess(cmd, rc, "", output)
            finally:
                with self._lock:
                    self._writer = None
                    writer.close()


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


def _run_guarded(
    cmd: list[str], cwd: Path, env: dict[str, str], log: BinaryIO,
    timeout_sec: int, guard_fds: tuple[int, ...], on_started: Callable[[int], None] | None,
) -> tuple[int, bool]:
    """Closing the sole writer requests cancellation without killing the lock owner."""
    script = Path(__file__).resolve().with_name("command_guard.py")
    with contextlib.ExitStack() as stack:
        read_fd, write_fd = os.pipe()
        reader = stack.enter_context(os.fdopen(read_fd, "rb"))
        writer = stack.enter_context(os.fdopen(write_fd, "wb"))

        def launch(*ready: int) -> subprocess.Popen[bytes]:
            extra = ["--ready", str(ready[0])] if ready else []
            return subprocess.Popen(
                [sys.executable, "-I", str(script), str(read_fd), *extra, str(timeout_sec), *cmd],
                cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=log,
                pass_fds=(*guard_fds, *ready, read_fd), start_new_session=True,
            )

        if on_started is not None:
            optional = stack.enter_context(contextlib.ExitStack())
            try:
                r, w = os.pipe()
            except OSError:
                on_started = None
            else:
                optional.callback(os.close, r)
                sender = optional.enter_context(os.fdopen(w, "wb"))
                try:
                    proc = launch(w)
                except OSError as exc:
                    if exc.errno not in (errno.EMFILE, errno.ENFILE):
                        raise
                    # No guard started. Release the optional pair before retrying.
                    optional.close()
                    on_started = None
        if on_started is None:
            proc = launch()
        assert proc.stdout is not None
        try:
            reader.close()
            with _ACTIVE_PGIDS_LOCK:
                _ACTIVE_GUARD_WRITERS.add(writer)
            if on_started is not None:
                sender.close()
                with contextlib.suppress(Exception):
                    if raw := os.read(r, 32):
                        on_started(int(raw))
            rc = proc.wait()
            status = proc.stdout.read().strip()
            if status == b"timeout":
                return 124, True
            return int(status) if status else rc, False
        finally:
            writer.close()
            with _ACTIVE_PGIDS_LOCK:
                _ACTIVE_GUARD_WRITERS.discard(writer)
            if proc.returncode is None:
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
            proc.stdout.close()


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
    guard_fds: tuple[int, ...] = (),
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
            if guard_fds:
                returncode, timed_out = _run_guarded(cmd, cwd, env, log_file, timeout_sec, guard_fds, on_started)
            else:
                proc = subprocess.Popen(
                    cmd, cwd=cwd, env=env, stdout=log_file, stderr=subprocess.STDOUT,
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
                returncode = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except OSError as exc:
            returncode = 126 if isinstance(exc, PermissionError) else 127
            marker = f"\n[factory:cmd_runner] Failed to execute command {cmd[0]!r}: {exc}\n"
            log_file.write(marker.encode("utf-8"))
            log_file.flush()
        except subprocess.TimeoutExpired:
            timed_out = True
            returncode = 124
            if proc is not None:
                _kill_process_group(proc.pid)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
            marker = f"\n[factory:cmd_runner] Command timed out after {timeout_sec}s\n"
            log_file.write(marker.encode("utf-8"))
            log_file.flush()
        except BaseException:
            if proc is not None and proc.poll() is None:
                _kill_process_group(proc.pid)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
            raise
        finally:
            if proc is not None:
                with _ACTIVE_PGIDS_LOCK:
                    _ACTIVE_PGIDS.discard(proc.pid)
            # Finish publication before the caller clears the observation.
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
