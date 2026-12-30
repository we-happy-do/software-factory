"""L4 background orchestration engine: loop, crash-safe agent dispatch, abort, and reports."""

from __future__ import annotations

import contextlib
import threading
import time
import traceback
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory.context_pack import render_stage_brief, stage_config_key
from factory.csr_bridge import CSRVerificationError, evaluate_csr_review, parse_csr_resolve_result
from factory.engine_concurrency import (
    finalize_interrupted_phase_wait,
    record_baseline_rereview,
    record_conflict_escalation,
    record_queued_wait,
    resolve_engine_phase_locks,
)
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
from factory.git_ops import GitError, cleanup_worktree, current_head_sha, working_tree_fingerprint
from factory.machine import (
    escalate,
    on_aborted,
    on_ci_fix_done,
    on_implementing_done,
    on_local_fix_done,
    on_planning_done,
    on_resolve_done,
    on_review_done,
    start_planning,
)
from factory.models import (
    ActiveAgentRef,
    AgentLaunchSpec,
    AgentStatus,
    IntakeSpec,
    RepoConfig,
    RunState,
    StageResult,
)
from factory.phase_locks import PhaseLockManager
from factory.queue_scheduler import activate_queued_resume
from factory.reporting import (
    finalize_run_reports_and_notify,
    notify_paseo_caller,
    wait_for_agent_with_heartbeat,
)
from factory.runner.base import AgentRunner, RunnerError
from factory.scm.base import SCMAdapter
from factory.states import PAUSED_STATES, TERMINAL_STATES, State, VerifySubstep
from factory.store import RunStore, StoreCorruptionError

