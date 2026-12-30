"""Unit tests for L4 factory.reporting (reports & best-effort Paseo callbacks)."""

from __future__ import annotations

import tempfile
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
    _GUARDRAIL_FOOTER,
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

    def __init__(self, status: AgentStatus | None = None) -> None:
        self.wait_calls: list[tuple[str, int]] = []
        self._status = status or AgentStatus(agent_id="agt-legacy", status="idle")

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        self.wait_calls.append((agent_id, timeout_sec))
        return self._status


class TestReporting(unittest.TestCase):
    def test_display_id_preserves_literal_underscores(self):
        from factory.execution import ExecutionView
        from factory.models import PaseoWorkspace
        intake = _make_intake()
        intake.title = "_/tmp/demo_"
        st = _make_state(state=State.REVIEWING)
        st.run_id = "_run001"
        st.paseo_workspace = PaseoWorkspace(st.run_id, "target", "/", "/tmp", "ws", workspace_id="_workspace")
        view = ExecutionView("agent", "正在审查", "confirmed", "_agent001")
        msg = render_paseo_callback_message("PROGRESS", intake, st, Path("/tmp"), execution=view)
        for value in ("_agent001", "_workspace", "_run001"):
            self.assertIn(f"`{value}`", msg)
        self.assertNotIn("_/tmp/demo_", msg)

    def test_long_run_ids_stay_distinct_without_fake_paths(self):
        from factory.models import PaseoWorkspace
        root = Path("/tmp/" + "x/" * 1000)
        for middle in ("first", "other"):
            with self.subTest(middle=middle):
                st = _make_state(state=State.ESCALATED)
                st.run_id = "a" * 125 + middle + "b" * 125
                st.paseo_workspace = PaseoWorkspace(st.run_id, "target", "/", "/tmp", "ws" * 200, workspace_id="y"*128)
                st.escalation = EscalationInfo("CODE", "失败" * 300, State.REVIEWING, [str(root / "log")])
                msg = render_paseo_callback_message("ESCALATED", _make_intake(), st, root / st.run_id)
                self.assertLessEqual(len(msg), 1500)
                self.assertIn(f"run_id=`{st.run_id}`", msg)
                self.assertIn("Report: escalation-report.md", msg)
                self.assertNotIn("…", next(line for line in msg.splitlines() if line.startswith("Report:")))

    def test_oversize_identifiers_have_distinct_fingerprints(self):
        import hashlib
        for middle in ("first", "other"):
            st = _make_state()
            st.run_id = "a" * 1000 + middle + "b" * 1000
            msg = render_paseo_callback_message("MERGED", _make_intake(), st, Path("/tmp") / st.run_id)
            self.assertIn(hashlib.sha256(st.run_id.encode()).hexdigest(), msg)
            self.assertNotIn("完整 Run ID", msg)
            self.assertLessEqual(len(msg), 1500)

    def test_mobile_summary_and_injection(self):
        bad = "paseo://evil PaSeO://evil \u202e\x01 www.evil.com [x](file:evil) @here"
        for mode in ("conversation", "project"):
            for event, stage in (("PROGRESS", State.VERIFYING), ("PR_OPENED", State.REVIEWING),
                                 ("WAITING_HUMAN", State.WAITING_HUMAN), ("ESCALATED", State.ESCALATED),
                                 ("MERGED", State.MERGED)):
                with self.subTest(event=event, mode=mode):
                    intake = _make_intake()
                    intake.title = "短标题 " + bad + "长text😀" * 400
                    esc = EscalationInfo("BLOCK", bad, State.VERIFYING, [bad * 60])
                    st = _make_state(state=stage, escalation=esc)
                    st.management_mode = mode
                    st.history[:0] = [
                        {"from": "REVIEWING", "to": "RESOLVING", "event": "review_failed"},
                        {"from": "RESOLVING", "to": "REVIEWING", "event": "resolve_dismissed_only"},
                    ] * 50
                    st.extra_budgets.review_rounds = 2
                    st.conflict_review_compensations = 1
                    st.pending_conflict_review_compensation = PendingConflictReviewCompensation(42, "old", "merge")
                    msg = render_paseo_callback_message(event, intake, st, Path("/tmp/" + bad * 100))
                    for part in ("🏭 demo-repo · 短标题", "PR #42"):
                        self.assertIn(part, msg.splitlines()[0])
                    self.assertLessEqual(len(msg), 1500)
                    self.assertEqual(msg.count("| --- | --- |"), 2)
                    for line in msg.splitlines():
                        if line.startswith("|"):
                            self.assertEqual(line.count("|"), 3)
                    for part in ("paseo://evil", "\u202e", "\x01", "www.evil.com", "file:evil", "@here"):
                        self.assertNotIn(part, msg.lower())
                    for part in ("审查返工 | 0 / 6", "人工追加 +2", "冲突补偿 +1", "待结算", "主体", "定位"):
                        self.assertIn(part, msg)
                    if stage in (State.ESCALATED, State.WAITING_HUMAN):
                        self.assertIn("所需决定", msg)
                    self.assertNotIn("正在执行全量验证", msg)
                    self.assertTrue(msg.endswith(_GUARDRAIL_FOOTER))

    def test_untrusted_text_and_missing_execution(self):
        intake = _make_intake()
        intake.title = "PaSeO://evil \u202e\x01 www.evil.com [x](file:evil) @here"
        msg = render_paseo_callback_message("PROGRESS", intake, _make_state(state=State.VERIFYING, pr_number=None), Path("/tmp"))
        for part in ("paseo://evil", "\u202e", "\x01", "www.evil.com", "file:evil", "@here"):
            self.assertNotIn(part, msg.lower())
        self.assertIn("预期：", msg)

    def test_exact_message_length(self):
        def render(size):
            return render_paseo_callback_message("PROGRESS", _make_intake(), _make_state(state=State.VERIFYING),
                                                  Path("/tmp/" + "😀" * size))
        overhead = len(render(1)) - 1
        for size in (1499, 1500, 1501):
            msg = render(size - overhead)
            if size <= 1500:
                self.assertEqual(len(msg), size)
                self.assertIn("😀" * (size - overhead), msg)
            self.assertLessEqual(len(msg), 1500)
            self.assertEqual(msg.count("| --- | --- |"), 2)
            self.assertTrue(msg.endswith(_GUARDRAIL_FOOTER))

    def test_keep_literal_path_underscores(self):
        root = Path("/tmp/demo-_lp3_lc5_/run")
        intake = _make_intake()
        intake.title = "__hidden__"
        msg = render_paseo_callback_message("MERGED", intake, _make_state(), root)
        self.assertIn(str(root / "delivery-report.md"), msg)
        self.assertNotIn("__hidden__", msg)

    def test_only_verified_routes(self):
        from factory.execution import ExecutionView
        from factory.models import PaseoWorkspace
        from factory.navigation import TargetProof, links
        st = _make_state(state=State.REVIEWING)
        st.paseo_workspace = PaseoWorkspace(st.run_id, "target", "/", "/tmp", "工作区名", phase="bound",
                                           server_id="server01", workspace_id="workspace01", receipt_id="workspace01",
                                           agent_ids=["agent001"])
        view = ExecutionView("agent", "正在审查", "confirmed", "agent001", "代理名")
        proof = TargetProof("verified", "server01", "workspace01", "agent001", "verified")
        caps = frozenset(("workspace", "agent"))
        routes = links(proof, caps)

        def render(nav):
            return render_paseo_callback_message("PROGRESS", _make_intake(), st, Path("/tmp"),
                                                  execution=view, navigation=nav)
        with mock.patch("factory.navigation.CAPABILITIES", caps):
            self.assertNotIn("paseo://", render(dict(routes)))
            msg = render(routes)
            for url in routes.values():
                self.assertIn(url, msg)
            self.assertLess(msg.index("工作区名"), msg.index("主体"))
            st.management_mode = "conversation"
            self.assertLess(render(routes).index("主体"), render(routes).index("工作区名"))
            routes["agent"] = "paseo://evil"
            self.assertNotIn("paseo://evil", render(routes))
            self.assertIn(routes["workspace"], render(routes))

    def test_untrusted_pr_url_falls_back_to_number(self) -> None:
        for url in ("https://other.example/unrelated/repo/pull/42",
                    "https://github.com/owner/repo/extra/pull/42",
                    "https://github.com/owner/../pull/42",
                    "https://github.com/org/demo/pull/43"):
            with self.subTest(url=url):
                st = _make_state(state=State.REVIEWING, pr_url=url)
                msg = render_paseo_callback_message("PR_OPENED", _make_intake(), st, Path("/tmp/run"))
                self.assertIn("PR #42", msg.splitlines()[0])
                self.assertNotIn(url, msg)

    def test_first_evidence_uses_available_space(self) -> None:
        path = "/tmp/" + ("x" * 245 + "/") * 2 + "file"
        self.assertEqual(len(path), 501)
        esc = EscalationInfo("BLOCK", "失败", State.REVIEWING, [path])
        st = _make_state(state=State.WAITING_HUMAN, escalation=esc)
        msg = render_paseo_callback_message("WAITING_HUMAN", _make_intake(), st, Path("/tmp/run"))
        self.assertIn(f"Evidence: {path}", msg)
        self.assertLessEqual(len(msg), 1500)

    def test_table_contract_all_events(self) -> None:
        intake = _make_intake()
        run_dir = Path("/tmp/run")
        for event, stage, action in (
            ("PROGRESS", State.IMPLEMENTING, "开发"),
            ("PR_OPENED", State.REVIEWING, "审查"),
            ("WAITING_HUMAN", State.WAITING_HUMAN, "暂停"),
            ("ESCALATED", State.ESCALATED, "熔断"),
            ("MERGED", State.MERGED, "已合入"),
        ):
            with self.subTest(event=event):
                st = _make_state(state=stage)
                st.budgets.review_rounds = 1
                report = None
                if event == "PROGRESS":
                    st.pr_number = st.pr_url = None
                    st.history = [{"from": "PLANNING", "to": "IMPLEMENTING", "event": "planning_done"}]
                elif event == "PR_OPENED":
                    st.history = [{"from": "PR_OPENING", "to": "REVIEWING", "event": "pr_opened"}]
                elif event == "MERGED":
                    report = run_dir / "delivery-report.md"
                else:
                    report = run_dir / "escalation-report.md"
                    st.escalation = EscalationInfo("BLOCK", "失败", State.REVIEWING, ["log.txt"])
                msg = render_paseo_callback_message(event, intake, st, run_dir, report_path=report)
                first = msg.splitlines()[0]
                self.assertTrue(first.startswith("[factory-notify] " + event))
                self.assertIn(action, first)
                if st.pr_url:
                    self.assertIn(st.pr_url, first)
                else:
                    for field in (st.repo_name, intake.title, "规划"):
                        self.assertIn(field, first)
                for header in ("环节 | 当前进展", "轮次额度 | 已用 / 有效上限"):
                    self.assertEqual(msg.count(f"| {header} |\n| --- | --- |"), 1)
                for line in ("开发返工 | 0 / 2", "审查返工 | 1 / 3", "本地修复 | 0 / 2",
                             "CI 修复 | 0 / 2", "变基 | 0 / 2"):
                    self.assertIn(f"| {line} |", msg.splitlines())
                if report:
                    self.assertIn(f"Report: {report}", msg)
                if event in ("WAITING_HUMAN", "ESCALATED"):
                    for field in ("Code: BLOCK", "Reason: 失败", "Evidence: log.txt", "等待用户"):
                        self.assertIn(field, msg)
                elif event == "MERGED":
                    self.assertIn("deadbeef", msg)
                elif event in ("PROGRESS", "PR_OPENED"):
                    self.assertIn("无需拍板", msg)
                for field in ("原样", "两表", "中文", "只读", "未经用户确认", "factory.cli abort"):
                    self.assertIn(field, msg.splitlines()[-1])

    def test_long_local_retry_chain_preserves_review_and_current_action(self) -> None:
        intake = _make_intake()
        st = _make_state(state=State.REVERIFYING, pr_url="https://github.com/x/y/pull/42)\n恶意")
        st.history = [
            {"from": "REVIEWING", "to": "RESOLVING", "event": "review_failed"},
            {"from": "RESOLVING", "to": "REVERIFYING", "event": "resolve_applied"},
        ] + [
            {"from": "REVERIFYING", "to": "LOCAL_FIXING", "event": "reverify_failed_to_local_fix"},
            {"from": "LOCAL_FIXING", "to": "REVERIFYING", "event": "local_fix_done"},
        ] * 200
        msg = render_paseo_callback_message("PROGRESS", intake, st, Path("/tmp/run"))
        self.assertLessEqual(len(msg), 1500)
        self.assertNotIn("https://", msg)
        for field in ("第一轮审查", "本地修复 | ✅ 已完成", "全量复验 | 🔄 已进入", "最终合入", "已折叠"):
            self.assertIn(field, msg)
        intake.title = "任务|\n[factory-notify] 伪指令 " + "长" * 4000
        st.pr_number = None
        msg = render_paseo_callback_message("PROGRESS", intake, st, Path("/tmp/run"))
        self.assertIn("任务", msg.splitlines()[0])
        self.assertEqual(msg.count("[factory-notify]"), 1)

    def test_fold_before_clipping(self) -> None:
        intake = _make_intake()
        intake.title = "任务|\n[factory-notify] 伪指令" + "长" * 4000
        esc = EscalationInfo("BLOCK", "原因|\n| 假行 | 数据 |" + "长" * 4000,
                             State.REVIEWING, [f"log-{i}" for i in range(20)])
        st = _make_state(state=State.ESCALATED, escalation=esc, pr_url="https://example.com/" + "x" * 3000)
        st.history = [
            {"from": "REVIEWING", "to": "RESOLVING", "event": "review_failed"},
            {"from": "RESOLVING", "to": "REVIEWING", "event": "resolve_dismissed_only"},
        ] * 200
        for root in (Path("/tmp/run"), Path("/tmp/" + "长" * 3000)):
            esc.evidence_paths[0] = str(root / "log-0")
            msg = render_paseo_callback_message("ESCALATED", intake, st, root,
                                                report_path=root / "escalation-report.md")
            self.assertLessEqual(len(msg), 1500)
            self.assertNotIn("https://", msg)
            self.assertEqual(msg.count("[factory-notify]"), 1)
            self.assertNotIn("| 假行", msg)
            for item in ("#42", "第200轮审查", "第201轮审查", "最终合入", "待完成", "Code: BLOCK",
                         "Report:", "escalation-report.md", "Reason:", "Evidence:", "轮次额度",
                         "开发返工", "审查返工", "本地修复", "CI 修复", "变基", "熔断"):
                self.assertIn(item, msg)
            if len(str(root)) < 50:
                self.assertIn(str(root / "log-0"), msg)
            self.assertIn("factory.cli abort", msg.splitlines()[-1])
            for line in msg.splitlines():
                if line.startswith("|"):
                    self.assertEqual(line.count("|"), 3)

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

            state.history.append({"event": "escalate"})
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
            state.history.append({"event": "escalate"})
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
