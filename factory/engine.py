"""L4 background orchestration engine: loop, crash-safe agent dispatch, abort, and reports."""

from __future__ import annotations

import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory.csr_bridge import (
    CSRVerificationError,
    evaluate_csr_review,
    parse_csr_resolve_result,
)
from factory.engine_cleanup import abort_locked
from factory.engine_concurrency import (
    finalize_interrupted_phase_wait,
    record_baseline_rereview,
    record_conflict_escalation,
    record_queued_wait,
    resolve_engine_phase_locks,
)
from factory.engine_dispatch import StageDispatcher, _utc_now_iso
from factory.engine_helpers import check_pr_before_review
from factory.engine_stages import (
    StageContext,
    handle_ci_waiting,
    handle_merging,
    handle_pr_opening,
    handle_reverifying,
    handle_verifying,
    handle_workspace_ready,
    stage_attempt_num,
)
from factory.execution_probe import ExecutionProbe, operation
from factory.git_ops import current_head_sha, working_tree_fingerprint
from factory.machine import (
    escalate,
    on_ci_fix_done,
    on_implementing_done,
    on_local_fix_done,
    on_planning_done,
    on_resolve_done,
    on_review_done,
    start_planning,
)
from factory.models import (
    IntakeSpec,
    RepoConfig,
    RunState,
    StageResult,
)
from factory.phase_locks import PhaseLockManager
from factory.progress_dispatch import ProgressDispatch
from factory.queue_scheduler import activate_queued_resume
from factory.reporting import finalize_run_reports_and_notify, log_notify_error
from factory.runner.base import AgentRunner
from factory.scm.base import SCMAdapter
from factory.stage_archive import decide_archives, reconcile_archives
from factory.states import PAUSED_STATES, TERMINAL_STATES, State
from factory.store import RunStore

_PASS_STATUSES: frozenset[str] = frozenset({"passed", "completed", "ok"})


