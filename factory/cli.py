"""L4 CLI entrypoint, detached background worker launcher, and `doctor` diagnostics."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

from factory import cmd_runner, git_ops, machine, models, repo_registry
from factory.cli_stubs import StubRunner, StubSCM
from factory.engine import FactoryEngine
from factory.runner import AgentRunner, RunnerError, create_runner
from factory.scm import SCMAdapter, SCMError, create_scm_adapter
from factory.states import PAUSED_STATES, TERMINAL_STATES, InvalidTransitionError, State
from factory.store import RunLockError, RunStore, StoreCorruptionError, ensure_factory_excluded

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_DEFAULT_SYNC_SKILLS_SCRIPT = "~/code/home_repo/scripts/sync-repo-skills.sh"
_DETACH_BOOT = (
    "import os,subprocess,sys;"
    "lp,cmd=sys.argv[1],sys.argv[2:];"
    "f=open(lp,'a',encoding='utf-8');"
    "p=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=f,stderr=subprocess.STDOUT,"
    "start_new_session=True,close_fds=True);"
    "f.close();sys.stdout.write(str(p.pid));sys.stdout.flush();os._exit(0)"
)


class _CliError(RuntimeError):
    def __init__(self, code: str, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code, self.message, self.exit_code = code, message, exit_code


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _CliError("INVALID_ARGUMENTS", message, exit_code=2)


def _emit_json(payload: dict[str, Any]) -> None:
    pretty = json.dumps(payload, ensure_ascii=False, indent=2)
    sys.stdout.write((pretty if len(pretty.splitlines()) <= 25 else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) + "\n")
    sys.stdout.flush()

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_config_path(raw: str | None) -> Path | None:
    if raw is None:
        return None
    path = Path(raw).expanduser().resolve()
    if not path.is_file():
        raise _CliError("CONFIG_NOT_FOUND", f"Config file not found: {path}")
    return path

def _is_stub_mode() -> bool:
    return os.environ.get("FACTORY_TEST_STUB_MODE", "").strip().lower() in {"1", "true", "yes"}

def _resolve_sync_skills_script() -> Path | None:
    if _is_stub_mode():
        return None
    cand = Path(os.environ.get("FACTORY_SYNC_SKILLS_SCRIPT") or _DEFAULT_SYNC_SKILLS_SCRIPT).expanduser().resolve()
    return cand if cand.is_file() else None

def _build_runtime_adapters(repo_cfg: models.RepoConfig) -> tuple[AgentRunner, SCMAdapter]:
    if _is_stub_mode():
        repo_cfg.desktop_notify = False
        return StubRunner(), StubSCM()
    return create_runner(repo_cfg.runner.type), create_scm_adapter("github")

def _load_run_repo_config(intake: models.IntakeSpec, config_path: Path | None) -> models.RepoConfig:
    try:
        cfg = repo_registry.load_repo_config(intake.target_repo.root or intake.target_repo.name, user_config_path=config_path)
    except repo_registry.ConfigError:
        cfg = repo_registry.load_repo_config(intake.target_repo.name, user_config_path=config_path)
    if intake.target_repo.base_branch:
        cfg.base_branch = intake.target_repo.base_branch
    return cfg

def _copy_if_distinct(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() != dst.resolve():
        shutil.copy2(src, dst)

def _ensure_excluded_or_error(path: Path) -> None:
    try:
        ensure_factory_excluded(path)
    except RuntimeError as exc:
        raise _CliError("NOT_A_GIT_REPO", str(exc)) from exc


def _spawn_detached_worker(run_dir: Path, config_path: Path | None) -> tuple[int, Path]:
    store = RunStore(run_dir)
    store.ensure_layout()
    log_path = store.logs_dir / "worker.log"
    worker_cmd = [sys.executable, "-m", "factory.cli", "run", "--run", str(store.run_dir)]
    if config_path is not None:
        worker_cmd.extend(["--config", str(config_path)])
    boot = subprocess.run([sys.executable, "-c", _DETACH_BOOT, str(log_path), *worker_cmd], capture_output=True, text=True, check=False, timeout=15)
    pid_str = boot.stdout.strip()
    if boot.returncode != 0 or not pid_str.isdigit():
        raise _CliError("DETACH_FAILED", f"Failed to spawn detached worker: {(boot.stderr or boot.stdout).strip() or boot.returncode}")
    pid = int(pid_str)
    (store.run_dir / "worker.pid").write_text(f"{pid}\n", encoding="utf-8")
    return pid, log_path


def _parse_other_pid(raw: str) -> int | None:
    txt = raw.strip().removeprefix("pid=").strip()
    return int(txt) if txt.isdigit() and int(txt) > 0 and int(txt) != os.getpid() else None


def _probe_lock(lock_path: Path) -> tuple[bool, int | None]:
    if not lock_path.is_file():
        return False, None
    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                return False, None
            return True, _parse_other_pid(lock_path.read_text(encoding="utf-8", errors="replace"))
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False, None
    finally:
        os.close(fd)


def _is_factory_cli_process(pid: int) -> bool:
    cmdline = Path(f"/proc/{pid}/cmdline")
    with contextlib.suppress(OSError):
        return cmdline.is_file() and "factory.cli" in cmdline.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
    return False


def _terminate_worker_if_alive(store: RunStore, timeout_sec: float = 2.0) -> int | None:
    locked, pid = _probe_lock(store.lock_path)
    if not locked or pid is None:
        pid_file = store.run_dir / "worker.pid"
        cand = _parse_other_pid(pid_file.read_text(encoding="utf-8", errors="replace")) if pid_file.is_file() else None
        pid = cand if (cand is not None and _is_factory_cli_process(cand)) else None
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
        time.sleep(0.05)
    return pid


def _resolve_design_source(args: argparse.Namespace, raw_design: dict[str, Any]) -> Path | None:
    if args.design_file:
        src = Path(args.design_file).expanduser().resolve()
        if not src.is_file():
            raise _CliError("DESIGN_FILE_NOT_FOUND", f"Design file not found: {src}")
        return src
    spec_path = raw_design.get("spec_path")
    if isinstance(spec_path, str) and spec_path.strip():
        cand = Path(spec_path).expanduser()
        if not cand.is_absolute() and getattr(args, "intake", None):
            cand = (Path(args.intake).expanduser().resolve().parent / cand).resolve()
        if cand.is_file():
            return cand
    return None


def _validate_run_id(raw_run_id: Any, title: str, runs_root: Path) -> tuple[str, Path]:
    if raw_run_id is not None:
        if not isinstance(raw_run_id, str) or not raw_run_id.strip():
            raise _CliError("INVALID_RUN_ID", "Intake run_id must be a non-empty string")
        run_id = raw_run_id.strip()
    else:
        slug = _SLUG_RE.sub("-", title.strip().lower()).strip("-")[:24] or "run"
        run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{slug}-{secrets.token_hex(2)}"
    if "/" in run_id or "\\" in run_id or ".." in run_id or "\x00" in run_id or run_id in {".", ".."}:
        raise _CliError("INVALID_RUN_ID", f"Invalid run_id (path traversal forbidden): {run_id!r}")
    root_resolved = runs_root.resolve()
    run_dir = (root_resolved / run_id).resolve()
    if run_dir.parent != root_resolved:
        raise _CliError("INVALID_RUN_ID", f"run_id escapes runs directory: {run_id!r}")
    return run_id, run_dir


def _validate_raw_intake(raw: dict[str, Any]) -> None:
    if "schema_version" in raw and raw["schema_version"] is not None:
        sv = raw["schema_version"]
        if isinstance(sv, bool) or not isinstance(sv, int) or sv != 1:
            raise _CliError("INVALID_INTAKE", f"Unsupported IntakeSpec schema_version: {sv!r}")
    for key in ("target_repo", "design", "source", "overrides"):
        if key in raw and raw[key] is not None and not isinstance(raw[key], dict):
            raise _CliError("INVALID_INTAKE", f"Intake field '{key}' must be a JSON object")
    for key in ("summary", "risk_tier", "created_at"):
        if key in raw and raw[key] is not None and not isinstance(raw[key], str):
            raise _CliError("INVALID_INTAKE", f"Intake field '{key}' must be a string")
    if "ui_touched" in raw and raw["ui_touched"] is not None and not isinstance(raw["ui_touched"], bool):
        raise _CliError("INVALID_INTAKE", "Intake field 'ui_touched' must be a boolean")
    raw_design = raw.get("design")
    if isinstance(raw_design, dict) and "frozen" in raw_design and raw_design["frozen"] is not None and not isinstance(raw_design["frozen"], bool):
        raise _CliError("INVALID_INTAKE", "Intake field 'design.frozen' must be a boolean")
    if "acceptance_criteria" in raw and raw["acceptance_criteria"] is not None:
        ac = raw["acceptance_criteria"]
        if not isinstance(ac, list) or not all(isinstance(x, str) for x in ac):
            raise _CliError("INVALID_INTAKE", "Intake field 'acceptance_criteria' must be a list of strings")


def _cmd_init(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, raw = _resolve_config_path(args.config), {}
    if args.intake:
        intake_file = Path(args.intake).expanduser().resolve()
        if not intake_file.is_file():
            raise _CliError("INTAKE_NOT_FOUND", f"Intake JSON file not found: {intake_file}")
        raw = RunStore.read_json_strict(intake_file)
        _validate_raw_intake(raw)
    raw_target = raw.get("target_repo") if isinstance(raw.get("target_repo"), dict) else {}
    repo_arg = args.repo or raw_target.get("root") or raw_target.get("name")
    if not isinstance(repo_arg, str) or not repo_arg.strip():
        raise _CliError("MISSING_REPO", "Specify --repo or provide target_repo in --intake")
    repo_cfg = repo_registry.load_repo_config(repo_arg, user_config_path=cfg_path)
    repo_root = Path(repo_cfg.root).resolve()
    base_branch, repo_name = str(raw_target.get("base_branch") or repo_cfg.base_branch), str(raw_target.get("name") or repo_cfg.name)
    title = args.title if args.title is not None else raw.get("title")
    if not isinstance(title, str) or not title.strip():
        raise _CliError("MISSING_TITLE", "Specify --title or provide title in --intake")
    now = _utc_now_iso()
    run_id, run_dir = _validate_run_id(raw.get("run_id"), title, repo_root / ".factory" / "runs")
    created_at, store = str(raw.get("created_at") or now), RunStore(run_dir)
    if store.intake_path.exists() or store.state_path.exists():
        raise _CliError("RUN_ALREADY_EXISTS", f"Run directory already initialized: {run_dir}")
    design_dest, raw_design = run_dir / "design.md", (raw.get("design") if isinstance(raw.get("design"), dict) else {})
    src_design, pre_frozen = _resolve_design_source(args, raw_design), bool(raw_design.get("frozen", False))
    design_text = src_design.read_text(encoding="utf-8") if (pre_frozen and src_design is not None) else ""
    if pre_frozen and not design_text.strip():
        raise _CliError("DESIGN_EMPTY_OR_MISSING", "Pre-frozen intake requires an existing non-empty design file")
    design_ref = models.DesignRef(str(design_dest), pre_frozen, str(raw_design.get("frozen_by") or "policy") if pre_frozen else None, str(raw_design.get("frozen_at") or now) if pre_frozen else None)
    intake = models.IntakeSpec(
        run_id=run_id, created_at=created_at, design=design_ref, title=title.strip(),
        source=models.IntakeSource.from_dict(raw["source"]) if isinstance(raw.get("source"), dict) else models.IntakeSource(),
        target_repo=models.TargetRepoRef(name=repo_name, root=str(repo_root), base_branch=base_branch),
        summary=args.summary if args.summary is not None else str(raw.get("summary") or ""),
        risk_tier=args.risk_tier if args.risk_tier is not None else str(raw.get("risk_tier") or "tier_a"),
        ui_touched=True if args.ui_touched else bool(raw.get("ui_touched", False)),
        acceptance_criteria=list(args.acceptance) if args.acceptance else list(raw.get("acceptance_criteria") or []),
        overrides=models.IntakeOverrides.from_dict(raw["overrides"]) if isinstance(raw.get("overrides"), dict) else models.IntakeOverrides(),
    )
    intake.validate()
    state = machine.begin_design(models.RunState(run_id, repo_name, State.INTAKE, created_at=created_at, updated_at=now, base_branch=base_branch))
    if pre_frozen:
        state = machine.freeze_design(state, intake, frozen_at=design_ref.frozen_at or now, frozen_by=design_ref.frozen_by or "policy", design_text=design_text)
    wt_to_exclude: Path | None = None
    if args.use_existing_worktree:
        wt = Path(args.use_existing_worktree).expanduser().resolve()
        if not wt.is_dir():
            raise _CliError("WORKTREE_NOT_FOUND", f"Existing worktree directory not found: {wt}")
        wt_to_exclude, state.worktree_path, state.created_worktree_by_factory = wt, str(wt), False
    if wt_to_exclude is not None:
        _ensure_excluded_or_error(wt_to_exclude)
    _ensure_excluded_or_error(repo_root)
    store.ensure_layout()
    if src_design is not None:
        _copy_if_distinct(src_design, design_dest)
    store.save_intake(intake)
    store.save_state(state)
    return {"ok": True, "run_id": run_id, "run_dir": str(run_dir), "repo": repo_name, "state": state.state.value, "design_path": str(design_dest), "source_type": intake.source.type}


def _cmd_freeze(args: argparse.Namespace) -> dict[str, Any]:
    store = RunStore(Path(args.run).expanduser().resolve())
    with store.acquire_lock():
        intake, state = store.load_intake(), store.load_state()
        if state.state != State.DESIGNING:
            raise InvalidTransitionError(state.state, State.DESIGN_FROZEN, "freeze requires DESIGNING")
        design_dest = store.run_dir / "design.md"
        src = _resolve_design_source(args, {"spec_path": "" if design_dest.is_file() else intake.design.spec_path})
        read_path = src if src is not None else design_dest
        if not read_path.is_file() or not (design_text := read_path.read_text(encoding="utf-8")).strip():
            raise _CliError("DESIGN_EMPTY_OR_MISSING", f"Design file missing or empty: {read_path}")
        now = _utc_now_iso()
        next_state = machine.freeze_design(state, intake, frozen_at=now, frozen_by=args.frozen_by, design_text=design_text)
        if src is not None:
            _copy_if_distinct(src, design_dest)
        intake.design = models.DesignRef(str(design_dest), True, args.frozen_by, now)
        store.save_intake(intake)
        store.save_state(next_state)
    return {"ok": True, "run_id": next_state.run_id, "run_dir": str(store.run_dir), "state": next_state.state.value, "design_path": str(design_dest), "frozen_by": args.frozen_by, "frozen_at": now}


def _cmd_run(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, store = _resolve_config_path(args.config), RunStore(Path(args.run).expanduser().resolve())
    intake, state = store.load_intake(), store.load_state()
    if args.detach:
        if state.state in {State.INTAKE, State.DESIGNING}:
            raise _CliError("DESIGN_NOT_FROZEN", f"Cannot detach in state {state.state.value}; run freeze first")
        if state.state in PAUSED_STATES:
            raise _CliError("RUN_PAUSED", f"Run is paused in {state.state.value}; use resume instead")
        if state.state in TERMINAL_STATES:
            raise _CliError("RUN_ALREADY_TERMINAL", f"Run already finished in {state.state.value}")
        if _probe_lock(store.lock_path)[0]:
            raise _CliError("RUN_ALREADY_LOCKED", f"Run lock already held: {store.lock_path}")
        pid, log_path = _spawn_detached_worker(store.run_dir, cfg_path)
        return {"ok": True, "run_id": state.run_id, "pid": pid, "log_path": str(log_path), "state": state.state.value}
    repo_cfg = _load_run_repo_config(intake, cfg_path)
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        final_state = FactoryEngine(store, repo_cfg, *_build_runtime_adapters(repo_cfg), sync_skills_script=_resolve_sync_skills_script()).run_until_pause()
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        cmd_runner.terminate_active_command_groups()
        pid_file = store.run_dir / "worker.pid"
        if pid_file.is_file() and pid_file.read_text(encoding="utf-8", errors="replace").strip() == str(os.getpid()):
            with contextlib.suppress(OSError):
                pid_file.unlink()
    return {"ok": True, "run_id": final_state.run_id, "state": final_state.state.value, "pr_url": final_state.pr_url, "head_sha": final_state.head_sha, "escalation_code": final_state.escalation.code if final_state.escalation else None, "updated_at": final_state.updated_at}


def _cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    if args.run:
        st = RunStore(Path(args.run).expanduser().resolve()).load_state()
        esc = {"code": st.escalation.code, "reason": st.escalation.reason, "paused_from_state": st.escalation.paused_from_state.value, "evidence_paths": st.escalation.evidence_paths, "suggested_actions": st.escalation.suggested_actions} if st.escalation else None
        act = {"agent_id": st.active_agent.agent_id, "state": st.active_agent.state.value, "round_num": st.active_agent.round_num} if st.active_agent else None
        return {"ok": True, "run_id": st.run_id, "repo": st.repo_name, "state": st.state.value, "pr_url": st.pr_url, "head_sha": st.head_sha, "budgets": st.budgets.to_dict(), "escalation": esc, "active_agent": act, "updated_at": st.updated_at}
    repo_cfg = repo_registry.load_repo_config(args.repo, user_config_path=_resolve_config_path(args.config))
    runs_root = Path(repo_cfg.root).resolve() / ".factory" / "runs"
    items: list[dict[str, Any]] = []
    if runs_root.is_dir():
        for run_dir in sorted(p for p in runs_root.iterdir() if p.is_dir() and (p / "state.json").is_file()):
            try:
                st = RunStore(run_dir).load_state()
                items.append({"run_id": st.run_id, "state": st.state.value, "pr_url": st.pr_url, "updated_at": st.updated_at, "run_dir": str(run_dir)})
            except StoreCorruptionError as exc:
                items.append({"run_id": run_dir.name, "state": "CORRUPT", "error": str(exc), "run_dir": str(run_dir)})
    items.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return {"ok": True, "repo": repo_cfg.name, "count": len(items), "runs": items}


def _cmd_resume(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, store = _resolve_config_path(args.config), RunStore(Path(args.run).expanduser().resolve())
    decision_file_str: str | None = None
    if args.decision_file:
        dec = Path(args.decision_file).expanduser().resolve()
        if not dec.is_file():
            raise _CliError("DECISION_FILE_NOT_FOUND", f"Decision file not found: {dec}")
        decision_file_str = str(dec)
    with store.acquire_lock():
        intake, state = store.load_intake(), store.load_state()
        repo_cfg = _load_run_repo_config(intake, cfg_path)
        allow_ratchet_fp: str | None = None
        if args.allow_ratchet_once:
            if not state.worktree_path or not Path(state.worktree_path).is_dir():
                raise _CliError("WORKTREE_NOT_FOUND", "Cannot compute ratchet fingerprint without an active worktree")
            hits = git_ops.scan_redlines(Path(state.worktree_path), state.base_branch or repo_cfg.base_branch, ratchet_paths=repo_cfg.ratchet_paths, forbidden_globs=repo_cfg.forbidden_path_globs)
            hit = next((v for v in hits if v.kind == "ratchet_modified"), None)
            if hit is None:
                raise _CliError("NO_RATCHET_VIOLATION", "No ratchet modification detected in worktree")
            allow_ratchet_fp = hit.fingerprint
        resumed = machine.apply_resume(state, repo_cfg, decision_note=args.note, decision_file=decision_file_str, extra_rounds=args.extra_rounds, allow_ratchet_fp=allow_ratchet_fp, reverify=args.reverify)
        resumed.updated_at = _utc_now_iso()
        store.save_state(resumed)
    result: dict[str, Any] = {"ok": True, "run_id": resumed.run_id, "state": resumed.state.value, "extra_budgets": resumed.extra_budgets.to_dict(), "allowed_ratchet_fingerprint": resumed.allowed_ratchet_fingerprint, "pending_human_decision": resumed.pending_human_decision}
    if args.detach:
        pid, log_path = _spawn_detached_worker(store.run_dir, cfg_path)
        result.update({"pid": pid, "log_path": str(log_path)})
    return result


def _cmd_abort(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, store = _resolve_config_path(args.config), RunStore(Path(args.run).expanduser().resolve())
    terminated_pid = _terminate_worker_if_alive(store)
    repo_cfg = _load_run_repo_config(store.load_intake(), cfg_path)
    aborted = FactoryEngine(store, repo_cfg, *_build_runtime_adapters(repo_cfg)).abort(reason=args.reason)
    with contextlib.suppress(OSError):
        (store.run_dir / "worker.pid").unlink()
    return {"ok": True, "run_id": aborted.run_id, "state": aborted.state.value, "reason": args.reason, "terminated_pid": terminated_pid}


def _cmd_doctor(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    vi = sys.version_info
    checks: list[dict[str, Any]] = [{"name": "python", "ok": vi >= (3, 10), "detail": f"Python {vi.major}.{vi.minor}.{vi.micro}"}]
    try:
        gp = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False, timeout=10)
        checks.append({"name": "git", "ok": gp.returncode == 0, "detail": (gp.stdout or gp.stderr).strip() or f"rc={gp.returncode}"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        checks.append({"name": "git", "ok": False, "detail": str(exc)})
    any_ui_evidence, csr_homes, runner_type, repo_configs = False, [], "paseo", []
    try:
        user_cfg = _resolve_config_path(args.config) if args.config else repo_registry.DEFAULT_USER_CONFIG_PATH
        ex_raw = json.loads(repo_registry.DEFAULT_EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
        user_raw = json.loads(user_cfg.read_text(encoding="utf-8")) if user_cfg.is_file() else {}
        if not isinstance(ex_raw, dict) or not isinstance(user_raw, dict) or not isinstance(ex_raw.get("repos") or {}, dict) or not isinstance(user_raw.get("repos") or {}, dict):
            raise repo_registry.ConfigError("Config files and 'repos' sections must be JSON objects")
        repo_names = sorted(set(ex_raw.get("repos") or {}) | set(user_raw.get("repos") or {}))
        if not repo_names:
            raise repo_registry.ConfigError("No repositories configured in config")
        for name in repo_names:
            rcfg = repo_registry.load_repo_config(name, user_config_path=user_cfg)
            repo_configs.append(rcfg)
            any_ui_evidence = any_ui_evidence or bool(rcfg.ui_evidence is not None and rcfg.commands.get("ui_evidence"))
            runner_type = rcfg.runner.type or runner_type
            ch = Path(rcfg.csr_home).expanduser().resolve()
            if ch not in csr_homes:
                csr_homes.append(ch)
        checks.append({"name": "config", "ok": True, "detail": f"Validated {len(repo_names)} repo configs"})
    except (_CliError, repo_registry.ConfigError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        checks.append({"name": "config", "ok": False, "detail": str(exc)})
    config_ok, runner = bool(checks[-1]["ok"]), None
    for name, attr, pargs, kw in (("gh_auth", "check_auth_health", (), {"require_gist_push": any_ui_evidence}), ("paseo_daemon", "check_daemon_health", (), {}), ("paseo_config", "check_runner_configs", (repo_configs,), {})):
        if name == "paseo_config" and not (config_ok and checks[-1]["ok"]):
            checks.append({"name": name, "ok": False, "detail": "Skipped: config or paseo_daemon unhealthy"})
            continue
        try:
            target = create_scm_adapter("github") if name == "gh_auth" else (runner := create_runner(runner_type)) if name == "paseo_daemon" else runner
            probe = getattr(target, attr, None)
            ok, detail = probe(*pargs, **kw) if callable(probe) else (False, f"Adapter lacks health check for {name}")
        except (SCMError, RunnerError) as exc:
            ok, detail = False, str(exc)
        checks.append({"name": name, "ok": ok, "detail": detail})
    missing = [str(p) for p in csr_homes if not p.is_dir()]
    csr_ok = bool(csr_homes) and not missing
    checks.append({"name": "csr_home", "ok": csr_ok, "detail": "No CSR home configured (config invalid)" if not csr_homes else (f"CSR home ready: {', '.join(str(p) for p in csr_homes)}" if csr_ok else f"Missing CSR home: {', '.join(missing)}")})
    all_ok = all(bool(c["ok"]) for c in checks)
    return (0 if all_ok else 1), {"ok": all_ok, "checks": checks}


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for all software-factory subcommands."""
    parser = _JsonArgumentParser(prog="factory", description="Software Factory deterministic CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    specs: dict[str, tuple[str, tuple[tuple[str, dict[str, Any]], ...]]] = {
        "init": ("Initialize a new factory run", (*[(f, {"default": None}) for f in ("--repo", "--title", "--summary", "--design-file", "--intake", "--use-existing-worktree", "--config")], ("--risk-tier", {"choices": ("tier_a", "tier_b"), "default": None}), ("--ui-touched", {"action": "store_true"}), ("--acceptance", {"action": "append", "default": None}))),
        "freeze": ("Freeze design document before background execution", (("--run", {"required": True}), ("--design-file", {"default": None}), ("--frozen-by", {"choices": ("human", "policy"), "default": "human"}))),
        "run": ("Run orchestration loop (foreground or --detach)", (("--run", {"required": True}), ("--detach", {"action": "store_true"}), ("--config", {"default": None}))),
        "resume": ("Resume a WAITING_HUMAN or ESCALATED run", (("--run", {"required": True}), *[(f, {"default": None}) for f in ("--decision-file", "--note", "--config")], ("--extra-rounds", {"type": int, "default": 0}), *[(f, {"action": "store_true"}) for f in ("--allow-ratchet-once", "--reverify", "--detach")])),
        "abort": ("Stop active worker/agent and abort a run", (("--run", {"required": True}), ("--reason", {"default": "aborted by user"}), ("--config", {"default": None}))),
        "doctor": ("Check runtime environment, auth, daemon, and config", (("--config", {"default": None}),)),
    }
    for cmd_name, (help_txt, arg_specs) in specs.items():
        p = sub.add_parser(cmd_name, help=help_txt)
        for flag, kw in arg_specs:
            p.add_argument(flag, **kw)
    p_status = sub.add_parser("status", help="Inspect a single run or list runs in a repo")
    st_grp = p_status.add_mutually_exclusive_group(required=True)
    st_grp.add_argument("--run", default=None)
    st_grp.add_argument("--repo", default=None)
    p_status.add_argument("--config", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit code and emitting compact JSON stdout."""
    try:
        args = build_parser().parse_args(argv)
        if args.command == "doctor":
            rc, payload = _cmd_doctor(args)
            _emit_json(payload)
            return rc
        handlers = {"init": _cmd_init, "freeze": _cmd_freeze, "run": _cmd_run, "status": _cmd_status, "resume": _cmd_resume, "abort": _cmd_abort}
        _emit_json(handlers[args.command](args))
        return 0
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    except _CliError as exc:
        _emit_json({"ok": False, "error_code": exc.code, "message": exc.message})
        return exc.exit_code
    except (repo_registry.ConfigError, StoreCorruptionError, RunLockError, InvalidTransitionError, RunnerError, SCMError, git_ops.GitError, ValueError, OSError, UnicodeDecodeError) as exc:
        _emit_json({"ok": False, "error_code": str(getattr(exc, "code", None) or type(exc).__name__.upper()), "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
