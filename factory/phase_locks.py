"""L1 cross-process phase lock manager (verification slots, per-repo serial merge, pre-verify wait)."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory.repo_identity import repo_identity_lock_key

__all__ = [
    "MergeLockAcquisition",
    "PhaseLockManager",
    "PreVerifyWaitResult",
    "VerifySlotAcquisition",
]

_CONTENTION_ERRNOS = (errno.EACCES, errno.EAGAIN)


@dataclass(frozen=True)
class VerifySlotAcquisition:
    slot: int
    waited_sec: float
    holders_seen: list[str]


@dataclass(frozen=True)
class MergeLockAcquisition:
    repo_identity: str
    waited_sec: float
    holders_seen: list[str]


@dataclass(frozen=True)
class PreVerifyWaitResult:
    waited: bool
    waited_sec: float
    reason: str
    target_holder: str | None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _normalize_branch(base_branch: str) -> str:
    return base_branch.strip().removeprefix("origin/")


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _require_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _require_positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{name} must be a positive number, got {value!r}")
    return float(value)


def _read_metadata_fd(fd: int) -> dict[str, Any]:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _write_metadata_fd(fd: int, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(encoded)
    written = 0
    while written < len(encoded):
        written += os.write(fd, view[written:])


def _release_fd(fd: int, *, clear_metadata: bool = False) -> None:
    if clear_metadata:
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(OSError):
        os.close(fd)


def _probe_lock_file(lock_path: Path) -> dict[str, Any] | None:
    if not lock_path.is_file():
        return None
    try:
        fd = os.open(lock_path, os.O_RDWR)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            return _read_metadata_fd(fd) if exc.errno in _CONTENTION_ERRNOS else None
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _holder_label(meta: dict[str, Any]) -> str:
    run_id = str(meta.get("run_id") or "").strip()
    if run_id:
        return run_id
    pid = meta.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return f"pid:{pid}"
    return "unknown"


def _record_holders(seen: list[str], metas: list[dict[str, Any]]) -> list[str]:
    current: list[str] = []
    for meta in metas:
        label = _holder_label(meta)
        if label not in current:
            current.append(label)
        if label not in seen:
            seen.append(label)
    return current


class PhaseLockManager:
    """Cross-process kernel-flock manager for verify slots, merge locks, and pre-verify wait."""

    def __init__(self, queue_dir: Path | str) -> None:
        self.queue_dir = Path(queue_dir).expanduser().resolve()
        self.lock_dir = self.queue_dir / "phase-locks"

    def _verify_select_path(self) -> Path:
        return self.lock_dir / "verify-select.lock"

    def _verify_slot_path(self, slot_idx: int) -> Path:
        return self.lock_dir / f"verify-slot-{slot_idx}.lock"

    def _merge_lock_path(self, repo_identity: str) -> Path:
        return self.lock_dir / f"merge-{repo_identity_lock_key(repo_identity)}.lock"

    def _existing_verify_slot_indices(self) -> set[int]:
        if not self.lock_dir.is_dir():
            return set()
        indices: set[int] = set()
        for lock_path in self.lock_dir.glob("verify-slot-*.lock"):
            suffix = lock_path.name[len("verify-slot-") : -len(".lock")]
            if suffix.isdigit():
                indices.add(int(suffix))
        return indices

    def probe_verify_slots(self, max_slots: int) -> list[dict[str, Any]]:
        limit = _require_positive_int(max_slots, "max_slots")
        active: list[dict[str, Any]] = []
        for idx in sorted(set(range(limit)) | self._existing_verify_slot_indices()):
            meta = _probe_lock_file(self._verify_slot_path(idx))
            if meta is not None:
                entry = dict(meta)
                entry.setdefault("kind", "verify_slot")
                entry.setdefault("slot", idx)
                active.append(entry)
        return active

    def probe_merge_lock(self, repo_identity: str) -> dict[str, Any] | None:
        clean_id = repo_identity.strip() if isinstance(repo_identity, str) else ""
        if not clean_id:
            return None
        meta = _probe_lock_file(self._merge_lock_path(clean_id))
        if meta is None:
            return None
        entry = dict(meta)
        entry.setdefault("kind", "merge_lock")
        entry.setdefault("repo_identity", clean_id)
        return entry

    def probe_all_merge_locks(self) -> list[dict[str, Any]]:
        if not self.lock_dir.is_dir():
            return []
        active: list[dict[str, Any]] = []
        for lock_path in sorted(self.lock_dir.glob("merge-*.lock")):
            meta = _probe_lock_file(lock_path)
            if meta is not None:
                entry = dict(meta)
                entry.setdefault("kind", "merge_lock")
                active.append(entry)
        return active

    def _try_claim_verify_slot(
        self,
        max_slots: int,
        *,
        run_id: str,
        repo_name: str,
        repo_identity: str,
        sleep_fn: Callable[[float], None],
        poll_interval_sec: float,
    ) -> tuple[int | None, int | None, list[dict[str, Any]]]:
        """Briefly hold verify-select.lock to claim a free slot, then always release it."""
        select_path = self._verify_select_path()
        select_fd: int | None = None
        while select_fd is None:
            fd = os.open(select_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                select_fd = fd
            except OSError as exc:
                os.close(fd)
                if exc.errno in _CONTENTION_ERRNOS:
                    sleep_fn(min(poll_interval_sec, 0.05))
                    continue
                raise

        current_metas: list[dict[str, Any]] = []
        cand_idx: int | None = None
        cand_fd: int | None = None
        try:
            for high_idx in sorted(idx for idx in self._existing_verify_slot_indices() if idx >= max_slots):
                meta = _probe_lock_file(self._verify_slot_path(high_idx))
                if meta is not None:
                    meta.setdefault("slot", high_idx)
                    current_metas.append(meta)

            for idx in range(max_slots):
                if cand_fd is None and len(current_metas) < max_slots:
                    slot_fd = os.open(self._verify_slot_path(idx), os.O_CREAT | os.O_RDWR, 0o600)
                    try:
                        fcntl.flock(slot_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        if exc.errno in _CONTENTION_ERRNOS:
                            meta = _read_metadata_fd(slot_fd)
                            meta.setdefault("slot", idx)
                            current_metas.append(meta)
                            os.close(slot_fd)
                            continue
                        os.close(slot_fd)
                        raise
                    cand_idx, cand_fd = idx, slot_fd
                else:
                    meta = _probe_lock_file(self._verify_slot_path(idx))
                    if meta is not None:
                        meta.setdefault("slot", idx)
                        current_metas.append(meta)

            if cand_fd is not None and len(current_metas) < max_slots:
                try:
                    _write_metadata_fd(
                        cand_fd,
                        {
                            "kind": "verify_slot",
                            "slot": cand_idx,
                            "run_id": run_id,
                            "repo_name": repo_name,
                            "repo_identity": repo_identity,
                            "pid": os.getpid(),
                            "started_at": _utc_now_iso(),
                        },
                    )
                except BaseException:
                    _release_fd(cand_fd, clear_metadata=False)
                    cand_fd = None
                    raise
                claimed_idx, claimed_fd = cand_idx, cand_fd
                cand_fd = None
                return claimed_idx, claimed_fd, current_metas
            return None, None, current_metas
        finally:
            if cand_fd is not None:
                _release_fd(cand_fd, clear_metadata=False)
            _release_fd(select_fd, clear_metadata=False)

    @contextmanager
    def acquire_verify_slot(
        self,
        max_slots: int,
        *,
        run_id: str,
        repo_name: str,
        repo_identity: str,
        on_wait_start: Callable[[list[str]], None] | None = None,
        on_wait_poll: Callable[[list[str]], None] | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        poll_interval_sec: float = 0.25,
    ) -> Iterator[VerifySlotAcquisition]:
        limit = _require_positive_int(max_slots, "max_slots")
        interval = _require_positive_float(poll_interval_sec, "poll_interval_sec")
        self.lock_dir.mkdir(parents=True, exist_ok=True)

        start_time = clock_fn()
        wait_started = False
        holders_seen: list[str] = []
        claimed_slot: int | None = None
        claimed_fd: int | None = None

        while claimed_fd is None:
            claimed_slot, claimed_fd, current_metas = self._try_claim_verify_slot(
                limit,
                run_id=run_id,
                repo_name=repo_name,
                repo_identity=repo_identity,
                sleep_fn=sleep_fn,
                poll_interval_sec=interval,
            )
            if claimed_fd is not None:
                break
            current_holders = _record_holders(holders_seen, current_metas)
            if not wait_started:
                wait_started = True
                if on_wait_start is not None:
                    on_wait_start(current_holders)
            elif on_wait_poll is not None:
                on_wait_poll(current_holders)
            sleep_fn(interval)

        assert claimed_slot is not None
        waited_sec = max(0.0, clock_fn() - start_time) if wait_started else 0.0
        try:
            yield VerifySlotAcquisition(claimed_slot, waited_sec, list(holders_seen))
        finally:
            _release_fd(claimed_fd, clear_metadata=True)

    @contextmanager
    def acquire_merge_lock(
        self,
        repo_identity: str,
        *,
        run_id: str,
        repo_name: str,
        base_branch: str,
        on_wait_start: Callable[[list[str]], None] | None = None,
        on_wait_poll: Callable[[list[str]], None] | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        poll_interval_sec: float = 0.25,
    ) -> Iterator[MergeLockAcquisition]:
        if not isinstance(repo_identity, str) or not repo_identity.strip():
            raise ValueError(f"repo_identity must be a non-empty string, got {repo_identity!r}")
        clean_id = repo_identity.strip()
        interval = _require_positive_float(poll_interval_sec, "poll_interval_sec")
        norm_branch = _normalize_branch(base_branch)
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self._merge_lock_path(clean_id)

        start_time = clock_fn()
        wait_started = False
        holders_seen: list[str] = []
        claimed_fd: int | None = None

        while claimed_fd is None:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in _CONTENTION_ERRNOS:
                    meta = _read_metadata_fd(fd)
                    os.close(fd)
                    current_holders = _record_holders(holders_seen, [meta])
                    if not wait_started:
                        wait_started = True
                        if on_wait_start is not None:
                            on_wait_start(current_holders)
                    elif on_wait_poll is not None:
                        on_wait_poll(current_holders)
                    sleep_fn(interval)
                    continue
                os.close(fd)
                raise
            try:
                _write_metadata_fd(
                    fd,
                    {
                        "kind": "merge_lock",
                        "repo_identity": clean_id,
                        "repo_name": repo_name,
                        "base_branch": norm_branch,
                        "run_id": run_id,
                        "pid": os.getpid(),
                        "started_at": _utc_now_iso(),
                    },
                )
            except BaseException:
                _release_fd(fd, clear_metadata=False)
                raise
            claimed_fd = fd

        waited_sec = max(0.0, clock_fn() - start_time) if wait_started else 0.0
        try:
            yield MergeLockAcquisition(clean_id, waited_sec, list(holders_seen))
        finally:
            _release_fd(claimed_fd, clear_metadata=True)

    def wait_for_active_merge(
        self,
        repo_identity: str,
        base_branch: str,
        *,
        max_wait_sec: int,
        self_run_id: str,
        on_wait_start: Callable[[list[str]], None] | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        poll_interval_sec: float = 0.25,
    ) -> PreVerifyWaitResult:
        limit = _require_non_negative_int(max_wait_sec, "max_wait_sec")
        interval = _require_positive_float(poll_interval_sec, "poll_interval_sec")
        if limit == 0:
            return PreVerifyWaitResult(False, 0.0, "disabled", None)

        norm_base = _normalize_branch(base_branch)
        initial = self.probe_merge_lock(repo_identity)
        if initial is None:
            return PreVerifyWaitResult(False, 0.0, "no_active_merge", None)

        initial_run_id = str(initial.get("run_id") or "").strip()
        initial_base = _normalize_branch(str(initial.get("base_branch") or ""))
        if initial_run_id == self_run_id or (norm_base and initial_base != norm_base):
            return PreVerifyWaitResult(False, 0.0, "no_active_merge", None)

        initial_token = (initial.get("run_id"), initial.get("pid"), initial.get("started_at"))
        target_holder = _holder_label(initial)
        start_time = clock_fn()
        deadline = start_time + float(limit)
        if on_wait_start is not None:
            on_wait_start([target_holder])

        while True:
            now = clock_fn()
            remaining = deadline - now
            if remaining <= 0.0:
                return PreVerifyWaitResult(True, max(0.0, now - start_time), "timeout", target_holder)
            sleep_fn(min(interval, remaining))
            current = self.probe_merge_lock(repo_identity)
            now_after = clock_fn()
            if current is None:
                return PreVerifyWaitResult(True, max(0.0, now_after - start_time), "holder_released", target_holder)
            current_token = (current.get("run_id"), current.get("pid"), current.get("started_at"))
            if current_token != initial_token:
                return PreVerifyWaitResult(True, max(0.0, now_after - start_time), "holder_changed", target_holder)
            if now_after >= deadline:
                return PreVerifyWaitResult(True, max(0.0, now_after - start_time), "timeout", target_holder)
