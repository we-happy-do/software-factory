"""L1 controlled subprocess command runner with log capture and safe env template loader."""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from factory.repo_registry import ConfigError, validate_template_env_paths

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


def run_logged_command(
    cmd: list[str],
    cwd: Path,
    log_path: Path,
    *,
    env_overrides: dict[str, str] | None = None,
    timeout_sec: int = 1800,
    tail_lines: int = 40,
) -> CommandResult:
    """Run a command with stdout+stderr redirected to `log_path`, returning exit code and tail."""
    if not cmd:
        raise ValueError("cmd must be a non-empty argument list")
    target_log = Path(log_path)
    target_log.parent.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)

    t0 = time.monotonic()
    timed_out = False
    returncode = 0

    with target_log.open("wb") as log_file:
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            with _ACTIVE_PGIDS_LOCK:
                _ACTIVE_PGIDS.add(proc.pid)
            returncode = proc.wait(timeout=timeout_sec)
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

    elapsed = max(0.0, time.monotonic() - t0)
    tail = _read_tail(target_log, tail_lines)
    return CommandResult(
        returncode=returncode,
        duration_sec=elapsed,
        log_path=target_log,
        tail=tail,
        timed_out=timed_out,
    )
