"""One durable UI acceptance cycle for both verification stages."""

from __future__ import annotations

from pathlib import Path

from factory import git_ops, machine, ui_store
from factory.engine_helpers import (
    StageContext,
    base_branch_for,
    ui_capability_error,
    ui_required,
    wt_path,
)
from factory.engine_ui import _check_tree, capture, check_exclusive, output_digest, register
from factory.models import RunState
from factory.runner.paseo import PaseoRunner
from factory.states import State, VerifySubstep
from factory.ui_contract import Doc, Slot, digest, require_scope
from factory.ui_review import evaluate

_VISUAL = VerifySubstep.CAPTURE_AND_CHECK_UI


def begin_cycle(ctx: StageContext, state: RunState, commit_msg: str, *, required: bool | None = None) -> bool:
    """Called only after verify. Preserve PR refs until publication has succeeded."""
    wt = wt_path(state)
    old = state.ui_checkpoint or {}
    head = git_ops.current_head_sha(wt)
    if required is None:
        required = ui_required(wt, base_branch_for(state, ctx.repo_cfg), ctx.intake, ctx.repo_cfg)
    required = required or (old.get("head_sha") == head and old.get("required") is True)
    state.ui_checkpoint = dict(
        schema_version=1, run_id=state.run_id, head_sha=head, tree_sha=git_ops.current_head_tree(wt),
        stage=state.state.value, origin=state.reverify_origin.value if state.reverify_origin else None,
        cycle=old.get("cycle", 0) + 1, attempt=0, sequence=old.get("sequence", 0),
        required=required, phase="scope_audit" if required and old.get("phase") == "scope_audit" else "verified",
        scope_sequence=old.get("scope_sequence", 0), stamp_required=git_ops.check_verify_stamp(wt)[0],
        commit_message=commit_msg, published=bool(old.get("published") or old.get("delivery")),
    )
    return required


def _slot(image: Doc) -> Slot:
    return image["scene_id"], image["viewport_id"]


def _read(root: Path, path: str, sha: str) -> Doc:
    doc = ui_store.read_json(root, path)
    if digest(doc) != sha:
        raise ValueError(f"文件已变化 {path}")
    return doc


def _merge(batch: Doc, request: Doc, kept: list[Doc]) -> None:
    plan = batch["plan"]
    prior = request.get("prior_plan")
    if prior:
        scenes = prior["scenes"]
        current = plan["scenes"]
        if current[:len(scenes)] != scenes or (not request["additions"] and current != scenes):
            raise ValueError("补拍不得改写场景或视口，仅可为新增项追加计划")
        added = {item["id"] for item in request["additions"]}
        if any(set(s["item_ids"]) - added for s in current[len(scenes):]):
            raise ValueError("追加计划只能覆盖新增项")
        retained = {_slot(f) for f in kept}
        if retained.intersection(map(_slot, batch["files"])):
            raise ValueError("补拍不得替换已通过图片")
        batch["gaps"] = [g for g in batch["gaps"] if _slot(g) not in retained]
        batch["files"].extend(kept)
    check_exclusive(request["scope"], plan, batch["files"])
    order = {(s["id"], v["id"]): (s["order"], n)
             for s in plan["scenes"] for n, v in enumerate(s["viewports"])}
    batch["files"].sort(key=lambda f: order[_slot(f)])
    batch["batch_sha256"] = digest(batch)


def _check_files(root: Path, batch: Doc) -> None:
    for file in batch["files"]:
        if ui_store.read_png(root, file["path"])[1] != file["sha256"]:
            raise ValueError(f"图片已变化 {_slot(file)}")


def _request(ctx: StageContext, state: RunState, cp: Doc, base: str) -> tuple[Doc, list[Doc]]:
    intake = ctx.intake
    scope = require_scope(state.ui_scope, intake.acceptance_criteria, state.ui_scope_baseline)
    if cp["phase"] == "reviewed" and cp.get("expanded_scope_sha256") == digest(scope):
        # The failed review expanded the next cycle. Replay its verdict against its original input.
        original = ui_store.read_json(ctx.store.run_dir, f"{base}/a{cp['attempt']}/request.json")
        scope = original["scope"]
    base_sha, paths = git_ops.change_scope(wt_path(state), base_branch_for(state, ctx.repo_cfg))
    request = {k: cp[k] for k in ("schema_version", "run_id", "head_sha", "cycle", "attempt")}
    request.update(base_sha=base_sha, changed_files=paths, criteria=intake.acceptance_criteria,
                   design_context=[dict(source=i["source"], expected=i["expected"]) for i in scope["items"]],
                   scope=scope, gaps=[], prior_plan_sha256=None)
    if cp["attempt"] == 0:
        return request, []
    previous = _read(ctx.store.run_dir, f"{base}/a0/retake.json", cp["retake_sha256"])
    request.update(previous["targets"])
    return request, previous["kept"]


