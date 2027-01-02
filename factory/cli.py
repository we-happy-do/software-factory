"""L4 CLI entrypoint, detached background worker launcher, queue commands, and `doctor`."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn

from factory import (
    caller_title,
    cli_parser,
    cmd_runner,
    doctor,
    git_ops,
    machine,
    models,
    overview,
    queue_relay,
    queue_relay_helpers,
    repo_registry,
    retro,
    watchdog,
)
from factory.cli_intake import (
    _CliError,
    _cmd_freeze,
    _cmd_init,
    _resolve_caller_agent_id,
    _resolve_config_path,
)
from factory.cli_stubs import StubRunner, StubSCM
from factory.engine import FactoryEngine
from factory.engine_cleanup import abort_run, retry_cleanup
from factory.engine_cleanup import load_run_repo_config as _load_run_repo_config
from factory.engine_workspace import check_resume_checkout
from factory.queue_models import QueueValidationError
from factory.runner import AgentRunner, RunnerError, create_runner
from factory.scm import SCMAdapter, SCMError, create_scm_adapter
from factory.states import ACTIVE_STATES, InvalidTransitionError, State
from factory.store import RunLockError, RunStore, StoreCorruptionError

_DEFAULT_SYNC_SKILLS_SCRIPT = "~/code/home_repo/scripts/sync-repo-skills.sh"


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _CliError("INVALID_ARGUMENTS", message, exit_code=2)


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _resolve_sync_skills_script() -> Path | None:
    if watchdog.is_stub_mode():
        return None
    cand = (
        Path(os.environ.get("FACTORY_SYNC_SKILLS_SCRIPT") or _DEFAULT_SYNC_SKILLS_SCRIPT)
        .expanduser()
        .resolve()
    )
    return cand if cand.is_file() else None


def _build_runtime_adapters(repo_cfg: models.RepoConfig) -> tuple[AgentRunner, SCMAdapter]:
    if watchdog.is_stub_mode():
        repo_cfg.desktop_notify = False
        return StubRunner(), StubSCM()
    return create_runner(repo_cfg.runner.type), create_scm_adapter("github")


def _safe_on_worker_exit(
    store: RunStore,
    final_state: models.RunState,
    repo_cfg: models.RepoConfig,
    cfg_path: Path | None,
) -> dict[str, Any]:
    try:
        return queue_relay.on_worker_exit(
            store.run_dir, final_state, repo_cfg, config_path=cfg_path
        )
    except Exception as exc:  # best-effort post-exit relay must not mask terminal state output
        with contextlib.suppress(OSError):
            store.write_log(
                "relay-error.log", f"on_worker_exit failed: {type(exc).__name__}: {exc}\n"
            )
        return {"auto_pull": None, "dispatched": []}


def _cmd_run(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, run_dirs, after_refs = (
        _resolve_config_path(args.config),
        [Path(r).expanduser().resolve() for r in args.run],
        list(args.after or []),
    )
    if args.supervised:
        if len(run_dirs) > 1:
            raise _CliError("INVALID_ARGUMENTS", "--supervised accepts a single --run", exit_code=2)
        sup_res = watchdog.run_supervised_worker(
            run_dirs[0],
            config_path=cfg_path,
            on_abort=lambda store: abort_run(
                store, cfg_path, _build_runtime_adapters, _safe_on_worker_exit
            ),
        )
        if sup_res.get("escalated"):
            with contextlib.suppress(Exception):
                queue_relay.trigger_dispatch(
                    config_path=cfg_path, clear_run_id=sup_res.get("run_id")
                )
        return sup_res
    if args.detach:
        for run_dir in run_dirs:
            target = RunStore(run_dir).load_intake().target_repo
            repo_registry.load_repo_config(
                target.root or target.name, cfg_path, require_commands=True
            )
        return queue_relay.enqueue_and_dispatch(
            run_dirs, after_refs=after_refs, config_path=cfg_path, single_mode=(len(run_dirs) == 1)
        )
    if len(run_dirs) > 1:
        raise _CliError(
            "BATCH_REQUIRES_DETACH",
            "Multiple --run arguments require --detach (or use 'queue enqueue')",
        )
    store = RunStore(run_dirs[0])
    if (pre := store.load_state()).state in {State.INTAKE, State.DESIGNING}:
        raise _CliError(
            "DESIGN_NOT_FROZEN", f"Cannot run in state {pre.state.value}; run freeze first"
        )
    if after_refs:
        queue_relay.attach_dependencies_locked(
            store,
            after_refs,
            config_path=cfg_path,
            expected_states=set(ACTIVE_STATES - {State.INTAKE, State.DESIGNING}),
            require_satisfied=True,
        )
    intake, state = store.load_intake(), store.load_state()
    repo_cfg = repo_registry.load_repo_config(
        intake.target_repo.root or intake.target_repo.name, cfg_path, require_commands=True
    )
    repo_cfg.base_branch = intake.target_repo.base_branch or repo_cfg.base_branch
    queue_dir = queue_relay_helpers.assert_foreground_admission_allowed(
        store.run_dir, state, config_path=cfg_path
    )
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    interrupted = False

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        nonlocal interrupted
        interrupted = True
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, _on_sigterm)
    final_state: models.RunState | None = None
    lock_failed = False
    try:
        final_state = FactoryEngine(
            store,
            repo_cfg,
            *_build_runtime_adapters(repo_cfg),
            sync_skills_script=_resolve_sync_skills_script(),
            queue_dir=queue_dir,
            config_path=cfg_path,
        ).run_until_pause()
    except RunLockError:
        lock_failed = True
        raise
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        cmd_runner.terminate_active_command_groups()
        pid_file = store.run_dir / watchdog.WORKER_PID_FILE
        if pid_file.is_file() and pid_file.read_text(
            encoding="utf-8", errors="replace"
        ).strip() == str(os.getpid()):
            with contextlib.suppress(OSError):
                pid_file.unlink()
        if final_state is None and not lock_failed and not interrupted:
            try:
                queue_relay.trigger_dispatch(config_path=cfg_path, clear_run_id=state.run_id)
            except Exception as exc:
                with contextlib.suppress(OSError):
                    store.write_log(
                        "relay-error.log", f"fallback relay failed: {type(exc).__name__}: {exc}\n"
                    )
    _safe_on_worker_exit(store, final_state, repo_cfg, cfg_path)
    return {
        "ok": True,
        "run_id": final_state.run_id,
        "state": final_state.state.value,
        "pr_url": final_state.pr_url,
        "head_sha": final_state.head_sha,
        "escalation_code": final_state.escalation.code if final_state.escalation else None,
        "updated_at": final_state.updated_at,
    }


def _cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    if args.run:
        return queue_relay_helpers.load_run_status(
            Path(args.run).expanduser().resolve(), config_path=_resolve_config_path(args.config)
        )
    repo_cfg = repo_registry.load_repo_config(
        args.repo, user_config_path=_resolve_config_path(args.config)
    )
    runs_root = Path(repo_cfg.root).resolve() / ".factory" / "runs"
    items: list[dict[str, Any]] = []
    if runs_root.is_dir():
        for run_dir in sorted(
            p for p in runs_root.iterdir() if p.is_dir() and (p / "state.json").is_file()
        ):
            try:
                st = RunStore(run_dir).load_state()
                items.append(
                    {
                        "run_id": st.run_id,
                        "state": st.state.value,
                        "pr_url": st.pr_url,
                        "updated_at": st.updated_at,
                        "run_dir": str(run_dir),
                    }
                )
            except StoreCorruptionError as exc:
                items.append(
                    {
                        "run_id": run_dir.name,
                        "state": "CORRUPT",
                        "error": str(exc),
                        "run_dir": str(run_dir),
                    }
                )
    items.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return {"ok": True, "repo": repo_cfg.name, "count": len(items), "runs": items}


def _cmd_resume(args: argparse.Namespace) -> dict[str, Any]:
    _resolve_caller_agent_id(args)
    cfg_path, store = (
        _resolve_config_path(args.config),
        RunStore(Path(args.run).expanduser().resolve()),
    )
    decision_file_str, decision_note = None, args.note
    if args.decision_file:
        dec = Path(args.decision_file).expanduser().resolve()
        if not dec.is_file():
            raise _CliError("DECISION_FILE_NOT_FOUND", f"Decision file not found: {dec}")
        decision_file_str = str(dec)
        if args.accept_review:
            dec_text = dec.read_text(encoding="utf-8").strip()
            if not dec_text and not (decision_note and decision_note.strip()):
                raise _CliError("EMPTY_DECISION_FILE", f"Decision file is empty: {dec}")
            if dec_text and not (decision_note and decision_note.strip()):
                decision_note = dec_text
    with store.acquire_lock():
        intake, paused_state = store.load_intake(), store.load_state()
        repo_cfg = _load_run_repo_config(intake, cfg_path)
        paseo = not watchdog.is_stub_mode() and repo_cfg.runner.type.strip().lower() == "paseo"
        check_resume_checkout(paused_state, repo_cfg, paseo=paseo)
        allow_ratchet_fp: str | None = None
        if args.allow_ratchet_once:
            if not paused_state.worktree_path or not Path(paused_state.worktree_path).is_dir():
                raise _CliError(
                    "WORKTREE_NOT_FOUND",
                    "Cannot compute ratchet fingerprint without an active worktree",
                )
            hits = git_ops.scan_redlines(
                Path(paused_state.worktree_path),
                paused_state.base_branch or repo_cfg.base_branch,
                ratchet_paths=repo_cfg.ratchet_paths,
                forbidden_globs=repo_cfg.forbidden_path_globs,
            )
            hit = next((v for v in hits if v.kind == "ratchet_modified"), None)
            if hit is None:
                raise _CliError(
                    "NO_RATCHET_VIOLATION", "No ratchet modification detected in worktree"
                )
            allow_ratchet_fp = hit.fingerprint
        resumed = machine.apply_resume(
            paused_state,
            repo_cfg,
            decision_note=decision_note,
            decision_file=decision_file_str,
            extra_rounds=args.extra_rounds,
            allow_ratchet_fp=allow_ratchet_fp,
            reverify=args.reverify,
            accept_review=args.accept_review,
        )
        resumed.caller_agent_id = _resolve_caller_agent_id(args, default=resumed.caller_agent_id)
        if resumed.caller_agent_id != paused_state.caller_agent_id:
            resumed.protected_agent_ids = sorted(
                {
                    aid
                    for aid in (
                        *resumed.protected_agent_ids,
                        resumed.origin_agent_id,
                        paused_state.caller_agent_id,
                        resumed.caller_agent_id,
                    )
                    if aid
                }
            )
        resumed.updated_at = queue_relay_helpers.utc_now_iso()
        if not args.detach:
            store.save_state(resumed)
    result: dict[str, Any] = {
        "ok": True,
        "run_id": resumed.run_id,
        "state": resumed.state.value,
        "extra_budgets": resumed.extra_budgets.to_dict(),
        "allowed_ratchet_fingerprint": resumed.allowed_ratchet_fingerprint,
        "pending_human_decision": resumed.pending_human_decision,
        "origin_agent_id": resumed.origin_agent_id,
        "caller_agent_id": resumed.caller_agent_id,
    }
    if args.detach:
        result.update(
            queue_relay.handle_resume_dispatch(
                paused_state, resumed, store.run_dir, config_path=cfg_path
            )
        )
    caller_title.sync_caller_title_transition(
        paused_state.caller_agent_id, repo_cfg=repo_cfg, store=store, config_path=cfg_path
    )
    return result


def _cmd_abort(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, store = (
        _resolve_config_path(args.config),
        RunStore(Path(args.run).expanduser().resolve()),
    )
    return abort_run(store, cfg_path, _build_runtime_adapters, _safe_on_worker_exit, args.reason)


def _cmd_retry_cleanup(args: argparse.Namespace) -> dict[str, Any]:
    return retry_cleanup(Path(args.run), _resolve_config_path(args.config), _build_runtime_adapters)


def _cmd_queue(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = _resolve_config_path(args.config)
    if args.queue_command == "status":
        return queue_relay.get_queue_status(repo_filter=args.repo, config_path=cfg_path)
    if args.queue_command == "enqueue":
        return queue_relay.enqueue_and_dispatch(
            [Path(r).expanduser().resolve() for r in args.run],
            after_refs=list(args.after or []),
            config_path=cfg_path,
            single_mode=False,
        )
    if args.queue_command == "dispatch":
        return queue_relay.trigger_dispatch(config_path=cfg_path)
    raise _CliError(
        "INVALID_ARGUMENTS", f"Unknown queue subcommand: {args.queue_command!r}", exit_code=2
    )


def _cmd_watchdog(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = _resolve_config_path(args.config)
    res = watchdog.run_watchdog(repo=args.repo, config_path=cfg_path, dry_run=args.dry_run)
    if not args.dry_run and res.get("escalated"):
        with contextlib.suppress(Exception):
            queue_relay.trigger_dispatch(
                config_path=cfg_path,
                clear_run_ids=[e["run_id"] for e in res["escalated"] if e.get("run_id")],
            )
    return res


def _cmd_doctor(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    return doctor.run_doctor(
        args.config,
        run_subprocess=subprocess.run,
        scm_factory=create_scm_adapter,
        runner_factory=create_runner,
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for all software-factory subcommands."""
    parser = _JsonArgumentParser(prog="factory", description="Software Factory deterministic CLI")
    cli_parser.register_commands(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit code and emitting compact JSON stdout."""
    try:
        args = build_parser().parse_args(argv)
        direct = {
            "overview": overview.run_overview,
            "doctor": _cmd_doctor,
            "retro": retro.run_retro,
        }
        if args.command in direct:
            rc, payload = direct[args.command](args)
            _emit_json(payload)
            return rc
        handlers = {
            "init": _cmd_init,
            "freeze": _cmd_freeze,
            "run": _cmd_run,
            "status": _cmd_status,
            "resume": _cmd_resume,
            "abort": _cmd_abort,
            "retry-cleanup": _cmd_retry_cleanup,
            "watchdog": _cmd_watchdog,
            "queue": _cmd_queue,
        }
        _emit_json(handlers[args.command](args))
        return 0
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    except _CliError as exc:
        _emit_json({"ok": False, "error_code": exc.code, "message": exc.message})
        return exc.exit_code
    except (
        QueueValidationError,
        repo_registry.ConfigError,
        StoreCorruptionError,
        RunLockError,
        InvalidTransitionError,
        RunnerError,
        SCMError,
        git_ops.GitError,
        ValueError,
        OSError,
        UnicodeDecodeError,
    ) as exc:
        _emit_json(
            {
                "ok": False,
                "error_code": str(getattr(exc, "code", None) or type(exc).__name__.upper()),
                "message": str(exc),
            }
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
