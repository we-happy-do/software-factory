"""L4 CLI entrypoint, detached background worker launcher, queue commands, and `doctor`."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

from factory import (
    cmd_runner,
    context_pack,
    doctor,
    git_ops,
    machine,
    models,
    queue_relay,
    repo_registry,
    watchdog,
)
from factory.cli_stubs import StubRunner, StubSCM
from factory.engine import FactoryEngine
from factory.queue_models import QueueValidationError
from factory.runner import AgentRunner, RunnerError, create_runner
from factory.scm import SCMAdapter, SCMError, create_scm_adapter
from factory.states import ACTIVE_STATES, InvalidTransitionError, State
from factory.store import RunLockError, RunStore, StoreCorruptionError, ensure_factory_excluded

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_DEFAULT_SYNC_SKILLS_SCRIPT = "~/code/home_repo/scripts/sync-repo-skills.sh"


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


def _resolve_sync_skills_script() -> Path | None:
    if watchdog.is_stub_mode():
        return None
    cand = Path(os.environ.get("FACTORY_SYNC_SKILLS_SCRIPT") or _DEFAULT_SYNC_SKILLS_SCRIPT).expanduser().resolve()
    return cand if cand.is_file() else None


def _build_runtime_adapters(repo_cfg: models.RepoConfig) -> tuple[AgentRunner, SCMAdapter]:
    if watchdog.is_stub_mode():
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
    for list_key in ("acceptance_criteria", "depends_on"):
        if list_key in raw and raw[list_key] is not None:
            val = raw[list_key]
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise _CliError("INVALID_INTAKE", f"Intake field '{list_key}' must be a list of strings")


def _safe_on_worker_exit(store: RunStore, final_state: models.RunState, repo_cfg: models.RepoConfig, cfg_path: Path | None) -> dict[str, Any]:
    try:
        return queue_relay.on_worker_exit(store.run_dir, final_state, repo_cfg, config_path=cfg_path)
    except Exception as exc:  # best-effort post-exit relay must not mask terminal state output
        with contextlib.suppress(OSError):
            store.write_log("relay-error.log", f"on_worker_exit failed: {type(exc).__name__}: {exc}\n")
        return {"auto_pull": None, "dispatched": []}


def _resolve_caller_agent_id(args: argparse.Namespace, *, existing: str | None = None) -> str | None:
    if getattr(args, "no_notify_agent", False):
        return None
    if (raw_notify := getattr(args, "notify_agent", None)) is not None:
        if not (cleaned := raw_notify.strip()):
            raise _CliError("INVALID_ARGUMENTS", "--notify-agent must be a non-empty agent ID", exit_code=2)
        return cleaned
    return os.environ.get("PASEO_AGENT_ID", "").strip() or existing


def _cmd_init(args: argparse.Namespace) -> dict[str, Any]:
    caller_agent_id = _resolve_caller_agent_id(args)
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
    raw_deps, after_refs = list(raw.get("depends_on") or []), list(args.after or [])
    merged_deps = queue_relay.register_and_validate_dependencies(run_id, repo_name, run_dir, raw_deps, after_refs, config_path=cfg_path, register_entry=False) if (raw_deps or after_refs) else []
    design_ref = models.DesignRef(str(design_dest), pre_frozen, str(raw_design.get("frozen_by") or "policy") if pre_frozen else None, str(raw_design.get("frozen_at") or now) if pre_frozen else None)
    intake = models.IntakeSpec(
        run_id=run_id, created_at=created_at, design=design_ref, title=title.strip(),
        source=models.IntakeSource.from_dict(raw["source"]) if isinstance(raw.get("source"), dict) else models.IntakeSource(),
        target_repo=models.TargetRepoRef(name=repo_name, root=str(repo_root), base_branch=base_branch),
        summary=args.summary if args.summary is not None else str(raw.get("summary") or ""),
        risk_tier=args.risk_tier if args.risk_tier is not None else str(raw.get("risk_tier") or "tier_a"),
        ui_touched=True if args.ui_touched else bool(raw.get("ui_touched", False)),
        acceptance_criteria=list(args.acceptance) if args.acceptance else list(raw.get("acceptance_criteria") or []),
        depends_on=list(merged_deps),
        overrides=models.IntakeOverrides.from_dict(raw["overrides"]) if isinstance(raw.get("overrides"), dict) else models.IntakeOverrides(),
    )
    intake.validate()
    state = machine.begin_design(models.RunState(run_id, repo_name, State.INTAKE, created_at=created_at, updated_at=now, base_branch=base_branch, caller_agent_id=caller_agent_id, depends_on=list(merged_deps)))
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
    if merged_deps:
        queue_relay.register_and_validate_dependencies(run_id, repo_name, run_dir, raw_deps, after_refs, config_path=cfg_path, register_entry=True)
    out: dict[str, Any] = {"ok": True, "run_id": run_id, "run_dir": str(run_dir), "repo": repo_name, "state": state.state.value, "design_path": str(design_dest), "source_type": intake.source.type, "caller_agent_id": state.caller_agent_id}
    if merged_deps:
        out["depends_on"] = merged_deps
    return out


def _cmd_freeze(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, store = _resolve_config_path(args.config), RunStore(Path(args.run).expanduser().resolve())
    if after_refs := list(args.after or []):
        pre_intake, design_dest = store.load_intake(), store.run_dir / "design.md"
        pre_src = _resolve_design_source(args, {"spec_path": "" if design_dest.is_file() else pre_intake.design.spec_path})
        probe_path = pre_src if pre_src is not None else design_dest
        if not probe_path.is_file() or not (probe_text := probe_path.read_text(encoding="utf-8")).strip():
            raise _CliError("DESIGN_EMPTY_OR_MISSING", f"Design file missing or empty: {probe_path}")
        context_pack.validate_design_doc(probe_text)
        queue_relay.attach_dependencies_locked(store, after_refs, config_path=cfg_path, expected_states={State.DESIGNING})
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
    out: dict[str, Any] = {"ok": True, "run_id": next_state.run_id, "run_dir": str(store.run_dir), "state": next_state.state.value, "design_path": str(design_dest), "frozen_by": args.frozen_by, "frozen_at": now}
    if next_state.depends_on:
        out["depends_on"] = list(next_state.depends_on)
    return out


def _cmd_run(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, run_dirs, after_refs = _resolve_config_path(args.config), [Path(r).expanduser().resolve() for r in args.run], list(args.after or [])
    if args.supervised:
        if len(run_dirs) > 1:
            raise _CliError("INVALID_ARGUMENTS", "--supervised accepts a single --run", exit_code=2)
        sup_res = watchdog.run_supervised_worker(run_dirs[0], config_path=cfg_path)
        if sup_res.get("escalated"):
            with contextlib.suppress(Exception):
                queue_relay.trigger_dispatch(config_path=cfg_path, clear_run_id=sup_res.get("run_id"))
        return sup_res
    if args.detach:
        return queue_relay.enqueue_and_dispatch(run_dirs, after_refs=after_refs, config_path=cfg_path, single_mode=(len(run_dirs) == 1))
    if len(run_dirs) > 1:
        raise _CliError("BATCH_REQUIRES_DETACH", "Multiple --run arguments require --detach (or use 'queue enqueue')")
    store = RunStore(run_dirs[0])
    if after_refs:
        if (pre := store.load_state()).state in {State.INTAKE, State.DESIGNING}:
            raise _CliError("DESIGN_NOT_FROZEN", f"Cannot run in state {pre.state.value}; run freeze first")
        queue_relay.attach_dependencies_locked(store, after_refs, config_path=cfg_path, expected_states=set(ACTIVE_STATES - {State.INTAKE, State.DESIGNING}), require_satisfied=True)
        intake, state = store.load_intake(), store.load_state()
    else:
        intake, state = store.load_intake(), store.load_state()
        queue_relay.assert_foreground_dependencies_satisfied(store.run_dir, state, config_path=cfg_path)
    if state.state in {State.INTAKE, State.DESIGNING}:
        raise _CliError("DESIGN_NOT_FROZEN", f"Cannot run in state {state.state.value}; run freeze first")
    repo_cfg = _load_run_repo_config(intake, cfg_path)
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, _on_sigterm)
    final_state: models.RunState | None = None
    lock_failed = False
    try:
        final_state = FactoryEngine(store, repo_cfg, *_build_runtime_adapters(repo_cfg), sync_skills_script=_resolve_sync_skills_script()).run_until_pause()
    except RunLockError:
        lock_failed = True
        raise
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        cmd_runner.terminate_active_command_groups()
        pid_file = store.run_dir / watchdog.WORKER_PID_FILE
        if pid_file.is_file() and pid_file.read_text(encoding="utf-8", errors="replace").strip() == str(os.getpid()):
            with contextlib.suppress(OSError):
                pid_file.unlink()
        if final_state is None and not lock_failed:
            try:
                queue_relay.trigger_dispatch(config_path=cfg_path, clear_run_id=state.run_id)
            except Exception as exc:
                with contextlib.suppress(OSError):
                    store.write_log("relay-error.log", f"fallback relay failed: {type(exc).__name__}: {exc}\n")
    _safe_on_worker_exit(store, final_state, repo_cfg, cfg_path)
    return {"ok": True, "run_id": final_state.run_id, "state": final_state.state.value, "pr_url": final_state.pr_url, "head_sha": final_state.head_sha, "escalation_code": final_state.escalation.code if final_state.escalation else None, "updated_at": final_state.updated_at}


def _cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    if args.run:
        st = RunStore(Path(args.run).expanduser().resolve()).load_state()
        esc = {"code": st.escalation.code, "reason": st.escalation.reason, "paused_from_state": st.escalation.paused_from_state.value, "evidence_paths": st.escalation.evidence_paths, "suggested_actions": st.escalation.suggested_actions} if st.escalation else None
        act = {"agent_id": st.active_agent.agent_id, "state": st.active_agent.state.value, "round_num": st.active_agent.round_num} if st.active_agent else None
        return {"ok": True, "run_id": st.run_id, "repo": st.repo_name, "state": st.state.value, "pr_url": st.pr_url, "head_sha": st.head_sha, "depends_on": st.depends_on, "queued_at": st.queued_at, "queue_block_reason": st.queue_block_reason, "resume_target_state": st.resume_target_state.value if st.resume_target_state else None, "budgets": st.budgets.to_dict(), "escalation": esc, "active_agent": act, "caller_agent_id": st.caller_agent_id, "updated_at": st.updated_at}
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
    _resolve_caller_agent_id(args)
    cfg_path, store = _resolve_config_path(args.config), RunStore(Path(args.run).expanduser().resolve())
    decision_file_str: str | None = None
    if args.decision_file:
        dec = Path(args.decision_file).expanduser().resolve()
        if not dec.is_file():
            raise _CliError("DECISION_FILE_NOT_FOUND", f"Decision file not found: {dec}")
        decision_file_str = str(dec)
    with store.acquire_lock():
        intake, paused_state = store.load_intake(), store.load_state()
        repo_cfg = _load_run_repo_config(intake, cfg_path)
        allow_ratchet_fp: str | None = None
        if args.allow_ratchet_once:
            if not paused_state.worktree_path or not Path(paused_state.worktree_path).is_dir():
                raise _CliError("WORKTREE_NOT_FOUND", "Cannot compute ratchet fingerprint without an active worktree")
            hits = git_ops.scan_redlines(Path(paused_state.worktree_path), paused_state.base_branch or repo_cfg.base_branch, ratchet_paths=repo_cfg.ratchet_paths, forbidden_globs=repo_cfg.forbidden_path_globs)
            hit = next((v for v in hits if v.kind == "ratchet_modified"), None)
            if hit is None:
                raise _CliError("NO_RATCHET_VIOLATION", "No ratchet modification detected in worktree")
            allow_ratchet_fp = hit.fingerprint
        resumed = machine.apply_resume(paused_state, repo_cfg, decision_note=args.note, decision_file=decision_file_str, extra_rounds=args.extra_rounds, allow_ratchet_fp=allow_ratchet_fp, reverify=args.reverify)
        resumed.caller_agent_id = _resolve_caller_agent_id(args, existing=resumed.caller_agent_id)
        resumed.updated_at = _utc_now_iso()
        if not args.detach:
            store.save_state(resumed)
    result: dict[str, Any] = {"ok": True, "run_id": resumed.run_id, "state": resumed.state.value, "extra_budgets": resumed.extra_budgets.to_dict(), "allowed_ratchet_fingerprint": resumed.allowed_ratchet_fingerprint, "pending_human_decision": resumed.pending_human_decision, "caller_agent_id": resumed.caller_agent_id}
    if args.detach:
        result.update(queue_relay.handle_resume_dispatch(paused_state, resumed, store.run_dir, config_path=cfg_path))
    return result


def _cmd_abort(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, store = _resolve_config_path(args.config), RunStore(Path(args.run).expanduser().resolve())
    terminated_pid = watchdog.terminate_run_processes(store)
    repo_cfg = _load_run_repo_config(store.load_intake(), cfg_path)
    aborted = FactoryEngine(store, repo_cfg, *_build_runtime_adapters(repo_cfg)).abort(reason=args.reason)
    for pid_name in (watchdog.WORKER_PID_FILE, watchdog.SUPERVISOR_PID_FILE):
        with contextlib.suppress(OSError):
            (store.run_dir / pid_name).unlink()
    relay = _safe_on_worker_exit(store, aborted, repo_cfg, cfg_path)
    return {"ok": True, "run_id": aborted.run_id, "state": aborted.state.value, "reason": args.reason, "terminated_pid": terminated_pid, "dispatched": relay.get("dispatched", [])}


def _cmd_queue(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = _resolve_config_path(args.config)
    if args.queue_command == "status":
        return queue_relay.get_queue_status(repo_filter=args.repo, config_path=cfg_path)
    if args.queue_command == "enqueue":
        return queue_relay.enqueue_and_dispatch([Path(r).expanduser().resolve() for r in args.run], after_refs=list(args.after or []), config_path=cfg_path, single_mode=False)
    if args.queue_command == "dispatch":
        return queue_relay.trigger_dispatch(config_path=cfg_path)
    raise _CliError("INVALID_ARGUMENTS", f"Unknown queue subcommand: {args.queue_command!r}", exit_code=2)


def _cmd_watchdog(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = _resolve_config_path(args.config)
    res = watchdog.run_watchdog(repo=args.repo, config_path=cfg_path, dry_run=args.dry_run)
    if not args.dry_run and res.get("escalated"):
        with contextlib.suppress(Exception):
            queue_relay.trigger_dispatch(config_path=cfg_path, clear_run_ids=[e["run_id"] for e in res["escalated"] if e.get("run_id")])
    return res


def _cmd_doctor(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    return doctor.run_doctor(args.config, run_subprocess=subprocess.run, scm_factory=create_scm_adapter, runner_factory=create_runner)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for all software-factory subcommands."""
    parser = _JsonArgumentParser(prog="factory", description="Software Factory deterministic CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    specs: dict[str, tuple[str, tuple[tuple[str, dict[str, Any]], ...]]] = {
        "init": ("Initialize a new factory run", (*[(f, {"default": None}) for f in ("--repo", "--title", "--summary", "--design-file", "--intake", "--use-existing-worktree", "--config")], ("--risk-tier", {"choices": ("tier_a", "tier_b"), "default": None}), ("--ui-touched", {"action": "store_true"}), ("--acceptance", {"action": "append", "default": None}), ("--after", {"action": "append", "default": None}))),
        "freeze": ("Freeze design document before background execution", (("--run", {"required": True}), ("--design-file", {"default": None}), ("--frozen-by", {"choices": ("human", "policy"), "default": "human"}), ("--after", {"action": "append", "default": None}), ("--config", {"default": None}))),
        "run": ("Run orchestration loop (foreground or --detach)", (("--run", {"action": "append", "required": True}), ("--after", {"action": "append", "default": None}), ("--config", {"default": None}))),
        "resume": ("Resume a WAITING_HUMAN or ESCALATED run", (("--run", {"required": True}), *[(f, {"default": None}) for f in ("--decision-file", "--note", "--config")], ("--extra-rounds", {"type": int, "default": 0}), *[(f, {"action": "store_true"}) for f in ("--allow-ratchet-once", "--reverify", "--detach")])),
        "abort": ("Stop active worker/agent and abort a run", (("--run", {"required": True}), ("--reason", {"default": "aborted by user"}), ("--config", {"default": None}))),
        "doctor": ("Check runtime environment, auth, daemon, and config", (("--config", {"default": None}),)),
    }
    for cmd_name, (help_txt, arg_specs) in specs.items():
        p = sub.add_parser(cmd_name, help=help_txt)
        for flag, kw in arg_specs:
            p.add_argument(flag, **kw)
        if cmd_name == "run":
            run_grp = p.add_mutually_exclusive_group(required=False)
            run_grp.add_argument("--detach", action="store_true")
            run_grp.add_argument("--supervised", action="store_true", help=argparse.SUPPRESS)
        if cmd_name in {"init", "resume"}:
            notify_grp = p.add_mutually_exclusive_group(required=False)
            notify_grp.add_argument("--notify-agent", default=None)
            notify_grp.add_argument("--no-notify-agent", action="store_true")
    p_status = sub.add_parser("status", help="Inspect a single run or list runs in a repo")
    st_grp = p_status.add_mutually_exclusive_group(required=True)
    for flag in ("--run", "--repo"):
        st_grp.add_argument(flag, default=None)
    p_status.add_argument("--config", default=None)
    p_wd = sub.add_parser("watchdog", help="Scan repos and escalate runs with dead workers")
    wd_grp = p_wd.add_mutually_exclusive_group(required=False)
    wd_grp.add_argument("--repo", default=None)
    wd_grp.add_argument("--all", action="store_true")
    p_wd.add_argument("--config", default=None)
    p_wd.add_argument("--dry-run", action="store_true")
    qsub = sub.add_parser("queue", help="Inspect, enqueue, or dispatch cross-repo DAG queue").add_subparsers(dest="queue_command", required=True)
    for qname, qhelp, qargs in (
        ("status", "Show global or per-repo queue status", (("--repo", {"default": None}), ("--config", {"default": None}))),
        ("enqueue", "Enqueue one or more frozen runs and dispatch eligible ones", (("--run", {"action": "append", "required": True}), ("--after", {"action": "append", "default": None}), ("--config", {"default": None}))),
        ("dispatch", "Reconcile queue and dispatch eligible runs", (("--config", {"default": None}),)),
    ):
        qp = qsub.add_parser(qname, help=qhelp)
        for flag, kw in qargs:
            qp.add_argument(flag, **kw)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit code and emitting compact JSON stdout."""
    try:
        args = build_parser().parse_args(argv)
        if args.command == "doctor":
            rc, payload = _cmd_doctor(args)
            _emit_json(payload)
            return rc
        handlers = {"init": _cmd_init, "freeze": _cmd_freeze, "run": _cmd_run, "status": _cmd_status, "resume": _cmd_resume, "abort": _cmd_abort, "watchdog": _cmd_watchdog, "queue": _cmd_queue}
        _emit_json(handlers[args.command](args))
        return 0
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    except _CliError as exc:
        _emit_json({"ok": False, "error_code": exc.code, "message": exc.message})
        return exc.exit_code
    except (QueueValidationError, repo_registry.ConfigError, StoreCorruptionError, RunLockError, InvalidTransitionError, RunnerError, SCMError, git_ops.GitError, ValueError, OSError, UnicodeDecodeError) as exc:
        _emit_json({"ok": False, "error_code": str(getattr(exc, "code", None) or type(exc).__name__.upper()), "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
