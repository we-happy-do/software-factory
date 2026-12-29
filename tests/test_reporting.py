"""Unit tests for L4 factory.reporting (reports & best-effort Paseo callbacks)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from factory.models import (
    DesignRef,
    EscalationInfo,
    IntakeSource,
    IntakeSpec,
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
    write_report,
)
from factory.runner.base import RunnerError
from factory.states import State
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


if __name__ == "__main__":
    unittest.main()
