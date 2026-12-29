"""Unit tests for L4 factory.reporting (reports & best-effort Paseo callbacks)."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from factory.models import (
    AgentStatus,
    BudgetsConfig,
    DesignRef,
    EscalationInfo,
    IntakeSource,
    IntakeSpec,
    PendingConflictReviewCompensation,
    RepoConfig,
    RunState,
    TargetRepoRef,
)
from factory.reporting import (
    PASEO_NOTIFY_MAX_CHARS,
    finalize_run_reports_and_notify,
    notify_paseo_caller,
    render_delivery_report,
    render_escalation_report,
    render_paseo_callback_message,
    wait_for_agent_with_heartbeat,
    write_report,
)
from factory.runner.base import RunnerError
from factory.states import State, VerifySubstep
from factory.store import RunStore


def _make_intake(run_id: str = "run-20261229-01") -> IntakeSpec:
    return IntakeSpec(
        run_id=run_id,
        created_at="2026-12-29T00:00:00Z",
        source=IntakeSource(type="conversation", ref="conv-1", author="dev"),
        target_repo=TargetRepoRef(name="demo-repo", root="/tmp/demo-repo", base_branch="main"),
        title="Add caller notification callbacks",
        summary="Push best-effort progress summaries to originating Paseo session.",
        design=DesignRef(spec_path="/tmp/design.md", frozen=True),
    )


def _make_state(
    *,
    state: State = State.MERGED,
    caller_agent_id: str | None = "agt-caller",
    pr_number: int | None = 42,
    pr_url: str | None = "https://github.com/org/demo-repo/pull/42",
    escalation: EscalationInfo | None = None,
) -> RunState:
    return RunState(
        run_id="run-20261229-01",
        repo_name="demo-repo",
        state=state,
        base_branch="main",
        caller_agent_id=caller_agent_id,
        branch="factory/demo-feature",
        pr_number=pr_number,
        pr_url=pr_url,
        head_sha="abc12345",
        escalation=escalation,
        history=[{"from": "MERGING", "to": "MERGED", "event": "merged", "merge_commit_sha": "deadbeef"}],
    )


class _RecordingRunner:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.error = error

    def send_message(self, agent_id: str, message: str, *, behavior: str = "queue") -> None:
        self.calls.append((agent_id, message, behavior))
        if self.error is not None:
            raise self.error


class _LegacyRunnerWithoutSend:
    """Fake runner implementing older protocol surface without send_message."""

    def __init__(self, status: AgentStatus | None = None) -> None:
        self.wait_calls: list[tuple[str, int]] = []
        self._status = status or AgentStatus(agent_id="agt-legacy", status="idle")

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        self.wait_calls.append((agent_id, timeout_sec))
        return self._status


class _ManualHeartbeatClock:
    """Deterministic manual clock + condition-backed wait_fn for heartbeat tests."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)
        self._cond = threading.Condition()
        self.wait_registered = threading.Event()
        self.wait_targets: list[float] = []

    def now(self) -> float:
        with self._cond:
            return self._now

    def advance(self, delta: float) -> float:
        with self._cond:
            self._now += float(delta)
            self._cond.notify_all()
            return self._now

    def wait_fn(self, stop_event: threading.Event, delay: float) -> bool:
        with self._cond:
            target = self._now + float(delay)
            self.wait_targets.append(target)
            self.wait_registered.set()
            while not stop_event.is_set() and self._now < target:
                self._cond.wait(timeout=0.005)
            return stop_event.is_set()


class _ControlledWaitRunner:
    """Fake runner supporting controlled wait() completion and send_message() hooks."""

    def __init__(
        self,
        *,
        wait_result: AgentStatus | None = None,
        wait_error: Exception | None = None,
        wait_gate: threading.Event | None = None,
        send_hook: Any = None,
    ) -> None:
        self.wait_calls: list[tuple[str, int]] = []
        self.send_calls: list[tuple[str, str, str]] = []
        self._wait_result = wait_result or AgentStatus(agent_id="agt-stage", status="idle")
        self._wait_error = wait_error
        self._wait_gate = wait_gate
        self._send_hook = send_hook
        self._lock = threading.Lock()
        self.active_sends = 0
        self.max_inflight = 0
        self.send_started = threading.Event()

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        self.wait_calls.append((agent_id, timeout_sec))
        if self._wait_gate is not None:
            self._wait_gate.wait(timeout=5.0)
        if self._wait_error is not None:
            raise self._wait_error
        return self._wait_result

    def send_message(self, agent_id: str, message: str, *, behavior: str = "queue") -> None:
        with self._lock:
            self.active_sends += 1
            self.max_inflight = max(self.max_inflight, self.active_sends)
            call_idx = len(self.send_calls)
            self.send_calls.append((agent_id, message, behavior))
        self.send_started.set()
        try:
            if self._send_hook is not None:
                self._send_hook(call_idx, agent_id, message, behavior)
        finally:
            with self._lock:
                self.active_sends -= 1