def _route(ctx: StageContext, state: RunState, result: Doc, review: Doc, path: str) -> RunState:
    args = dict(passed=False, repo_cfg=ctx.repo_cfg, failure_summary="; ".join(result["defects"]),
                needs_human_reason=review.get("needs_human_reason"), evidence_paths=[path],
                tree_fp=git_ops.working_tree_fingerprint(wt_path(state)))
    if state.state == State.REVERIFYING:
        return machine.on_reverify_done(state, **args)
    return machine.on_verifying_step_done(state, substep=_VISUAL, **args)


def _review(ctx: StageContext, state: RunState, cp: Doc, folder: str, request: Doc, batch: Doc) -> Doc | RunState:
    root = ctx.store.run_dir
    data = dict(request=request, batch=batch, tree_sha=cp["tree_sha"], snapshot_root=str(root.absolute()),
                spec_path=ctx.intake.design.spec_path, title=ctx.intake.title, summary=ctx.intake.summary,
                prior_approved=[f for f in batch["files"] if f["attempt"] < cp["attempt"]])
    ref = f"{folder}/review-input.json"
    if cp["phase"] == "ready":
        ui_store.write_json(root, ref, data)
        cp.update(phase="reviewing", sequence=cp["sequence"] + 1)
        ctx.save_state(state)
    _read(root, ref, digest(data))
    seq = cp["sequence"]
    review_ref = f"{folder}/review-r{seq}.json"
    if cp["phase"] == "reviewed":
        return _read(root, review_ref, cp["review_sha256"])
    if cp["phase"] != "reviewing":
        raise ValueError("巡检检查点无效")
    active = state.active_agent or state.pending_dispatch
    expected = ctx.store.results_dir / f"verifying_visual-r{seq}.json"
    if active and (active.substep != _VISUAL or not state.dispatch_matches(state.state)
                   or active.round_num != seq or active.result_path != str(expected)):
        raise ValueError("视觉会话与验收检查点不符")

    def persist(raw: Doc, _: Path) -> Doc:
        evaluate(request["scope"], batch["plan"], batch, raw)
        ui_store.write_json(root, review_ref, raw)
        ui_store.write_json(root, f"{folder}/review.json", raw)
        cp.update(phase="reviewed", review_sha256=digest(raw), review_ref=review_ref)
        state.active_agent = state.pending_human_decision = None
        ctx.save_state(state)
        return raw

    if ctx.probe:
        ctx.probe.clear()
    outcome = ctx.dispatch_agent(state, state.state, _VISUAL, seq, validator=persist,
                                 human_decision=state.pending_human_decision, ui_review_ref=str(root / ref))
    if isinstance(outcome, RunState):
        if outcome.ui_checkpoint and not (outcome.active_agent or outcome.pending_dispatch):
            outcome.ui_checkpoint["phase"] = "ready"
        return outcome
    return outcome[0]


def check_cycle_identity(state: RunState, cp: Doc) -> None:
    wt = wt_path(state)
    origin = state.reverify_origin.value if state.reverify_origin else None
    if (cp["schema_version"] != 1 or cp["stage"] != state.state.value or cp["origin"] != origin
            or cp["run_id"] != state.run_id or cp["tree_sha"] != git_ops.current_head_tree(wt)
            or cp.get("closed") or type(cp["required"]) is not bool or cp["attempt"] not in (0, 1)
            or (not cp["required"] and (state.active_agent or state.pending_dispatch or cp["phase"] != "verified"))):
        raise ValueError("验收周期与当前运行不符")
    if state.state == State.VERIFYING and (
        cp["head_sha"] != state.last_verified_head_sha or cp["tree_sha"] != state.last_verified_tree_sha
    ):
        raise ValueError("初验缺少匹配的验证记录")
    _check_tree(wt, cp["head_sha"], required=cp["stamp_required"])


