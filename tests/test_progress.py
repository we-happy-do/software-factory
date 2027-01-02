"""Progress follows recorded transitions and the current budget snapshot."""

import unittest
from dataclasses import replace
from itertools import product
from pathlib import Path
from types import SimpleNamespace

from factory import machine, progress
from factory.models import (
    ActiveAgentRef,
    BudgetsConfig,
    CIStatus,
    CSRResolveOutcome,
    CSRReviewOutcome,
    PendingDispatch,
    RepoConfig,
    RunState,
)
from factory.progress import build_progress, select_event
from factory.queue_relay_helpers import build_run_status_payload
from factory.queue_scheduler import activate_queued_resume, park_resumed_in_queue
from factory.reporting import render_paseo_callback_message
from factory.states import ReverifyOrigin, State, VerifySubstep


class ProgressTests(unittest.TestCase):
    cfg = RepoConfig(name="test", root="/tmp/test")

    def test_progress_matches_status_and_callback(self):
        st = RunState("run", "test", state=State.REVERIFYING)
        status = build_run_status_payload(st, self.cfg)
        msg = render_paseo_callback_message(
            "PROGRESS", SimpleNamespace(title="test"), st, Path("/tmp")
        )
        self.assertIn("| 全量复验 | 🔄 进行中 |", msg)
        self.assertIn("全量复验 · 🔄 进行中", msg.splitlines()[0])
        self.assertIn(status["progress"]["summary"], msg.splitlines()[0])
        self.assertIn(status["progress"]["tables"], msg)

    def start_review(self):
        state = RunState(
            run_id="run",
            repo_name="test",
            state=State.PR_OPENING,
            branch="factory/test",
            worktree_path="/tmp/test-worktree",
        )
        return machine.on_pr_opened(
            state, pr_number=1, pr_url="https://example.com/pr/1", head_sha="old"
        )

    def review(self, state, *, passed=True, score=None):
        return machine.on_review_done(
            state,
            CSRReviewOutcome(state.head_sha, passed, score=score, blocking_count=2),
            self.cfg,
        )

    def test_event_precedence(self):
        review = self.start_review()
        for pr, current, legacy, interval in product(
            (False, True), (False, True), (False, True), (0, 300)
        ):
            events = [
                event
                for event, enabled in zip(
                    ("PR_OPENED", "PROGRESS", "HEARTBEAT"), (pr, current, legacy), strict=True
                )
                if enabled
            ]
            with self.subTest(events=events, interval=interval):
                cfg = replace(self.cfg, paseo_notify_events=events, heartbeat_interval_sec=interval)
                expected = (
                    "PR_OPENED" if pr else "PROGRESS" if current or (legacy and interval) else None
                )
                self.assertEqual(progress.select_event(review, cfg), expected)

        for event, src, dst in (
            ("workspace_ready", "DESIGN_FROZEN", "WORKSPACE_READY"),
            ("verify_substep_done", "VERIFYING", "VERIFYING"),
            ("planning_done", "IMPLEMENTING", "IMPLEMENTING"),
            ("park_resumed_in_queue", "VERIFYING", "QUEUED"),
            ("aborted", "REVIEWING", "ABORTED"),
            ("escalate", "VERIFYING", "ESCALATED"),
            ("waiting_human", "VERIFYING", "WAITING_HUMAN"),
            ("merged", "MERGING", "MERGED"),
            ("unrecognized", "PR_OPENING", "REVIEWING"),
            ("pr_opened", "REVERIFYING", "REVIEWING"),
        ):
            with self.subTest(event=event, src=src, dst=dst):
                state = replace(
                    review, state=State(dst), history=[{"event": event, "from": src, "to": dst}]
                )
                cfg = replace(self.cfg, paseo_notify_events=["PROGRESS", "PR_OPENED"])
                self.assertIsNone(progress.select_event(state, cfg))

        for event, src, dst in (
            ("escalate", "VERIFYING", "ESCALATED"),
            ("waiting_human", "VERIFYING", "WAITING_HUMAN"),
            ("merged", "MERGING", "MERGED"),
        ):
            with self.subTest(event=event):
                state = replace(
                    review, state=State(dst), history=[{"event": event, "from": src, "to": dst}]
                )
                cfg = replace(self.cfg, paseo_notify_events=["PROGRESS", dst])
                self.assertEqual(progress.select_event(state, cfg), dst)

    def test_resume_event_skips_unfinished_dispatch(self):
        cfg = self.cfg
        impl = machine.start_planning(
            RunState(run_id="run", repo_name="test", state=State.WORKSPACE_READY)
        )
        for active, pending in (
            (ActiveAgentRef("A", State.IMPLEMENTING), None),
            (
                None,
                PendingDispatch(
                    "t", State.IMPLEMENTING, None, 1, "test", "original.json", receipt_agent_id="A"
                ),
            ),
            (None, None),
        ):
            state = replace(impl, active_agent=active, pending_dispatch=pending)
            paused = machine.escalate(state, "WORKER_CRASHED", "crash", [])
            self.assertEqual(select_event(paused, cfg), "ESCALATED")
            resumed = machine.apply_resume(paused, cfg)
            parked = park_resumed_in_queue(paused, resumed, queued_at="now")
            for restored in (resumed, activate_queued_resume(parked)):
                with self.subTest(
                    event=restored.history[-1]["event"], active=bool(active), pending=bool(pending)
                ):
                    self.assertEqual(
                        (restored.active_agent, restored.pending_dispatch), (active, pending)
                    )
                    self.assertIsNone(select_event(restored, replace(cfg, paseo_notify_events=[])))
                    self.assertEqual(
                        select_event(restored, cfg), None if (active or pending) else "PROGRESS"
                    )

    def test_limits_and_local_reset(self):
        state = self.start_review()
        state = self.review(state, passed=False)
        state = machine.on_resolve_done(
            state, CSRResolveOutcome("dismissed_only"), "old-tree", self.cfg
        )
        state.budgets.local_fix_rounds = 1
        state = self.review(state, passed=False)
        self.assertEqual((state.budgets.review_rounds, state.budgets.local_fix_rounds), (2, 0))
        self.assertEqual(build_progress(state, self.cfg).quotas[2][1], 0)

        cfg = RepoConfig(
            name="test",
            root="/tmp/test",
            budgets=BudgetsConfig(
                max_dev_fix_rounds=2,
                max_review_rounds=3,
                max_local_fix_rounds=4,
                max_ci_fix_rounds=5,
            ),
        )
        state = machine.escalate(
            RunState(run_id="run", repo_name="test", state=State.MERGING),
            "MERGE_CONFLICT",
            "conflict",
            [],
        )
        for key in vars(state.extra_budgets):
            setattr(state.extra_budgets, key, 1)
        before = state.to_dict()
        self.assertEqual([q[2] for q in build_progress(state, cfg).quotas], [3, 4, 5, 6])
        self.assertEqual(state.to_dict(), before)

    def test_review_budget_stop_preserves_blocked_round_after_resume(self):
        state = self.start_review()
        for _ in range(2):
            state = self.review(state, passed=False)
            state = machine.on_resolve_done(
                state, CSRResolveOutcome("dismissed_only"), "old-tree", self.cfg
            )
        paused = self.review(state, passed=False)
        stopped = build_progress(paused, self.cfg)
        self.assertIn("第三轮审查", stopped.summary)
        self.assertIn("BUDGET_EXHAUSTED", stopped.summary)
        self.assertNotIn("第四轮审查", str(stopped.rows))
        self.assertEqual(stopped.quotas[1], ("审查返工", 2, 2))

        resumed = machine.apply_resume(paused, self.cfg, extra_rounds=1)
        active = build_progress(resumed, self.cfg)
        self.assertIn("第四轮审查", active.summary)
        self.assertIn("🔄", dict(active.rows)["第四轮审查"])
        self.assertEqual(active.quotas[1], ("审查返工", 2, 3))

        conflict = machine.escalate(resumed, "MERGE_CONFLICT", "preflight conflict", [])
        retry = machine.apply_resume(conflict, self.cfg)
        final = self.review(retry, score=96)
        passed = build_progress(final, self.cfg)
        msg = render_paseo_callback_message(
            "PROGRESS", SimpleNamespace(title="test"), final, Path("/tmp")
        )
        for part in ("第四轮审查 | ✅ 通过，评分 96", "审查返工 | 2 / 3", "人工追加 +1"):
            self.assertIn(part, msg)
        self.assertIn("第四轮审查", passed.summary)
        self.assertIn("✅ 通过，评分 96", dict(passed.rows)["第四轮审查"])
        self.assertNotIn("第五轮审查", str(passed.rows))
        self.assertEqual(passed.quotas[1], ("审查返工", 2, 3))
        for view in (stopped, active, passed):
            self.assertEqual([name for name, _ in view.rows].count("第三轮审查"), 1)
            self.assertIn("BUDGET_EXHAUSTED", dict(view.rows)["第三轮审查"])

    def test_repeated_blockers_end_a_review_without_consuming_rework(self):
        outcome = CSRReviewOutcome("old", False, open_blocking_fps=["same"])
        state = machine.on_review_done(self.start_review(), outcome, self.cfg)
        state = machine.on_resolve_done(
            state, CSRResolveOutcome("dismissed_only"), "old-tree", self.cfg
        )
        paused = machine.on_review_done(state, outcome, self.cfg)
        resumed = build_progress(machine.apply_resume(paused, self.cfg), self.cfg)
        self.assertIn("第三轮审查", resumed.summary)
        self.assertIn("NO_PROGRESS", dict(resumed.rows)["第二轮审查"])
        self.assertEqual(resumed.quotas[1], ("审查返工", 1, 2))

    def test_review_cycles(self):
        state = self.review(self.start_review(), passed=False)
        state = machine.on_resolve_done(
            state, CSRResolveOutcome("dismissed_only"), "old-tree", self.cfg
        )
        paused = machine.escalate(state, "MERGE_CONFLICT", "preflight conflict", [])
        interrupted = build_progress(paused, self.cfg)
        self.assertIn("第二轮审查", dict(interrupted.rows))
        self.assertNotIn("✅ 通过", str(interrupted.rows))
        state = machine.apply_resume(paused, self.cfg)
        self.assertIn("第二轮审查", dict(build_progress(state, self.cfg).rows))
        state = self.review(state, score=96)
        view = build_progress(state, self.cfg)
        self.assertIn("第二轮审查", dict(view.rows))
        self.assertEqual(view.quotas[1], ("审查返工", 1, 2))
        for text in ("96", "2 个阻塞", "驳回"):
            self.assertIn(text, str(view.rows))
        for text in ("96/5", "已修改", "第三轮审查"):
            self.assertNotIn(text, str(view.rows))

    def test_merge_rebase_failure_invalidates_both_approvals(self):
        state = self.review(self.start_review())
        state = machine.on_ci_result(state, ci_status=CIStatus("old", "SUCCESS"), repo_cfg=self.cfg)
        failed = machine.escalate(state, "MERGE_REBASE_FAILED", "git rebase failed", [])
        rows = build_progress(failed, self.cfg).rows
        for name in ("第一轮审查", "远端 CI"):
            self.assertIn("失效", next(text for label, text in rows if label == name))
        for label in ("变基后复验", "重新审查", "远端 CI", "最终合入"):
            self.assertIn((label, "⏳ 待完成"), rows)

    def test_merge_ci_regression_invalidates_only_ci(self):
        state = self.review(self.start_review())
        state = machine.on_ci_result(state, ci_status=CIStatus("old", "SUCCESS"), repo_cfg=self.cfg)
        failed = machine.escalate(state, "MERGE_GATE_CI_NOT_GREEN", "CI state is 'FAILURE'", [])
        rows = build_progress(failed, self.cfg).rows
        self.assertEqual(dict(rows)["第一轮审查"], "✅ 通过")
        self.assertIn("失效", next(text for label, text in rows if label == "远端 CI"))
        self.assertIn(("远端 CI", "⏳ 待重新确认"), rows)
        self.assertIn(("最终合入", "⏳ 待完成"), rows)
        self.assertNotIn("重新审查", dict(rows))

    def test_pre_review_rebase_is_visible_without_skipping_review(self):
        pending = machine.on_merge_behind_rebased(
            self.start_review(), repo_cfg=self.cfg, head_sha="new"
        )
        done = machine.on_reverify_done(pending, passed=True, repo_cfg=self.cfg, head_sha="new")
        rows = build_progress(done, self.cfg).rows
        self.assertIn(("变基", "✅ 已完成"), rows)
        self.assertIn(("变基后复验", "✅ 通过"), rows)
        self.assertEqual(done.state, State.REVIEWING)

    def test_review_carryover_and_fallback(self):
        state = machine.on_ci_result(
            self.review(self.start_review()),
            ci_status=CIStatus("old", "SUCCESS"),
            repo_cfg=self.cfg,
        )
        pending = machine.on_merge_behind_rebased(
            state, repo_cfg=self.cfg, head_sha="new", preserve_review=True
        )
        self.assertFalse(pending.last_review_merge_allowed)
        rows = build_progress(pending, self.cfg).rows
        self.assertIn(("第一轮审查", "✅ 通过"), rows)
        self.assertNotIn("重新审查", dict(rows))
        self.assertTrue(any(label == "远端 CI" and "失效" in text for label, text in rows))
        ci = machine.on_reverify_done(
            RunState.from_dict(pending.to_dict()), passed=True, repo_cfg=self.cfg, head_sha="new"
        )
        self.assertEqual(ci.state, State.CI_WAITING)
        self.assertIsNone(ci.review_carryover_head_sha)
        self.assertEqual(select_event(ci, self.cfg), "PROGRESS")
        self.assertIn(
            ("变基后复验", "✅ 通过（沿用已通过审查）"), build_progress(ci, self.cfg).rows
        )
        failed = machine.on_reverify_done(pending, passed=False, repo_cfg=self.cfg)
        self.assertIn("失效", dict(build_progress(failed, self.cfg).rows)["第一轮审查"])
        ci_failed = machine.on_ci_result(
            ci, ci_status=CIStatus("new", "FAILURE"), repo_cfg=self.cfg
        )
        paused = machine.escalate(pending, "WORKER_CRASHED", "pause", [])
        for retry in (
            machine.on_local_fix_done(failed, tree_fp="fixed"),
            machine.on_ci_fix_done(ci_failed, tree_fp="fixed"),
            machine.apply_resume(paused, self.cfg),
        ):
            self.assertIsNone(retry.review_carryover_head_sha)
            self.assertEqual(
                machine.on_reverify_done(
                    retry, passed=True, repo_cfg=self.cfg, head_sha="fixed"
                ).state,
                State.REVIEWING,
            )
        drift = machine.on_reverify_done(pending, passed=True, repo_cfg=self.cfg, head_sha="other")
        self.assertEqual(drift.state, State.REVIEWING)
        self.assertIn("失效", dict(build_progress(drift, self.cfg).rows)["第一轮审查"])
        for changed in (
            replace(state, last_review_head_sha="stale"),
            replace(state, last_review_merge_allowed=False),
            replace(state, last_review_blocking_fps=["fp"]),
            replace(state, state=State.REVIEWING),
            replace(state, history=[{"accept_review": True, "head_sha": "old"}]),
        ):
            retry = machine.on_merge_behind_rebased(
                changed, repo_cfg=self.cfg, head_sha="new", preserve_review=True
            )
            self.assertIsNone(retry.review_carryover_head_sha)

    def test_legacy_budget_resume(self):
        cfg = RepoConfig.from_dict(dict(self.cfg.to_dict(), budgets={"max_rebase_rounds": 0}))
        paused = machine.escalate(
            RunState("r", "test", State.MERGING),
            "BUDGET_EXHAUSTED",
            "rebase_rounds limit reached",
            [],
        )
        old = RunState.from_dict(
            dict(paused.to_dict(), budgets={"rebase_rounds": 3}, extra_budgets={"rebase_rounds": 1})
        )
        resumed = machine.apply_resume(old, cfg)
        self.assertEqual(resumed.state, State.MERGING)
        self.assertNotIn("max_rebase_rounds", cfg.budgets.to_dict())
        self.assertNotIn("rebase_rounds", resumed.budgets.to_dict())
        self.assertEqual(
            [q[0] for q in build_progress(resumed, cfg).quotas],
            ["开发返工", "审查返工", "本地修复", "CI 修复"],
        )

    def test_rollback_and_resume(self):
        state = self.review(self.start_review(), score=96)
        state = machine.on_ci_result(state, ci_status=CIStatus("old", "FAILURE"), repo_cfg=self.cfg)
        state = machine.on_ci_fix_done(state, tree_fp="fixed")
        text = str(build_progress(state, self.cfg).rows)
        for expected in ("失效", "全量复验", "重新审查", "远端 CI", "最终合入"):
            self.assertIn(expected, text)
        state = machine.on_reverify_done(state, passed=True, repo_cfg=self.cfg, head_sha="fixed")
        state = self.review(state)
        state = machine.on_ci_result(
            state, ci_status=CIStatus("fixed", "SUCCESS"), repo_cfg=self.cfg
        )
        rebased = machine.on_merge_behind_rebased(state, repo_cfg=self.cfg, head_sha="rebased")
        rows = dict(build_progress(rebased, self.cfg).rows)
        self.assertIn("失效", rows["第二轮审查"])
        self.assertTrue(
            any(
                label == "远端 CI" and text.startswith("✅ 通过") and "失效" in text
                for label, text in build_progress(rebased, self.cfg).rows
            )
        )
        self.assertIn("变基后复验", rows)
        self.assertNotIn("已合入", str(rows))

        stale = machine.escalate(
            state, "MERGE_GATE_STALE_BEHIND", "remote still reports BEHIND", []
        )
        stale_rows = dict(build_progress(stale, self.cfg).rows)
        self.assertEqual(stale_rows["第二轮审查"], "✅ 通过")
        self.assertEqual(stale_rows["远端 CI"], "✅ 通过")
        self.assertIn("已熔断", stale_rows["合入终检"])
        self.assertNotIn("变基后复验", stale_rows)

        paused = machine.escalate(state, "MERGE_CONFLICT", "conflict", [])
        resumed = machine.apply_resume(paused, self.cfg, reverify=True)
        parked = park_resumed_in_queue(paused, resumed, queued_at="now", block_reason="REPO_BUSY")
        before = build_progress(parked, self.cfg)
        self.assertEqual(before.quotas, build_progress(paused, self.cfg).quotas)
        self.assertIn("变基后复验", str(before.rows))
        self.assertIn("失效", str(before.rows))
        state = activate_queued_resume(parked)
        state = machine.on_reverify_done(state, passed=True, repo_cfg=self.cfg, head_sha="new")
        limits_before = [q[2] for q in before.quotas]
        self.assertEqual(
            [
                q[2] - limit
                for q, limit in zip(
                    build_progress(state, self.cfg).quotas, limits_before, strict=True
                )
            ],
            [0, 0, 0, 0],
        )

    def test_remote_ci_recovered_fix_preserves_review_approval(self):
        state = self.review(self.start_review(), score=96)
        state = machine.on_ci_result(state, ci_status=CIStatus("old", "FAILURE"), repo_cfg=self.cfg)
        state.last_stage_tree_fp = "unchanged-tree"
        recovered = machine.on_ci_fix_done(
            state, tree_fp="unchanged-tree", remote_ci_recovered=True
        )
        rows = build_progress(recovered, self.cfg).rows
        self.assertEqual(dict(rows)["第一轮审查"], "✅ 通过，评分 96")
        self.assertIn(("CI 修复", "✅ 已完成"), rows)
        self.assertNotIn("重新审查", dict(rows))

    def test_ci_timeout_resume_keeps_merge_label_and_resets_retry_label(self):
        state = self.review(self.start_review())
        state = machine.on_ci_result(state, ci_status=CIStatus("old", "SUCCESS"), repo_cfg=self.cfg)
        state = machine.on_merge_behind_rebased(state, repo_cfg=self.cfg, head_sha="rebased")
        state = machine.on_reverify_done(state, passed=True, repo_cfg=self.cfg, head_sha="rebased")
        merge_pass = build_progress(state, self.cfg)
        self.assertTrue(merge_pass.summary.startswith("变基后复验"), merge_pass.summary)
        self.assertEqual([name for name, _ in merge_pass.rows].count("变基后复验"), 1)

        state = self.review(state)
        paused = machine.on_ci_result(
            state,
            ci_status=CIStatus("rebased", "TIMED_OUT"),
            repo_cfg=self.cfg,
        )
        self.assertEqual(paused.escalation.code, "CI_TIMEOUT")
        for queued in (False, True):
            with self.subTest(queued=queued):
                resumed = machine.apply_resume(paused, self.cfg, reverify=True)
                if queued:
                    parked = park_resumed_in_queue(
                        paused,
                        resumed,
                        queued_at="now",
                        block_reason="REPO_BUSY",
                    )
                    resumed = activate_queued_resume(parked)
                before = build_run_status_payload(resumed, self.cfg)["progress"]
                self.assertTrue(before["summary"].startswith("全量复验"), before["summary"])
                self.assertEqual(before["tables"].count("| 第二轮审查 |"), 1)
                self.assertNotIn("| 第三轮审查 |", before["tables"])
                self.assertEqual(before["tables"].count("| 变基后复验 |"), 1)

                for passed in (True, False):
                    with self.subTest(passed=passed):
                        final = machine.on_reverify_done(
                            resumed,
                            passed=passed,
                            repo_cfg=self.cfg,
                            head_sha="fixed",
                            tree_fp="fixed",
                        )
                        event = select_event(final, self.cfg)
                        self.assertEqual(event, "PROGRESS")
                        message = render_paseo_callback_message(
                            event,
                            SimpleNamespace(title="test"),
                            final,
                            Path("/tmp/test"),
                            repo_cfg=self.cfg,
                        )
                        progress = build_run_status_payload(final, self.cfg)["progress"]
                        self.assertTrue(
                            progress["summary"].startswith("全量复验"), progress["summary"]
                        )
                        self.assertEqual(progress["tables"].count("| 变基后复验 |"), 1)
                        self.assertIn("| 全量复验 |", progress["tables"])
                        self.assertEqual(message.count("| 变基后复验 |"), 1)
                        self.assertIn("| 全量复验 |", message)
                        self.assertIn(progress["summary"], message.splitlines()[0])
                        self.assertEqual(str(progress["summary"]).count("第三轮审查"), int(passed))
                        if not passed:
                            self.assertIn("本地修复", progress["summary"])

    def test_merge_reverify_failure_resume_keeps_merge_label(self):
        state = self.review(self.start_review())
        state = machine.on_ci_result(state, ci_status=CIStatus("old", "SUCCESS"), repo_cfg=self.cfg)
        state = machine.on_merge_behind_rebased(state, repo_cfg=self.cfg, head_sha="rebased")
        no_local_fix = replace(self.cfg, budgets=replace(self.cfg.budgets, max_local_fix_rounds=0))
        failed = machine.on_reverify_done(
            state,
            passed=False,
            repo_cfg=no_local_fix,
            head_sha="rebased",
            failure_summary="check failed",
        )
        self.assertEqual(failed.escalation.code, "BUDGET_EXHAUSTED")

        resumed = machine.apply_resume(failed, self.cfg, reverify=True)
        self.assertEqual(resumed.reverify_origin, ReverifyOrigin.MERGING_REBASE)
        passed = machine.on_reverify_done(
            resumed,
            passed=True,
            repo_cfg=self.cfg,
            head_sha="fixed",
            tree_fp="fixed",
        )
        view = build_progress(passed, self.cfg)
        self.assertTrue(view.summary.startswith("变基后复验"), view.summary)
        self.assertIn(("变基后复验", "✅ 通过"), view.rows)

    def test_status_variants(self):
        state = RunState(run_id="run", repo_name="test", state=State.VERIFYING)
        state = machine.on_verifying_step_done(
            state,
            substep=VerifySubstep.COMMIT_AND_VERIFY,
            passed=False,
            repo_cfg=self.cfg,
        )
        self.assertIn("初验失败", str(build_progress(state, self.cfg).rows))
        for origin, stage in (
            (ReverifyOrigin.RESOLVING, "本地修复"),
            (ReverifyOrigin.CI_FIXING, "CI 修复"),
        ):
            with self.subTest(origin=origin):
                state = RunState(
                    run_id="run", repo_name="test", state=State.REVERIFYING, reverify_origin=origin
                )
                state = machine.on_reverify_done(state, passed=False, repo_cfg=self.cfg)
                view = build_progress(state, self.cfg)
                self.assertIn(stage, dict(view.rows))
                self.assertIn("复验失败", str(view.rows))

        paused = machine.escalate(state, "FAIL", "stop", [])
        self.assertNotIn("🔄", str(build_progress(paused, self.cfg).rows))
        state = self.review(self.start_review())
        state = machine.on_ci_result(state, ci_status=CIStatus("old", "SUCCESS"), repo_cfg=self.cfg)
        merged = build_progress(machine.on_merged(state), self.cfg)
        self.assertIn("已合入", str(merged.rows))
        self.assertNotIn("⏳", str(merged.rows))
        aborted = build_progress(machine.on_aborted(state), self.cfg)
        self.assertNotIn("⏳", str(aborted.rows))

        state = RunState(run_id="run", repo_name="test", state=State.REVIEWING)
        self.assertNotIn("✅", str(build_progress(state, self.cfg).rows))
        state.history.append({"from": "PR_OPENING", "to": "REVIEWING", "event": "unrecognized"})
        self.assertNotIn("✅", str(build_progress(state, self.cfg).rows))
