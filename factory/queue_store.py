"""L1 queue store, cross-repo run discovery, lock/PID utilities, and safe fast-forward pull."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import signal
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from factory.models import IntakeSpec, QueueConfig, RepoConfig
from factory.queue_models import QueueRegistryEntry, QueueRunSnapshot
from factory.repo_identity import (
    repo_git_admin_lock,
    resolve_repo_identity,
    resolve_worktree_branch,
    resolve_worktree_real_path,
    run_git_network_with_retry,
)
from factory.repo_registry import ConfigError, load_repo_config
from factory.states import State
from factory.store import RunStore, StoreCorruptionError

__all__ = [
    "QueueStore",
    "fast_forward_main_repo",
    "is_factory_cli_process",
    "is_pid_alive",
    "parse_other_pid",
    "probe_worker_lock",
    "resolve_queue_dir",
    "resolve_run_repo_config",
    "terminate_worker_if_alive",
]


def resolve_queue_dir(
    defaults_queue: QueueConfig | None = None,
    config_path: Path | None = None,
    *, follow_symlinks: bool = True,
) -> Path:
    """Resolve queue state directory: FACTORY_QUEUE_DIR > defaults.state_dir > config parent > home."""
    # Read-only discovery must retain every component for O_NOFOLLOW traversal.
    normalize = Path.resolve if follow_symlinks else Path.absolute
    env_dir = os.environ.get("FACTORY_QUEUE_DIR", "").strip()
    if env_dir:
        return normalize(Path(env_dir).expanduser())
    if defaults_queue is not None and defaults_queue.state_dir and defaults_queue.state_dir.strip():
        return normalize(Path(defaults_queue.state_dir.strip()).expanduser())
    default_home_dir = normalize(Path.home() / ".config" / "software-factory")
    if config_path is not None:
        resolved_cfg = normalize(Path(config_path).expanduser())
        if resolved_cfg != (default_home_dir / "repos.json"):
            return normalize(resolved_cfg.parent / ".factory-queue")
    return normalize(default_home_dir / "queue")


def resolve_run_repo_config(
    store: RunStore,
    run_dir: Path,
    repo_configs: Mapping[str, RepoConfig],
    *,
    repo_names: Sequence[str] = (),
    config_path: Path | None = None,
    intake: IntakeSpec | None = None,
    root_cfg_cache: dict[Path, RepoConfig | None] | None = None,
    configs_by_root: Mapping[Path, RepoConfig] | None = None,
) -> RepoConfig | None:
    """Resolve a run's RepoConfig by actual repo root first, falling back to name only if root is unknown."""
    cand_root: Path | None = None
    if intake is not None and intake.target_repo.root:
        cand_root = Path(intake.target_repo.root).expanduser().resolve()
    elif store.intake_path.is_file():
        with contextlib.suppress(StoreCorruptionError, ValueError, OSError):
            loaded_intake = store.load_intake()
            if loaded_intake.target_repo.root:
                cand_root = Path(loaded_intake.target_repo.root).expanduser().resolve()
    if cand_root is None and run_dir.parent.name == "runs" and run_dir.parent.parent.name == ".factory":
        cand_root = run_dir.parent.parent.parent.resolve()
    if cand_root is not None:
        by_root = (
            configs_by_root
            if configs_by_root is not None
            else {Path(rc.root).expanduser().resolve(): rc for rc in repo_configs.values()}
        )
        if (matched := by_root.get(cand_root)) is not None:
            return matched
        if not cand_root.is_dir():
            return None
        if root_cfg_cache is not None and cand_root in root_cfg_cache:
            return root_cfg_cache[cand_root]
        try:
            loaded = load_repo_config(cand_root, user_config_path=config_path)
        except (ConfigError, ValueError, OSError):
            loaded = None
        if root_cfg_cache is not None:
            root_cfg_cache[cand_root] = loaded
        return loaded
    for name in repo_names:
        if name and (rcfg := repo_configs.get(name)) is not None:
            return rcfg
    return None


def parse_other_pid(raw: str) -> int | None:
    """Parse a positive PID from lock/PID text, ignoring the current process PID."""
    txt = raw.strip().removeprefix("pid=").strip()
    return int(txt) if txt.isdigit() and int(txt) > 0 and int(txt) != os.getpid() else None


def probe_worker_lock(lock_path: Path) -> tuple[bool, int | None]:
    """Probe whether `<run_dir>/worker.lock` is held by another process."""
    if not lock_path.is_file():
        return False, None
    try:
        fd = os.open(lock_path, os.O_RDWR)
    except OSError:
        return False, None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                return False, None
            with contextlib.suppress(OSError):
                return True, parse_other_pid(lock_path.read_text(encoding="utf-8", errors="replace"))
            return True, None
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False, None
    finally:
        os.close(fd)