def _repair_scope(ctx: StageContext, state: RunState, cp: Doc) -> RunState | None:
    if cp["attempt"] != 0:
        raise ValueError("补拍期间不得重建清单，请 --reverify")
    wt, branch = wt_path(state), base_branch_for(state, ctx.repo_cfg)
    base_sha, _ = git_ops.change_scope(wt, branch)
    active = state.active_agent or state.pending_dispatch
    audit = VerifySubstep.AUDIT_AND_WIKI
    if not active:
        cp.update(scope_base=base_sha, scope_sequence=cp.get("scope_sequence", 0) + 1)
    seq = cp["scope_sequence"]
    expected = ctx.store.results_dir / f"verifying_audit-scope-r{seq}.json"
    if cp["scope_base"] != base_sha or (active and (
        not state.dispatch_matches(state.state) or active.substep != audit or active.round_num != seq
        or active.result_path != str(expected)
    )):
        raise ValueError("清单补审基点或会话已变化，请 --reverify")
    if ctx.probe:
        ctx.probe.clear()
    outcome = ctx.dispatch_agent(state, state.state, audit, seq, human_decision=state.pending_human_decision)
    if isinstance(outcome, RunState):
        return outcome
    raw, path = outcome
    state.active_agent = None
    check_cycle_identity(state, cp)
    if git_ops.change_scope(wt, branch)[0] != base_sha:
        raise ValueError("清单补审基点已变化，请 --reverify")
    if raw.get("status") == "needs_human":
        reason = raw.get("needs_human_reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("清单补审缺少人工决定原因")
        state.pending_human_decision = None
        return _route(ctx, state, {"defects": []}, raw, str(path))
    if raw.get("status") != "passed":
        raise ValueError("清单补审未通过，请 resume 重试")
    state.ui_scope = require_scope(raw.get("ui_scope"), ctx.intake.acceptance_criteria, state.ui_scope_baseline)
    state.pending_human_decision = None
    cp.update(phase="verified")
    ctx.save_state(state)
    return None


def _preflight_code(ctx: StageContext, state: RunState, code: str) -> str:
    if state.active_agent and (state.paseo_workspace or isinstance(ctx.runner, PaseoRunner)):
        return "PASEO_DISPATCH_UNCERTAIN"
    return code


def _run(ctx: StageContext, state: RunState, cp: Doc, base: str) -> Doc | RunState:
    root = ctx.store.run_dir
    check_cycle_identity(state, cp)
    if not cp["required"]:
        raise ValueError("视觉验收与触发记录不符")
    if (state.active_agent or state.pending_dispatch) and cp["phase"] not in ("reviewing", "scope_audit"):
        raise ValueError("存在未匹配的视觉会话")
    if error := ui_capability_error(ctx.repo_cfg):
        code = _preflight_code(ctx, state, "UI_CAPABILITY_MISSING")
        return machine.escalate(state, code, error, [base])
    if cp["phase"] == "verified" and cp["attempt"] == 0:
        try:
            require_scope(state.ui_scope, ctx.intake.acceptance_criteria, state.ui_scope_baseline)
        except ValueError as exc:
            cp["phase"] = "scope_audit"
            return machine.escalate(state, "INVALID_STAGE_OUTPUT", f"{exc}，请 resume 只读补审清单", [base])
    if cp["phase"] == "scope_audit":
        paused = _repair_scope(ctx, state, cp)
        if paused:
            return paused
    if cp["phase"] == "approved":
        approved = _read(root, f"{base}/approved.json", cp["approved_sha256"])
        _check_files(root, approved["batch"])
        return approved

    folder = f"{base}/a{cp['attempt']}"
    request, kept = _request(ctx, state, cp, base)
    if (cp["phase"] == "verified" and cp["attempt"] == 0
            and "scope_base" in cp and cp["scope_base"] != request["base_sha"]):
        cp["phase"] = "scope_audit"
        raise ValueError("清单补审基点已变化，请 resume 重新补审")
    if cp["phase"] == "reserved":
        raise ValueError("采集命令结果未知，禁止重放，请 --reverify")
    if cp["phase"] != "verified" and cp["request_sha256"] != digest(request):
        raise ValueError("验收请求上下文已变化，请 --reverify")

    def recorded() -> None:
        cp.update(phase="captured", output_sha256=output_digest(root, folder, request))
        ctx.save_state(state)

    if cp["phase"] in ("verified", "captured"):
        if cp["phase"] == "verified":
            context = digest(dict(argv=ctx.repo_cfg.commands["ui_evidence"], base_sha=request["base_sha"],
                                  criteria=request["criteria"], changed_files=request["changed_files"]))
            if cp["attempt"] and (context != cp["context_sha256"] or not ctx.repo_cfg.ui_evidence.supports_retake):
                raise ValueError("补拍入口、能力或验收上下文已变化，请 --reverify")
            cp.update(phase="reserved", request_sha256=digest(request), context_sha256=context)
            ctx.save_state(state)
            batch = capture(ctx, state, request, root / folder, on_success=recorded)
        else:
            batch = register(ctx, state, request, root / folder)
        _merge(batch, request, kept)
        ui_store.write_json(root, f"{folder}/batch.json", batch)
        cp.update(phase="ready", batch_sha256=batch["batch_sha256"], batch_digest=digest(batch))
        ctx.save_state(state)
    batch = _read(root, f"{folder}/batch.json", cp["batch_digest"])
    _check_files(root, batch)
    scope = request["scope"]
    if batch["files"]:
        review = _review(ctx, state, cp, folder, request, batch)
        if isinstance(review, RunState):
            return review
        check_cycle_identity(state, cp)
        _check_files(root, batch)
        result = evaluate(scope, batch["plan"], batch, review)
    else:
        review = {}
        result = dict(outcome="gap", gaps=batch["gaps"], approved=[], additions=[])
    additions = result["additions"]
    if additions:
        sources = {a["source"] for a in additions}
        updated = dict(items=scope["items"] + additions,
                       non_visual=[n for n in scope["non_visual"] if n["source"] not in sources])
        state.ui_scope = require_scope(updated, ctx.intake.acceptance_criteria, scope)
        cp["expanded_scope_sha256"] = digest(state.ui_scope)
        ctx.save_state(state)
    if result["outcome"] in ("needs_human", "defect"):
        if result["outcome"] == "needs_human":
            cp["phase"] = "ready"
        return _route(ctx, state, result, review, str(root / cp["review_ref"]))
    if result["outcome"] == "approved":
        approved = {k: cp[k] for k in ("schema_version", "run_id", "head_sha", "tree_sha", "cycle", "attempt",
                                      "batch_sha256", "review_ref", "review_sha256")}
        files = [dict(f, order=n, review_ref=cp["review_ref"]) for n, f in enumerate(batch["files"])]
        approved.update(scope=scope, batch=batch, base_sha=request["base_sha"], files=files,
                        items=review["items"], review=review)
        ui_store.write_json(root, f"{base}/approved.json", approved)
        cp.update(phase="approved", approved_sha256=digest(approved))
        ctx.save_state(state)
        return approved

    if cp["attempt"] or not ctx.repo_cfg.ui_evidence.supports_retake:
        missing = [str(_slot(g)) for g in result["gaps"]] + [a["id"] for a in additions]
        return machine.escalate(state, "UI_EVIDENCE_INCOMPLETE", f"缺少 UI 证据 {missing}，请 --reverify", [folder])
    targets = dict(gaps=result["gaps"], prior_plan=batch["plan"],
                   prior_plan_sha256=batch["plan_sha256"], additions=additions)
    retake = dict(targets=targets, kept=result["approved"])
    ui_store.write_json(root, f"{folder}/retake.json", retake)
    cp.pop("expanded_scope_sha256", None)
    cp.update(phase="verified", attempt=1, retake_sha256=digest(retake))
    ctx.save_state(state)
    return _run(ctx, state, cp, base)


def check_ui(ctx: StageContext, state: RunState) -> Doc | RunState:
    base = "ui"
    try:
        if state.ui_checkpoint is None and state.state == State.VERIFYING:
            begin_cycle(ctx, state, state.commit_message or "", required=True)
        cp = state.ui_checkpoint
        if cp is None:
            raise ValueError("缺少验收周期")
        base = f"ui/{cp['head_sha']}/{cp['cycle']}"
        return _run(ctx, state, cp, base)
    except (OSError, git_ops.GitError, ValueError, KeyError, TypeError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "UI 文件、检查点或 Git 身份无效"
        code = _preflight_code(ctx, state, "INVALID_STAGE_OUTPUT")
        return machine.escalate(state, code, reason, [base])
