"""L1 atomic run store, crash-safe file locking, and git info/exclude management."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import secrets
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory.models import IntakeSpec, RunState

EXCLUDE_BEGIN_MARKER = "# BEGIN home_repo factory exclude"
EXCLUDE_END_MARKER = "# END home_repo factory exclude"
_MANAGED_EXCLUDE_ENTRIES: tuple[str, ...] = (".factory/",)


class StoreCorruptionError(RuntimeError):
    """Raised when persisted JSON state or intake data is corrupt or schema-invalid."""


class RunLockError(RuntimeError):
    """Raised when an exclusive run lock is already held by another process."""


def parse_pid_text(raw: str, *, exclude_self: bool = True) -> int | None:
    """Parse a positive PID from lockfile text (e.g. `pid=12345\\n`)."""
    cleaned = raw.strip().removeprefix("pid=").strip()
    try:
        pid = int(cleaned)
    except ValueError:
        return None
    if pid <= 0:
        return None
    if exclude_self and pid == os.getpid():
        return None
    return pid


def probe_lock(lock_path: Path) -> tuple[bool, int | None]:
    """Non-blocking probe of a kernel flock file; returns `(is_locked, owner_pid)`."""
    target = Path(lock_path)
    if not target.is_file():
        return False, None
    try:
        fd = os.open(target, os.O_RDWR)
    except OSError:
        return False, None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                try:
                    raw = os.read(fd, 128).decode("utf-8", errors="replace")
                except OSError:
                    raw = ""
                return True, parse_pid_text(raw, exclude_self=True)
            return False, None
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False, None
    finally:
        os.close(fd)


def _write_at(dir_fd: int, name: str, content: str) -> None:
    if not name or name in {".", ".."} or "/" in name:
        raise ValueError("Atomic write requires a single filename")
    temp = f".{secrets.token_hex(16)}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp, dir_fd=dir_fd)
        raise


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _write_at(parent, path.name, content)
    finally:
        os.close(parent)


def _resolve_git_common_dir(repo_root: Path) -> Path:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"Not a git repository ({repo_root}): {detail}")
    raw = proc.stdout.strip()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = (repo_root / candidate).resolve()
    else:
        candidate = candidate.resolve()
    return candidate


def _check_ignore_source(repo_root: Path, probe_rel: str) -> Path | None:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "check-ignore", "-v", "--", probe_rel],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    first_line = proc.stdout.splitlines()[0] if proc.stdout else ""
    left, _, _ = first_line.partition("\t")
    parts = left.rsplit(":", 2)
    if len(parts) != 3 or not parts[0] or parts[2].startswith("!"):
        return None
    source_raw = parts[0]
    source_path = Path(source_raw)
    if not source_path.is_absolute():
        source_path = (repo_root / source_path).resolve()
    else:
        source_path = source_path.resolve()
    return source_path


def _render_managed_exclude_block() -> str:
    body = "\n".join(_MANAGED_EXCLUDE_ENTRIES)
    return f"{EXCLUDE_BEGIN_MARKER}\n{body}\n{EXCLUDE_END_MARKER}\n"


def _upsert_managed_exclude_block(existing: str) -> str:
    lines = existing.splitlines()
    kept: list[str] = []
    inside_block = False
    for line in lines:
        stripped = line.strip()
        if stripped == EXCLUDE_BEGIN_MARKER:
            inside_block = True
            continue
        if stripped == EXCLUDE_END_MARKER:
            inside_block = False
            continue
        if not inside_block:
            kept.append(line)

    while kept and kept[-1] == "":
        kept.pop()

    block = _render_managed_exclude_block()
    if not kept:
        return block
    return "\n".join(kept) + "\n\n" + block


def link_local_skills(repo_root: Path, worktree: Path) -> None:
    """Link missing local skill directories without replacing checkout content."""
    source, dest = repo_root / ".agents/skills", worktree / ".agents/skills"
    if not source.is_dir() or dest.resolve() != dest:
        return
    paths = subprocess.check_output(["git", "ls-files", "-z", "--", ".agents/skills"], cwd=repo_root)
    tracked = {Path(os.fsdecode(path)).parts[2] for path in paths.split(b"\0") if path.count(b"/") >= 2}
    for skill in source.iterdir():
        target = dest / skill.name
        if skill.name in tracked or not skill.is_dir() or target.exists() or target.is_symlink():
            continue
        if any(c in skill.name for c in "\r\n*?[]\\") or skill.name.endswith(" "):
            continue
        dest.mkdir(parents=True, exist_ok=True)
        relative = target.relative_to(worktree).as_posix()
        ensure_factory_excluded(worktree, skill_path=relative)
        # A tracked .gitignore can explicitly negate the shared exclude rule.
        if _check_ignore_source(worktree, relative) is not None:
            target.symlink_to(skill, target_is_directory=True)


def ensure_factory_excluded(repo_root: Path, *, skill_path: str | None = None) -> bool:
    """Exclude `.factory/` or one local skill link via `<git-common-dir>/info/exclude`.

    Returns True if `<git-common-dir>/info/exclude` was written/updated, False if skipped or
    already up to date. Safe under repeated and concurrent calls across worktrees.
    """
    resolved_root = Path(repo_root).resolve()
    common_dir = _resolve_git_common_dir(resolved_root)
    info_dir = common_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude_path = info_dir / "exclude"
    lock_path = info_dir / ".factory-exclude.lock"

    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)

        existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
        if skill_path:
            pattern = f"/{skill_path}"
            if pattern in existing.splitlines() or _check_ignore_source(resolved_root, skill_path) is not None:
                return False
            _write_text_atomic(exclude_path, f"{existing}\n{pattern}\n")
            return True

        ignore_source = _check_ignore_source(resolved_root, ".factory/probe")
        if ignore_source is not None and ignore_source != exclude_path.resolve():
            return False

        has_markers = EXCLUDE_BEGIN_MARKER in existing or EXCLUDE_END_MARKER in existing
        if ignore_source == exclude_path.resolve() and not has_markers:
            return False

        updated = _upsert_managed_exclude_block(existing)
        if updated == existing:
            return False

        _write_text_atomic(exclude_path, updated)
        return True
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class RunStore:
    """Atomic filesystem persistence and exclusive flock locking for a single factory run."""

    def __init__(self, run_dir: Path | str) -> None:
        self.run_dir = Path(run_dir)
        self.intake_path = self.run_dir / "intake.json"
        self.state_path = self.run_dir / "state.json"
        self.lock_path = self.run_dir / "worker.lock"
        self.logs_dir = self.run_dir / "logs"
        self.prompts_dir = self.run_dir / "prompts"
        self.results_dir = self.run_dir / "results"

    def ensure_layout(self) -> None:
        """Ensure run directory and standard subdirectories exist."""
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.prompts_dir.mkdir(parents=True, exist_ok=True)
        self.results_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def write_json_atomic(path: Path, data: dict[str, Any], *, dir_fd: int | None = None) -> None:
        """Atomically serialize a JSON object to `path` via temp file + `os.replace`."""
        serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        if dir_fd is None:
            _write_text_atomic(Path(path), serialized)
        else:
            _write_at(dir_fd, str(path), serialized)

    @staticmethod
    def read_json_strict(path: Path) -> dict[str, Any]:
        """Read a JSON object strictly; raise StoreCorruptionError on malformed data."""
        target = Path(path)
        raw_bytes = target.read_bytes()
        try:
            text = raw_bytes.decode("utf-8")
            parsed = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StoreCorruptionError(f"Corrupt JSON file {target}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise StoreCorruptionError(
                f"Expected JSON object in {target}, got {type(parsed).__name__}"
            )
        return parsed

    def save_intake(self, intake: IntakeSpec) -> None:
        intake.validate()
        self.ensure_layout()
        self.write_json_atomic(self.intake_path, intake.to_dict())

    def load_intake(self) -> IntakeSpec:
        data = self.read_json_strict(self.intake_path)
        try:
            return IntakeSpec.from_dict(data)
        except (ValueError, TypeError, KeyError) as exc:
            raise StoreCorruptionError(f"Invalid IntakeSpec in {self.intake_path}: {exc}") from exc

    def save_state(self, state: RunState) -> None:
        self.ensure_layout()
        if state.history:
            try:
                previous = self.read_json_strict(self.state_path).get("history")
            except (FileNotFoundError, StoreCorruptionError):
                previous = None
            prev_len = len(previous) if isinstance(previous, list) else 0
            at = state.updated_at or datetime.now(timezone.utc).isoformat()
            for entry in state.history[prev_len:]:
                if isinstance(entry, dict):
                    entry.setdefault("at", at)
        self.write_json_atomic(self.state_path, state.to_dict())

    def load_state(self) -> RunState:
        data = self.read_json_strict(self.state_path)
        try:
            return RunState.from_dict(data)
        except (ValueError, TypeError, KeyError) as exc:
            raise StoreCorruptionError(f"Invalid RunState in {self.state_path}: {exc}") from exc

    def write_log(self, name: str, content: str) -> Path:
        """Write log text safely inside `<run_dir>/logs/`."""
        if not name or not name.strip():
            raise ValueError("Log name must be non-empty")
        normalized = name.replace("\\", "/")
        candidate = Path(normalized)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError(f"Invalid log path outside logs directory: {name!r}")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        logs_root = self.logs_dir.resolve()
        target = (logs_root / candidate).resolve()
        if not target.is_relative_to(logs_root):
            raise ValueError(f"Log path escapes logs directory: {name!r}")
        _write_text_atomic(target, content)
        return self.logs_dir / candidate

    @contextmanager
    def acquire_lock(self) -> Iterator[None]:
        """Acquire a non-blocking exclusive kernel flock on `<run_dir>/worker.lock`.

        The lock is kernel-managed (never trusts PID file text), so SIGKILLing a worker
        releases the lock immediately without stale-PID deadlocks.
        """
        self.run_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        locked = False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise RunLockError(f"Run lock already held: {self.lock_path}") from exc
                raise

            # Diagnostic metadata only; ownership is governed exclusively by kernel flock.
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"pid={os.getpid()}\n".encode("ascii"))
            os.fsync(fd)
            yield
        finally:
            if locked:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def probe_lock(self) -> tuple[bool, int | None]:
        """Non-blocking probe of `<run_dir>/worker.lock`."""
        return probe_lock(self.lock_path)

    ensure_factory_excluded = staticmethod(ensure_factory_excluded)
