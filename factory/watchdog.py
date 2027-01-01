"""L4 supervisor loop, dead-worker escalation, and deterministic multi-repo watchdog."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory import machine
from factory.cli_stubs import StubRunner
from factory.models import IntakeSpec, RepoConfig, RunState
from factory.overview_store import queue_entries, queue_roots
from factory.repo_registry import ConfigError, list_registered_repo_names, load_repo_config
from factory.reporting import finalize_run_reports_and_notify
from factory.runner import AgentRunner, RunnerError, create_runner
from factory.states import ACTIVE_STATES, TERMINAL_STATES, State
from factory.store import RunLockError, RunStore, StoreCorruptionError, parse_pid_text, probe_lock

SUPERVISOR_PID_FILE = "supervisor.pid"
WORKER_PID_FILE = "worker.pid"
PRE_EXECUTION_STATES: frozenset[State] = frozenset({State.INTAKE, State.DESIGNING})
WATCHDOG_EXECUTION_STATES: frozenset[State] = (
    ACTIVE_STATES - PRE_EXECUTION_STATES - frozenset({State.DESIGN_FROZEN, State.QUEUED})
)

_DETACH_BOOT = (
    "import os,subprocess,sys;"
    "lp,cmd=sys.argv[1],sys.argv[2:];"
    "f=open(lp,'a',encoding='utf-8');"
    "p=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=f,stderr=subprocess.STDOUT,"
    "start_new_session=True,close_fds=True);"
    "f.close();sys.stdout.write(str(p.pid));sys.stdout.flush();os._exit(0)"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_stub_mode() -> bool:
    """Return True when offline test stub mode is enabled via FACTORY_TEST_STUB_MODE."""
    return os.environ.get("FACTORY_TEST_STUB_MODE", "").strip().lower() in {"1", "true", "yes"}


def _build_notify_runner(repo_cfg: RepoConfig) -> AgentRunner:
    if is_stub_mode():
        repo_cfg.desktop_notify = False
        return StubRunner()
    return create_runner(repo_cfg.runner.type)


def _load_run_repo_config_best_effort(intake: IntakeSpec, config_path: Path | None) -> RepoConfig:
    """Resolve RepoConfig for notification/reporting, falling back to intake metadata."""
    cfg: RepoConfig | None = None
    for key in (intake.target_repo.root, intake.target_repo.name):
        if not key:
            continue
        try:
            cfg = load_repo_config(key, user_config_path=config_path)
            break
        except ConfigError:
            continue
    if cfg is None:
        cfg = RepoConfig(
            name=intake.target_repo.name,
            root=intake.target_repo.root,
            base_branch=intake.target_repo.base_branch or "main",
        )
    if intake.target_repo.base_branch:
        cfg.base_branch = intake.target_repo.base_branch
    return cfg


def format_exit_status(returncode: int) -> str:
    """Format a subprocess return code into a human-readable exit/signal description."""
    if returncode < 0:
        sig_num = -returncode
        try:
            sig_name = signal.Signals(sig_num).name
        except ValueError:
            sig_name = f"SIG{sig_num}"
        return f"{sig_name} (rc={returncode})"
    return f"exit code {returncode}"


def is_factory_cli_process(pid: int, *, run_dir: Path | None = None) -> bool:
    """Best-effort check whether `pid` is a live `factory.cli` process (optionally bound to `run_dir`)."""
    cmdline = Path(f"/proc/{pid}/cmdline")
    with contextlib.suppress(OSError):
        if not cmdline.is_file():
            return False
        argv = [
            tok.decode("utf-8", errors="replace")
            for tok in cmdline.read_bytes().split(b"\x00")
            if tok
        ]
        if not any("factory.cli" in tok for tok in argv):
            return False
        if run_dir is not None:
            targets = {str(run_dir), str(run_dir.resolve())}
            if not any(tok in targets for tok in argv):
                return False
        return True
    return False


def live_factory_pid_from_file(pid_path: Path, *, run_dir: Path | None = None) -> int | None:
    """Read a PID file and return its PID only if it refers to a live `factory.cli` process."""
    if not pid_path.is_file():
        return None
    try:
        raw = pid_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    pid = parse_pid_text(raw, exclude_self=True)
    return pid if (pid is not None and is_factory_cli_process(pid, run_dir=run_dir)) else None


def _unlink_pid_if_matches(pid_path: Path, expected_pid: int | None = None) -> None:
    if not pid_path.is_file():
        return
    if expected_pid is not None:
        try:
            raw = pid_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        if parse_pid_text(raw, exclude_self=False) != expected_pid:
            return
    with contextlib.suppress(OSError):
        pid_path.unlink()


def _signal_and_wait(pid: int, timeout_sec: float = 2.0) -> int | None:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return None
    deadline = time.monotonic() + max(timeout_sec, 0.0)
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            return None
        time.sleep(0.05)
    return pid


def _is_eligible_for_escalation(
    store: RunStore, state: RunState, *, require_pid_for_design_frozen: bool
) -> bool:
    if state.state in WATCHDOG_EXECUTION_STATES:
        return True
    if state.state in {State.DESIGN_FROZEN, State.QUEUED}:
        if not require_pid_for_design_frozen:
            return True
        return (store.run_dir / WORKER_PID_FILE).is_file() or (store.run_dir / SUPERVISOR_PID_FILE).is_file()
    return False


def spawn_detached_supervisor(run_dir: Path, config_path: Path | None = None) -> tuple[int, Path]:
    """Spawn a detached supervisor process; return `(supervisor_pid, worker_log_path)`."""
    store = RunStore(run_dir.resolve())
    store.ensure_layout()
    supervisor_log, worker_log = store.logs_dir / "supervisor.log", store.logs_dir / "worker.log"
    sup_cmd = [sys.executable, "-m", "factory.cli", "run", "--run", str(store.run_dir), "--supervised"]
    if config_path is not None:
        sup_cmd.extend(["--config", str(config_path.resolve())])
    # Keep source checkouts importable by both supervisor and worker outside the caller's cwd.
    root = Path(__file__).resolve().parents[1]
    pythonpath = os.pathsep.join(filter(None, (str(root), os.environ.get("PYTHONPATH"))))
    boot = subprocess.run(
        [sys.executable, "-c", _DETACH_BOOT, str(supervisor_log), *sup_cmd],
        cwd=store.run_dir, env={**os.environ, "PYTHONPATH": pythonpath},
        capture_output=True, text=True, check=False, timeout=15,
    )
    pid_str = boot.stdout.strip()
    if boot.returncode != 0 or not pid_str.isdigit():
        detail = (boot.stderr or boot.stdout).strip() or str(boot.returncode)
        raise RuntimeError(f"Failed to spawn detached supervisor: {detail}")
    pid = int(pid_str)
    (store.run_dir / SUPERVISOR_PID_FILE).write_text(f"{pid}\n", encoding="utf-8")
    return pid, worker_log


def terminate_run_processes(store: RunStore, timeout_sec: float = 2.0) -> int | None:
    """Terminate supervisor (preferred) or worker process for a run; return signaled PID."""
    sup_pid = live_factory_pid_from_file(store.run_dir / SUPERVISOR_PID_FILE, run_dir=store.run_dir)
    if sup_pid is not None:
        # Keep the supervisor responsible for its child and cleanup even when
        # archive/stop takes longer than the short worker termination timeout.
        signaled = _signal_and_wait(sup_pid, timeout_sec=0)
        deadline = time.monotonic() + max(0, timeout_sec)
        while live_factory_pid_from_file(store.run_dir / SUPERVISOR_PID_FILE, run_dir=store.run_dir) == sup_pid:
            if signaled is None:
                raise OSError("无法通知监督进程，中止请求已保留。请检查进程权限和任务状态。")
            if time.monotonic() >= deadline:
                raise TimeoutError("等待监督进程收尾超时，中止请求已保留。请用 status 核对进度。")
            time.sleep(0.05)
        if signaled is not None and store.load_state().state in TERMINAL_STATES:
            return signaled

    locked, lock_pid = probe_lock(store.lock_path)
    worker_pid = (
        lock_pid
        if (locked and lock_pid is not None)
        else live_factory_pid_from_file(store.run_dir / WORKER_PID_FILE, run_dir=store.run_dir)
    )
    return _signal_and_wait(worker_pid, timeout_sec=min(2.0, timeout_sec)) if worker_pid is not None else None


def escalate_dead_worker(
    store: RunStore,
    *,
    code: str,
    reason: str,
    config_path: Path | None = None,
    runner_factory: Callable[[RepoConfig], AgentRunner] | None = None,
    require_pid_for_design_frozen: bool = False,
) -> RunState | None:
    """Atomically lock, re-check state, escalate a dead/crashed worker, and notify."""
    try:
        with store.acquire_lock():
            state = store.load_state()
            if not _is_eligible_for_escalation(store, state, require_pid_for_design_frozen=require_pid_for_design_frozen):
                return None
            intake = store.load_intake()

            worker_log, supervisor_log = store.logs_dir / "worker.log", store.logs_dir / "supervisor.log"
            evidence_paths = [str(worker_log)]
            if supervisor_log.is_file():
                evidence_paths.append(str(supervisor_log))
            actions = [
                f"Inspect {worker_log}",
                f"Run python3 -m factory.cli resume --run {store.run_dir} --detach",
            ]
            repo_cfg = _load_run_repo_config_best_effort(intake, config_path)
            now_iso = _utc_now_iso()
            escalated = machine.escalate(state, code, reason, evidence_paths, suggested_actions=actions)
            escalated.updated_at = now_iso
            store.save_state(escalated)
            _unlink_pid_if_matches(store.run_dir / WORKER_PID_FILE)
            _unlink_pid_if_matches(store.run_dir / SUPERVISOR_PID_FILE)

            runner = runner_factory(repo_cfg) if runner_factory is not None else _build_notify_runner(repo_cfg)
            finalize_run_reports_and_notify(
                store, repo_cfg, intake, escalated, runner, config_path=config_path
            )
            return escalated
    except RunLockError:
        return None


def run_supervised_worker(
    run_dir: Path,
    *,
    config_path: Path | None = None,
    worker_cmd: list[str] | None = None,
    on_abort: Callable[[RunStore], dict[str, Any]] | None = None,
    runner_factory: Callable[[RepoConfig], AgentRunner] | None = None,
) -> dict[str, Any]:
    """Supervise a child worker process and escalate immediately if it crashes while active."""
    store = RunStore(Path(run_dir).expanduser().resolve())
    store.ensure_layout()
    sup_pid_path, worker_pid_path = store.run_dir / SUPERVISOR_PID_FILE, store.run_dir / WORKER_PID_FILE
    worker_log, my_pid = store.logs_dir / "worker.log", os.getpid()
    sup_pid_path.write_text(f"{my_pid}\n", encoding="utf-8")

    abort_requested = False
    worker_proc: subprocess.Popen[bytes] | None = None
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        nonlocal abort_requested
        abort_requested = True
        if worker_proc is not None and worker_proc.poll() is None:
            with contextlib.suppress(OSError):
                worker_proc.terminate()

    cmd = list(worker_cmd) if worker_cmd is not None else [
        sys.executable, "-m", "factory.cli", "run", "--run", str(store.run_dir),
        *(["--config", str(config_path)] if config_path is not None else []),
    ]

    sigterm_restored = False
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        with worker_log.open("a", encoding="utf-8") as log_fh:
            worker_proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT)
        worker_pid_path.write_text(f"{worker_proc.pid}\n", encoding="utf-8")
        if abort_requested and worker_proc.poll() is None:
            with contextlib.suppress(OSError):
                worker_proc.terminate()

        returncode = worker_proc.wait()
        if abort_requested and on_abort is not None:
            on_abort(store)
        signal.signal(signal.SIGTERM, prev_sigterm)
        sigterm_restored = True
        escalated_state: RunState | None = None
        if not abort_requested:
            reason = f"Background worker exited unexpectedly ({format_exit_status(returncode)}) while run remained active; see {worker_log}"
            escalated_state = escalate_dead_worker(
                store, code="WORKER_CRASHED", reason=reason, config_path=config_path,
                runner_factory=runner_factory, require_pid_for_design_frozen=False,
            )

        final_state = escalated_state
        if final_state is None:
            with contextlib.suppress(StoreCorruptionError, OSError):
                final_state = store.load_state()
        return {
            "ok": True,
            "run_id": final_state.run_id if final_state is not None else store.run_dir.name,
            "state": final_state.state.value if final_state is not None else "UNKNOWN",
            "worker_returncode": returncode,
            "abort_requested": abort_requested,
            "escalated": escalated_state is not None,
            "escalation_code": escalated_state.escalation.code if (escalated_state and escalated_state.escalation) else None,
            "log_path": str(worker_log),
        }
    finally:
        if not sigterm_restored:
            signal.signal(signal.SIGTERM, prev_sigterm)
        if worker_proc is not None:
            _unlink_pid_if_matches(worker_pid_path, worker_proc.pid)
        _unlink_pid_if_matches(sup_pid_path, my_pid)


def _alive_entry(repo: str, run_id: str, run_dir: Path, state_val: str, pid: int | None, source: str) -> dict[str, Any]:
    return {"repo": repo, "run_id": run_id, "run_dir": str(run_dir), "state": state_val, "pid": pid, "source": source}


def _scan_repo_runs(
    repo_cfg: RepoConfig,
    *,
    config_path: Path | None,
    dry_run: bool,
    runner_factory: Callable[[RepoConfig], AgentRunner] | None,
    alive: list[dict[str, Any]],
    escalated: list[dict[str, Any]],
    errors: list[dict[str, Any]],
) -> int:
    repo_root = Path(repo_cfg.root).resolve()
    if not repo_root.is_dir():
        errors.append({"repo": repo_cfg.name, "root": str(repo_root), "error": f"Repository root not found: {repo_root}"})
        return 0
    runs_root = repo_root / ".factory" / "runs"
    if runs_root.parent.is_symlink() or runs_root.is_symlink() or not runs_root.is_dir():
        return 0

    scanned = 0
    for run_dir in sorted(runs_root.iterdir()):
        if run_dir.is_symlink() or not run_dir.is_dir():
            continue
        if (run_dir / "state.json").is_symlink() or (run_dir / "intake.json").is_symlink() or not (run_dir / "state.json").is_file():
            continue
        scanned += 1
        store = RunStore(run_dir)
        try:
            state = store.load_state()
        except (StoreCorruptionError, OSError) as exc:
            errors.append({"repo": repo_cfg.name, "run_id": run_dir.name, "run_dir": str(run_dir), "error": str(exc)})
            continue

        if not _is_eligible_for_escalation(store, state, require_pid_for_design_frozen=True):
            continue

        locked, lock_pid = store.probe_lock()
        if locked:
            alive.append(_alive_entry(repo_cfg.name, state.run_id, run_dir, state.state.value, lock_pid, "lock"))
            continue
        sup_pid = live_factory_pid_from_file(store.run_dir / SUPERVISOR_PID_FILE, run_dir=store.run_dir)
        if sup_pid is not None:
            alive.append(_alive_entry(repo_cfg.name, state.run_id, run_dir, state.state.value, sup_pid, "supervisor"))
            continue

        if dry_run:
            escalated.append({"repo": repo_cfg.name, "run_id": state.run_id, "run_dir": str(run_dir), "from_state": state.state.value, "code": "WORKER_DEAD", "dry_run": True})
            continue

        reason = f"Watchdog detected dead worker in state {state.state.value} (no active worker.lock or live supervisor); see {store.logs_dir / 'worker.log'}"
        try:
            esc_state = escalate_dead_worker(
                store, code="WORKER_DEAD", reason=reason, config_path=config_path,
                runner_factory=runner_factory, require_pid_for_design_frozen=True,
            )
        except (StoreCorruptionError, RunnerError, OSError) as exc:
            errors.append({"repo": repo_cfg.name, "run_id": state.run_id, "run_dir": str(run_dir), "error": str(exc)})
            continue

        if esc_state is not None:
            escalated.append({"repo": repo_cfg.name, "run_id": esc_state.run_id, "run_dir": str(run_dir), "from_state": state.state.value, "state": esc_state.state.value, "code": "WORKER_DEAD", "dry_run": False})
            continue

        now_locked, now_pid = store.probe_lock()
        if now_locked:
            alive.append(_alive_entry(repo_cfg.name, state.run_id, run_dir, state.state.value, now_pid, "lock"))
        else:
            with contextlib.suppress(StoreCorruptionError, OSError):
                reloaded = store.load_state()
                if _is_eligible_for_escalation(store, reloaded, require_pid_for_design_frozen=True):
                    alive.append(_alive_entry(repo_cfg.name, reloaded.run_id, run_dir, reloaded.state.value, None, "lock"))
    return scanned


def run_watchdog(
    *,
    repo: str | None = None,
    config_path: Path | None = None,
    dry_run: bool = False,
    runner_factory: Callable[[RepoConfig], AgentRunner] | None = None,
    example_config_path: Path | None = None,
) -> dict[str, Any]:
    """Scan one or all managed repos and escalate dead runs deterministically."""
    alive: list[dict[str, Any]] = []
    escalated: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    scanned = 0

    target_specs = [repo] if repo is not None else list_registered_repo_names(
        user_config_path=config_path, example_config_path=example_config_path
    )
    targets = {}
    for spec in target_specs:
        try:
            repo_cfg = load_repo_config(spec, user_config_path=config_path, example_config_path=example_config_path)
        except ConfigError as exc:
            errors.append({"repo": spec, "error": str(exc)})
            continue
        targets.setdefault(Path(repo_cfg.root).resolve(), repo_cfg)
    if repo is None:
        try:
            # Pin discovery to the recorded root. Escalation loads notification settings separately.
            for root, name in queue_roots(queue_entries(config_path)).items():
                targets.setdefault(root, RepoConfig(name, str(root)))
        except FileNotFoundError:
            pass  # No user configuration, only example repos.
        except Exception as exc:
            errors.append({"repo": "queue", "error": str(exc)})
    for repo_cfg in targets.values():
        scanned += _scan_repo_runs(
            repo_cfg, config_path=config_path, dry_run=dry_run, runner_factory=runner_factory,
            alive=alive, escalated=escalated, errors=errors,
        )

    return {"ok": True, "dry_run": dry_run, "scanned": scanned, "alive": alive, "escalated": escalated, "errors": errors}
