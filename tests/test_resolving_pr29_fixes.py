"""Focused TDD regression tests for PR #29 review findings (T-001 through T-005)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import git_ops, machine
from factory.engine_helpers import StageContext, commit_and_verify
from factory.engine_merge import _execute_merging_under_lock
from factory.engine_stages import handle_reverifying
from factory.models import (
    BudgetsConfig,
    CIStatus,
    DesignRef,
    EscalationInfo,
    IntakeSource,
    IntakeSpec,
    PendingConflictReviewCompensation,
    PRSnapshot,
    RepoConfig,
    RunnerConfig,
    RunState,
    TargetRepoRef,
)
from factory.scm.base import SCMError
from factory.scm.github import GitHubAdapter
from factory.states import ReverifyOrigin, State, VerifySubstep
from factory.store import RunStore


def _git(cwd: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="t@example.com")
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env)
    return proc.stdout.strip()


def _init_repo_with_origin(tmp: Path) -> tuple[Path, Path]:
    origin = tmp / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    wt = tmp / "wt"
    subprocess.run(["git", "clone", str(origin), str(wt)], check=True, capture_output=True)
    _git(wt, "config", "user.name", "Test")
    _git(wt, "config", "user.email", "t@example.com")
    (wt / "README.md").write_text("# Demo\nbase-line\n", encoding="utf-8")
    _git(wt, "add", "README.md")
    _git(wt, "commit", "-m", "chore: init")
    _git(wt, "push", "-u", "origin", "main")
    return origin, wt


def _push_upstream_readme(tmp: Path, origin: Path, content: str, extra_file: tuple[str, str] | None = None) -> str:
    up = tmp / f"up-{abs(hash(content)) % 100000}"
    subprocess.run(["git", "clone", str(origin), str(up)], check=True, capture_output=True)
    (up / "README.md").write_text(content, encoding="utf-8")
    if extra_file is not None:
        (up / extra_file[0]).write_text(extra_file[1], encoding="utf-8")
    _git(up, "add", "-A")
    _git(up, "commit", "-m", "docs: upstream update")
    _git(up, "push", "origin", "main")
    return _git(up, "rev-parse", "HEAD")


def _make_cfg(root: Path, *, max_dev_fix_rounds: int = 2, max_local_fix_rounds: int = 2, verify_cmd: list[str] | None = None) -> RepoConfig:
    cmds = {"verify": verify_cmd} if verify_cmd else {}
    return RepoConfig(
        name="demo",
        root=str(root),
        base_branch="main",
        commands=cmds,
        runner=RunnerConfig(default_provider="codex", default_model="gpt-5", default_thinking="medium"),
        budgets=BudgetsConfig(
            max_dev_fix_rounds=max_dev_fix_rounds,
            max_local_fix_rounds=max_local_fix_rounds,
            max_ci_fix_rounds=2,
            max_rebase_rounds=2,
        ),
    )


def _make_intake(root: Path, run_id: str = "run-pr29") -> IntakeSpec:
    return IntakeSpec(
        run_id=run_id,
        created_at="2026-12-30T10:00:00Z",
        source=IntakeSource(type="conversation", ref="c1"),
        target_repo=TargetRepoRef(name="demo", root=str(root), base_branch="main"),
        title="fix conflict auto-heal",
        summary="summary",
        design=DesignRef(spec_path=str(root / "design.md"), frozen=True),
    )


class TestPreVerifyConflictAutoHealRealGit(unittest.TestCase):
    """T-001 (F-002): Pre-verify rebase conflict must apply resolution onto target base without replaying old conflicting commit."""

    def test_pre_verify_conflict_resolution_applies_onto_new_base_preserving_non_conflicting_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r1")
            (wt / "README.md").write_text("# Demo\nfeature-line\n", encoding="utf-8")
            (wt / "keep.txt").write_text("keep-me\n", encoding="utf-8")

            upstream_sha = _push_upstream_readme(
                tmp, origin, "# Demo\nupstream-line\n", extra_file=("upstream_only.txt", "from-main\n")
            )

            store = RunStore(tmp / "run")
            cfg = _make_cfg(wt, max_dev_fix_rounds=2, verify_cmd=["python3", "-c", "print('ok')"])
            intake = _make_intake(wt)
            state = RunState(
                run_id="r1",
                repo_name="demo",
                state=State.VERIFYING,
                verify_substep=VerifySubstep.COMMIT_AND_VERIFY,
                worktree_path=str(wt),
                branch="factory/r1",
            )
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=intake,
                runner=object(), scm=object(),  # type: ignore[arg-type]
                sleep_fn=lambda _: None, clock_fn=lambda: 0.0, sync_skills_script=None,
                dispatch_agent=lambda *a, **kw: state, save_state=lambda _: None,
            )

            # Round 1: hits rebase conflict -> routes to IMPLEMENTING with conflict prepared on target base
            ok1, _msg1, err1, _logs1, esc1 = commit_and_verify(
                ctx, wt, "main", state, "verify-r1.log", rebase_before_verify=True
            )
            self.assertFalse(ok1)
            self.assertIsNone(esc1)
            self.assertIn("README.md", err1)
            # Working tree must already be based on upstream_sha with non-conflicting change preserved
            self.assertEqual(git_ops.current_head_sha(wt), upstream_sha)
            self.assertEqual((wt / "keep.txt").read_text(encoding="utf-8"), "keep-me\n")
            self.assertEqual((wt / "upstream_only.txt").read_text(encoding="utf-8"), "from-main\n")
            self.assertIn("<<<<<<<", (wt / "README.md").read_text(encoding="utf-8"))

            # Agent only edits working tree to resolve README.md (no git commit/rebase)
            (wt / "README.md").write_text("# Demo\nupstream-line\nfeature-line\n", encoding="utf-8")

            # Round 2: commit_and_verify succeeds cleanly on top of upstream_sha
            ok2, _msg2, err2, _logs2, esc2 = commit_and_verify(
                ctx, wt, "main", state, "verify-r2.log", rebase_before_verify=True
            )
            self.assertTrue(ok2, f"Expected round 2 verify to pass, got err={err2!r}, esc={esc2!r}")
            self.assertIsNone(esc2)
            # upstream_sha must be ancestor of HEAD
            anc = subprocess.run(["git", "-C", str(wt), "merge-base", "--is-ancestor", upstream_sha, "HEAD"])
            self.assertEqual(anc.returncode, 0)
            self.assertEqual((wt / "keep.txt").read_text(encoding="utf-8"), "keep-me\n")
            self.assertEqual((wt / "upstream_only.txt").read_text(encoding="utf-8"), "from-main\n")


class TestMergingRemoteConflictBehindRouting(unittest.TestCase):
    """T-002 (F-001): Remote CONFLICTING/DIRTY snapshot on a behind branch must route to local rebase/conflict auto-heal."""

    def test_remote_conflicting_when_behind_routes_to_local_fixing_instead_of_immediate_escalate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r2")
            (wt / "README.md").write_text("# Demo\nfeature-line\n", encoding="utf-8")
            (wt / "keep.txt").write_text("keep-me\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "feat(demo): branch change")
            _git(wt, "push", "-u", "origin", "factory/r2")
            local_head = git_ops.current_head_sha(wt)
            local_tree = git_ops.current_head_tree(wt)

            upstream_sha = _push_upstream_readme(tmp, origin, "# Demo\nupstream-line\n")

            pr = PRSnapshot(
                number=21, url="https://github.com/o/r/pull/21", state="OPEN",
                head_sha=local_head, head_branch="factory/r2", base_branch="main",
                is_draft=False, mergeable="CONFLICTING", merge_state_status="DIRTY",
            )

            class _StubSCM:
                def get_pr_status(self, _wt: Path, _num: int) -> PRSnapshot:
                    return pr

                def get_ci_status(self, _wt: Path, _num: int, sha: str) -> CIStatus:
                    return CIStatus(head_sha=sha, state="SUCCESS", summary="ok")

                def merge_pr(self, *_a: object, **_kw: object) -> str:
                    raise AssertionError("merge_pr must not be called when behind/conflicting")

            store = RunStore(tmp / "run")
            cfg = _make_cfg(wt, max_local_fix_rounds=2)
            intake = _make_intake(wt)
            state = RunState(
                run_id="r2", repo_name="demo", state=State.MERGING,
                worktree_path=str(wt), branch="factory/r2", pr_number=21,
                head_sha=local_head, last_review_head_sha=local_head,
                last_review_merge_allowed=True,
                last_verified_head_sha=local_head, last_verified_tree_sha=local_tree,
            )
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=intake,
                runner=object(), scm=_StubSCM(),  # type: ignore[arg-type]
                sleep_fn=lambda _: None, clock_fn=lambda: 0.0, sync_skills_script=None,
                dispatch_agent=lambda *a, **kw: state, save_state=lambda _: None,
            )
            with patch("factory.engine_merge._run_gates_and_redlines", return_value=(True, "", [], None)):
                nxt = _execute_merging_under_lock(ctx, wt, "main", state)

            self.assertEqual(nxt.state, State.LOCAL_FIXING)
            self.assertEqual(nxt.reverify_origin, ReverifyOrigin.MERGING_REBASE)
            self.assertIsNotNone(nxt.pending_conflict_review_compensation)
            # T-003: working tree must be moved onto upstream_sha so LOCAL_FIXING resolves onto target base
            self.assertEqual(git_ops.current_head_sha(wt), upstream_sha)
            self.assertEqual((wt / "keep.txt").read_text(encoding="utf-8"), "keep-me\n")
            self.assertIn("<<<<<<<", (wt / "README.md").read_text(encoding="utf-8"))

            # T-003: after agent resolves README.md, handle_reverifying verifies & force-pushes on top of upstream_sha
            (wt / "README.md").write_text("# Demo\nupstream-line\nfeature-line\n", encoding="utf-8")
            rv = machine.on_local_fix_done(nxt, tree_fp=git_ops.working_tree_fingerprint(wt), status="completed")
            self.assertEqual(rv.state, State.REVERIFYING)
            with patch("factory.engine_stages._run_gates_and_redlines", return_value=(True, "", [], None)):
                done = handle_reverifying(ctx, rv)
            self.assertEqual(done.state, State.REVIEWING)
            self.assertEqual(_git(origin, "rev-parse", "refs/heads/factory/r2"), git_ops.current_head_sha(wt))
            anc = subprocess.run(["git", "-C", str(wt), "merge-base", "--is-ancestor", upstream_sha, "HEAD"])
            self.assertEqual(anc.returncode, 0)
            self.assertEqual(done.conflict_review_compensations, 1)
            self.assertIsNone(done.pending_conflict_review_compensation)

    def test_remote_conflicting_when_base_already_included_still_escalates_merge_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r2b")
            (wt / "a.txt").write_text("x\n", encoding="utf-8")
            _git(wt, "add", "a.txt")
            _git(wt, "commit", "-m", "feat(demo): up to date")
            local_head = git_ops.current_head_sha(wt)
            local_tree = git_ops.current_head_tree(wt)

            pr = PRSnapshot(
                number=22, url="https://github.com/o/r/pull/22", state="OPEN",
                head_sha=local_head, head_branch="factory/r2b", base_branch="main",
                is_draft=False, mergeable="CONFLICTING", merge_state_status="DIRTY",
            )

            class _StubSCM:
                def get_pr_status(self, _wt: Path, _num: int) -> PRSnapshot:
                    return pr

                def get_ci_status(self, _wt: Path, _num: int, sha: str) -> CIStatus:
                    return CIStatus(head_sha=sha, state="SUCCESS", summary="ok")

                def merge_pr(self, *_a: object, **_kw: object) -> str:
                    raise AssertionError("merge_pr must not be called on remote CONFLICTING")

            store = RunStore(tmp / "run")
            cfg = _make_cfg(wt, max_local_fix_rounds=2)
            intake = _make_intake(wt)
            state = RunState(
                run_id="r2b", repo_name="demo", state=State.MERGING,
                worktree_path=str(wt), branch="factory/r2b", pr_number=22,
                head_sha=local_head, last_review_head_sha=local_head,
                last_review_merge_allowed=True,
                last_verified_head_sha=local_head, last_verified_tree_sha=local_tree,
            )
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=intake,
                runner=object(), scm=_StubSCM(),  # type: ignore[arg-type]
                sleep_fn=lambda _: None, clock_fn=lambda: 0.0, sync_skills_script=None,
                dispatch_agent=lambda *a, **kw: state, save_state=lambda _: None,
            )
            with patch("factory.engine_merge._run_gates_and_redlines", return_value=(True, "", [], None)):
                esc = _execute_merging_under_lock(ctx, wt, "main", state)
            self.assertEqual(esc.state, State.ESCALATED)
            assert esc.escalation is not None
            self.assertEqual(esc.escalation.code, "MERGE_CONFLICT")

    def test_reverifying_merging_rebase_rejects_head_missing_target_base_without_settling_compensation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r3")
            (wt / "feature.txt").write_text("f\n", encoding="utf-8")
            _git(wt, "add", "feature.txt")
            _git(wt, "commit", "-m", "feat(demo): stale base")
            _push_upstream_readme(tmp, origin, "# Demo\nnewer-main\n")
            _git(wt, "fetch", "origin", "main")

            comp = PendingConflictReviewCompensation(
                pr_number=23, source="merging_rebase_conflict", invalidated_head_sha="a" * 40
            )
            store = RunStore(tmp / "run")
            cfg = _make_cfg(wt, max_local_fix_rounds=2)
            intake = _make_intake(wt)
            rv = RunState(
                run_id="r3", repo_name="demo", state=State.REVERIFYING,
                reverify_origin=ReverifyOrigin.MERGING_REBASE,
                worktree_path=str(wt), branch="factory/r3", pr_number=23,
                pending_conflict_review_compensation=comp,
            )
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=intake,
                runner=object(), scm=object(),  # type: ignore[arg-type]
                sleep_fn=lambda _: None, clock_fn=lambda: 0.0, sync_skills_script=None,
                dispatch_agent=lambda *a, **kw: rv, save_state=lambda _: None,
            )
            out = handle_reverifying(ctx, rv)
            self.assertEqual(out.state, State.ESCALATED)
            assert out.escalation is not None
            self.assertEqual(out.escalation.code, "MERGE_REBASE_FAILED")
            self.assertEqual(out.conflict_review_compensations, 0)
            self.assertEqual(out.pending_conflict_review_compensation, comp)


class TestResumeLocalFixPreservesCompensation(unittest.TestCase):
    """T-004 (F-004): Resuming paused LOCAL_FIXING with MERGING_REBASE origin must preserve pending compensation."""

    def test_apply_resume_to_merging_rebase_local_fixing_preserves_pending_compensation(self) -> None:
        cfg = _make_cfg(Path("/tmp/demo"), max_local_fix_rounds=1)
        comp = PendingConflictReviewCompensation(
            pr_number=30,
            source="merging_rebase_conflict",
            invalidated_head_sha="sha1",
        )
        paused = RunState(
            run_id="r4",
            repo_name="demo",
            state=State.WAITING_HUMAN,
            pr_number=30,
            head_sha="sha1",
            reverify_origin=ReverifyOrigin.MERGING_REBASE,
            pending_conflict_review_compensation=comp,
            escalation=EscalationInfo(
                code="NEEDS_HUMAN",
                reason="need guidance",
                paused_from_state=State.LOCAL_FIXING,
            ),
        )
        resumed = machine.apply_resume(paused, cfg, decision_note="proceed")
        self.assertEqual(resumed.state, State.LOCAL_FIXING)
        self.assertEqual(resumed.reverify_origin, ReverifyOrigin.MERGING_REBASE)
        self.assertEqual(resumed.pending_conflict_review_compensation, comp)


class TestGitHubEditRetryDoesNotOverwriteHumanBody(unittest.TestCase):
    """T-005 (F-005): Retrying expected_pr edit after transient error must abort if body/snapshot drifted or readback failed."""

    @staticmethod
    def _proc(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["gh"], returncode=rc, stdout=stdout, stderr=stderr)

    @staticmethod
    def _pr_json(*, number: int = 50, state: str = "OPEN", head_sha: str = "a" * 40, body: str = "old body") -> str:
        return json.dumps({
            "number": number,
            "url": f"https://github.com/o/r/pull/{number}",
            "state": state,
            "isDraft": False,
            "headRefName": "factory/r5",
            "baseRefName": "main",
            "headRefOid": head_sha,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "title": "feat(demo): x",
            "body": body,
        })

    def test_expected_pr_edit_aborts_instead_of_replaying_when_human_modified_body(self) -> None:
        sleeps: list[float] = []
        adapter = GitHubAdapter(sleep_fn=sleeps.append)
        expected = PRSnapshot(
            number=50, url="https://github.com/o/r/pull/50", state="OPEN",
            head_sha="a" * 40, head_branch="factory/r5", base_branch="main",
            is_draft=False, mergeable="MERGEABLE", merge_state_status="CLEAN",
            title="feat(demo): x", body="old body",
        )
        with (
            patch(
                "factory.scm.github.subprocess.run",
                side_effect=[
                    self._proc(stdout=f"[{self._pr_json(body='old body')}]"),  # initial find_open_pr
                    self._proc(stderr="Post https://api.github.com/graphql: EOF", rc=1),  # gh pr edit hits EOF
                    self._proc(stdout=self._pr_json(body="human edited body")),  # readback sees drifted body!
                ],
            ) as mock_run,
            self.assertRaises(SCMError) as ctx,
        ):
            adapter.create_or_update_pr(
                Path("/tmp"), "main", "factory/r5", "feat(demo): x", "new ui body", expected_pr=expected
            )
        self.assertEqual(ctx.exception.code, "PR_UPDATE_FAILED")
        # Must NOT replay gh pr edit after detecting drifted body
        self.assertEqual(
            [c.args[0][1:3] for c in mock_run.call_args_list],
            [["pr", "list"], ["pr", "edit"], ["pr", "view"]],
        )
        self.assertEqual(sleeps, [])

    def test_expected_pr_edit_aborts_when_readback_fails(self) -> None:
        sleeps: list[float] = []
        adapter = GitHubAdapter(sleep_fn=sleeps.append)
        expected = PRSnapshot(
            number=50, url="https://github.com/o/r/pull/50", state="OPEN",
            head_sha="a" * 40, head_branch="factory/r5", base_branch="main",
            is_draft=False, mergeable="MERGEABLE", merge_state_status="CLEAN",
            title="feat(demo): x", body="old body",
        )
        with (
            patch(
                "factory.scm.github.subprocess.run",
                side_effect=[
                    self._proc(stdout=f"[{self._pr_json(body='old body')}]"),  # initial find_open_pr
                    self._proc(stderr="Post https://api.github.com/graphql: EOF", rc=1),  # gh pr edit hits EOF
                    self._proc(stderr="HTTP 500 Internal Server Error", rc=1),  # readback fails!
                ],
            ) as mock_run,
            self.assertRaises(SCMError) as ctx,
        ):
            adapter.create_or_update_pr(
                Path("/tmp"), "main", "factory/r5", "feat(demo): x", "new ui body", expected_pr=expected
            )
        self.assertEqual(ctx.exception.code, "PR_UPDATE_FAILED")
        self.assertEqual(
            [c.args[0][1:3] for c in mock_run.call_args_list],
            [["pr", "list"], ["pr", "edit"], ["pr", "view"]],
        )


if __name__ == "__main__":
    unittest.main()
