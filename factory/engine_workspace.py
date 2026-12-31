"""Bind a run to one visible Paseo workspace, without adopting existing user work."""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path

from factory.models import AgentStatus, IntakeSpec, PaseoWorkspace, RepoConfig, RunState
from factory.paseo_locks import registration_lock
from factory.repo_identity import main_checkout, resolve_worktree_branch
from factory.runner.base import RunnerError
from factory.runner.paseo import PaseoRunner
from factory.runner.paseo_payloads import Project, Workspace
from factory.store import RunStore

_INVALID = "PASEO_BINDING_INVALID"
_UNCERTAIN = "PASEO_BINDING_UNCERTAIN"
_RECOVERY = "核对原 daemon、主仓项目与工作区绑定后 resume；无法确认时请 abort。"
_FAILURES = (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired)

DISPATCH_UNCERTAIN = "PASEO_DISPATCH_UNCERTAIN"
DISPATCH_RECOVERY = "核对原 daemon、工作区、Agent 标签和执行目录，恢复唯一可核验记录后 resume。无法确认时请人工检查后 abort。"
RUNNING_AGENT_STATUSES = {"initializing", "running", "queued", "starting", "pending", "in_progress", "active", "busy"}
FAILED_AGENT_STATUSES = {"error", "failed", "crashed", "killed"}
SETTLED_AGENT_STATUSES = {"idle", "completed", "closed", "done", "stopped", "success"} | FAILED_AGENT_STATUSES


def uncertain_dispatch(state: RunState) -> RunnerError:
    recovery = DISPATCH_RECOVERY
    if state.pending_dispatch and state.pending_dispatch.receipt_conflict:
        recovery = "启动回执与派发证据冲突，无法自动续接。请人工核对原 daemon 和 Agent，安全停止后 abort。"
    if state.paseo_workspace:
        state.paseo_workspace.error, state.paseo_workspace.recovery = DISPATCH_UNCERTAIN, recovery
    return RunnerError(recovery, code=DISPATCH_UNCERTAIN)


def check_agent_inspection(
    state: RunState,
    inspected: AgentStatus,
    aid: str,
    labels: dict[str, str] | None = None,
    *,
    allow_background: bool = False,
) -> None:
    raw = inspected.raw
    if labels is not None:
        for key in ("Labels", "labels"):
            if key in raw and raw[key] != labels:
                raise uncertain_dispatch(state)
    if inspected.agent_id != aid or inspected.status.lower() not in RUNNING_AGENT_STATUSES | SETTLED_AGENT_STATUSES:
        raise uncertain_dispatch(state)
    binding = state.paseo_workspace
    ids = [raw[k] for k in ("Id", "id", "AgentId", "agentId", "agent_id") if k in raw]
    paths = [raw[k] for k in ("Cwd", "cwd") if k in raw]
    if any(value != aid for value in ids) or any(path != state.worktree_path for path in paths):
        raise uncertain_dispatch(state)
    if binding and (
        not ids or not paths
        or (binding.server_id and any(value != binding.server_id for key, value in raw.items()
                                     if key.replace("_", "").lower() == "serverid"))
        or any(raw[k] != binding.workspace_id for k in ("WorkspaceId", "workspaceId", "workspace_id") if k in raw)
        or (not allow_background and any(raw[k] is not False for k in ("Background", "background") if k in raw))
    ):
        raise uncertain_dispatch(state)


def _fail(state: RunState, exc: Exception) -> RunnerError:
    binding = state.paseo_workspace
    code = _INVALID
    if (binding and binding.phase == "creating" and not binding.receipt_id) or (
        isinstance(exc, RunnerError) and exc.code == _UNCERTAIN
    ):
        code = _UNCERTAIN
    if binding:
        binding.error, binding.recovery = code, _RECOVERY
    return RunnerError(f"{code}。{_RECOVERY}", code=code)


def check_resume_checkout(state: RunState, cfg: RepoConfig, *, paseo: bool) -> None:
    """Guard queued and direct Paseo resumes against missing or redirected factory worktrees."""
    if not state.created_worktree_by_factory or not state.worktree_path:
        return
    if not paseo and not state.paseo_workspace:
        return
    try:
        _checkout(state, cfg)
    except _FAILURES as exc:
        raise _fail(state, exc) from None


