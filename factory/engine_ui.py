"""Lightweight on-demand UI capture and visual review for verification stages."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from factory import git_ops, machine
from factory.engine_concurrency import hold_operation
from factory.engine_helpers import (
    StageContext,
    base_branch_for,
    git_stdout,
    run_cmd,
    ui_capability_error,
    ui_required,
    wt_path,
)
from factory.models import RunState, StageResult
from factory.states import State, VerifySubstep

_VISUAL = VerifySubstep.CAPTURE_AND_CHECK_UI
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_PASS_STATUSES: frozenset[str] = frozenset({"passed", "completed", "ok"})


def begin_cycle(ctx: StageContext, state: RunState, commit_msg: str, *, required: bool | None = None) -> bool:
    """Initialize a lightweight UI checkpoint after verify passes."""
    wt = wt_path(state)
    old = state.ui_checkpoint or {}
    head = git_ops.current_head_sha(wt)
    if required is None:
        required = ui_required(wt, base_branch_for(state, ctx.repo_cfg), ctx.intake, ctx.repo_cfg)
    required = required or (old.get("head_sha") == head and old.get("required") is True)
    cycle = int(old.get("cycle", 0)) + 1
    state.ui_checkpoint = {
        "schema_version": 1,
        "run_id": state.run_id,
        "head_sha": head,
        "tree_sha": git_ops.current_head_tree(wt),
        "stage": state.state.value,
        "origin": state.reverify_origin.value if state.reverify_origin else None,
        "cycle": cycle,
        "sequence": int(old.get("sequence", 0)),
        "required": required,
        "phase": "verified",
        "ui_dir": f"ui/{head}/{cycle}",
        "commit_message": commit_msg,
        "images": [],
        "published": bool(old.get("published") or old.get("delivery")),
    }
    return required


def check_cycle_identity(state: RunState, cp: dict[str, Any]) -> None:
    wt = wt_path(state)
    origin = state.reverify_origin.value if state.reverify_origin else None
    if (
        cp.get("schema_version") != 1
        or cp.get("stage") != state.state.value
        or cp.get("origin") != origin
        or cp.get("run_id") != state.run_id
        or cp.get("head_sha") != git_ops.current_head_sha(wt)
        or cp.get("tree_sha") != git_ops.current_head_tree(wt)
        or cp.get("closed")
        or type(cp.get("required")) is not bool
    ):
        raise ValueError("UI 验收周期与当前运行或 HEAD 不符")


def _check_clean_worktree(wt: Path, expected_head: str) -> str | None:
    if git_ops.current_head_sha(wt) != expected_head:
        return "UI 验收期间工作区 HEAD 发生变化，严禁修改提交"
    rc, out = git_stdout(wt, "status", "--porcelain")
    if rc != 0 or out.strip():
        return "UI 验收期间工作区被污染，截图必须保存在运行目录而非业务仓"
    return None


def _validated_ui_dir(run_dir: Path, cp: dict[str, Any]) -> Path:
    head = cp.get("head_sha")
    cycle = cp.get("cycle")
    if (
        not isinstance(head, str)
        or not head
        or "/" in head
        or "\\" in head
        or head in {".", ".."}
        or type(cycle) is not int
        or cycle < 1
    ):
        raise ValueError("UI 检查点缺少合法的 HEAD 或周期号")
    expected_rel = f"ui/{head}/{cycle}"
    raw_rel = cp.get("ui_dir")
    if raw_rel is not None and raw_rel != expected_rel:
        raise ValueError(f"UI 截图目录与当前周期不符: {raw_rel!r} != {expected_rel!r}")
    run_root = run_dir.resolve()
    cur = run_dir
    for part in ("ui", head, str(cycle)):
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"UI 截图目录不允许使用符号链接: {cur}")
        if cur.exists() and not cur.is_dir():
            raise ValueError(f"UI 截图路径不是目录: {cur}")
        resolved = cur.resolve()
        if resolved == run_root or not resolved.is_relative_to(run_root):
            raise ValueError(f"UI 截图目录越出运行目录: {cur}")
    return cur


def _clear_ui_dir_pngs(ui_dir: Path, run_dir: Path | None = None) -> None:
    if ui_dir.is_symlink() or not ui_dir.is_dir():
        return
    base = ui_dir.resolve()
    if run_dir is not None:
        run_root = run_dir.resolve()
        if base == run_root or not base.is_relative_to(run_root):
            raise ValueError(f"拒绝清理运行目录外的 UI 截图目录: {ui_dir}")
    for root, dirnames, filenames in os.walk(ui_dir, followlinks=False):
        root_path = Path(root)
        if root_path.is_symlink() or not root_path.resolve().is_relative_to(base):
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if not (root_path / d).is_symlink()]
        for name in filenames:
            if not name.endswith(".png"):
                continue
            target = root_path / name
            if target.is_symlink() or target.is_file():
                target.unlink()


def _collect_valid_pngs(ui_dir: Path, run_dir: Path) -> list[str]:
    if not ui_dir.is_dir():
        return []
    collected: list[str] = []
    for path in sorted(ui_dir.rglob("*.png")):
        if not path.is_file() or path.is_symlink():
            continue
        raw = path.read_bytes()
        if len(raw) < len(_PNG_MAGIC) or not raw.startswith(_PNG_MAGIC):
            raise ValueError(f"UI 截图文件为空或非合法 PNG: {path.name}")
        collected.append(path.relative_to(run_dir).as_posix())
    return collected


def _resolve_output_dir(wt: Path, cfg_output_dir: str | None, ui_dir: Path) -> Path | None:
    if not cfg_output_dir:
        return None
    src = Path(cfg_output_dir)
    if not src.is_absolute():
        src = wt / src
    if not src.is_dir() or src.resolve() == ui_dir.resolve():
        return None
    return src


def _snapshot_output_dir_pngs(wt: Path, cfg_output_dir: str | None, ui_dir: Path) -> dict[str, tuple[int, int]]:
    src = _resolve_output_dir(wt, cfg_output_dir, ui_dir)
    if src is None:
        return {}
    snap: dict[str, tuple[int, int]] = {}
    for png in sorted(src.rglob("*.png")):
        if png.is_file() and not png.is_symlink():
            st = png.stat()
            snap[png.relative_to(src).as_posix()] = (st.st_mtime_ns, st.st_size)
    return snap


def _sync_output_dir_pngs(
    wt: Path,
    cfg_output_dir: str | None,
    ui_dir: Path,
    before: dict[str, tuple[int, int]],
) -> None:
    src = _resolve_output_dir(wt, cfg_output_dir, ui_dir)
    if src is None:
        return
    for png in sorted(src.rglob("*.png")):
        if not png.is_file() or png.is_symlink():
            continue
        st = png.stat()
        if st.st_size <= 0:
            continue
        rel = png.relative_to(src)
        if before.get(rel.as_posix()) == (st.st_mtime_ns, st.st_size):
            continue
        dst = ui_dir / rel
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(png, dst)


def _route_failure(
    ctx: StageContext,
    state: RunState,
    reason: str,
    *,
    needs_human_reason: str | None = None,
    evidence_paths: list[str] | None = None,
    escalation_code: str | None = None,
) -> RunState:
    args: dict[str, Any] = {
        "passed": False,
        "repo_cfg": ctx.repo_cfg,
        "failure_summary": reason,
        "needs_human_reason": needs_human_reason,
        "evidence_paths": evidence_paths or [],
        "escalation_code": escalation_code,
        "tree_fp": git_ops.working_tree_fingerprint(wt_path(state)),
    }
    if state.state == State.REVERIFYING:
        return machine.on_reverify_done(state, **args)
    return machine.on_verifying_step_done(state, substep=_VISUAL, **args)


def check_ui(ctx: StageContext, state: RunState) -> dict[str, Any] | RunState:
    """Run optional ui_evidence command, dispatch verifying_visual agent, and validate PNGs."""
    wt = wt_path(state)
    if state.ui_checkpoint is None and state.state == State.VERIFYING:
        begin_cycle(ctx, state, state.commit_message or "", required=True)
    cp = state.ui_checkpoint
    if cp is None:
        return machine.escalate(state, "INVALID_STAGE_OUTPUT", "缺少 UI 验收检查点", [])
    try:
        check_cycle_identity(state, cp)
    except (git_ops.GitError, ValueError) as exc:
        return machine.escalate(state, "INVALID_STAGE_OUTPUT", str(exc), [])

    if error := ui_capability_error(ctx.repo_cfg):
        return machine.escalate(state, "UI_CAPABILITY_MISSING", error, [])

    try:
        ui_dir = _validated_ui_dir(ctx.store.run_dir, cp)
        ui_dir.mkdir(parents=True, exist_ok=True)
        ui_dir = _validated_ui_dir(ctx.store.run_dir, cp)
    except (OSError, ValueError) as exc:
        return machine.escalate(state, "INVALID_STAGE_OUTPUT", str(exc), [])

    if cp.get("phase") == "approved":
        try:
            images = _collect_valid_pngs(ui_dir, ctx.store.run_dir)
        except (OSError, ValueError) as exc:
            return _route_failure(ctx, state, str(exc))
        approved_images = cp.get("images") or []
        if images and images == approved_images:
            return cp
        cp.pop("delivery", None)
        cp["images"] = []
        cp["phase"] = "captured" if images else "verified"
        ctx.save_state(state)

    if cp.get("phase") == "verified":
        cmd = ctx.repo_cfg.commands.get("ui_evidence")
        if cmd:
            log_name = f"ui-{cp['cycle']}.log"
            out_dir = ctx.repo_cfg.ui_evidence.output_dir if ctx.repo_cfg.ui_evidence else None
            sync_err: str | None = None
            with hold_operation(ctx, wt, state, "ui_evidence") as fds:
                _clear_ui_dir_pngs(ui_dir, ctx.store.run_dir)
                before = _snapshot_output_dir_pngs(wt, out_dir, ui_dir)
                ok, err, log_p = run_cmd(
                    ctx, wt, "ui_evidence", log_name, state=state, guard_fds=fds,
                    env_overrides={"FACTORY_UI_OUTPUT_DIR": str(ui_dir.resolve())},
                )
                if ok:
                    try:
                        _sync_output_dir_pngs(wt, out_dir, ui_dir, before)
                    except OSError as exc:
                        sync_err = f"UI 截图同步失败: {exc}"
            dirty = _check_clean_worktree(wt, cp["head_sha"])
            ev = [log_p] if log_p else []
            if not ok:
                msg = err or f"ui_evidence failed ({log_name})"
                if dirty:
                    msg = f"{msg}；{dirty}"
                return _route_failure(ctx, state, msg, evidence_paths=ev)
            if sync_err:
                return _route_failure(ctx, state, f"{sync_err}；{dirty}" if dirty else sync_err, evidence_paths=ev)
            if dirty:
                return _route_failure(ctx, state, dirty, evidence_paths=ev)
        cp["phase"] = "captured"
        ctx.save_state(state)

    if cp.get("phase") == "captured":
        cp["sequence"] = int(cp.get("sequence", 0)) + 1
        cp["phase"] = "reviewing"
        ctx.save_state(state)

    seq = int(cp["sequence"])
    if ctx.probe:
        ctx.probe.clear()
    outcome = ctx.dispatch_agent(
        state,
        state.state,
        _VISUAL,
        seq,
        validator=lambda raw, _: StageResult.from_dict(raw),
        human_decision=state.pending_human_decision,
        ui_review_ref=str(ui_dir.resolve()),
    )
    if isinstance(outcome, RunState):
        if outcome.ui_checkpoint and not (outcome.active_agent or outcome.pending_dispatch):
            outcome.ui_checkpoint["phase"] = "captured"
        return outcome

    parsed, res_path = outcome
    state.active_agent = None
    if dirty := _check_clean_worktree(wt, cp["head_sha"]):
        cp["phase"] = "captured"
        return _route_failure(ctx, state, dirty, evidence_paths=[str(res_path)])

    norm = parsed.status.strip().lower()
    if norm == "needs_human":
        cp["phase"] = "captured"
        reason = parsed.needs_human_reason or parsed.summary or "视觉验收请求人工确认"
        return _route_failure(ctx, state, reason, needs_human_reason=reason, evidence_paths=[str(res_path)])
    if norm not in _PASS_STATUSES:
        detail = "; ".join(parsed.defects) or parsed.summary or "视觉验收未通过"
        return _route_failure(ctx, state, detail, evidence_paths=[str(res_path)])

    try:
        images = _collect_valid_pngs(ui_dir, ctx.store.run_dir)
    except (OSError, ValueError) as exc:
        return _route_failure(ctx, state, str(exc), evidence_paths=[str(res_path)])
    if not images:
        return _route_failure(
            ctx,
            state,
            f"视觉验收声称 passed，但 {ui_dir} 下未发现任何非空 PNG 截图",
            evidence_paths=[str(res_path)],
        )

    cp["images"] = images
    cp["phase"] = "approved"
    cp["review_ref"] = str(res_path)
    state.pending_human_decision = None
    ctx.save_state(state)
    return cp
