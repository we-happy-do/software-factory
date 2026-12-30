"""Focused TDD tests for eliminating high-frequency false escalations and last-round High."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from factory import machine
from factory.engine import FactoryEngine
from factory.engine_helpers import StageContext, commit_and_verify
from factory.engine_merge import _execute_merging_under_lock
from factory.models import (
    BudgetsConfig,
    CIStatus,
    DesignRef,
    IntakeSource,
    IntakeSpec,
    PRSnapshot,
    RepoConfig,
    RunnerConfig,
    RunState,
    TargetRepoRef,
)
from factory.scm.base import SCMError
from factory.scm.github import GitHubAdapter
from factory.states import ReverifyOrigin, State, VerifySubstep, can_transition
from factory.store import RunStore


def _make_repo_cfg(
    root: str = "/tmp/demo",
    *,
    max_dev_fix_rounds: int = 2,
    max_local_fix_rounds: int = 2,
    max_ci_fix_rounds: int = 2,
    max_rebase_rounds: int = 2,
    default_thinking: str = "medium",
    stage_overrides: dict | None = None,
) -> RepoConfig:
    return RepoConfig(
        name="demo",
        root=root,
        base_branch="main",
        runner=RunnerConfig(
            default_provider="codex",
            default_model="gpt-5",
            default_thinking=default_thinking,
            stage_overrides=stage_overrides or {},
        ),
        budgets=BudgetsConfig(
            max_dev_fix_rounds=max_dev_fix_rounds,
            max_local_fix_rounds=max_local_fix_rounds,
            max_ci_fix_rounds=max_ci_fix_rounds,
            max_rebase_rounds=max_rebase_rounds,
        ),
    )


def _make_intake(root: str = "/tmp/demo", run_id: str = "run-1") -> IntakeSpec:
    return IntakeSpec(
        run_id=run_id,
        created_at="2026-12-30T10:00:00Z",
        source=IntakeSource(type="conversation", ref="c1"),
        target_repo=TargetRepoRef(name="demo", root=root, base_branch="main"),
        title="fix false escalations",
        summary="summary",
        design=DesignRef(spec_path=f"{root}/design.md", frozen=True),
    )


class TestConflictAndPostRebaseAutoHeal(unittest.TestCase):
    def test_merging_allows_transitions_to_ci_waiting_and_local_fixing(self) -> None:
        self.assertTrue(can_transition(State.MERGING, State.CI_WAITING))
        self.assertTrue(can_transition(State.MERGING, State.LOCAL_FIXING))

    def test_merging_rebase_conflict_routes_to_local_fixing_and_exhausts_budget(self) -> None:
        cfg = _make_repo_cfg(max_local_fix_rounds=1)
        state = RunState(
            run_id="r1",
            repo_name="demo",
            state=State.MERGING,
            pr_number=7,
            head_sha="sha1",
            last_review_head_sha="sha1",
            last_review_merge_allowed=True,
            last_stage_tree_fp="fp1",
        )
        nxt = machine.on_merge_behind_rebased(
            state,
            repo_cfg=cfg,
            tree_fp="fp1",
            conflict=True,
            failure_summary="Rebase conflict on README.md",
            evidence_paths=["/tmp/conflict.log"],
        )
        self.assertEqual(nxt.state, State.LOCAL_FIXING)
        self.assertEqual(nxt.budgets.local_fix_rounds, 1)
        self.assertEqual(nxt.reverify_origin, ReverifyOrigin.MERGING_REBASE)
        self.assertIn("README.md", nxt.last_error_summary or "")
        self.assertIsNotNone(nxt.pending_conflict_review_compensation)

        # Completing local fix keeps MERGING_REBASE origin so push uses --force-with-lease
        rv = machine.on_local_fix_done(nxt, tree_fp="fp2", status="completed")
        self.assertEqual(rv.state, State.REVERIFYING)
        self.assertEqual(rv.reverify_origin, ReverifyOrigin.MERGING_REBASE)
        self.assertIsNotNone(rv.pending_conflict_review_compensation)

        # Budget exhausted on next conflict escalates BUDGET_EXHAUSTED
        state_exhausted = replace(state, budgets=replace(state.budgets, local_fix_rounds=1))
        esc = machine.on_merge_behind_rebased(
            state_exhausted,
            repo_cfg=cfg,
            tree_fp="fp1",
            conflict=True,
            failure_summary="Rebase conflict again",
        )
        self.assertEqual(esc.state, State.ESCALATED)
        assert esc.escalation is not None
        self.assertEqual(esc.escalation.code, "BUDGET_EXHAUSTED")
        self.assertIsNotNone(esc.pending_conflict_review_compensation)

    def test_post_rebase_verify_failure_routes_to_local_fixing_and_exhausts_budget(self) -> None:
        cfg = _make_repo_cfg(max_local_fix_rounds=1)
        rv = RunState(
            run_id="r2",
            repo_name="demo",
            state=State.REVERIFYING,
            reverify_origin=ReverifyOrigin.MERGING_REBASE,
            pr_number=8,
            head_sha="sha2",
            last_stage_tree_fp="fp2",
        )
        nxt = machine.on_reverify_done(
            rv,
            passed=False,
            repo_cfg=cfg,
            failure_summary="unit test failed after rebase",
            tree_fp="fp2",
        )
        self.assertEqual(nxt.state, State.LOCAL_FIXING)
        self.assertEqual(nxt.budgets.local_fix_rounds, 1)
        self.assertEqual(nxt.reverify_origin, ReverifyOrigin.MERGING_REBASE)
        self.assertIn("unit test failed after rebase", nxt.last_error_summary or "")

        # Budget exhausted still escalates BUDGET_EXHAUSTED
        rv_exhausted = replace(rv, budgets=replace(rv.budgets, local_fix_rounds=1))
        esc = machine.on_reverify_done(
            rv_exhausted,
            passed=False,
            repo_cfg=cfg,
            failure_summary="still failing",
            tree_fp="fp2",
        )
        self.assertEqual(esc.state, State.ESCALATED)
        assert esc.escalation is not None
        self.assertEqual(esc.escalation.code, "BUDGET_EXHAUSTED")

    def test_pre_verify_rebase_conflict_routes_to_implementing_without_merge_conflict_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = RunStore(root / "run")
            cfg = _make_repo_cfg(str(root), max_dev_fix_rounds=2)
            intake = _make_intake(str(root))
            state = RunState(
                run_id="r3",
                repo_name="demo",
                state=State.VERIFYING,
                verify_substep=VerifySubstep.COMMIT_AND_VERIFY,
                worktree_path=str(root),
                branch="factory/r3",
            )
            ctx = StageContext(
                store=store,
                repo_cfg=cfg,
                intake=intake,
                runner=None,  # type: ignore[arg-type]
                scm=None,  # type: ignore[arg-type]
                sleep_fn=lambda _: None,
                clock_fn=lambda: 0.0,
                sync_skills_script=None,
                dispatch_agent=lambda *a, **kw: state,
                save_state=lambda _: None,
            )
            with (
                patch("factory.engine_helpers.scan_redlines_err", return_value=None),
                patch("factory.engine_helpers.git_ops.commit_changes", return_value="a" * 40),
                patch("factory.engine_helpers._remote_branch_exists", return_value=False),
                patch("factory.engine_helpers.run_pre_verify_merge_wait"),
                patch("factory.engine_helpers.git_ops.current_head_sha", return_value="a" * 40),
                patch(
                    "factory.engine_helpers.git_ops.rebase_onto_base",
                    return_value=(False, "Rebase conflict on app.py: CONFLICT (content)"),
                ),
                patch(
                    "factory.engine_helpers.git_ops.prepare_conflict_worktree",
                    return_value=("b" * 40, ["app.py"]),
                ) as mock_prep,
            ):
                ok, _msg, err, logs, esc_code = commit_and_verify(
                    ctx, root, "main", state, "verify-r1.log", rebase_before_verify=True
                )
            mock_prep.assert_called_once_with(root, "main")
            self.assertFalse(ok)
            self.assertIsNone(esc_code)
            self.assertIn("app.py", err)
            self.assertEqual(len(logs), 1)

            routed = machine.on_verifying_step_done(
                state,
                substep=VerifySubstep.COMMIT_AND_VERIFY,
                passed=ok,
                repo_cfg=cfg,
                failure_summary=err,
                tree_fp="fp1",
                evidence_paths=logs,
                escalation_code=esc_code,
            )
            self.assertEqual(routed.state, State.IMPLEMENTING)
            self.assertEqual(routed.budgets.dev_fix_rounds, 1)
            self.assertIn("app.py", routed.last_error_summary or "")


class TestMergingCiPendingFallback(unittest.TestCase):
    def test_merging_ci_pending_returns_to_ci_waiting_while_failure_escalates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = RunStore(root / "run")
            cfg = _make_repo_cfg(str(root))
            intake = _make_intake(str(root))
            head = "a" * 40
            tree = "b" * 40
            pr = PRSnapshot(
                number=12,
                url="https://github.com/o/r/pull/12",
                state="OPEN",
                head_sha=head,
                head_branch="factory/r4",
                base_branch="main",
                is_draft=False,
                mergeable="MERGEABLE",
                merge_state_status="CLEAN",
            )

            class _StubSCM:
                def __init__(self, ci_state: str) -> None:
                    self._ci_state = ci_state
                    self.merge_called = False

                def get_pr_status(self, _wt: Path, _num: int) -> PRSnapshot:
                    return pr

                def get_ci_status(self, _wt: Path, _num: int, sha: str) -> CIStatus:
                    return CIStatus(head_sha=sha, state=self._ci_state, summary=f"ci={self._ci_state}")

                def merge_pr(self, *_a: object, **_kw: object) -> str:
                    self.merge_called = True
                    return "c" * 40

            base_state = RunState(
                run_id="r4",
                repo_name="demo",
                state=State.MERGING,
                worktree_path=str(root),
                branch="factory/r4",
                pr_number=12,
                head_sha=head,
                last_review_head_sha=head,
                last_review_merge_allowed=True,
                last_verified_head_sha=head,
                last_verified_tree_sha=tree,
            )

            def _run_with(ci_state: str) -> tuple[RunState, _StubSCM]:
                scm = _StubSCM(ci_state)
                ctx = StageContext(
                    store=store,
                    repo_cfg=cfg,
                    intake=intake,
                    runner=object(),  # type: ignore[arg-type]
                    scm=scm,  # type: ignore[arg-type]
                    sleep_fn=lambda _: None,
                    clock_fn=lambda: 0.0,
                    sync_skills_script=None,
                    dispatch_agent=lambda *a, **kw: base_state,
                    save_state=lambda _: None,
                )
                with (
                    patch("factory.engine_merge.git_stdout", side_effect=[(0, ""), (0, "")]),
                    patch("factory.engine_merge.git_ops.current_head_sha", return_value=head),
                    patch("factory.engine_merge.git_ops.current_head_tree", return_value=tree),
                    patch("factory.engine_merge._run_gates_and_redlines", return_value=(True, "", [], None)),
                    patch("factory.engine_merge.fetch_and_check_base_included", return_value=(True, head, "origin/main")),
                ):
                    return _execute_merging_under_lock(ctx, root, "main", base_state), scm

            pending_out, pending_scm = _run_with("PENDING")
            self.assertEqual(pending_out.state, State.CI_WAITING)
            self.assertFalse(pending_scm.merge_called)
            self.assertEqual(pending_out.history[-1]["event"], "merge_ci_pending")

            failed_out, failed_scm = _run_with("FAILURE")
            self.assertEqual(failed_out.state, State.ESCALATED)
            self.assertFalse(failed_scm.merge_called)
            assert failed_out.escalation is not None
            self.assertEqual(failed_out.escalation.code, "MERGE_GATE_CI_NOT_GREEN")


class TestLastRoundThinkingHigh(unittest.TestCase):
    def test_fix_stages_switch_to_high_on_final_budget_round(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = RunStore(root / "run")
            cfg = _make_repo_cfg(
                str(root),
                max_dev_fix_rounds=2,
                max_local_fix_rounds=2,
                max_ci_fix_rounds=2,
                default_thinking="medium",
            )
            intake = _make_intake(str(root))
            engine = FactoryEngine(
                store, cfg, object(), object(), sleep_fn=lambda _: None  # type: ignore[arg-type]
            )

            # IMPLEMENTING: used=0,1 -> medium; used=2 (final) -> high
            st = RunState(run_id="r5", repo_name="demo", state=State.IMPLEMENTING)
            self.assertEqual(engine._resolve_runner_params(intake, "implementing", state=st)[2], "medium")
            st.budgets.dev_fix_rounds = 1
            self.assertEqual(engine._resolve_runner_params(intake, "implementing", state=st)[2], "medium")
            st.budgets.dev_fix_rounds = 2
            self.assertEqual(engine._resolve_runner_params(intake, "implementing", state=st)[2], "high")
            # Extra budget extends limit to 3 -> used=2 is no longer final; used=3 is final
            st.extra_budgets.dev_fix_rounds = 1
            self.assertEqual(engine._resolve_runner_params(intake, "implementing", state=st)[2], "medium")
            st.budgets.dev_fix_rounds = 3
            self.assertEqual(engine._resolve_runner_params(intake, "implementing", state=st)[2], "high")

            # LOCAL_FIXING: used=1 -> medium; used=2 (final) -> high
            st_local = RunState(run_id="r5", repo_name="demo", state=State.LOCAL_FIXING)
            st_local.budgets.local_fix_rounds = 1
            self.assertEqual(engine._resolve_runner_params(intake, "local_fixing", state=st_local)[2], "medium")
            st_local.budgets.local_fix_rounds = 2
            self.assertEqual(engine._resolve_runner_params(intake, "local_fixing", state=st_local)[2], "high")

            # CI_FIXING: used=1 -> medium; used=2 (final) -> high
            st_ci = RunState(run_id="r5", repo_name="demo", state=State.CI_FIXING)
            st_ci.budgets.ci_fix_rounds = 1
            self.assertEqual(engine._resolve_runner_params(intake, "ci_fixing", state=st_ci)[2], "medium")
            st_ci.budgets.ci_fix_rounds = 2
            self.assertEqual(engine._resolve_runner_params(intake, "ci_fixing", state=st_ci)[2], "high")

            # Non-fix stage stays medium
            st_rev = RunState(run_id="r5", repo_name="demo", state=State.REVIEWING)
            st_rev.budgets.review_rounds = 3
            self.assertEqual(engine._resolve_runner_params(intake, "reviewing", state=st_rev)[2], "medium")


class TestGitHubTransientRetryAndReadback(unittest.TestCase):
    @staticmethod
    def _proc(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["gh"], returncode=rc, stdout=stdout, stderr=stderr)

    @staticmethod
    def _pr_json(*, number: int = 99, state: str = "OPEN", title: str = "feat(demo): x", body: str = "body") -> str:
        return json.dumps({
            "number": number,
            "url": f"https://github.com/o/r/pull/{number}",
            "state": state,
            "isDraft": False,
            "headRefName": "factory/r6",
            "baseRefName": "main",
            "headRefOid": "a" * 40,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "title": title,
            "body": body,
        })

    def test_read_gh_retries_transient_eof_up_to_two_times_and_fails_fast_on_non_transient(self) -> None:
        sleeps: list[float] = []
        adapter = GitHubAdapter(sleep_fn=sleeps.append)
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                self._proc(stderr='Post "https://api.github.com/graphql": EOF', rc=1),
                self._proc(stderr="read tcp: connection reset by peer", rc=1),
                self._proc(stdout=self._pr_json()),
            ],
        ) as mock_run:
            snap = adapter.get_pr_status(Path("/tmp"), 99)
        self.assertEqual(snap.number, 99)
        self.assertEqual(mock_run.call_count, 3)
        self.assertEqual(len(sleeps), 2)

        # Non-transient error does not retry
        sleeps.clear()
        with (
            patch(
                "factory.scm.github.subprocess.run",
                side_effect=[self._proc(stderr="HTTP 404: Not Found", rc=1)],
            ) as mock_run2,
            self.assertRaises(SCMError),
        ):
            adapter.get_pr_status(Path("/tmp"), 99)
        self.assertEqual(mock_run2.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_create_or_update_pr_reads_back_after_transient_eof_to_prevent_false_failure(self) -> None:
        sleeps: list[float] = []
        adapter = GitHubAdapter(sleep_fn=sleeps.append)
        created_json = self._pr_json(number=101, title="feat(demo): new", body="new body")
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                self._proc(stdout="[]"),  # initial find_open_pr -> None
                self._proc(stderr="unexpected EOF", rc=1),  # gh pr create hits EOF after server created PR
                self._proc(stdout=f"[{created_json}]"),  # read-back find_open_pr sees created PR
            ],
        ) as mock_run:
            snap = adapter.create_or_update_pr(Path("/tmp"), "main", "factory/r6", "feat(demo): new", "new body")
        self.assertEqual(snap.number, 101)
        self.assertEqual([c.args[0][1:3] for c in mock_run.call_args_list], [["pr", "list"], ["pr", "create"], ["pr", "list"]])

    def test_merge_pr_reads_back_on_timeout_and_retries_transient_eof_when_still_open(self) -> None:
        sleeps: list[float] = []
        adapter = GitHubAdapter(sleep_fn=sleeps.append)

        # Case 1: gh pr merge times out, read-back sees MERGED -> returns mergeCommit sha without retrying merge
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                subprocess.TimeoutExpired(cmd=["gh", "pr", "merge"], timeout=120),
                self._proc(stdout=self._pr_json(number=99, state="MERGED")),
                self._proc(stdout=json.dumps({"mergeCommit": {"oid": "f" * 40}})),
            ],
        ) as mock_run:
            sha = adapter.merge_pr(Path("/tmp"), 99, "squash", True, expected_head_sha="a" * 40)
        self.assertEqual(sha, "f" * 40)
        self.assertEqual(
            [c.args[0][1:3] for c in mock_run.call_args_list],
            [["pr", "merge"], ["pr", "view"], ["pr", "view"]],
        )

        # Case 2: gh pr merge hits EOF while still OPEN -> retries after backoff and succeeds
        sleeps.clear()
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                self._proc(stderr="Post https://api.github.com/graphql: EOF", rc=1),
                self._proc(stdout=self._pr_json(number=99, state="OPEN")),
                self._proc(stdout="Merged\n", rc=0),
                self._proc(stdout=json.dumps({"mergeCommit": {"oid": "e" * 40}})),
            ],
        ) as mock_run2:
            sha2 = adapter.merge_pr(Path("/tmp"), 99, "squash", True, expected_head_sha="a" * 40)
        self.assertEqual(sha2, "e" * 40)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(
            [c.args[0][1:3] for c in mock_run2.call_args_list],
            [["pr", "merge"], ["pr", "view"], ["pr", "merge"], ["pr", "view"]],
        )


if __name__ == "__main__":
    unittest.main()