def is_pid_alive(pid: int) -> bool:
    """Return True if `pid` refers to a live, non-zombie process."""
    if isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False

    if Path("/proc").is_dir():
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return False
        except OSError:
            return True
        rparen = raw.rfind(")")
        if rparen != -1:
            rest = raw[rparen + 1 :].lstrip()
            if rest and rest[0] in {"Z", "X", "x"}:
                return False
    return True


def is_factory_cli_process(pid: int) -> bool:
    """Return True if `/proc/<pid>/cmdline` identifies a `factory.cli` process."""
    cmdline = Path(f"/proc/{pid}/cmdline")
    with contextlib.suppress(OSError):
        return cmdline.is_file() and "factory.cli" in cmdline.read_bytes().replace(
            b"\x00", b" "
        ).decode("utf-8", errors="replace")
    return False


def terminate_worker_if_alive(store: RunStore, timeout_sec: float = 2.0) -> int | None:
    """Send SIGTERM to a live worker owning `store` and wait up to `timeout_sec`."""
    locked, pid = probe_worker_lock(store.lock_path)
    if not locked or pid is None:
        pid_file = store.run_dir / "worker.pid"
        cand = (
            parse_other_pid(pid_file.read_text(encoding="utf-8", errors="replace"))
            if pid_file.is_file()
            else None
        )
        pid = cand if (cand is not None and is_factory_cli_process(cand)) else None
    if pid is None:
        return None
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return None
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            return None
        if not is_pid_alive(pid):
            return pid
        time.sleep(0.05)
    return pid


def _write_ff_log(log_path: Path | None, lines: list[str]) -> None:
    if log_path is None:
        return
    with contextlib.suppress(OSError):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _run_git(repo_root: Path, args: list[str], timeout_sec: int) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "LANG": "C"})
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_sec,
        env=env,
    )


def fast_forward_main_repo(
    repo_root: Path,
    base_branch: str,
    *,
    log_path: Path | None = None,
    timeout_sec: int = 60,
) -> tuple[bool, str]:
    """Safely fast-forward a clean main repo on `base_branch`; never raises on git/OS errors."""
    root = Path(repo_root).expanduser().resolve()
    log_lines: list[str] = [f"repo_root={root}", f"base_branch={base_branch}"]

    def _finish(ok: bool, msg: str) -> tuple[bool, str]:
        _write_ff_log(log_path, [*log_lines, f"result={'ok: ' if ok else ''}{msg}"])
        return ok, msg

    try:
        if not root.is_dir():
            return _finish(False, "skipped: repo root not found")
        with repo_git_admin_lock(root):
            inside = _run_git(root, ["rev-parse", "--is-inside-work-tree"], timeout_sec)
            if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
                return _finish(False, "skipped: not a git repo")
            if _run_git(root, ["remote", "get-url", "origin"], timeout_sec).returncode != 0:
                return _finish(False, "skipped: no origin remote")

            skip_reason: str | None = None

            def _pull_if_clean_base() -> subprocess.CompletedProcess[str]:
                nonlocal skip_reason
                branch_proc = _run_git(root, ["symbolic-ref", "--short", "HEAD"], timeout_sec)
                if branch_proc.returncode != 0:
                    skip_reason = "skipped: current branch is detached HEAD"
                    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
                current_branch = branch_proc.stdout.strip()
                if current_branch != base_branch:
                    skip_reason = f"skipped: current branch {current_branch!r} != {base_branch!r}"
                    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
                status_proc = _run_git(root, ["status", "--porcelain"], timeout_sec)
                if status_proc.returncode != 0 or status_proc.stdout.strip():
                    skip_reason = "skipped: dirty working tree"
                    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
                return _run_git(root, ["pull", "--ff-only", "origin", base_branch], timeout_sec)

            pull_proc = run_git_network_with_retry(_pull_if_clean_base)
            if skip_reason is not None:
                return _finish(False, skip_reason)
        combined = "\n".join(
            part.strip() for part in (pull_proc.stdout, pull_proc.stderr) if part and part.strip()
        )
        log_lines.append(f"returncode={pull_proc.returncode}")
        if combined:
            log_lines.append(combined)
        if pull_proc.returncode == 0:
            return _finish(True, combined.splitlines()[-1] if combined else f"fast-forwarded {base_branch}")
        detail = combined.splitlines()[-1] if combined else f"exit code {pull_proc.returncode}"
        return _finish(False, f"pull failed: {detail}")
    except (subprocess.TimeoutExpired, OSError) as exc:
        log_lines.append(f"error={exc}")
        return _finish(False, f"pull failed: {exc}")