_RUNNING_AGENT_STATUSES: frozenset[str] = frozenset(
    {"running", "queued", "starting", "pending", "in_progress", "active", "busy"}
)
_FAILED_AGENT_STATUSES: frozenset[str] = frozenset({"error", "failed", "crashed", "killed"})
_PASS_STATUSES: frozenset[str] = frozenset({"passed", "completed", "ok"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FactoryEngine:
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
        heartbeat_wait_fn: Callable[[threading.Event, float], bool] | None = None,
        queue_dir: Path | None = None,
        phase_locks: PhaseLockManager | None = None,
    ) -> None:
        self.store, self.repo_cfg, self.runner, self.scm = store, repo_cfg, runner, scm
        self.sleep_fn, self.sync_skills_script = sleep_fn, sync_skills_script
        self.clock_fn, self.heartbeat_wait_fn = clock_fn, heartbeat_wait_fn
        self.queue_dir = queue_dir
        self._archive_after_save: str | None = None
        self.phase_locks = resolve_engine_phase_locks(repo_cfg, queue_dir=queue_dir, phase_locks=phase_locks)

    def _wait_for_stage_agent(
        self,
        *,
        agent_id: str,
        timeout_sec: int,
        intake: IntakeSpec,
        state: RunState,
        stage: State,
        substep: VerifySubstep | None,
        round_num: int,
    ) -> AgentStatus:
        return wait_for_agent_with_heartbeat(
            agent_id=agent_id, timeout_sec=timeout_sec, store=self.store, repo_cfg=self.repo_cfg,
            intake=intake, state=state, runner=self.runner, stage=stage, substep=substep,
            round_num=round_num, clock_fn=self.clock_fn, wait_fn=self.heartbeat_wait_fn,
        )

    def _save_state(self, state: RunState) -> None:
        state.updated_at = _utc_now_iso()
        self.store.save_state(state)

    def _capture_agent_logs(self, agent_id: str, log_name: str) -> Path:
        try:
            content = self.runner.logs(agent_id, tail=40)
        except RunnerError as exc:
            content = f"[factory:engine] Failed to retrieve logs for {agent_id}: {exc}\n"
        return self.store.write_log(log_name, content)

    def _resolve_runner_params(
        self, intake: IntakeSpec, stage_key: str
    ) -> tuple[str, str | None, str | None, str | None, int]:
        rcfg = self.repo_cfg.runner
        override = rcfg.stage_overrides.get(stage_key, {})
        provider = str(intake.overrides.provider or override.get("provider") or rcfg.default_provider)
        model = override.get("model") or rcfg.default_model
        thinking = override.get("thinking") or rcfg.default_thinking
        mode = override.get("mode") or rcfg.provider_modes.get(provider)
        timeout_sec = int(override.get("timeout_sec") or rcfg.stage_timeout_sec)
        return provider, model, thinking, mode, timeout_sec

    def _dispatch_stage_agent(
        self,
        intake: IntakeSpec,
        state: RunState,
        stage: State,
        substep: VerifySubstep | None,
        round_num: int,
        *,
        failure_summary: str | None = None,
        human_decision: str | None = None,
        extra_prompt_note: str | None = None,
        validator: Callable[[dict[str, Any], Path], Any] | None = None,
        validation_error_code: str = "INVALID_STAGE_OUTPUT",
        on_launch: Callable[[], None] | None = None,
    ) -> tuple[Any, Path] | RunState:
        """Two-step crash-safe agent dispatch: inspect active_agent -> launch/persist -> wait."""
        stage_key = stage_config_key(stage, substep)
        stem = f"{stage_key}-r{round_num}"
        brief_path = self.store.prompts_dir / f"{stem}-brief.md"
        result_path = self.store.results_dir / f"{stem}.json"
        provider, model, thinking, mode, timeout_sec = self._resolve_runner_params(intake, stage_key)

        def _wait(aid: str) -> AgentStatus:
            return self._wait_for_stage_agent(
                agent_id=aid, timeout_sec=timeout_sec, intake=intake, state=state,
                stage=stage, substep=substep, round_num=round_num,
            )

        active = state.active_agent
        reusing = (
            active is not None
            and active.state == stage
            and active.substep == substep
            and active.round_num == round_num
        )
        if reusing and active is not None:
            agent_id = active.agent_id
            effective_result_path = Path(active.result_path) if active.result_path else result_path
            try:
                inspected = self.runner.inspect(agent_id)
                wait_status = _wait(agent_id) if inspected.status.strip().lower() in _RUNNING_AGENT_STATUSES else inspected
            except RunnerError as exc:
                with contextlib.suppress(RunnerError):
                    self.runner.stop(agent_id)
                ev = [str(brief_path)] if brief_path.is_file() else []
                return escalate(state, exc.code, f"Stage {stage_key} (agent={agent_id}) failed: {exc}", ev)
        else:
            effective_result_path = result_path
            brief_text = render_stage_brief(
                stage=stage, substep=substep, intake=intake, state=state, repo_cfg=self.repo_cfg,
                result_path=str(effective_result_path), failure_summary=failure_summary, human_decision=human_decision,
            )
            if extra_prompt_note:
                brief_text = f"{brief_text}\n{extra_prompt_note}\n"
            brief_path.parent.mkdir(parents=True, exist_ok=True)
            brief_path.write_text(brief_text, encoding="utf-8")
            with contextlib.suppress(OSError):
                if effective_result_path.exists():
                    effective_result_path.unlink()

            stage_label = f"{stage.value}/{substep.value}" if substep else stage.value
            spec = AgentLaunchSpec(
                cwd=str(state.worktree_path or self.repo_cfg.root),
                prompt=brief_text,
                title=f"[factory:{self.repo_cfg.name}] {stage_label} r{round_num}",
                provider=provider, model=model, thinking=thinking, mode=mode,
                labels={"factory_run": intake.run_id, "factory_stage": stage_key, "factory_round": str(round_num)},
                timeout_sec=timeout_sec, origin_agent_id=state.origin_agent_id,
            )
            try:
                agent_id = self.runner.launch(spec)
            except RunnerError as exc:
                return escalate(state, exc.code, str(exc), [str(brief_path)])

            state.active_agent = ActiveAgentRef(
                agent_id=agent_id, state=stage, substep=substep, round_num=round_num,
                provider=provider, result_path=str(effective_result_path), launched_at=_utc_now_iso(),
            )
            if on_launch is not None:
                on_launch()
            self._save_state(state)
            try:
                wait_status = _wait(agent_id)
            except RunnerError as exc:
                with contextlib.suppress(RunnerError):
                    self.runner.stop(agent_id)
                return escalate(state, exc.code, f"Stage {stage_key} (agent={agent_id}) failed: {exc}", [str(brief_path)])

        settled = wait_status.status.strip().lower()
        if settled == "timeout":
            with contextlib.suppress(RunnerError):
                self.runner.stop(agent_id)
            log_path = self._capture_agent_logs(agent_id, f"{stem}-timeout.log")
            return escalate(state, "STAGE_TIMEOUT", f"Stage {stage_key} (agent={agent_id}) timed out after {timeout_sec}s", [str(log_path)])

        if not effective_result_path.is_file():
            log_path = self._capture_agent_logs(agent_id, f"{stem}-invalid-output.log")
            extra = f" (agent status={wait_status.status!r})" if settled in _FAILED_AGENT_STATUSES else ""
            return escalate(state, "INVALID_STAGE_OUTPUT", f"Agent {agent_id} finished without writing {effective_result_path}{extra}", [str(log_path)])

        try:
            raw_result = RunStore.read_json_strict(effective_result_path)
        except (OSError, StoreCorruptionError) as exc:
            log_path = self._capture_agent_logs(agent_id, f"{stem}-invalid-output.log")
            return escalate(state, "INVALID_STAGE_OUTPUT", f"Invalid JSON in {effective_result_path}: {exc}", [str(log_path), str(effective_result_path)])

        payload: Any = raw_result
        if validator is not None:
            try:
                payload = validator(raw_result, effective_result_path)
            except (ValueError, TypeError, KeyError, OSError, StoreCorruptionError, CSRVerificationError) as exc:
                log_path = self._capture_agent_logs(agent_id, f"{stem}-invalid-output.log")
                return escalate(state, validation_error_code, str(exc), [str(log_path), str(effective_result_path)])

        # A valid result can still pause the run or send a failed audit back for rework.
        passed = not isinstance(payload, StageResult) or payload.status.strip().lower() in _PASS_STATUSES
        finished = settled in {"idle", "completed", "closed"} and wait_status.exit_code in (None, 0)
        if self.repo_cfg.runner.archive_agent_on_done and passed and finished:
            self._archive_after_save = agent_id
        return payload, effective_result_path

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
            status=parsed.status, needs_human_reason=parsed.needs_human_reason or parsed.summary, evidence_paths=[str(res_path)],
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
        if not reusing_active and state.pr_number is not None:
            guard_esc = check_pr_before_review(self.scm, wt, state, sleep_fn=self.sleep_fn)
            if guard_esc is not None:
                if guard_esc.escalation and guard_esc.escalation.code == "MERGE_CONFLICT":
                    record_conflict_escalation(guard_esc, key=f"pre_review:{state.pr_number}:{state.head_sha or ''}")
                return guard_esc

        def _validate_review(raw: dict[str, Any], res_path: Path) -> tuple[Any, Path]:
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
            return outcome, final_p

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
        (outcome, final_p), res_path = res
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

    def run_until_pause(self) -> RunState:
        """Acquire exclusive lock and advance state machine until MERGED/WAITING_HUMAN/ESCALATED/ABORTED."""
        with self.store.acquire_lock():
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
                save_state=self._save_state, phase_locks=self.phase_locks,
            )
            while state.state not in PAUSED_STATES and state.state not in TERMINAL_STATES:
                prev_state = state.state
                self._archive_after_save = None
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
                self._save_state(state)
                if self._archive_after_save and state.state not in PAUSED_STATES:
                    with contextlib.suppress(RunnerError):
                        self.runner.archive(self._archive_after_save)
                if prev_state == State.PR_OPENING and state.state == State.REVIEWING and state.pr_url:
                    notify_paseo_caller(
                        "PR_OPENED",
                        store=self.store,
                        repo_cfg=self.repo_cfg,
                        intake=intake,
                        state=state,
                        runner=self.runner,
                    )
            finalize_run_reports_and_notify(self.store, self.repo_cfg, intake, state, self.runner)
            return state

    def abort(self, reason: str = "aborted by user") -> RunState:
        """Stop active agent, transition to ABORTED, and clean up factory-created worktree."""
        with self.store.acquire_lock():
            state = self.store.load_state()
            if state.state == State.ABORTED:
                return state
            if state.active_agent is not None:
                try:
                    self.runner.stop(state.active_agent.agent_id)
                except RunnerError as exc:
                    self.store.write_log("abort.log", f"Failed stopping agent: {exc}\n")
            finalize_interrupted_phase_wait(
                state, now_iso=_utc_now_iso(), max_pre_verify_wait_sec=self.repo_cfg.queue.pre_verify_merge_wait_sec,
            )
            aborted = on_aborted(state, reason=reason)
            aborted.phase_wait = None
            self._save_state(aborted)
            if aborted.worktree_path and aborted.created_worktree_by_factory:
                try:
                    cleanup_worktree(Path(self.repo_cfg.root), Path(aborted.worktree_path), created_by_factory=True)
                except GitError as exc:
                    self.store.write_log("abort.log", f"Failed cleaning worktree: {exc}\n")
            return aborted