class TestReporting(unittest.TestCase):
    def test_render_paseo_callback_message_for_all_events(self) -> None:
        intake = _make_intake()
        run_dir = Path("/tmp/factory-runs/run-20261229-01")

        cases = [
            (
                "MERGED",
                _make_state(state=State.MERGED),
                run_dir / "delivery-report.md",
                "delivery-report.md",
            ),
            (
                "WAITING_HUMAN",
                _make_state(
                    state=State.WAITING_HUMAN,
                    escalation=EscalationInfo(
                        code="NEEDS_HUMAN",
                        reason="Need approval for schema migration",
                        paused_from_state=State.PLANNING,
                        evidence_paths=[str(run_dir / "results/planning-r1.json")],
                    ),
                ),
                run_dir / "escalation-report.md",
                "escalation-report.md",
            ),
            (
                "ESCALATED",
                _make_state(
                    state=State.ESCALATED,
                    escalation=EscalationInfo(
                        code="STAGE_TIMEOUT",
                        reason="Stage implementing timed out after 1800s",
                        paused_from_state=State.IMPLEMENTING,
                        evidence_paths=[str(run_dir / "logs/implementing-r1-timeout.log")],
                    ),
                ),
                run_dir / "escalation-report.md",
                "escalation-report.md",
            ),
            (
                "PR_OPENED",
                _make_state(state=State.REVIEWING),
                None,
                None,
            ),
        ]

        for event, state, report_path, expected_report_name in cases:
            with self.subTest(event=event):
                msg = render_paseo_callback_message(
                    event, intake, state, run_dir, report_path=report_path
                )
                self.assertTrue(msg.startswith("[factory-notify]"))
                self.assertIn(event, msg)
                self.assertIn(state.run_id, msg)
                self.assertIn(state.repo_name, msg)
                self.assertIn(state.state.value, msg)
                self.assertIn(str(run_dir), msg)
                self.assertIn(state.pr_url or "", msg)
                if expected_report_name is not None:
                    self.assertIn(expected_report_name, msg)
                self.assertIn("factory.cli resume", msg)
                self.assertIn("只读", msg)
                self.assertIn("等待", msg)
                self.assertLessEqual(len(msg), PASEO_NOTIFY_MAX_CHARS)

    def test_render_paseo_callback_message_caps_length_without_truncating_guardrail(self) -> None:
        intake = _make_intake()
        run_dir = Path("/tmp/factory-runs/run-20261229-01")
        report_path = run_dir / "escalation-report.md"
        huge_reason = "R" * 4000
        many_evidence = [f"/tmp/factory-runs/run-20261229-01/logs/evidence-{i:02d}.log" for i in range(20)]
        state = _make_state(
            state=State.ESCALATED,
            escalation=EscalationInfo(
                code="VERIFY_FAILED",
                reason=huge_reason,
                paused_from_state=State.VERIFYING,
                evidence_paths=many_evidence,
            ),
        )

        msg = render_paseo_callback_message(
            "ESCALATED", intake, state, run_dir, report_path=report_path
        )

        self.assertLessEqual(len(msg), PASEO_NOTIFY_MAX_CHARS)
        self.assertTrue(msg.startswith("[factory-notify]"))
        self.assertIn(str(run_dir), msg)
        self.assertIn("ESCALATED", msg)
        self.assertIn("escalation-report.md", msg)
        self.assertIn("factory.cli resume", msg)
        self.assertIn("factory.cli abort", msg)
        self.assertIn("只读", msg)
        self.assertIn("等待", msg)
        self.assertIn("...", msg)

    def test_notify_paseo_caller_filters_events_and_skips_missing_caller_or_method(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "run-1")
            repo_cfg = RepoConfig(name="demo-repo", root=tmp)
            intake = _make_intake()

            # 1. caller_agent_id=None -> False, never calls send_message
            runner = _RecordingRunner()
            state_none = _make_state(caller_agent_id=None)
            self.assertFalse(
                notify_paseo_caller(
                    "MERGED",
                    store=store,
                    repo_cfg=repo_cfg,
                    intake=intake,
                    state=state_none,
                    runner=cast(Any, runner),
                )
            )
            self.assertEqual(runner.calls, [])

            # 2. whitespace caller_agent_id -> False
            state_ws = _make_state(caller_agent_id="   \t  ")
            self.assertFalse(
                notify_paseo_caller(
                    "MERGED",
                    store=store,
                    repo_cfg=repo_cfg,
                    intake=intake,
                    state=state_ws,
                    runner=cast(Any, runner),
                )
            )
            self.assertEqual(runner.calls, [])

            # 3. PR_OPENED disabled by default -> False
            state_pr = _make_state(state=State.REVIEWING, caller_agent_id="agt-caller")
            self.assertFalse(
                notify_paseo_caller(
                    "PR_OPENED",
                    store=store,
                    repo_cfg=repo_cfg,
                    intake=intake,
                    state=state_pr,
                    runner=cast(Any, runner),
                )
            )
            self.assertEqual(runner.calls, [])

            # 4. Legacy runner without send_message -> False without AttributeError
            legacy_runner = _LegacyRunnerWithoutSend()
            state_ok = _make_state(state=State.MERGED, caller_agent_id="agt-caller")
            self.assertFalse(
                notify_paseo_caller(
                    "MERGED",
                    store=store,
                    repo_cfg=repo_cfg,
                    intake=intake,
                    state=state_ok,
                    runner=cast(Any, legacy_runner),
                )
            )

            # 5. Enabled event with valid caller_agent_id -> sends with behavior="queue"
            report_path = store.run_dir / "delivery-report.md"
            self.assertTrue(
                notify_paseo_caller(
                    "MERGED",
                    store=store,
                    repo_cfg=repo_cfg,
                    intake=intake,
                    state=state_ok,
                    runner=cast(Any, runner),
                    report_path=report_path,
                )
            )
            self.assertEqual(len(runner.calls), 1)
            target_id, sent_msg, behavior = runner.calls[0]
            self.assertEqual(target_id, "agt-caller")
            self.assertEqual(behavior, "queue")
            self.assertTrue(sent_msg.startswith("[factory-notify]"))
            self.assertIn("delivery-report.md", sent_msg)

    def test_notify_paseo_caller_logs_failure_to_notify_log_and_never_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "run-1")
            repo_cfg = RepoConfig(name="demo-repo", root=tmp)
            intake = _make_intake()
            state = _make_state(state=State.ESCALATED, caller_agent_id="agt-caller")

            runner_err = _RecordingRunner(error=RunnerError("daemon offline", code="RUNNER_UNAVAILABLE"))
            self.assertFalse(
                notify_paseo_caller(
                    "ESCALATED",
                    store=store,
                    repo_cfg=repo_cfg,
                    intake=intake,
                    state=state,
                    runner=cast(Any, runner_err),
                )
            )

            os_err = _RecordingRunner(error=OSError("broken pipe"))
            self.assertFalse(
                notify_paseo_caller(
                    "ESCALATED",
                    store=store,
                    repo_cfg=repo_cfg,
                    intake=intake,
                    state=state,
                    runner=cast(Any, os_err),
                )
            )

            log_path = store.logs_dir / "notify.log"
            self.assertTrue(log_path.is_file())
            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("event=ESCALATED", lines[0])
            self.assertIn("caller_agent_id=agt-caller", lines[0])
            self.assertIn("RunnerError", lines[0])
            self.assertIn("daemon offline", lines[0])
            self.assertIn("OSError", lines[1])
            self.assertIn("broken pipe", lines[1])

            # Even if writing notify.log itself raises OSError, never raise.
            with mock.patch.object(Path, "open", side_effect=OSError("disk full")):
                self.assertFalse(
                    notify_paseo_caller(
                        "ESCALATED",
                        store=store,
                        repo_cfg=repo_cfg,
                        intake=intake,
                        state=state,
                        runner=cast(Any, runner_err),
                    )
                )

    def test_finalize_run_reports_and_notify_writes_reports_and_dispatches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            intake = _make_intake()
            repo_cfg = RepoConfig(name="demo-repo", root=tmp, desktop_notify=True)

            # MERGED path
            store_m = RunStore(Path(tmp) / "run-merged")
            runner_m = _RecordingRunner()
            state_m = _make_state(state=State.MERGED, caller_agent_id="agt-m")
            with mock.patch("factory.reporting.send_desktop_notification") as desk_mock:
                finalize_run_reports_and_notify(
                    store_m, repo_cfg, intake, state_m, cast(Any, runner_m)
                )
            self.assertTrue((store_m.run_dir / "delivery-report.md").is_file())
            desk_mock.assert_called_once()
            self.assertEqual(len(runner_m.calls), 1)
            self.assertEqual(runner_m.calls[0][0], "agt-m")
            self.assertIn("delivery-report.md", runner_m.calls[0][1])

            # WAITING_HUMAN path
            store_p = RunStore(Path(tmp) / "run-paused")
            runner_p = _RecordingRunner()
            state_p = _make_state(
                state=State.WAITING_HUMAN,
                caller_agent_id="agt-p",
                escalation=EscalationInfo(
                    code="NEEDS_HUMAN",
                    reason="Clarify API contract",
                    paused_from_state=State.PLANNING,
                ),
            )
            with mock.patch("factory.reporting.send_desktop_notification") as desk_mock:
                finalize_run_reports_and_notify(
                    store_p, repo_cfg, intake, state_p, cast(Any, runner_p)
                )
            self.assertTrue((store_p.run_dir / "escalation-report.md").is_file())
            desk_mock.assert_called_once()
            self.assertEqual(len(runner_p.calls), 1)
            self.assertEqual(runner_p.calls[0][0], "agt-p")
            self.assertIn("escalation-report.md", runner_p.calls[0][1])

            # Direct helpers sanity check
            written = write_report(Path(tmp) / "sub" / "r.md", "ok\n")
            self.assertEqual(written.read_text(encoding="utf-8"), "ok\n")
            self.assertIn("交付报告", render_delivery_report(intake, state_m))
            self.assertIn("挂起 / 熔断报告", render_escalation_report(intake, state_p, store_p.run_dir))

    def test_render_escalation_report_merge_conflict_includes_quoted_run_dir_resume_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run with space"
            intake = _make_intake()
            state = _make_state(
                state=State.ESCALATED,
                escalation=EscalationInfo(
                    code="MERGE_CONFLICT",
                    reason="PR #12 has merge conflicts before REVIEWING",
                    paused_from_state=State.REVIEWING,
                    suggested_actions=["Resolve conflicts against main in worktree /tmp/wt."],
                ),
            )
            report = render_escalation_report(intake, state, run_dir)
            self.assertIn("Resolve conflicts against main in worktree /tmp/wt.", report)
            self.assertIn(
                f"`python3 -m factory.cli resume --run '{run_dir}' --reverify --detach`",
                report,
            )

    def test_render_paseo_callback_message_heartbeat_content_substep_and_truncation(self) -> None:
        run_dir = Path("/tmp/factory-runs/run-20261229-01")
        intake = _make_intake()
        state_with_esc = _make_state(
            state=State.VERIFYING,
            escalation=EscalationInfo(
                code="SHOULD_NOT_APPEAR",
                reason="Stale escalation reason must never leak into heartbeat",
                paused_from_state=State.VERIFYING,
            ),
        )

        # With substep
        msg_sub = render_paseo_callback_message(
            "HEARTBEAT",
            intake,
            state_with_esc,
            run_dir,
            report_path=run_dir / "escalation-report.md",
            stage=State.VERIFYING,
            substep=VerifySubstep.AUDIT_AND_WIKI,
            round_num=2,
            wait_elapsed_sec=300,
        )
        self.assertTrue(msg_sub.startswith("[factory-notify] HEARTBEAT"))
        self.assertIn(f"repo={state_with_esc.repo_name}", msg_sub)
        self.assertIn(f"run_id={state_with_esc.run_id}", msg_sub)
        self.assertIn("VERIFYING", msg_sub)
        self.assertIn("AUDIT_AND_WIKI", msg_sub)
        self.assertIn("Round: 2", msg_sub)
        self.assertIn("本次等待耗时（单调时钟）", msg_sub)
        self.assertIn("300s", msg_sub)
        self.assertIn("5m00s", msg_sub)
        self.assertNotIn("Report:", msg_sub)
        self.assertNotIn("Code:", msg_sub)
        self.assertNotIn("Reason:", msg_sub)
        self.assertNotIn("SHOULD_NOT_APPEAR", msg_sub)
        self.assertIn("只读", msg_sub)
        self.assertIn("仍在等待", msg_sub)
        self.assertIn("无需人工决策", msg_sub)
        self.assertIn("factory.cli resume", msg_sub)
        self.assertIn("factory.cli abort", msg_sub)
        self.assertLessEqual(len(msg_sub), PASEO_NOTIFY_MAX_CHARS)

        # Without substep
        msg_no_sub = render_paseo_callback_message(
            "HEARTBEAT",
            intake,
            _make_state(state=State.IMPLEMENTING),
            run_dir,
            stage=State.IMPLEMENTING,
            substep=None,
            round_num=1,
            wait_elapsed_sec=3661,
        )
        self.assertTrue(msg_no_sub.startswith("[factory-notify] HEARTBEAT"))
        self.assertIn("Stage: IMPLEMENTING", msg_no_sub)
        self.assertNotIn("None", msg_no_sub)
        self.assertIn("Round: 1", msg_no_sub)
        self.assertIn("1h01m01s (3661s)", msg_no_sub)
        self.assertNotIn("Report:", msg_no_sub)

        # Long title truncation must preserve header, stage/round/elapsed, and full guardrail footer
        long_intake = IntakeSpec(
            run_id=intake.run_id,
            created_at=intake.created_at,
            source=intake.source,
            target_repo=intake.target_repo,
            title="T" * 4000,
            summary=intake.summary,
            design=intake.design,
        )
        msg_trunc = render_paseo_callback_message(
            "HEARTBEAT",
            long_intake,
            state_with_esc,
            run_dir,
            stage=State.IMPLEMENTING,
            substep=None,
            round_num=3,
            wait_elapsed_sec=600,
        )
        self.assertLessEqual(len(msg_trunc), PASEO_NOTIFY_MAX_CHARS)
        self.assertTrue(msg_trunc.startswith("[factory-notify] HEARTBEAT"))
        self.assertIn("Stage: IMPLEMENTING", msg_trunc)
        self.assertIn("Round: 3", msg_trunc)
        self.assertIn("10m00s (600s)", msg_trunc)
        self.assertIn("factory.cli resume", msg_trunc)
        self.assertIn("factory.cli abort", msg_trunc)
        self.assertIn("无需人工决策", msg_trunc)
        self.assertIn("...", msg_trunc)

    def test_notify_paseo_caller_heartbeat_filters_interval_zero_and_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "run-hb")
            intake = _make_intake()
            state = _make_state(state=State.IMPLEMENTING, caller_agent_id="agt-caller")

            # heartbeat_interval_sec=0 -> False
            runner = _RecordingRunner()
            cfg_zero = RepoConfig(name="demo-repo", root=tmp, heartbeat_interval_sec=0)
            self.assertFalse(
                notify_paseo_caller(
                    "HEARTBEAT",
                    store=store,
                    repo_cfg=cfg_zero,
                    intake=intake,
                    state=state,
                    runner=cast(Any, runner),
                    stage=State.IMPLEMENTING,
                    round_num=1,
                    wait_elapsed_sec=300,
                )
            )
            self.assertEqual(runner.calls, [])

            # Explicit events missing HEARTBEAT -> False
            cfg_no_hb = RepoConfig(
                name="demo-repo",
                root=tmp,
                paseo_notify_events=["WAITING_HUMAN", "ESCALATED", "MERGED"],
                heartbeat_interval_sec=300,
            )
            self.assertFalse(
                notify_paseo_caller(
                    "HEARTBEAT",
                    store=store,
                    repo_cfg=cfg_no_hb,
                    intake=intake,
                    state=state,
                    runner=cast(Any, runner),
                    stage=State.IMPLEMENTING,
                    round_num=1,
                    wait_elapsed_sec=300,
                )
            )
            self.assertEqual(runner.calls, [])

            # Empty events list -> False
            cfg_empty = RepoConfig(
                name="demo-repo",
                root=tmp,
                paseo_notify_events=[],
                heartbeat_interval_sec=300,
            )
            self.assertFalse(
                notify_paseo_caller(
                    "HEARTBEAT",
                    store=store,
                    repo_cfg=cfg_empty,
                    intake=intake,
                    state=state,
                    runner=cast(Any, runner),
                    stage=State.IMPLEMENTING,
                    round_num=1,
                    wait_elapsed_sec=300,
                )
            )
            self.assertEqual(runner.calls, [])

            # Missing / whitespace caller_agent_id or legacy runner -> False
            cfg_ok = RepoConfig(name="demo-repo", root=tmp, heartbeat_interval_sec=300)
            for bad_caller in (None, "   "):
                self.assertFalse(
                    notify_paseo_caller(
                        "HEARTBEAT",
                        store=store,
                        repo_cfg=cfg_ok,
                        intake=intake,
                        state=_make_state(state=State.IMPLEMENTING, caller_agent_id=bad_caller),
                        runner=cast(Any, runner),
                        stage=State.IMPLEMENTING,
                        round_num=1,
                        wait_elapsed_sec=300,
                    )
                )
            self.assertFalse(
                notify_paseo_caller(
                    "HEARTBEAT",
                    store=store,
                    repo_cfg=cfg_ok,
                    intake=intake,
                    state=state,
                    runner=cast(Any, _LegacyRunnerWithoutSend()),
                    stage=State.IMPLEMENTING,
                    round_num=1,
                    wait_elapsed_sec=300,
                )
            )
            self.assertEqual(runner.calls, [])

            # Enabled -> sends with behavior="queue" and returns True
            self.assertTrue(
                notify_paseo_caller(
                    "HEARTBEAT",
                    store=store,
                    repo_cfg=cfg_ok,
                    intake=intake,
                    state=state,
                    runner=cast(Any, runner),
                    stage=State.IMPLEMENTING,
                    round_num=1,
                    wait_elapsed_sec=300,
                )
            )
            self.assertEqual(len(runner.calls), 1)
            self.assertEqual(runner.calls[0][0], "agt-caller")
            self.assertEqual(runner.calls[0][2], "queue")
            self.assertTrue(runner.calls[0][1].startswith("[factory-notify] HEARTBEAT"))

            # RunnerError / OSError -> logs to logs/notify.log and returns False
            for exc in (RunnerError("offline", code="RUNNER_UNAVAILABLE"), OSError("pipe closed")):
                err_runner = _RecordingRunner(error=exc)
                self.assertFalse(
                    notify_paseo_caller(
                        "HEARTBEAT",
                        store=store,
                        repo_cfg=cfg_ok,
                        intake=intake,
                        state=state,
                        runner=cast(Any, err_runner),
                        stage=State.IMPLEMENTING,
                        round_num=1,
                        wait_elapsed_sec=300,
                    )
                )
            log_text = (store.logs_dir / "notify.log").read_text(encoding="utf-8")
            self.assertIn("event=HEARTBEAT", log_text)
            self.assertIn("RunnerError", log_text)
            self.assertIn("OSError", log_text)

    def test_wait_for_agent_with_heartbeat_short_stage_and_disabled_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "run-short")
            intake = _make_intake()
            state = _make_state(state=State.IMPLEMENTING, caller_agent_id="agt-caller")
            expected = AgentStatus(agent_id="agt-stage-1", status="idle")

            # Short stage (< interval_sec): calls runner.wait once, 0 heartbeats, no desktop notify
            clock = _ManualHeartbeatClock(start=100.0)
            runner = _ControlledWaitRunner(wait_result=expected)
            cfg_ok = RepoConfig(name="demo-repo", root=tmp, heartbeat_interval_sec=300)
            with mock.patch("factory.reporting.send_desktop_notification") as desk_mock:
                result = wait_for_agent_with_heartbeat(
                    agent_id="agt-stage-1",
                    timeout_sec=1800,
                    store=store,
                    repo_cfg=cfg_ok,
                    intake=intake,
                    state=state,
                    runner=cast(Any, runner),
                    stage=State.IMPLEMENTING,
                    substep=None,
                    round_num=1,
                    clock_fn=clock.now,
                    wait_fn=clock.wait_fn,
                )
            self.assertEqual(result, expected)
            self.assertEqual(runner.wait_calls, [("agt-stage-1", 1800)])
            self.assertEqual(runner.send_calls, [])
            desk_mock.assert_not_called()

            # Disabled paths: must call runner.wait once and NOT spawn any background thread
            disabled_cases: list[tuple[str, RepoConfig, RunState, Any]] = [
                (
                    "interval_zero",
                    RepoConfig(name="demo-repo", root=tmp, heartbeat_interval_sec=0),
                    state,
                    _ControlledWaitRunner(wait_result=expected),
                ),
                (
                    "missing_heartbeat_event",
                    RepoConfig(
                        name="demo-repo",
                        root=tmp,
                        paseo_notify_events=["WAITING_HUMAN", "ESCALATED", "MERGED"],
                        heartbeat_interval_sec=300,
                    ),
                    state,
                    _ControlledWaitRunner(wait_result=expected),
                ),
                (
                    "empty_events",
                    RepoConfig(name="demo-repo", root=tmp, paseo_notify_events=[], heartbeat_interval_sec=300),
                    state,
                    _ControlledWaitRunner(wait_result=expected),
                ),
                (
                    "no_caller",
                    cfg_ok,
                    _make_state(state=State.IMPLEMENTING, caller_agent_id=None),
                    _ControlledWaitRunner(wait_result=expected),
                ),
                (
                    "legacy_runner",
                    cfg_ok,
                    state,
                    _LegacyRunnerWithoutSend(status=expected),
                ),
            ]
            for label, cfg, st, rnr in disabled_cases:
                with self.subTest(case=label), mock.patch("factory.reporting.threading.Thread") as thread_cls:
                    res = wait_for_agent_with_heartbeat(
                        agent_id="agt-stage-2",
                        timeout_sec=900,
                        store=store,
                        repo_cfg=cfg,
                        intake=intake,
                        state=st,
                        runner=cast(Any, rnr),
                        stage=State.IMPLEMENTING,
                        substep=None,
                        round_num=1,
                        clock_fn=clock.now,
                        wait_fn=clock.wait_fn,
                    )
                    self.assertEqual(res, expected)
                    self.assertEqual(rnr.wait_calls, [("agt-stage-2", 900)])
                    thread_cls.assert_not_called()

    def test_wait_for_agent_with_heartbeat_rate_limit_slow_send_and_single_inflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "run-rate")
            intake = _make_intake()
            state = _make_state(state=State.IMPLEMENTING, caller_agent_id="agt-caller")
            cfg = RepoConfig(name="demo-repo", root=tmp, heartbeat_interval_sec=300)
            clock = _ManualHeartbeatClock(start=0.0)
            wait_gate = threading.Event()
            first_send_entered = threading.Event()
            first_send_release = threading.Event()
            second_send_done = threading.Event()

            def _send_hook(call_idx: int, _agent_id: str, _msg: str, _behavior: str) -> None:
                if call_idx == 0:
                    first_send_entered.set()
                    first_send_release.wait(timeout=5.0)
                elif call_idx == 1:
                    second_send_done.set()

            runner = _ControlledWaitRunner(
                wait_result=AgentStatus(agent_id="agt-impl", status="idle"),
                wait_gate=wait_gate,
                send_hook=_send_hook,
            )

            result_holder: list[AgentStatus] = []

            def _run_wait() -> None:
                result_holder.append(
                    wait_for_agent_with_heartbeat(
                        agent_id="agt-impl",
                        timeout_sec=3600,
                        store=store,
                        repo_cfg=cfg,
                        intake=intake,
                        state=state,
                        runner=cast(Any, runner),
                        stage=State.IMPLEMENTING,
                        substep=None,
                        round_num=1,
                        clock_fn=clock.now,
                        wait_fn=clock.wait_fn,
                    )
                )

            worker = threading.Thread(target=_run_wait, daemon=True)
            worker.start()
            self.assertTrue(clock.wait_registered.wait(timeout=2.0))

            # t=299 -> 0 sends
            clock.advance(299.0)
            self.assertFalse(first_send_entered.wait(timeout=0.05))
            self.assertEqual(len(runner.send_calls), 0)

            # t=300 -> 1st send starts (300s) and blocks
            clock.advance(1.0)
            self.assertTrue(first_send_entered.wait(timeout=2.0))
            self.assertEqual(len(runner.send_calls), 1)
            self.assertIn("300s", runner.send_calls[0][1])

            # Advance across t=600 and t=900 while 1st send is blocked -> still 1 inflight, 1 call
            clock.advance(350.0)  # t=650
            clock.advance(300.0)  # t=950
            self.assertEqual(runner.max_inflight, 1)
            self.assertEqual(len(runner.send_calls), 1)

            # Release 1st send -> must NOT catch up t=600 or t=900
            clock.wait_registered.clear()
            first_send_release.set()
            self.assertTrue(clock.wait_registered.wait(timeout=2.0))
            self.assertEqual(len(runner.send_calls), 1)
            self.assertEqual(clock.wait_targets[-1], 1200.0)

            # Advance to t=1200 -> 2nd send fires (1200s)
            clock.advance(250.0)
            self.assertTrue(second_send_done.wait(timeout=2.0))
            self.assertEqual(len(runner.send_calls), 2)
            self.assertIn("1200s", runner.send_calls[1][1])
            self.assertEqual(runner.max_inflight, 1)

            # Finish runner.wait and advance to t=1800 -> no further heartbeats
            wait_gate.set()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
            self.assertEqual(result_holder, [AgentStatus(agent_id="agt-impl", status="idle")])
            clock.advance(600.0)
            threading.Event().wait(0.05)
            self.assertEqual(len(runner.send_calls), 2)

    def test_wait_for_agent_with_heartbeat_blocked_send_and_callback_errors_do_not_block_or_break_wait(
        self,
    ) -> None:
        thread_errors: list[Any] = []
        orig_excepthook = threading.excepthook

        def _capture_exc(args: Any) -> None:
            thread_errors.append(args)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            threading, "excepthook", side_effect=_capture_exc
        ):
            intake = _make_intake()
            cfg = RepoConfig(name="demo-repo", root=tmp, heartbeat_interval_sec=300)

            # Subcase A: blocked send does not block wait return; main mutating state is safe
            store_a = RunStore(Path(tmp) / "run-a")
            state_a = _make_state(state=State.IMPLEMENTING, caller_agent_id="agt-caller")
            clock_a = _ManualHeartbeatClock(start=0.0)
            wait_gate_a = threading.Event()
            send_entered_a = threading.Event()
            send_release_a = threading.Event()

            def _block_send(_idx: int, _aid: str, _msg: str, _beh: str) -> None:
                send_entered_a.set()
                send_release_a.wait(timeout=5.0)

            runner_a = _ControlledWaitRunner(
                wait_result=AgentStatus(agent_id="agt-a", status="idle"),
                wait_gate=wait_gate_a,
                send_hook=_block_send,
            )
            res_a: list[AgentStatus] = []

            def _run_a() -> None:
                res_a.append(
                    wait_for_agent_with_heartbeat(
                        agent_id="agt-a",
                        timeout_sec=1800,
                        store=store_a,
                        repo_cfg=cfg,
                        intake=intake,
                        state=state_a,
                        runner=cast(Any, runner_a),
                        stage=State.IMPLEMENTING,
                        substep=None,
                        round_num=1,
                        clock_fn=clock_a.now,
                        wait_fn=clock_a.wait_fn,
                    )
                )

            t_a = threading.Thread(target=_run_a, daemon=True)
            t_a.start()
            self.assertTrue(clock_a.wait_registered.wait(timeout=2.0))
            clock_a.advance(300.0)
            self.assertTrue(send_entered_a.wait(timeout=2.0))

            # Release wait while send_message is STILL blocked -> must return immediately
            wait_gate_a.set()
            t_a.join(timeout=2.0)
            self.assertFalse(t_a.is_alive())
            self.assertEqual(res_a, [AgentStatus(agent_id="agt-a", status="idle")])

            # Main mutates state after wait returns; then release blocked send and advance clock
            state_a.state = State.ESCALATED
            state_a.escalation = EscalationInfo(
                code="POST_WAIT",
                reason="Mutated by main thread",
                paused_from_state=State.IMPLEMENTING,
            )
            send_release_a.set()
            clock_a.advance(600.0)
            threading.Event().wait(0.05)
            self.assertEqual(len(runner_a.send_calls), 1)
            self.assertEqual(state_a.state, State.ESCALATED)
            self.assertIsNotNone(state_a.escalation)
            self.assertEqual(state_a.escalation.code, "POST_WAIT")

            # Subcase B: runner.wait raises RunnerError -> propagates and cancels future heartbeats
            store_b = RunStore(Path(tmp) / "run-b")
            state_b = _make_state(state=State.IMPLEMENTING, caller_agent_id="agt-caller")
            clock_b = _ManualHeartbeatClock(start=0.0)
            runner_b = _ControlledWaitRunner(
                wait_error=RunnerError("boom", code="RUNNER_UNAVAILABLE"),
            )
            with self.assertRaises(RunnerError) as ctx:
                wait_for_agent_with_heartbeat(
                    agent_id="agt-b",
                    timeout_sec=1800,
                    store=store_b,
                    repo_cfg=cfg,
                    intake=intake,
                    state=state_b,
                    runner=cast(Any, runner_b),
                    stage=State.IMPLEMENTING,
                    substep=None,
                    round_num=1,
                    clock_fn=clock_b.now,
                    wait_fn=clock_b.wait_fn,
                )
            self.assertEqual(ctx.exception.code, "RUNNER_UNAVAILABLE")
            clock_b.advance(900.0)
            threading.Event().wait(0.05)
            self.assertEqual(runner_b.send_calls, [])

            # Subcase C: send_message raises RunnerError then RuntimeError -> both logged, wait succeeds
            store_c = RunStore(Path(tmp) / "run-c")
            state_c = _make_state(state=State.IMPLEMENTING, caller_agent_id="agt-caller")
            clock_c = _ManualHeartbeatClock(start=0.0)
            wait_gate_c = threading.Event()
            err1_done = threading.Event()
            err2_done = threading.Event()

            def _failing_send(call_idx: int, _aid: str, _msg: str, _beh: str) -> None:
                if call_idx == 0:
                    err1_done.set()
                    raise RunnerError("first fail", code="RUNNER_UNAVAILABLE")
                err2_done.set()
                raise RuntimeError("unexpected callback crash")

            runner_c = _ControlledWaitRunner(
                wait_result=AgentStatus(agent_id="agt-c", status="idle"),
                wait_gate=wait_gate_c,
                send_hook=_failing_send,
            )
            res_c: list[AgentStatus] = []

            def _run_c() -> None:
                res_c.append(
                    wait_for_agent_with_heartbeat(
                        agent_id="agt-c",
                        timeout_sec=1800,
                        store=store_c,
                        repo_cfg=cfg,
                        intake=intake,
                        state=state_c,
                        runner=cast(Any, runner_c),
                        stage=State.IMPLEMENTING,
                        substep=None,
                        round_num=1,
                        clock_fn=clock_c.now,
                        wait_fn=clock_c.wait_fn,
                    )
                )

            t_c = threading.Thread(target=_run_c, daemon=True)
            t_c.start()
            self.assertTrue(clock_c.wait_registered.wait(timeout=2.0))

            clock_c.wait_registered.clear()
            clock_c.advance(300.0)
            self.assertTrue(err1_done.wait(timeout=2.0))
            self.assertTrue(clock_c.wait_registered.wait(timeout=2.0))

            clock_c.advance(300.0)
            self.assertTrue(err2_done.wait(timeout=2.0))
            threading.Event().wait(0.05)

            wait_gate_c.set()
            t_c.join(timeout=2.0)
            self.assertFalse(t_c.is_alive())
            self.assertEqual(res_c, [AgentStatus(agent_id="agt-c", status="idle")])

            notify_log = (store_c.logs_dir / "notify.log").read_text(encoding="utf-8")
            self.assertIn("RunnerError: first fail", notify_log)
            self.assertIn("RuntimeError: unexpected callback crash", notify_log)
            self.assertEqual(thread_errors, [])
            self.assertIsNotNone(orig_excepthook)

    def test_wait_for_agent_with_heartbeat_default_event_wait_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "run-smoke")
            intake = _make_intake()
            state = _make_state(state=State.IMPLEMENTING, caller_agent_id="agt-caller")
            cfg = RepoConfig(name="demo-repo", root=tmp, heartbeat_interval_sec=300)
            runner = _ControlledWaitRunner(wait_result=AgentStatus(agent_id="agt-smoke", status="idle"))

            result = wait_for_agent_with_heartbeat(
                agent_id="agt-smoke",
                timeout_sec=1800,
                store=store,
                repo_cfg=cfg,
                intake=intake,
                state=state,
                runner=cast(Any, runner),
                stage=State.IMPLEMENTING,
                substep=None,
                round_num=1,
            )
            self.assertEqual(result, AgentStatus(agent_id="agt-smoke", status="idle"))
            self.assertEqual(runner.wait_calls, [("agt-smoke", 1800)])
            self.assertEqual(runner.send_calls, [])
            # Give daemon thread a tiny moment to observe stop_event and exit cleanly
            deadline = 0.5
            step = 0.01
            waited = 0.0
            while waited < deadline:
                alive = [
                    t
                    for t in threading.enumerate()
                    if t.name == f"factory-heartbeat-{state.run_id}" and t.is_alive()
                ]
                if not alive:
                    break
                threading.Event().wait(step)
                waited += step
            self.assertEqual(
                [
                    t
                    for t in threading.enumerate()
                    if t.name == f"factory-heartbeat-{state.run_id}" and t.is_alive()
                ],
                [],
            )

    def test_render_delivery_and_escalation_reports_include_concurrency_and_rework_metrics(self) -> None:
        intake = _make_intake()
        state_m = _make_state(state=State.MERGED)
        state_m.concurrency_metrics.queued_wait_sec = 12.5
        state_m.concurrency_metrics.pre_verify_merge_wait_sec = 4.25
        state_m.concurrency_metrics.pre_verify_merge_waited = True
        state_m.concurrency_metrics.pre_verify_merge_wait_reason = "holder_released"
        state_m.concurrency_metrics.group_lock_wait_sec = 2.5
        state_m.concurrency_metrics.verify_slot_wait_sec = 8.0
        state_m.concurrency_metrics.merge_lock_wait_sec = 3.5
        state_m.concurrency_metrics.auto_rebase_count = 2
        state_m.concurrency_metrics.baseline_reverify_count = 1
        state_m.concurrency_metrics.baseline_rereview_count = 1
        state_m.concurrency_metrics.conflict_escalation_count = 0

        delivery = render_delivery_report(intake, state_m)
        self.assertIn("## 并发与返工统计", delivery)
        self.assertIn("`queued_wait_sec`: 12.5s", delivery)
        self.assertIn("`pre_verify_merge_wait_sec`: 4.25s", delivery)
        self.assertIn("holder_released", delivery)
        self.assertIn("`group_lock_wait_sec`: 2.5s", delivery)
        self.assertIn("`verify_slot_wait_sec`: 8.0s", delivery)
        self.assertIn("`merge_lock_wait_sec`: 3.5s", delivery)
        self.assertIn("`auto_rebase_count`: 2", delivery)
        self.assertIn("`baseline_reverify_count`: 1", delivery)
        self.assertIn("`baseline_rereview_count`: 1", delivery)
        self.assertIn("`conflict_escalation_count`: 0", delivery)

        state_e = _make_state(
            state=State.ESCALATED,
            escalation=EscalationInfo(
                code="MERGE_CONFLICT",
                reason="Conflict on shared.txt",
                paused_from_state=State.MERGING,
            ),
        )
        state_e.concurrency_metrics.conflict_escalation_count = 1
        state_e.concurrency_metrics.merge_lock_wait_sec = 5.0
        escalation = render_escalation_report(intake, state_e, Path("/tmp/run-esc"))
        self.assertIn("## 证据与日志路径", escalation)
        self.assertIn("## 建议恢复操作", escalation)
        self.assertIn("## 并发与返工统计", escalation)
        self.assertIn("`conflict_escalation_count`: 1", escalation)
        self.assertIn("`merge_lock_wait_sec`: 5.0s", escalation)
        self.assertIn("`group_lock_wait_sec`: 0.0s", escalation)

    def test_reports_render_review_budget_breakdown_and_trace(self) -> None:
        intake = _make_intake()
        cfg = RepoConfig(
            name="demo-repo",
            root="/tmp/demo-repo",
            budgets=BudgetsConfig(max_review_rounds=3, max_conflict_review_compensations=3),
        )
        state = _make_state(
            state=State.ESCALATED,
            escalation=EscalationInfo(
                code="MERGE_CONFLICT",
                reason="PR #42 has merge conflicts",
                paused_from_state=State.MERGING,
            ),
        )
        state.budgets.review_rounds = 3
        state.extra_budgets.review_rounds = 2
        state.conflict_review_compensations = 3
        state.pending_conflict_review_compensation = PendingConflictReviewCompensation(
            pr_number=42,
            invalidated_head_sha="sha-old",
            source="merging_pr_conflict",
        )
        state.history = [
            {
                "from": "REVERIFYING",
                "to": "REVIEWING",
                "event": "reverify_passed",
                "review_budget_compensated": 1,
                "review_budget_compensation_reason": "merging_pr_conflict",
                "invalidated_review_head_sha": "sha-old",
                "new_head_sha": "sha-new",
                "conflict_review_compensations": 3,
                "effective_review_limit": 8,
            },
            {"from": "MERGING", "to": "MERGED", "event": "merged", "merge_commit_sha": "deadbeef"},
        ]

        delivery = render_delivery_report(intake, state, repo_cfg=cfg)
        escalation = render_escalation_report(intake, state, Path("/tmp/run-rb"), repo_cfg=cfg)

        for label, report in (("delivery", delivery), ("escalation", escalation)):
            with self.subTest(report=label):
                self.assertIn("## 检视额度明细", report)
                self.assertIn("`base_limit`: 3", report)
                self.assertIn("`used`: 3", report)
                self.assertIn("`manual_extra`: 2", report)
                self.assertIn("`conflict_compensated`: 3", report)
                self.assertIn("`compensation_cap`: 3", report)
                self.assertIn("`effective_limit`: 8", report)
                self.assertIn("`remaining`: 5", report)
                self.assertIn("merging_pr_conflict", report)
                self.assertIn("sha-old", report)
                self.assertIn("sha-new", report)

        # Delivery report history trace also annotates compensated reverify_passed
        self.assertIn("sha-old->sha-new", delivery)

        # Backward-compatible calls without repo_cfg still work with default BudgetsConfig()
        delivery_default = render_delivery_report(intake, state)
        escalation_default = render_escalation_report(intake, state, Path("/tmp/run-rb"))
        self.assertIn("## 检视额度明细", delivery_default)
        self.assertIn("## 检视额度明细", escalation_default)
        self.assertIn("`base_limit`: 3", delivery_default)

        # finalize_run_reports_and_notify passes custom repo_cfg into written reports
        with tempfile.TemporaryDirectory() as tmp:
            custom_cfg = RepoConfig(
                name="demo-repo",
                root=tmp,
                desktop_notify=False,
                budgets=BudgetsConfig(max_review_rounds=4, max_conflict_review_compensations=2),
            )
            store_m = RunStore(Path(tmp) / "run-merged-custom")
            state_m = _make_state(state=State.MERGED, caller_agent_id=None)
            state_m.budgets.review_rounds = 1
            state_m.conflict_review_compensations = 2
            finalize_run_reports_and_notify(
                store_m, custom_cfg, intake, state_m, cast(Any, _RecordingRunner())
            )
            written_delivery = (store_m.run_dir / "delivery-report.md").read_text(encoding="utf-8")
            self.assertIn("`base_limit`: 4", written_delivery)
            self.assertIn("`compensation_cap`: 2", written_delivery)
            self.assertIn("`effective_limit`: 6", written_delivery)

            store_e = RunStore(Path(tmp) / "run-esc-custom")
            state_e = _make_state(
                state=State.ESCALATED,
                caller_agent_id=None,
                escalation=EscalationInfo(
                    code="MERGE_CONFLICT",
                    reason="Conflict",
                    paused_from_state=State.MERGING,
                ),
            )
            state_e.budgets.review_rounds = 2
            state_e.conflict_review_compensations = 1
            finalize_run_reports_and_notify(
                store_e, custom_cfg, intake, state_e, cast(Any, _RecordingRunner())
            )
            written_esc = (store_e.run_dir / "escalation-report.md").read_text(encoding="utf-8")
            self.assertIn("`base_limit`: 4", written_esc)
            self.assertIn("`compensation_cap`: 2", written_esc)
            self.assertIn("`effective_limit`: 5", written_esc)


if __name__ == "__main__":
    unittest.main()
