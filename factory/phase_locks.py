"""L1 cross-process per-repo serial MERGING file lock."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory.repo_identity import repo_identity_lock_key

__all__ = ["MergeLockAcquisition", "PhaseLockManager"]
_CONTENTION = (errno.EACCES, errno.EAGAIN)


@dataclass(frozen=True)
class MergeLockAcquisition:
    repo_identity: str
    waited_sec: float
    holders_seen: list[str]


def _read_meta(fd: int) -> dict[str, Any]:
    with suppress(OSError, ValueError):
        parsed = json.loads(os.pread(fd, 4096, 0).decode("utf-8", errors="replace").strip() or "{}")
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _release_fd(fd: int, *, clear: bool = False) -> None:
    with suppress(OSError):
        if clear:
            os.ftruncate(fd, 0)
        fcntl.flock(fd, fcntl.LOCK_UN)
    with suppress(OSError):
        os.close(fd)


def _probe_file(path: Path) -> dict[str, Any] | None:
    with suppress(FileNotFoundError):
        fd = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return None
        except OSError as exc:
            if exc.errno in _CONTENTION:
                return _read_meta(fd)
            raise
        finally:
            os.close(fd)
    return None


class PhaseLockManager:
    """Cross-process kernel-flock manager for per-repo serial MERGING locks."""

    def __init__(self, queue_dir: Path | str) -> None:
        self.queue_dir = Path(queue_dir).expanduser().resolve()
        self.lock_dir = self.queue_dir / "phase-locks"

    def _lock_path(self, repo_identity: str) -> Path:
        return self.lock_dir / f"merge-{repo_identity_lock_key(repo_identity)}.lock"

    def probe_merge_lock(self, repo_identity: str) -> dict[str, Any] | None:
        clean_id = repo_identity.strip() if isinstance(repo_identity, str) else ""
        meta = _probe_file(self._lock_path(clean_id)) if clean_id else None
        return None if meta is None else {"kind": "merge_lock", "repo_identity": clean_id, **meta}

    def probe_all_merge_locks(self) -> list[dict[str, Any]]:
        return [{"kind": "merge_lock", **m} for p in sorted(self.lock_dir.glob("merge-*.lock")) if (m := _probe_file(p)) is not None] if self.lock_dir.is_dir() else []

    @contextmanager
    def acquire_merge_lock(
        self, repo_identity: str, *, run_id: str, repo_name: str, base_branch: str,
        on_wait_start: Callable[[list[str]], None] | None = None, on_wait_poll: Callable[[list[str]], None] | None = None,
        clock_fn: Callable[[], float] = time.monotonic, sleep_fn: Callable[[float], None] = time.sleep, poll_interval_sec: float = 0.25,
    ) -> Iterator[MergeLockAcquisition]:
        if not isinstance(repo_identity, str) or not repo_identity.strip():
            raise ValueError(f"repo_identity must be a non-empty string, got {repo_identity!r}")
        if isinstance(poll_interval_sec, bool) or not isinstance(poll_interval_sec, (int, float)) or poll_interval_sec <= 0:
            raise ValueError(f"poll_interval_sec must be a positive number, got {poll_interval_sec!r}")
        clean_id, start, waited, holders = repo_identity.strip(), clock_fn(), False, []
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        path = self._lock_path(clean_id)
        while True:
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                payload = {"kind": "merge_lock", "repo_identity": clean_id, "repo_name": repo_name, "base_branch": base_branch.strip().removeprefix("origin/"), "run_id": run_id, "pid": os.getpid(), "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
                os.ftruncate(fd, 0)
                os.pwrite(fd, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8"), 0)
                break
            except OSError as exc:
                if exc.errno not in _CONTENTION:
                    _release_fd(fd)
                    raise
                meta = _read_meta(fd)
                os.close(fd)
                pid = meta.get("pid")
                label = str(meta.get("run_id") or "").strip() or (f"pid:{pid}" if type(pid) is int and pid > 0 else "unknown")
                holders = holders if label in holders else [*holders, label]
                if cb := (on_wait_poll if waited else on_wait_start):
                    cb([label])
                waited = True
                sleep_fn(float(poll_interval_sec))
            except BaseException:
                _release_fd(fd)
                raise
        try:
            yield MergeLockAcquisition(clean_id, max(0.0, clock_fn() - start) if waited else 0.0, list(holders))
        finally:
            _release_fd(fd, clear=True)