class QueueStore:
    """Atomic filesystem persistence, blocking scheduler lock, and cross-repo run discovery."""

    def __init__(self, queue_dir: Path | str) -> None:
        self.queue_dir = Path(queue_dir)
        self.registry_path = self.queue_dir / "registry.json"
        self.lock_path = self.queue_dir / "scheduler.lock"

    @contextmanager
    def acquire_scheduler_lock(self) -> Iterator[None]:
        """Acquire a blocking exclusive kernel flock on `<queue_dir>/scheduler.lock`."""
        self.queue_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        locked = False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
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

    def load_registry(self, *, reader: Callable[[Path], dict] | None = None) -> dict[str, QueueRegistryEntry]:
        """Load `<queue_dir>/registry.json` as a dict keyed by `run_id`."""
        if reader is None and not self.registry_path.is_file():
            return {}
        raw = (reader or RunStore.read_json_strict)(self.registry_path)
        raw_entries = raw.get("entries")
        if raw_entries is None:
            return {}
        entries: dict[str, QueueRegistryEntry] = {}
        try:
            if isinstance(raw_entries, Mapping):
                for key, item in raw_entries.items():
                    entry = QueueRegistryEntry.from_dict(item)
                    entries[entry.run_id or str(key)] = entry
            elif isinstance(raw_entries, list):
                for item in raw_entries:
                    entry = QueueRegistryEntry.from_dict(item)
                    entries[entry.run_id] = entry
            else:
                raise StoreCorruptionError(f"Invalid 'entries' field in {self.registry_path}")
        except (ValueError, TypeError, KeyError) as exc:
            raise StoreCorruptionError(f"Invalid QueueRegistryEntry in {self.registry_path}: {exc}") from exc
        return entries

    def save_registry(
        self,
        entries: Mapping[str, QueueRegistryEntry] | Sequence[QueueRegistryEntry],
    ) -> None:
        """Atomically persist queue registry entries to `<queue_dir>/registry.json`."""
        items = entries.values() if isinstance(entries, Mapping) else entries
        normalized = {entry.run_id: entry for entry in items}
        payload = {"version": 1, "entries": {rid: normalized[rid].to_dict() for rid in sorted(normalized)}}
        RunStore.write_json_atomic(self.registry_path, payload)

    def upsert_entry(self, entry: QueueRegistryEntry) -> None:
        entries = self.load_registry()
        entries[entry.run_id] = entry
        self.save_registry(entries)

    def mark_dispatched(self, run_id: str, pid: int, dispatched_at: str) -> None:
        entries = self.load_registry()
        if run_id not in entries:
            raise KeyError(f"Unknown run_id in queue registry: {run_id!r}")
        entries[run_id].dispatched_pid = pid
        entries[run_id].dispatched_at = dispatched_at
        self.save_registry(entries)

    def clear_dispatched(self, run_id: str) -> None:
        entries = self.load_registry()
        entry = entries.get(run_id)
        if entry is not None and (entry.dispatched_pid is not None or entry.dispatched_at is not None):
            entry.dispatched_pid = None
            entry.dispatched_at = None
            self.save_registry(entries)

    def discover_runs(
        self,
        repo_configs: Mapping[str, RepoConfig],
        *,
        config_path: Path | None = None,
        default_max_per_repo: int = 2,
    ) -> tuple[list[QueueRunSnapshot], dict[str, list[str]]]:
        """Discover runs across `registry.json` and all configured repo `.factory/runs/*`."""
        registry = self.load_registry()
        candidates_by_dir: dict[Path, tuple[str, str, QueueRegistryEntry | None]] = {}
        for entry in registry.values():
            candidates_by_dir[Path(entry.run_dir).expanduser().resolve()] = (
                entry.run_id, entry.repo_name, entry,
            )
        for repo_name in sorted(repo_configs):
            runs_root = Path(repo_configs[repo_name].root).expanduser().resolve() / ".factory" / "runs"
            if not runs_root.is_dir():
                continue
            with contextlib.suppress(OSError):
                for child in sorted(runs_root.iterdir()):
                    if child.is_dir():
                        candidates_by_dir.setdefault(child.resolve(), (child.name, repo_name, None))

        fallback_cfg_cache: dict[Path, RepoConfig | None] = {}
        identity_cache: dict[Path, tuple[str | None, str | None]] = {}
        configs_by_root = {
            Path(rc.root).expanduser().resolve(): rc for rc in repo_configs.values()
        }

        def _resolve_identity(
            store: RunStore, run_dir: Path, rcfg: RepoConfig | None, repo_label: str
        ) -> tuple[str, bool, int]:
            cand_root: Path | None = None
            if rcfg is not None and rcfg.root:
                cand_root = Path(rcfg.root).expanduser().resolve()
            elif store.intake_path.is_file():
                with contextlib.suppress(StoreCorruptionError, ValueError, OSError):
                    loaded_intake = store.load_intake()
                    if loaded_intake.target_repo.root:
                        cand_root = Path(loaded_intake.target_repo.root).expanduser().resolve()
            if cand_root is None and run_dir.parent.name == "runs" and run_dir.parent.parent.name == ".factory":
                cand_root = run_dir.parent.parent.parent.resolve()
            ident: str | None = None
            if cand_root is not None:
                if cand_root not in identity_cache:
                    identity_cache[cand_root] = resolve_repo_identity(cand_root)
                ident = identity_cache[cand_root][0]
            if ident is not None:
                cap = rcfg.queue.max_concurrent_runs_per_repo if rcfg is not None else default_max_per_repo
                return ident, True, cap
            return f"unresolved:{cand_root or repo_label or run_dir}", False, 1

        snapshots: list[QueueRunSnapshot] = []
        dirs_by_run_id: dict[str, list[str]] = {}
        registry_dirty = False
        for resolved_dir, (fallback_id, fallback_repo, reg_entry) in candidates_by_dir.items():
            store = RunStore(resolved_dir)
            is_locked, _ = probe_worker_lock(store.lock_path)
            dispatched_pid: int | None = None
            if reg_entry is not None and reg_entry.dispatched_pid is not None:
                if is_pid_alive(reg_entry.dispatched_pid):
                    dispatched_pid = reg_entry.dispatched_pid
                else:
                    reg_entry.dispatched_pid = None
                    reg_entry.dispatched_at = None
                    registry_dirty = True
            try:
                state = store.load_state()
            except (StoreCorruptionError, ValueError, OSError) as exc:
                rcfg = resolve_run_repo_config(
                    store, resolved_dir, repo_configs,
                    repo_names=(fallback_repo,), config_path=config_path,
                    root_cfg_cache=fallback_cfg_cache, configs_by_root=configs_by_root,
                )
                repo_id, id_ok, max_per_repo = _resolve_identity(store, resolved_dir, rcfg, fallback_repo)
                snap = QueueRunSnapshot(
                    run_id=fallback_id, repo_name=fallback_repo, run_dir=str(resolved_dir),
                    state=State.ESCALATED,
                    weight=rcfg.queue.weight if rcfg is not None else 1,
                    concurrency_group=rcfg.queue.concurrency_group if rcfg is not None else None,
                    is_locked=is_locked, dispatched_pid=dispatched_pid, corrupt_error=str(exc),
                    repo_identity=repo_id, repo_identity_resolved=id_ok,
                    max_concurrent_runs_per_repo=max_per_repo,
                )
            else:
                repo_name = state.repo_name or fallback_repo
                rcfg = resolve_run_repo_config(
                    store, resolved_dir, repo_configs,
                    repo_names=(repo_name, fallback_repo), config_path=config_path,
                    root_cfg_cache=fallback_cfg_cache, configs_by_root=configs_by_root,
                )
                repo_id, id_ok, max_per_repo = _resolve_identity(store, resolved_dir, rcfg, repo_name)
                wt_real = resolve_worktree_real_path(state.worktree_path)
                branch = state.branch or (resolve_worktree_branch(wt_real) if wt_real else None)
                snap = QueueRunSnapshot(
                    run_id=state.run_id, repo_name=repo_name, run_dir=str(resolved_dir),
                    state=state.state, depends_on=list(state.depends_on),
                    created_at=state.created_at, updated_at=state.updated_at,
                    queued_at=state.queued_at, queue_block_reason=state.queue_block_reason,
                    resume_target_state=state.resume_target_state,
                    weight=rcfg.queue.weight if rcfg is not None else 1,
                    concurrency_group=rcfg.queue.concurrency_group if rcfg is not None else None,
                    is_locked=is_locked, dispatched_pid=dispatched_pid,
                    escalation_code=state.escalation.code if state.escalation else None,
                    escalation_reason=state.escalation.reason if state.escalation else None,
                    repo_identity=repo_id, repo_identity_resolved=id_ok,
                    max_concurrent_runs_per_repo=max_per_repo,
                    worktree_path=wt_real, branch=branch,
                )
            snapshots.append(snap)
            dirs_by_run_id.setdefault(snap.run_id, []).append(snap.run_dir)

        if registry_dirty:
            self.save_registry(registry)
        ambiguous_ids = {rid: sorted(dirs) for rid, dirs in dirs_by_run_id.items() if len(dirs) > 1}
        snapshots.sort(key=lambda s: (s.run_id, s.run_dir))
        return snapshots, ambiguous_ids
