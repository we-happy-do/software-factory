"""Crash-safe stage dispatch and reconciliation under the worker lock."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory.context_pack import render_stage_brief, stage_config_key
from factory.csr_bridge import CSRVerificationError
from factory.engine_helpers import dispatch_round
from factory.engine_workspace import (
    DISPATCH_RECOVERY as _RECOVERY,
)
from factory.engine_workspace import (
    DISPATCH_UNCERTAIN as _UNCERTAIN,
)
from factory.engine_workspace import (
    FAILED_AGENT_STATUSES as _FAILED_AGENT_STATUSES,
)
from factory.engine_workspace import (
    RUNNING_AGENT_STATUSES as _RUNNING_AGENT_STATUSES,
)
from factory.engine_workspace import (
    SETTLED_AGENT_STATUSES as _SETTLED,
)
from factory.engine_workspace import (
    check_agent_inspection as _check_inspection,
)
from factory.engine_workspace import (
    check_resume_checkout,
    ensure_workspace,
    verify_binding,
    verify_cleanup_binding,
)
from factory.engine_workspace import (
    uncertain_dispatch as _uncertain,
)
from factory.execution_probe import ExecutionProbe
from factory.machine import escalate
from factory.models import (
    ActiveAgentRef,
    AgentLaunchSpec,
    AgentStatus,
    IntakeSpec,
    PendingDispatch,
    RepoConfig,
    RunState,
)
from factory.review_budget import effective_budget_limit
from factory.runner.base import AgentRunner, RunnerError
from factory.runner.paseo import PaseoRunner
from factory.runner.paseo_payloads import check_activity, check_inspect_fields
from factory.states import State, VerifySubstep
from factory.store import RunStore, StoreCorruptionError

_FINAL_BUDGET_STAGE_COUNTERS: dict[str, tuple[str, str]] = {
    "implementing": ("dev_fix_rounds", "max_dev_fix_rounds"),
    "local_fixing": ("local_fix_rounds", "max_local_fix_rounds"),
    "ci_fixing": ("ci_fix_rounds", "max_ci_fix_rounds"),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _labels(run_id: str, stage: State, substep: VerifySubstep | None, number: int) -> dict[str, str]:
    return {"factory_run": run_id, "factory_stage": stage_config_key(stage, substep), "factory_round": str(number)}


def _inspect(runner: AgentRunner, aid: str) -> AgentStatus:
    inspected = runner.inspect(aid)
    return replace(inspected, observed_at=datetime.now(timezone.utc).isoformat())


def _has_valid_result_json(result_path: str) -> bool:
    if not result_path:
        return False
    path = Path(result_path)
    if not path.is_file():
        return False
    try:
        RunStore.read_json_strict(path)
        return True
    except (OSError, ValueError, StoreCorruptionError):
        return False


def _reconcile(state: RunState, runner: PaseoRunner, *, settled: bool = False, stopping: bool = False) -> tuple[ActiveAgentRef, AgentStatus]:
    active, pending, binding = state.active_agent, state.pending_dispatch, state.paseo_workspace
    if not binding or not binding.workspace_id or bool(active) == bool(pending):
        raise _uncertain(state)
    if pending and pending.receipt_conflict:
        raise _uncertain(state)
    try:
        agents = runner.list_agents()
        if pending:
            matches = [a for a in agents if pending.token and a.labels.get("factory_dispatch") == pending.token]
            if len(matches) == 1 and pending.receipt_agent_id and matches[0].id != pending.receipt_agent_id:
                pending.receipt_conflict = "agent_id"
                raise _uncertain(state)
            if len(matches) != 1 or matches[0].id in binding.agent_ids:
                raise _uncertain(state)
            active = ActiveAgentRef(matches[0].id, pending.stage, pending.substep, pending.round_num,
                                    pending.provider, pending.result_path, _utc_now_iso())
        elif active and active.agent_id in binding.agent_ids:
            matches = [a for a in agents if a.id == active.agent_id]
            if len(matches) != 1:
                raise _uncertain(state)
            # Older bound references have only the full ID. Pin the verified label on next save.
            token = matches[0].labels.get("factory_dispatch")
            if (binding.dispatch_tokens.get(active.agent_id, token) != token
                    or (active.dispatch_token is not None and token != active.dispatch_token)):
                raise _uncertain(state)
            if not token or sum(a.labels.get("factory_dispatch") == token for a in agents) != 1:
                raise _uncertain(state)
        else:
            raise _uncertain(state)
        agent = matches[0]
        labels = _labels(state.run_id, active.state, active.substep, active.round_num)
        allow_background = (
            not stopping
            and agent.status.lower() in {"idle", "completed"}
            and _has_valid_result_json(active.result_path)
        )
        if (state.protects(agent.id) or (stopping and not agent.aliases_consistent)
                or agent.workspace_id != binding.workspace_id or agent.cwd != binding.path
                or (agent.background and not allow_background)
                or agent.status.lower() not in _RUNNING_AGENT_STATUSES | _SETTLED
                or not agent.labels.get("factory_dispatch") or not labels.items() <= agent.labels.items()):
            raise _uncertain(state)
        inspected = _inspect(runner, agent.id)
        _check_inspection(state, inspected, agent.id, agent.labels, allow_background=allow_background)
        if stopping:
            try:
                if inspected.status.lower() != agent.status.lower():
                    raise _uncertain(state)
                check_inspect_fields(agent, inspected.raw, stopping=True)
            except ValueError:
                raise _uncertain(state) from None
        if settled or (agent.background and allow_background):
            if agent.status.lower() not in _SETTLED or inspected.status.lower() != agent.status.lower():
                raise _uncertain(state)
            try:
                check_activity(agent, inspected.raw, archived=False, attention=False, allow_background=allow_background)
            except ValueError:
                raise _uncertain(state) from None
        active.dispatch_token = agent.labels["factory_dispatch"]
        return active, inspected
    except RunnerError:
        raise _uncertain(state) from None


def recover_dispatch(state: RunState, runner: AgentRunner) -> ActiveAgentRef | None:
    if not state.pending_dispatch and not state.active_agent:
        return None
    if state.paseo_workspace or state.pending_dispatch:
        if not isinstance(runner, PaseoRunner):
            raise _uncertain(state)
        return _reconcile(state, runner)[0]
    return state.active_agent


class StageDispatcher:
    """Stage execution shared by the engine's handlers."""

    store: RunStore
    repo_cfg: RepoConfig
    runner: AgentRunner
    probe: ExecutionProbe

    def _guard_dispatch(self, state: RunState) -> RunState | None:
        """Reject incompatible recovery before any stage side effects, including Git."""
        active, pending = state.active_agent, state.pending_dispatch
        if (state.paseo_workspace or pending) and not isinstance(self.runner, PaseoRunner):
            return escalate(state, _uncertain(state).code, _RECOVERY, [])
        try:
            check_resume_checkout(state, self.repo_cfg, paseo=isinstance(self.runner, PaseoRunner))
        except RunnerError as exc:
            return escalate(state, exc.code, str(exc), [])
        if not active and not pending:
            return None
        stage = state.resume_target_state if state.state == State.QUEUED else state.state
        if not state.dispatch_matches(stage):
            return escalate(state, _uncertain(state).code, _RECOVERY, [])
        return None

    def _save_state(self, state: RunState) -> None:
        state.updated_at = _utc_now_iso()
        self.store.save_state(state)
        self.probe.notify(state)

    def _capture_agent_logs(self, state: RunState, agent_id: str, log_name: str) -> Path:
        if self._legacy_paseo(state):
            return self.store.write_log(log_name, "Legacy Paseo session without binding. Check original result file.")
        try:
            content = self.runner.logs(agent_id, tail=40)
        except RunnerError as exc:
            content = f"[factory:engine] Failed to retrieve logs for {agent_id}: {exc}\n"
        return self.store.write_log(log_name, content)

    def _resolve_runner_params(
        self, intake: IntakeSpec, stage_key: str, *, state: RunState | None = None
    ) -> tuple[str, str | None, str | None, str | None, int]:
        rcfg = self.repo_cfg.runner
        override = rcfg.stage_overrides.get(stage_key, {})
        provider = str(intake.overrides.provider or override.get("provider") or rcfg.default_provider)
        model = override.get("model") or rcfg.default_model
        thinking = override.get("thinking") or rcfg.default_thinking
        if state is not None and stage_key in _FINAL_BUDGET_STAGE_COUNTERS:
            counter, max_attr = _FINAL_BUDGET_STAGE_COUNTERS[stage_key]
            used = int(getattr(state.budgets, counter))
            limit = effective_budget_limit(state, self.repo_cfg, counter, max_attr)
            if used > 0 and used >= limit and (thinking or "").strip().lower() != "high":
                thinking = "high"
        mode = override.get("mode") or rcfg.provider_modes.get(provider)
        timeout_sec = int(override.get("timeout_sec") or rcfg.stage_timeout_sec)
        return provider, model, thinking, mode, timeout_sec

    def _start(
        self, state: RunState, stage: State, substep: VerifySubstep | None,
        number: int, spec: AgentLaunchSpec, path: Path,
    ) -> tuple[ActiveAgentRef, AgentStatus | None]:
        runner = self.runner
        if not isinstance(runner, PaseoRunner):
            aid = runner.launch(spec)
            return ActiveAgentRef(aid, stage, substep, number, spec.provider, str(path), _utc_now_iso()), None

        token = uuid.uuid4().hex
        spec.labels["factory_dispatch"] = token
        pending = PendingDispatch(token, stage, substep, number, spec.provider, str(path))
        state.pending_dispatch = pending
        self._save_state(state)

        attempted = False

        def preflight() -> str | None:
            nonlocal attempted
            verify_binding(state, self.repo_cfg, runner)
            matches = []
            if attempted:
                try:
                    matches = [a.id for a in runner.list_agents() if a.labels.get("factory_dispatch") == token]
                except RunnerError:
                    raise RunnerError("Cannot verify retry inventory", code="PASEO_RETRY_UNCERTAIN") from None
                if len(matches) > 1:
                    raise RunnerError("Duplicate dispatch token", code="PASEO_RETRY_UNCERTAIN")
            check_resume_checkout(state, self.repo_cfg, paseo=True)
            if matches:
                return matches[0]
            self.probe.record(state, "starting")
            attempted = True
            return None

        try:
            self.probe.record(state, "provider_lock")
            receipt = runner.launch(spec, before_attempt=preflight)
        except RunnerError as exc:
            if not attempted and exc.code == "RUNNER_UNAVAILABLE":
                state.pending_dispatch = None
                self._save_state(state)
                raise
            if exc.code == "PASEO_RETRY_UNCERTAIN":
                raise _uncertain(state) from None
            if exc.code == "PASEO_LAUNCH_REJECTED":
                try:
                    created = any(a.labels.get("factory_dispatch") == token for a in runner.list_agents())
                except RunnerError:
                    raise _uncertain(state) from None
                if not created:
                    state.pending_dispatch = None
                    self._save_state(state)
                    raise RunnerError(str(exc), code="RUNNER_UNAVAILABLE") from None
            if exc.code in {"PASEO_BINDING_INVALID", "INVALID_LAUNCH_SPEC"}:
                if not attempted:
                    state.pending_dispatch = None
                raise
            if exc.code == _UNCERTAIN:
                pending.receipt_conflict = "cwd"
                self._save_state(state)
                raise _uncertain(state) from None
        else:
            # Keep the receipt even if the daemon is unreachable during the first inventory.
            pending.receipt_agent_id = receipt
            self._save_state(state)
        self.probe.record(state, "awaiting_receipt")
        return _reconcile(state, runner)

    def _attach(
        self, state: RunState, stage: State, substep: VerifySubstep | None, number: int,
    ) -> tuple[ActiveAgentRef, AgentStatus] | None:
        runner, active, pending = self.runner, state.active_agent, state.pending_dispatch
        if (state.paseo_workspace or pending) and not isinstance(runner, PaseoRunner):
            raise _uncertain(state)
        if not active and not pending:
            return None
        if active and (active.state, active.substep, active.round_num) != (stage, substep, number):
            raise _uncertain(state)
        if pending and (pending.stage, pending.substep, pending.round_num) != (stage, substep, number):
            raise _uncertain(state)
        if isinstance(runner, PaseoRunner) and state.paseo_workspace:
            verify_binding(state, self.repo_cfg, runner)
            result = _reconcile(state, runner)
            check_resume_checkout(state, self.repo_cfg, paseo=True)
            return result
        if not active or pending:
            raise _uncertain(state)
        try:
            inspected = _inspect(runner, active.agent_id)
        except RunnerError:
            if not isinstance(runner, PaseoRunner):
                self._stop(state, active.agent_id)
            raise
        if isinstance(runner, PaseoRunner):
            _check_inspection(state, inspected, active.agent_id)
        return active, inspected

    def _legacy_paseo(self, state: RunState) -> bool:
        return isinstance(self.runner, PaseoRunner) and state.paseo_workspace is None

    def _stop(self, state: RunState, aid: str) -> None:
        if self._legacy_paseo(state) or state.protects(aid):
            return
        try:
            if isinstance(self.runner, PaseoRunner):
                verify_cleanup_binding(state, self.repo_cfg, self.runner)
                ref, _ = _reconcile(state, self.runner, stopping=True)
                if not ref or ref.agent_id != aid:
                    return
                verify_cleanup_binding(state, self.repo_cfg, self.runner)
            self.runner.stop(aid)
            if isinstance(self.runner, PaseoRunner):
                stopped, check = _reconcile(state, self.runner, stopping=True)
                if stopped.agent_id != aid or check.status.lower() not in _SETTLED:
                    return
            state.active_agent = None
        except RunnerError:
            pass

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
        ui_review_ref: str | None = None,
        validator: Callable[[dict[str, Any], Path], Any] | None = None,
        validation_error_code: str = "INVALID_STAGE_OUTPUT",
        on_launch: Callable[[], None] | None = None,
    ) -> tuple[Any, Path] | RunState:
        """Two-step crash-safe agent dispatch: inspect active_agent -> launch/persist -> wait."""
        round_num = dispatch_round(state, stage, substep, round_num)
        stage_key = stage_config_key(stage, substep)
        stem = f"{stage_key}-r{round_num}"
        brief_path = self.store.prompts_dir / f"{stem}-brief.md"
        result_path = self.store.results_dir / f"{stem}.json"
        provider, model, thinking, mode, timeout_sec = self._resolve_runner_params(intake, stage_key, state=state)

        try:
            if not state.active_agent and not state.pending_dispatch:
                self.probe.record(state, "prepare")
            attached = self._attach(state, stage, substep, round_num)
            if not attached and isinstance(self.runner, PaseoRunner):
                ensure_workspace(self.store, self.repo_cfg, intake, state, self.runner)
        except RunnerError as exc:
            return escalate(state, exc.code, str(exc), [str(brief_path)])

        if attached:
            active, inspected = attached
        else:
            effective_result_path = result_path
            try:
                brief_text = render_stage_brief(
                    stage=stage, substep=substep, intake=intake, state=state, repo_cfg=self.repo_cfg,
                    result_path=str(effective_result_path), failure_summary=failure_summary,
                    human_decision=human_decision, ui_review_ref=ui_review_ref,
                )
            except (OSError, ValueError) as exc:
                return escalate(state, "INVALID_STAGE_INPUT", str(exc), [ui_review_ref] if ui_review_ref else [])
            brief_path.parent.mkdir(parents=True, exist_ok=True)
            brief_path.write_text(brief_text, encoding="utf-8")
            effective_result_path.unlink(missing_ok=True)

            stage_label = f"{stage.value}/{substep.value}" if substep else stage.value
            spec = AgentLaunchSpec(
                cwd=str(state.worktree_path or self.repo_cfg.root),
                prompt=brief_text,
                title=f"[factory:{self.repo_cfg.name}] {stage_label} r{round_num}",
                provider=provider, model=model, thinking=thinking, mode=mode,
                labels=_labels(state.run_id, stage, substep, round_num),
                workspace_id=state.paseo_workspace.workspace_id if state.paseo_workspace else None,
                timeout_sec=timeout_sec, origin_agent_id=state.origin_agent_id,
            )
            try:
                active, inspected = self._start(state, stage, substep, round_num, spec, result_path)
            except RunnerError as exc:
                return escalate(state, exc.code, str(exc), [str(brief_path)])

        agent_id = active.agent_id
        effective_result_path = Path(active.result_path) if active.result_path else result_path
        if not state.active_agent:
            state.active_agent = active
            if state.paseo_workspace:
                state.paseo_workspace.agent_ids.append(agent_id)
                if state.pending_dispatch:
                    state.paseo_workspace.dispatch_tokens[agent_id] = state.pending_dispatch.token
            state.pending_dispatch = None
            if on_launch is not None:
                on_launch()
        if state.paseo_workspace:
            state.paseo_workspace.error = state.paseo_workspace.recovery = None
        self._save_state(state)
        if inspected:
            self.probe.record(state, "agent", inspected=inspected)
        else:
            self.probe.clear()
        try:
            wait_status = (
                self.runner.wait(agent_id, timeout_sec)
                if not inspected or inspected.status.lower() in _RUNNING_AGENT_STATUSES else inspected
            )
        except RunnerError as exc:
            self.probe.clear()
            self._stop(state, agent_id)
            code = _uncertain(state).code if state.active_agent else exc.code
            return escalate(state, code, _RECOVERY if state.active_agent else f"Agent {agent_id}: {exc}", [str(brief_path)])

        self.probe.clear()
        settled = wait_status.status.strip().lower()
        if wait_status.agent_id != agent_id or (settled != "timeout" and settled not in _SETTLED):
            return escalate(state, _uncertain(state).code, _RECOVERY, [str(brief_path)])
        if settled == "timeout":
            self._stop(state, agent_id)
            if state.active_agent:
                return escalate(state, _uncertain(state).code, _RECOVERY, [str(brief_path)])
            log_path = self._capture_agent_logs(state, agent_id, f"{stem}-timeout.log")
            return escalate(state, "STAGE_TIMEOUT", f"Stage {stage_key} (agent={agent_id}) timed out after {timeout_sec}s", [str(log_path)])

        self.probe.record(state, "agent", inspected=wait_status)
        if state.paseo_workspace:
            try:
                _reconcile(state, self.runner, settled=True)
            except RunnerError:
                return escalate(state, _uncertain(state).code, _RECOVERY, [str(brief_path)])

        if not effective_result_path.is_file():
            log_path = self._capture_agent_logs(state, agent_id, f"{stem}-invalid-output.log")
            extra = f" (agent status={wait_status.status!r})" if settled in _FAILED_AGENT_STATUSES else ""
            return escalate(state, "INVALID_STAGE_OUTPUT", f"Agent {agent_id} finished without writing {effective_result_path}{extra}", [str(log_path)])

        try:
            raw_result = RunStore.read_json_strict(effective_result_path)
        except (OSError, ValueError, StoreCorruptionError) as exc:
            log_path = self._capture_agent_logs(state, agent_id, f"{stem}-invalid-output.log")
            return escalate(state, "INVALID_STAGE_OUTPUT", f"Invalid JSON in {effective_result_path}: {exc}", [str(log_path), str(effective_result_path)])

        payload: Any = raw_result
        if validator is not None:
            try:
                payload = validator(raw_result, effective_result_path)
            except (ValueError, TypeError, KeyError, OSError, StoreCorruptionError, CSRVerificationError) as exc:
                log_path = self._capture_agent_logs(state, agent_id, f"{stem}-invalid-output.log")
                return escalate(state, validation_error_code, str(exc), [str(log_path), str(effective_result_path)])

        archive_on_done = (
            self.repo_cfg.runner.archive_agent_on_done
            if state.archive_agent_on_done is None
            else state.archive_agent_on_done
        )
        raw_status = str(raw_result.get("status", "")).strip().lower()
        if (
            archive_on_done
            and not self._legacy_paseo(state)
            and not state.protects(agent_id)
            and settled in {"idle", "completed", "done", "success"}
            and wait_status.exit_code in (None, 0)
            and raw_status != "needs_human"
        ):
            try:
                self.runner.archive(agent_id)
            except Exception as exc:
                with contextlib.suppress(OSError):
                    self.store.write_log(
                        "stage-archive.log",
                        f"[{_utc_now_iso()}] best-effort archive failed for {agent_id} ({stage_key}): {type(exc).__name__}: {exc}\n",
                    )

        return payload, effective_result_path