class FactoryEngine(StageDispatcher):
    """Deterministic L4 background orchestration loop with crash-safe agent dispatch."""

    def __init__(
        self,
        store: RunStore,
        repo_cfg: RepoConfig,
        runner: AgentRunner,
        scm: SCMAdapter,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        sync_skills_script: Path | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        queue_dir: Path | None = None,
        phase_locks: PhaseLockManager | None = None,
    ) -> None:
        self.store, self.repo_cfg, self.runner, self.scm = store, repo_cfg, runner, scm
        self.sleep_fn, self.sync_skills_script = sleep_fn, sync_skills_script
        self.clock_fn = clock_fn
        self.probe = ExecutionProbe(store)
        self.queue_dir = queue_dir
        self.phase_locks = resolve_engine_phase_locks(repo_cfg, queue_dir=queue_dir, phase_locks=phase_locks)

    def _run_stage_result(
        self, intake: IntakeSpec, state: RunState, stage: State, **kw: Any
    ) -> tuple[StageResult, Path] | RunState:
        return self._dispatch_stage_agent(
            intake, state, stage, None, stage_attempt_num(state, stage),
            validator=lambda raw, _: StageResult.from_dict(raw), **kw,
        )

    def _handle_planning(self, intake: IntakeSpec, state: RunState) -> RunState:
        out = self._run_stage_result(intake, state, State.PLANNING, human_decision=state.pending_human_decision)
        if isinstance(out, RunState):
            return out
        parsed, res_path = out
        norm_status = parsed.status.strip().lower()
        if norm_status == "needs_human":
            return on_planning_done(
                state, status=norm_status,
                needs_human_reason=parsed.needs_human_reason or parsed.summary,
                evidence_paths=[str(res_path)],
            )
        if norm_status not in _PASS_STATUSES:
            return escalate(state, "PLANNING_FAILED", parsed.summary or f"PLANNING status={parsed.status!r}", [str(res_path)])
        return on_planning_done(
            state, commit_message=parsed.commit_message, fallback_scope=self.repo_cfg.name,
            fallback_title=intake.title, tree_fp=working_tree_fingerprint(Path(state.worktree_path or self.repo_cfg.root)),
        )

    def _handle_implementing(self, intake: IntakeSpec, state: RunState) -> RunState:
        out = self._run_stage_result(
            intake, state, State.IMPLEMENTING,
            failure_summary=state.last_error_summary, human_decision=state.pending_human_decision,
        )
        if isinstance(out, RunState):
            return out
        parsed, res_path = out
        return on_implementing_done(
            state, tree_fp=working_tree_fingerprint(Path(state.worktree_path or self.repo_cfg.root)),
            status=parsed.status, needs_human_reason=parsed.needs_human_reason or parsed.summary,
            evidence_paths=[str(res_path)], repo_cfg=self.repo_cfg, failure_summary=parsed.summary,
            ui_touched=intake.ui_touched,
        )

    def _handle_reviewing(self, intake: IntakeSpec, state: RunState) -> RunState:
        wt = Path(state.worktree_path or self.repo_cfg.root)
        round_num = stage_attempt_num(state, State.REVIEWING)
        active = state.active_agent
        reusing_active = (
            active is not None
            and active.state == State.REVIEWING
            and active.substep is None
            and active.round_num == round_num
        )
        if not reusing_active and not state.pending_dispatch and state.pr_number is not None:
            with operation(self.probe, state, "pre_review"):
                guard_esc = check_pr_before_review(self.scm, wt, state, sleep_fn=self.sleep_fn)
            if guard_esc is not None:
                if guard_esc.escalation and guard_esc.escalation.code == "MERGE_CONFLICT":
                    record_conflict_escalation(guard_esc, key=f"pre_review:{state.pr_number}:{state.head_sha or ''}")
                return guard_esc

        def _validate_review(raw: dict[str, Any], res_path: Path) -> tuple[Any, Path | None, str | None]:
            if isinstance(raw.get("status"), str) and raw["status"].strip().lower() == "needs_human":
                reason = raw.get("needs_human_reason") or raw.get("summary") or "REVIEWING stage requested human decision"
                return None, None, str(reason).strip() or "REVIEWING stage requested human decision"
            final_raw, csr_dir_raw = raw.get("final_json_path"), raw.get("csr_run_dir")
            if not isinstance(final_raw, str) or not final_raw.strip():
                raise CSRVerificationError(f"REVIEWING missing final_json_path: {res_path}")
            final_p = (Path(final_raw) if Path(final_raw).is_absolute() else (wt / final_raw)).resolve()
            csr_dir = Path(csr_dir_raw) if isinstance(csr_dir_raw, str) and csr_dir_raw.strip() else final_p.parent
            csr_dir = (csr_dir if csr_dir.is_absolute() else (wt / csr_dir)).resolve()
            if not final_p.is_relative_to(csr_dir):
                raise CSRVerificationError(
                    f"CSR final_json_path {final_p} is outside csr_run_dir {csr_dir}"
                )
            preflight_p = csr_dir / "preflight.json"
            outcome = evaluate_csr_review(
                raw, RunStore.read_json_strict(preflight_p), RunStore.read_json_strict(final_p),
                expected_head_sha=state.head_sha or current_head_sha(wt),
            )
            return outcome, final_p, None

        rereview_cb = (
            (lambda: record_baseline_rereview(state, head_sha=state.head_sha or current_head_sha(wt)))
            if state.concurrency_metrics.awaiting_baseline_rereview
            else None
        )
        res = self._dispatch_stage_agent(
            intake, state, State.REVIEWING, None, round_num,
            human_decision=state.pending_human_decision,
            validator=_validate_review, validation_error_code="CSR_VERIFICATION_FAILED",
            on_launch=rereview_cb,
        )
        if isinstance(res, RunState):
            return res
        (outcome, final_p, needs_human_reason), res_path = res
        if needs_human_reason is not None:
            return on_review_done(
                state, None, self.repo_cfg,
                needs_human_reason=needs_human_reason, evidence_paths=[str(res_path)],
            )
        return on_review_done(state, outcome, self.repo_cfg, evidence_paths=[str(res_path), str(final_p)])

    def _handle_resolving(self, intake: IntakeSpec, state: RunState) -> RunState:
        wt = Path(state.worktree_path or self.repo_cfg.root)
        if state.last_stage_tree_fp is None:
            state.last_stage_tree_fp = working_tree_fingerprint(wt)
            self._save_state(state)
        res = self._dispatch_stage_agent(
            intake, state, State.RESOLVING, None, stage_attempt_num(state, State.RESOLVING),
            failure_summary=state.last_error_summary, human_decision=state.pending_human_decision,
            validator=lambda raw, _: parse_csr_resolve_result(raw),
        )
        if isinstance(res, RunState):
            return res
        outcome, res_path = res
        return on_resolve_done(state, outcome, working_tree_fingerprint(wt), self.repo_cfg, evidence_paths=[str(res_path)])

    def _handle_fix_stage(self, intake: IntakeSpec, state: RunState, *, is_ci: bool) -> RunState:
        stage = State.CI_FIXING if is_ci else State.LOCAL_FIXING
        out = self._run_stage_result(
            intake, state, stage,
            failure_summary=state.last_error_summary, human_decision=state.pending_human_decision,
        )
        if isinstance(out, RunState):
            return out
        parsed, res_path = out
        fn = on_ci_fix_done if is_ci else on_local_fix_done
        return fn(
            state, tree_fp=working_tree_fingerprint(Path(state.worktree_path or self.repo_cfg.root)),
            status=parsed.status, needs_human_reason=parsed.needs_human_reason or parsed.summary, evidence_paths=[str(res_path)],
        )

    def _step(self, ctx: StageContext, state: RunState) -> RunState:
        st = state.state
        blocked = self._guard_dispatch(state)
        if blocked:
            return blocked
        if st == State.QUEUED:
            record_queued_wait(state, now_iso=_utc_now_iso())
            return (
                activate_queued_resume(state)
                if state.resume_target_state is not None
                else handle_workspace_ready(ctx, state)
            )
        if st == State.DESIGN_FROZEN:
            return handle_workspace_ready(ctx, state)
        if st == State.WORKSPACE_READY:
            return start_planning(state)
        if st == State.PLANNING:
            return self._handle_planning(ctx.intake, state)
        if st == State.IMPLEMENTING:
            return self._handle_implementing(ctx.intake, state)
        if st == State.VERIFYING:
            return handle_verifying(ctx, state)
        if st == State.PR_OPENING:
            return handle_pr_opening(ctx, state)
        if st == State.REVIEWING:
            return self._handle_reviewing(ctx.intake, state)
        if st == State.RESOLVING:
            return self._handle_resolving(ctx.intake, state)
        if st == State.LOCAL_FIXING:
            return self._handle_fix_stage(ctx.intake, state, is_ci=False)
        if st == State.REVERIFYING:
            return handle_reverifying(ctx, state)
        if st == State.CI_WAITING:
            return handle_ci_waiting(ctx, state)
        if st == State.CI_FIXING:
            return self._handle_fix_stage(ctx.intake, state, is_ci=True)
        if st == State.MERGING:
            return handle_merging(ctx, state)
        raise ValueError(f"FactoryEngine cannot run in foreground state {st.value}; freeze design first")

    def _finalize(self, intake: IntakeSpec, state: RunState) -> None:
        finalize_run_reports_and_notify(self.store, self.repo_cfg, intake, state, self.runner)

    def run_until_pause(self) -> RunState:
        """Acquire exclusive lock and advance state machine until MERGED/WAITING_HUMAN/ESCALATED/ABORTED."""
        with self.store.acquire_lock():
            self.probe.clear()
            intake = self.store.load_intake()
            state = self.store.load_state()
            if state.phase_wait and state.phase_wait.kind in {"WAITING_GROUP_LOCK", "WAITING_VERIFY_SLOT"}:
                finalize_interrupted_phase_wait(
                    state, now_iso=_utc_now_iso(), max_pre_verify_wait_sec=self.repo_cfg.queue.pre_verify_merge_wait_sec,
                )
                self._save_state(state)
            if state.state in {State.INTAKE, State.DESIGNING}:
                raise ValueError(f"FactoryEngine cannot run in foreground state {state.state.value}")
            ctx = StageContext(
                store=self.store, repo_cfg=self.repo_cfg, intake=intake, runner=self.runner, scm=self.scm,
                sleep_fn=self.sleep_fn, clock_fn=self.clock_fn, sync_skills_script=self.sync_skills_script,
                dispatch_agent=lambda st, stage, sub, r, **kw: self._dispatch_stage_agent(intake, st, stage, sub, r, **kw),
                save_state=self._save_state, phase_locks=self.phase_locks, probe=self.probe,
            )
            try:
                dispatch = ProgressDispatch(self.store, self.repo_cfg, intake, self.runner)
            except Exception as exc:
                log_notify_error(self.store, "PROGRESS", state.caller_agent_id or "", exc)
                dispatch = None
            try:
                if dispatch is not None:
                    self.probe.observer = dispatch.observe
                    self.probe.invalidate = dispatch.invalidate
                last = state.history[-1] if state.history else None
                if (dispatch is not None and not state.active_agent
                        and isinstance(last, dict) and last.get("event") == "resume"):
                    dispatch.submit(state)
                if state.state not in TERMINAL_STATES:
                    reconcile_archives(self.store, self.repo_cfg, state, self.runner)
                while state.state not in PAUSED_STATES and state.state not in TERMINAL_STATES:
                    prev_state, size = state.state, len(state.history)
                    try:
                        state = self._step(ctx, state)
                    except Exception as exc:
                        tb_text = (
                            f"[{_utc_now_iso()}] state={state.state.value} "
                            f"error={type(exc).__name__}: {exc}\n"
                            f"{traceback.format_exc()}"
                        )
                        try:
                            log_path = self.store.write_log("runtime-error.log", tb_text)
                            evidence = [str(log_path)]
                        except OSError:
                            evidence = [str(self.store.logs_dir)]
                        state = escalate(
                            state,
                            "RUNTIME_ERROR",
                            f"Unhandled {type(exc).__name__} in {state.state.value}: {exc}",
                            evidence,
                        )
                    self.probe.clear()
                    decide_archives(state, prev_state, size)
                    self._save_state(state)
                    if state.state not in TERMINAL_STATES:
                        reconcile_archives(self.store, self.repo_cfg, state, self.runner)
                    if (dispatch is not None and state.state != prev_state and state.state not in PAUSED_STATES
                            and state.state not in TERMINAL_STATES and len(state.history) > size):
                        last = state.history[-1]
                        if isinstance(last, dict) and last.get("from") == prev_state and last.get("to") == state.state:
                            dispatch.submit(state)
            finally:
                self.probe.clear()
                if dispatch is not None:
                    self.probe.observer = self.probe.invalidate = None
                    dispatch.close()
            self._finalize(intake, state)
            return state

    def abort(self, reason: str = "aborted by user") -> RunState:
        """Stop active agent, transition to ABORTED, and clean up factory-created worktree."""
        with self.store.acquire_lock():
            return abort_locked(self.store, self.repo_cfg, self.runner, reason)[0]
