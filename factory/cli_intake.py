"""L4 CLI intake, initialization, and design-freeze subcommand handlers."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import secrets
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory import (
    context_pack,
    machine,
    models,
    queue_relay,
    queue_relay_helpers,
    repo_registry,
    ui_delivery,
    watchdog,
)
from factory.queue_store import QueueStore, resolve_queue_dir
from factory.states import InvalidTransitionError, State
from factory.store import RunStore, ensure_factory_excluded

_SLUG_RE = re.compile(r"[^a-z0-9]+")


class _CliError(RuntimeError):
    def __init__(self, code: str, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code, self.message, self.exit_code = code, message, exit_code


def _resolve_config_path(raw: str | None) -> Path | None:
    if raw is None:
        return None
    path = Path(raw).expanduser().resolve()
    if not path.is_file():
        raise _CliError("CONFIG_NOT_FOUND", f"Config file not found: {path}")
    return path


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
        run_id = (
            f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{slug}-{secrets.token_hex(2)}"
        )
    if (
        "/" in run_id
        or "\\" in run_id
        or ".." in run_id
        or "\x00" in run_id
        or run_id in {".", ".."}
    ):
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
        if (
            key in raw
            and (key == "overrides" or raw[key] is not None)
            and not isinstance(raw[key], dict)
        ):
            raise _CliError("INVALID_INTAKE", f"Intake field '{key}' must be a JSON object")
    for key in ("summary", "created_at"):
        if key in raw and raw[key] is not None and not isinstance(raw[key], str):
            raise _CliError("INVALID_INTAKE", f"Intake field '{key}' must be a string")
    if (
        "ui_touched" in raw
        and raw["ui_touched"] is not None
        and not isinstance(raw["ui_touched"], bool)
    ):
        raise _CliError("INVALID_INTAKE", "Intake field 'ui_touched' must be a boolean")
    raw_design = raw.get("design")
    if (
        isinstance(raw_design, dict)
        and "frozen" in raw_design
        and raw_design["frozen"] is not None
        and not isinstance(raw_design["frozen"], bool)
    ):
        raise _CliError("INVALID_INTAKE", "Intake field 'design.frozen' must be a boolean")
    for list_key in ("acceptance_criteria", "depends_on"):
        if list_key in raw and raw[list_key] is not None:
            val = raw[list_key]
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise _CliError(
                    "INVALID_INTAKE", f"Intake field '{list_key}' must be a list of strings"
                )


def _resolve_caller_agent_id(args: argparse.Namespace, *, default: str | None = None) -> str | None:
    if getattr(args, "no_notify_agent", False):
        return None
    if (raw_notify := getattr(args, "notify_agent", None)) is not None:
        if not (cleaned := raw_notify.strip()):
            raise _CliError(
                "INVALID_ARGUMENTS", "--notify-agent must be a non-empty agent ID", exit_code=2
            )
        return cleaned
    return default


def _cmd_init(args: argparse.Namespace) -> dict[str, Any]:
    origin_agent_id = os.environ.get("PASEO_AGENT_ID", "").strip() or None
    caller_agent_id = _resolve_caller_agent_id(args, default=origin_agent_id)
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
    repo_cfg = repo_registry.load_repo_config(
        repo_arg, user_config_path=cfg_path, require_commands=True
    )
    repo_root = Path(repo_cfg.root).resolve()
    base_branch, repo_name = (
        str(raw_target.get("base_branch") or repo_cfg.base_branch),
        str(raw_target.get("name") or repo_cfg.name),
    )
    title = args.title if args.title is not None else raw.get("title")
    if not isinstance(title, str) or not title.strip():
        raise _CliError("MISSING_TITLE", "Specify --title or provide title in --intake")
    now = queue_relay_helpers.utc_now_iso()
    run_id, run_dir = _validate_run_id(raw.get("run_id"), title, repo_root / ".factory" / "runs")
    created_at, store = str(raw.get("created_at") or now), RunStore(run_dir)
    if store.intake_path.exists() or store.state_path.exists():
        raise _CliError("RUN_ALREADY_EXISTS", f"Run directory already initialized: {run_dir}")
    design_dest, raw_design = (
        run_dir / "design.md",
        (raw.get("design") if isinstance(raw.get("design"), dict) else {}),
    )
    diagram_sources = (
        ui_delivery.validate_design_diagrams(args.design_diagram) if args.design_diagram else []
    )
    src_design, pre_frozen = (
        _resolve_design_source(args, raw_design),
        bool(raw_design.get("frozen", False)),
    )
    design_text = (
        src_design.read_text(encoding="utf-8") if (pre_frozen and src_design is not None) else ""
    )
    if pre_frozen and not design_text.strip():
        raise _CliError(
            "DESIGN_EMPTY_OR_MISSING",
            "Pre-frozen intake requires an existing non-empty design file",
        )
    raw_deps, after_refs = list(raw.get("depends_on") or []), list(args.after or [])
    merged_deps = (
        queue_relay.register_and_validate_dependencies(
            run_id,
            repo_name,
            run_dir,
            raw_deps,
            after_refs,
            config_path=cfg_path,
            register_entry=False,
        )
        if (raw_deps or after_refs)
        else []
    )
    design_ref = models.DesignRef(
        str(design_dest),
        pre_frozen,
        str(raw_design.get("frozen_by") or "policy") if pre_frozen else None,
        str(raw_design.get("frozen_at") or now) if pre_frozen else None,
    )
    intake = models.IntakeSpec(
        run_id=run_id,
        created_at=created_at,
        design=design_ref,
        title=title.strip(),
        source=models.IntakeSource.from_dict(raw["source"])
        if isinstance(raw.get("source"), dict)
        else models.IntakeSource(),
        target_repo=models.TargetRepoRef(
            name=repo_name, root=str(repo_root), base_branch=base_branch
        ),
        summary=args.summary if args.summary is not None else str(raw.get("summary") or ""),
        ui_touched=True if args.ui_touched else bool(raw.get("ui_touched", False)),
        acceptance_criteria=list(args.acceptance)
        if args.acceptance
        else list(raw.get("acceptance_criteria") or []),
        depends_on=list(merged_deps),
        overrides=models.IntakeOverrides.from_dict(raw["overrides"])
        if isinstance(raw.get("overrides"), dict)
        else models.IntakeOverrides(),
    )
    intake.validate()
    if args.management_mode is not None:
        intake.overrides.management_mode = args.management_mode
    if args.archive_agent_on_done is not None:
        intake.overrides.archive_agent_on_done = args.archive_agent_on_done
    mode, archive = models.freeze_management(repo_cfg, intake.overrides)
    state = machine.begin_design(
        models.RunState(
            run_id,
            repo_name,
            State.INTAKE,
            created_at=created_at,
            updated_at=now,
            base_branch=base_branch,
            caller_agent_id=caller_agent_id,
            origin_agent_id=origin_agent_id,
            depends_on=list(merged_deps),
            management_mode=mode,
            archive_agent_on_done=archive,
            protected_agent_ids=sorted({aid for aid in (origin_agent_id, caller_agent_id) if aid}),
        )
    )
    if pre_frozen:
        state = machine.freeze_design(
            state,
            intake,
            frozen_at=design_ref.frozen_at or now,
            frozen_by=design_ref.frozen_by or "policy",
            design_text=design_text,
        )
    wt_to_exclude: Path | None = None
    if args.use_existing_worktree:
        wt = Path(args.use_existing_worktree).expanduser().resolve()
        if not wt.is_dir():
            raise _CliError("WORKTREE_NOT_FOUND", f"Existing worktree directory not found: {wt}")
        wt_to_exclude, state.worktree_path, state.created_worktree_by_factory = wt, str(wt), False
    if wt_to_exclude is not None:
        _ensure_excluded_or_error(wt_to_exclude)
    _ensure_excluded_or_error(repo_root)
    queue = None if merged_deps else repo_registry.standalone_queue(repo_root, cfg_path)
    qstore = QueueStore(resolve_queue_dir(queue, cfg_path)) if queue else None
    if wt_to_exclude is not None or (queue and cfg_path is None and watchdog.is_stub_mode()):
        qstore = queue_relay_helpers.load_queue_context(cfg_path)[2]
    with qstore.acquire_scheduler_lock() if qstore else contextlib.nullcontext():
        if (
            queue
            and qstore is not None
            and (existing := qstore.load_registry().get(run_id))
            and existing.run_dir != str(run_dir)
        ):
            raise _CliError("AMBIGUOUS_RUN_ID", f"Duplicate cross-repo run_id: {run_id}")
        if wt_to_exclude is not None:
            queue_relay_helpers.assert_external_worktree_available(
                wt_to_exclude,
                repo_root,
                config_path=cfg_path,
                self_run_dir=run_dir,
                acquire_lock=False,
            )
        if store.intake_path.exists() or store.state_path.exists():
            raise _CliError("RUN_ALREADY_EXISTS", f"Run directory already initialized: {run_dir}")
        store.ensure_layout()
        if src_design is not None:
            _copy_if_distinct(src_design, design_dest)
        stage_cm = (
            ui_delivery.staged_design_diagrams(run_dir, diagram_sources)
            if diagram_sources
            else contextlib.nullcontext(list(intake.design.diagram_paths))
        )
        with stage_cm as staged_paths:
            intake.design.diagram_paths = staged_paths
            store.save_intake(intake)
            store.save_state(state)
        if queue and qstore is not None:
            queue_relay_helpers.upsert_registry_preserving_dispatch(
                qstore, run_id=run_id, repo_name=repo_name, run_dir=run_dir
            )
    if merged_deps:
        queue_relay.register_and_validate_dependencies(
            run_id,
            repo_name,
            run_dir,
            raw_deps,
            after_refs,
            config_path=cfg_path,
            register_entry=True,
        )
    out: dict[str, Any] = {
        "ok": True,
        "run_id": run_id,
        "run_dir": str(run_dir),
        "repo": repo_name,
        "state": state.state.value,
        "design_path": str(design_dest),
        "source_type": intake.source.type,
        "origin_agent_id": state.origin_agent_id,
        "caller_agent_id": state.caller_agent_id,
        "management_mode": mode,
        "archive_agent_on_done": archive,
    }
    if merged_deps:
        out["depends_on"] = merged_deps
    if intake.design.diagram_paths:
        out["design_diagrams"] = list(intake.design.diagram_paths)
    return out


def _cmd_freeze(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path, store = (
        _resolve_config_path(args.config),
        RunStore(Path(args.run).expanduser().resolve()),
    )
    diagram_sources = (
        ui_delivery.validate_design_diagrams(args.design_diagram) if args.design_diagram else None
    )
    if after_refs := list(args.after or []):
        pre_intake, design_dest = store.load_intake(), store.run_dir / "design.md"
        pre_src = _resolve_design_source(
            args, {"spec_path": "" if design_dest.is_file() else pre_intake.design.spec_path}
        )
        probe_path = pre_src if pre_src is not None else design_dest
        if (
            not probe_path.is_file()
            or not (probe_text := probe_path.read_text(encoding="utf-8")).strip()
        ):
            raise _CliError(
                "DESIGN_EMPTY_OR_MISSING", f"Design file missing or empty: {probe_path}"
            )
        context_pack.validate_design_doc(probe_text)
        queue_relay.attach_dependencies_locked(
            store, after_refs, config_path=cfg_path, expected_states={State.DESIGNING}
        )
    with store.acquire_lock():
        intake, state = store.load_intake(), store.load_state()
        if state.state != State.DESIGNING:
            raise InvalidTransitionError(
                state.state, State.DESIGN_FROZEN, "freeze requires DESIGNING"
            )
        design_dest = store.run_dir / "design.md"
        src = _resolve_design_source(
            args, {"spec_path": "" if design_dest.is_file() else intake.design.spec_path}
        )
        read_path = src if src is not None else design_dest
        if (
            not read_path.is_file()
            or not (design_text := read_path.read_text(encoding="utf-8")).strip()
        ):
            raise _CliError("DESIGN_EMPTY_OR_MISSING", f"Design file missing or empty: {read_path}")
        now = queue_relay_helpers.utc_now_iso()
        next_state = machine.freeze_design(
            state, intake, frozen_at=now, frozen_by=args.frozen_by, design_text=design_text
        )
        if src is not None:
            _copy_if_distinct(src, design_dest)
        stage_cm = (
            ui_delivery.staged_design_diagrams(store.run_dir, diagram_sources)
            if diagram_sources is not None
            else contextlib.nullcontext(list(intake.design.diagram_paths))
        )
        with stage_cm as diagram_paths:
            intake.design = models.DesignRef(
                str(design_dest), True, args.frozen_by, now, diagram_paths=diagram_paths
            )
            store.save_intake(intake)
            store.save_state(next_state)
    out: dict[str, Any] = {
        "ok": True,
        "run_id": next_state.run_id,
        "run_dir": str(store.run_dir),
        "state": next_state.state.value,
        "design_path": str(design_dest),
        "frozen_by": args.frozen_by,
        "frozen_at": now,
    }
    if next_state.depends_on:
        out["depends_on"] = list(next_state.depends_on)
    if diagram_paths:
        out["design_diagrams"] = diagram_paths
    return out