def _checkout(state: RunState, cfg: RepoConfig) -> tuple[Path, Path]:
    if not state.worktree_path or not state.branch:
        raise ValueError("Missing checkout")
    wt = Path(state.worktree_path)
    root = Path(cfg.root).expanduser().resolve(strict=True)
    main = main_checkout(root, wt)
    if wt.resolve(strict=True) != wt or resolve_worktree_branch(wt) != state.branch:
        raise ValueError("Redirected checkout or changed branch")
    if state.branch == state.base_branch.removeprefix("origin/"):
        raise ValueError("Base branch cannot be used as workspace")
    if state.created_worktree_by_factory and wt != root / ".worktrees" / f"factory-{state.run_id}":
        raise ValueError("Unexpected factory worktree path")
    return main, wt


def _project(projects: list[Project], main: Path) -> Project | None:
    matches = [p for p in projects if Path(p.path).resolve() == main]
    if len(matches) > 1:
        raise ValueError("Multiple projects for main checkout")
    if matches and Path(matches[0].path).resolve(strict=True) != main:
        raise ValueError("Project path changed")
    return matches[0] if matches else None


def _register(runner: PaseoRunner, main: Path, marker: Path, run_id: str) -> Project:
    project = _project(runner.list_projects(), main)
    if not project:
        if marker.exists():
            raise RunnerError("Pending registration", code=_UNCERTAIN)
        RunStore.write_json_atomic(marker, {"root": str(main), "run_id": run_id})
        try:
            receipt = runner.create_project(main)
        except _FAILURES:
            receipt = None
        try:
            project = _project(runner.list_projects(), main)
        except _FAILURES as exc:
            raise RunnerError("Unconfirmed registration", code=_UNCERTAIN) from exc
        if not project or (receipt and receipt != project.id):
            raise RunnerError("Unconfirmed registration", code=_UNCERTAIN)
    marker.unlink(missing_ok=True)
    return project


def _title(intake: IntakeSpec, project: Project, workspaces: list[Workspace]) -> str:
    used = {
        w.title
        for w in workspaces
        if w.project_id == project.id or (w.project_id is None and w.project_name == project.name)
    }
    base = "🏭 " + " ".join(intake.title.split())[:32]
    if base not in used:
        return base
    digest = hashlib.sha256(intake.run_id.encode()).hexdigest()
    for size in range(6, len(digest) + 1):
        title = f"{base} · {digest[:size]}"
        if title not in used:
            return title
    raise ValueError("Cannot allocate unique title")


def _confirm(binding: PaseoWorkspace, runner: PaseoRunner) -> Workspace:
    projects = runner.list_projects()
    project = _project(projects, Path(binding.root))
    workspaces = runner.list_workspaces()
    if not project or project.id != binding.project_id or not binding.receipt_id:
        raise ValueError("Missing project or workspace receipt")
    matches = [
        w
        for w in workspaces
        if w.id == binding.receipt_id or str(Path(w.path).resolve()) == binding.path
    ]
    if len(matches) != 1:
        raise ValueError("Workspace not unique")
    ws = matches[0]
    if (
        ws.id != binding.receipt_id
        or (binding.server_id is not None and ws.server_id != binding.server_id)
        or ws.background
        or ws.isolation not in ("local", "worktree")
        or str(Path(ws.path).resolve(strict=True)) != binding.path
    ):
        raise ValueError("Workspace identity mismatch")
    if ws.project_id is None:
        # 0.23: the explicit project ID sent on create and the saved receipt are
        # required above. A unique display name only corroborates that evidence.
        if ws.project_name != project.name or sum(p.name == project.name for p in projects) != 1:
            raise ValueError("Ambiguous project display name")
    elif ws.project_id != project.id:
        raise ValueError("Workspace project mismatch")
    return ws


def _check_identity(state: RunState, main: Path, wt: Path, target: str) -> PaseoWorkspace:
    binding = state.paseo_workspace
    if (
        not binding
        or binding.run_id != state.run_id
        or binding.target_key != target
        or binding.root != str(main)
        or binding.path != str(wt)
    ):
        raise ValueError("Run identity mismatch")
    if binding.phase == "preparing":
        if (
            any(
                value is not None
                for value in (binding.workspace_id, binding.receipt_id, binding.project_id)
            )
            or binding.agent_ids
        ):
            raise ValueError("Unexpected ownership evidence before registration")
    elif binding.phase == "bound":
        if not binding.workspace_id or binding.workspace_id != binding.receipt_id:
            raise ValueError("Lost binding evidence")
    elif binding.phase != "creating" or binding.workspace_id is not None:
        raise ValueError("Invalid binding phase")
    return binding


def verify_binding(state: RunState, cfg: RepoConfig, runner: PaseoRunner) -> Workspace:
    """Check existing ownership without registering, creating or changing IDs."""
    try:
        binding = _check_identity(state, *_checkout(state, cfg), runner.target_key())
        if binding.phase != "bound":
            raise ValueError("Workspace not bound")
        return _confirm(binding, runner)
    except _FAILURES as exc:
        raise _fail(state, exc) from None


def verify_cleanup_binding(state: RunState, cfg: RepoConfig, runner: PaseoRunner) -> Workspace:
    """Destructive calls additionally require unambiguous workspace fields."""
    ws = verify_binding(state, cfg, runner)
    if not ws.aliases_consistent:
        raise RunnerError("Conflicting workspace fields", code=_INVALID)
    return ws


def ensure_workspace(
    store: RunStore,
    cfg: RepoConfig,
    intake: IntakeSpec,
    state: RunState,
    runner: PaseoRunner,
) -> PaseoWorkspace:
    """Call under worker lock. The registration lock is released before launch."""
    # Only a diagnostics-only placeholder may be replaced after a failed preflight.
    empty = PaseoWorkspace(state.run_id, "", "", "", "", phase="validating")
    if state.paseo_workspace is None:
        state.paseo_workspace = empty
    try:
        main, wt = _checkout(state, cfg)
        if (
            intake.run_id != state.run_id
            or main_checkout(Path(intake.target_repo.root), wt) != main
        ):
            raise ValueError("Intake mismatch")
        target = runner.target_key()
        if replace(state.paseo_workspace, error=None, recovery=None) == empty:
            state.paseo_workspace = PaseoWorkspace(
                state.run_id, target, str(main), str(wt), "", phase="preparing"
            )
        _check_identity(state, main, wt, target)
        runner.check_workspace_support()
        key = runner.target_key(registration=True)
        with registration_lock(main, key) as marker:
            if key != runner.target_key(registration=True):
                raise ValueError("Daemon home changed while waiting for registration")
            binding = _check_identity(state, *_checkout(state, cfg), runner.target_key())
            creation = None
            if binding.phase == "preparing":
                project = _register(runner, main, marker, state.run_id)
                workspaces = runner.list_workspaces()
                if any(Path(w.path).resolve() == wt for w in workspaces):
                    raise ValueError("Workspace path in use")
                title = _title(intake, project, workspaces)
                binding = PaseoWorkspace(
                    state.run_id, target, str(main), str(wt), title, project_id=project.id
                )
                state.paseo_workspace = binding
                store.save_state(state)
                receipt = runner.create_workspace(project.id, wt, title)
                if any(w.id == receipt for w in workspaces):
                    raise ValueError("Receipt points at an existing workspace")
                creation = getattr(runner, "creation_identity", None)
                binding.receipt_id = receipt
                store.save_state(state)
            binding = _check_identity(state, *_checkout(state, cfg), runner.target_key())
            ws = _confirm(binding, runner)
            # Pin only corroborated evidence from this creation. Never adopt on resume.
            if ws.aliases_consistent and ws.server_id and creation == (ws.id, ws.server_id):
                binding.server_id = ws.server_id
            binding.workspace_id = ws.id
            binding.phase = "bound"
            binding.error = binding.recovery = None
            store.save_state(state)
            return binding
    except _FAILURES as exc:
        error = _fail(state, exc)
        store.save_state(state)
        raise error from None
