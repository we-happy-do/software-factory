"""Focused TDD regression tests for PR #29 round-2 review findings (T-001..T-005)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import git_ops
from factory.engine_helpers import StageContext, commit_and_verify
from factory.engine_merge import _execute_merging_under_lock
from factory.engine_stages import handle_reverifying
from factory.models import (
    CIStatus,
    PRSnapshot,
    RunState,
)
from factory.scm.base import SCMError
from factory.scm.github import GitHubAdapter
from factory.states import ReverifyOrigin, State, VerifySubstep
from factory.store import RunStore
from tests.test_resolving_pr29_fixes import (
    _git,
    _init_repo_with_origin,
    _make_cfg,
    _make_intake,
    _push_upstream_readme,
)


class TestCleanSquashMergeRouting(unittest.TestCase):
    """T-001 (F-010): Clean net squash after per-commit rebase conflict must route to REVERIFYING or empty-diff escalation."""

    def _make_stub_scm(self, pr: PRSnapshot) -> object:
        class _StubSCM:
            def get_pr_status(self, _wt: Path, _num: int) -> PRSnapshot:
                return pr

            def get_ci_status(self, _wt: Path, _num: int, sha: str) -> CIStatus:
                return CIStatus(head_sha=sha, state="SUCCESS", summary="ok")

            def merge_pr(self, *_a: object, **_kw: object) -> str:
                raise AssertionError("merge_pr must not be called")

        return _StubSCM()

    def test_clean_squash_with_net_changes_routes_to_reverifying_and_pushes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r10")
            # Commit 1 modifies README.md (will conflict with upstream during per-commit rebase)
            (wt / "README.md").write_text("# Demo\ntemp-branch-edit\n", encoding="utf-8")
            _git(wt, "add", "README.md")
            _git(wt, "commit", "-m", "feat(demo): temp edit")
            # Commit 2 reverts README.md to base and adds feature.txt (net diff has NO conflict!)
            (wt / "README.md").write_text("# Demo\nbase-line\n", encoding="utf-8")
            (wt / "feature.txt").write_text("clean-feature\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "feat(demo): revert readme and add feature")
            _git(wt, "push", "-u", "origin", "factory/r10")
            local_head = git_ops.current_head_sha(wt)
            local_tree = git_ops.current_head_tree(wt)

            upstream_sha = _push_upstream_readme(tmp, origin, "# Demo\nupstream-line\n")
            pr = PRSnapshot(
                number=101, url="https://github.com/o/r/pull/101", state="OPEN",
                head_sha=local_head, head_branch="factory/r10", base_branch="main",
                is_draft=False, mergeable="MERGEABLE", merge_state_status="BEHIND",
            )
            store = RunStore(tmp / "run")
            cfg = _make_cfg(wt, max_local_fix_rounds=2)
            state = RunState(
                run_id="r10", repo_name="demo", state=State.MERGING,
                worktree_path=str(wt), branch="factory/r10", pr_number=101,
                head_sha=local_head, last_review_head_sha=local_head,
                last_review_merge_allowed=True,
                last_verified_head_sha=local_head, last_verified_tree_sha=local_tree,
            )
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=_make_intake(wt, "r10"),
                runner=object(), scm=self._make_stub_scm(pr),  # type: ignore[arg-type]
                sleep_fn=lambda _: None, clock_fn=lambda: 0.0, sync_skills_script=None,
                dispatch_agent=lambda *a, **kw: state, save_state=lambda _: None,
            )
            with patch("factory.engine_merge._run_gates_and_redlines", return_value=(True, "", [], None)):
                nxt = _execute_merging_under_lock(ctx, wt, "main", state)

            self.assertEqual(nxt.state, State.REVERIFYING)
            self.assertEqual(nxt.reverify_origin, ReverifyOrigin.MERGING_REBASE)
            self.assertEqual(nxt.budgets.rebase_rounds, 1)
            self.assertEqual(nxt.budgets.local_fix_rounds, 0)
            self.assertTrue(nxt.concurrency_metrics.awaiting_baseline_rereview)

            with patch("factory.engine_stages._run_gates_and_redlines", return_value=(True, "", [], None)):
                done = handle_reverifying(ctx, nxt)
            self.assertEqual(done.state, State.REVIEWING)
            new_head = git_ops.current_head_sha(wt)
            self.assertEqual(_git(origin, "rev-parse", "refs/heads/factory/r10"), new_head)
            anc = subprocess.run(["git", "-C", str(wt), "merge-base", "--is-ancestor", upstream_sha, "HEAD"])
            self.assertEqual(anc.returncode, 0)
            self.assertEqual((wt / "feature.txt").read_text(encoding="utf-8"), "clean-feature\n")

    def test_clean_squash_with_empty_net_changes_escalates_no_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r10b")
            # Commit 1 modifies README.md (conflicts during per-commit rebase)
            (wt / "README.md").write_text("# Demo\ntemp-branch-edit\n", encoding="utf-8")
            _git(wt, "add", "README.md")
            _git(wt, "commit", "-m", "feat(demo): temp edit")
            # Commit 2 sets README.md to exact upstream content (empty net diff vs upstream)
            (wt / "README.md").write_text("# Demo\nupstream-line\n", encoding="utf-8")
            _git(wt, "add", "README.md")
            _git(wt, "commit", "-m", "feat(demo): match upstream")
            _git(wt, "push", "-u", "origin", "factory/r10b")
            local_head = git_ops.current_head_sha(wt)
            local_tree = git_ops.current_head_tree(wt)

            _push_upstream_readme(tmp, origin, "# Demo\nupstream-line\n")
            pr = PRSnapshot(
                number=102, url="https://github.com/o/r/pull/102", state="OPEN",
                head_sha=local_head, head_branch="factory/r10b", base_branch="main",
                is_draft=False, mergeable="MERGEABLE", merge_state_status="BEHIND",
            )
            store = RunStore(tmp / "run")
            cfg = _make_cfg(wt, max_local_fix_rounds=2)
            state = RunState(
                run_id="r10b", repo_name="demo", state=State.MERGING,
                worktree_path=str(wt), branch="factory/r10b", pr_number=102,
                head_sha=local_head, last_review_head_sha=local_head,
                last_review_merge_allowed=True,
                last_verified_head_sha=local_head, last_verified_tree_sha=local_tree,
            )
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=_make_intake(wt, "r10b"),
                runner=object(), scm=self._make_stub_scm(pr),  # type: ignore[arg-type]
                sleep_fn=lambda _: None, clock_fn=lambda: 0.0, sync_skills_script=None,
                dispatch_agent=lambda *a, **kw: state, save_state=lambda _: None,
            )
            with patch("factory.engine_merge._run_gates_and_redlines", return_value=(True, "", [], None)):
                esc = _execute_merging_under_lock(ctx, wt, "main", state)

            self.assertEqual(esc.state, State.ESCALATED)
            assert esc.escalation is not None
            self.assertEqual(esc.escalation.code, "PRE_VERIFY_REBASE_NO_CHANGES")


class TestPrepareConflictWorktreeSafety(unittest.TestCase):
    """T-002 (F-007) & T-003 (F-008): Squash failure rollback + preserving tracked files across .gitignore."""

    def test_squash_failure_without_conflicts_restores_old_head_and_raises_git_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r7")
            (wt / "feature.txt").write_text("important-branch-work\n", encoding="utf-8")
            _git(wt, "add", "feature.txt")
            _git(wt, "commit", "-m", "feat(demo): branch work")
            old_head = git_ops.current_head_sha(wt)
            _push_upstream_readme(tmp, origin, "# Demo\nupstream-line\n")

            real_run = git_ops._run_git_bytes

            def _fail_squash(cwd: Path | None, args: list[str], *, check: bool = True, timeout_sec: int = 120):
                if len(args) >= 2 and args[0] == "merge" and args[1] == "--squash":
                    return subprocess.CompletedProcess(
                        args=["git", *args], returncode=128, stdout=b"", stderr=b"fatal: refusing to merge unrelated histories"
                    )
                return real_run(cwd, args, check=check, timeout_sec=timeout_sec)

            with (
                patch("factory.git_ops._run_git_bytes", side_effect=_fail_squash),
                self.assertRaises(git_ops.GitError),
            ):
                git_ops.prepare_conflict_worktree(wt, "main")

            # Original branch HEAD and worktree content must be completely restored
            self.assertEqual(git_ops.current_head_sha(wt), old_head)
            self.assertEqual((wt / "feature.txt").read_text(encoding="utf-8"), "important-branch-work\n")

    def test_callers_escalate_git_error_from_prepare_conflict_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r7b")
            (wt / "README.md").write_text("# Demo\nbranch-line\n", encoding="utf-8")
            _push_upstream_readme(tmp, origin, "# Demo\nupstream-line\n")

            store = RunStore(tmp / "run")
            cfg = _make_cfg(wt, max_dev_fix_rounds=2, max_local_fix_rounds=2)
            state_v = RunState(
                run_id="r7b", repo_name="demo", state=State.VERIFYING,
                verify_substep=VerifySubstep.COMMIT_AND_VERIFY,
                worktree_path=str(wt), branch="factory/r7b",
            )
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=_make_intake(wt, "r7b"),
                runner=object(), scm=object(),  # type: ignore[arg-type]
                sleep_fn=lambda _: None, clock_fn=lambda: 0.0, sync_skills_script=None,
                dispatch_agent=lambda *a, **kw: state_v, save_state=lambda _: None,
            )
            with patch("factory.git_ops.prepare_conflict_worktree", side_effect=git_ops.GitError("squash exploded")):
                ok, _msg, err, logs, esc = commit_and_verify(
                    ctx, wt, "main", state_v, "verify-r1.log", rebase_before_verify=True
                )
            self.assertFalse(ok)
            self.assertEqual(esc, "PRE_VERIFY_REBASE_FAILED")
            self.assertIn("squash exploded", err)
            self.assertTrue(logs)

            # Now test engine_merge caller
            local_head = git_ops.current_head_sha(wt)
            local_tree = git_ops.current_head_tree(wt)
            pr = PRSnapshot(
                number=77, url="https://github.com/o/r/pull/77", state="OPEN",
                head_sha=local_head, head_branch="factory/r7b", base_branch="main",
                is_draft=False, mergeable="CONFLICTING", merge_state_status="DIRTY",
            )

            class _StubSCM:
                def get_pr_status(self, _wt: Path, _num: int) -> PRSnapshot:
                    return pr

            state_m = RunState(
                run_id="r7b", repo_name="demo", state=State.MERGING,
                worktree_path=str(wt), branch="factory/r7b", pr_number=77,
                head_sha=local_head, last_review_head_sha=local_head,
                last_review_merge_allowed=True,
                last_verified_head_sha=local_head, last_verified_tree_sha=local_tree,
            )
            ctx_m = StageContext(
                store=store, repo_cfg=cfg, intake=_make_intake(wt, "r7b"),
                runner=object(), scm=_StubSCM(),  # type: ignore[arg-type]
                sleep_fn=lambda _: None, clock_fn=lambda: 0.0, sync_skills_script=None,
                dispatch_agent=lambda *a, **kw: state_m, save_state=lambda _: None,
            )
            with (
                patch("factory.engine_merge._run_gates_and_redlines", return_value=(True, "", [], None)),
                patch("factory.git_ops.prepare_conflict_worktree", side_effect=git_ops.GitError("squash exploded")),
            ):
                esc_m = _execute_merging_under_lock(ctx_m, wt, "main", state_m)
            self.assertEqual(esc_m.state, State.ESCALATED)
            assert esc_m.escalation is not None
            self.assertEqual(esc_m.escalation.code, "MERGE_REBASE_FAILED")

    def test_prepare_conflict_worktree_preserves_tracked_new_file_even_if_main_added_gitignore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r8")
            (wt / "README.md").write_text("# Demo\nbranch-line\n", encoding="utf-8")
            (wt / "artifact.log").write_text("tracked-before-ignore\n", encoding="utf-8")
            _git(wt, "add", "-f", "--", "README.md", "artifact.log")
            _git(wt, "commit", "-m", "feat(demo): add tracked log and edit readme")

            # Upstream main adds *.log to .gitignore and edits README.md
            _push_upstream_readme(tmp, origin, "# Demo\nupstream-line\n", extra_file=(".gitignore", "*.log\n"))

            _target_sha, conflicted = git_ops.prepare_conflict_worktree(wt, "main")
            self.assertIn("README.md", conflicted)
            # artifact.log must remain tracked in index despite .gitignore
            self.assertIn("artifact.log", _git(wt, "ls-files", "artifact.log"))

            # Resolve README.md and commit via git_ops.commit_changes
            (wt / "README.md").write_text("# Demo\nupstream-line\nbranch-line\n", encoding="utf-8")
            git_ops.commit_changes(wt, "main", "feat(demo): resolved with tracked log")
            committed_files = _git(wt, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
            self.assertIn("artifact.log", committed_files)


class TestCommitChangesRejectsUntrackedConflictMarkers(unittest.TestCase):
    """T-004 (F-009): Untracked file with conflict markers must be rejected before committing."""

    def test_commit_changes_rejects_untracked_file_with_conflict_markers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r9")
            before_head = git_ops.current_head_sha(wt)
            (wt / "untracked_conflict.txt").write_text(
                "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> branch\n",
                encoding="utf-8",
            )
            with self.assertRaises(git_ops.GitError) as ctx:
                git_ops.commit_changes(wt, "main", "feat(demo): should fail")
            self.assertIn("untracked_conflict.txt", str(ctx.exception))
            self.assertEqual(git_ops.current_head_sha(wt), before_head)


class TestGitHubEditRechecksSnapshotAfterBackoff(unittest.TestCase):
    """T-005 (F-011): expected_pr edit must re-check snapshot after backoff sleep before replaying."""

    @staticmethod
    def _proc(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["gh"], returncode=rc, stdout=stdout, stderr=stderr)

    @staticmethod
    def _pr_json(*, number: int = 51, body: str = "old body") -> str:
        return json.dumps({
            "number": number,
            "url": f"https://github.com/o/r/pull/{number}",
            "state": "OPEN",
            "isDraft": False,
            "headRefName": "factory/r11",
            "baseRefName": "main",
            "headRefOid": "b" * 40,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "title": "feat(demo): x",
            "body": body,
        })

    def test_expected_pr_edit_aborts_if_human_edits_body_during_backoff_sleep(self) -> None:
        sleeps: list[float] = []
        adapter = GitHubAdapter(sleep_fn=sleeps.append)
        expected = PRSnapshot(
            number=51, url="https://github.com/o/r/pull/51", state="OPEN",
            head_sha="b" * 40, head_branch="factory/r11", base_branch="main",
            is_draft=False, mergeable="MERGEABLE", merge_state_status="CLEAN",
            title="feat(demo): x", body="old body",
        )
        with (
            patch(
                "factory.scm.github.subprocess.run",
                side_effect=[
                    self._proc(stdout=f"[{self._pr_json(body='old body')}]"),  # initial find_open_pr
                    self._proc(stderr="Post https://api.github.com/graphql: EOF", rc=1),  # gh pr edit #1 hits EOF
                    self._proc(stdout=self._pr_json(body="old body")),  # immediate readback: still old body
                    self._proc(stdout=self._pr_json(body="human edited during sleep")),  # post-backoff readback: drifted!
                ],
            ) as mock_run,
            self.assertRaises(SCMError) as ctx,
        ):
            adapter.create_or_update_pr(
                Path("/tmp"), "main", "factory/r11", "feat(demo): x", "new ui body", expected_pr=expected
            )
        self.assertEqual(ctx.exception.code, "PR_UPDATE_FAILED")
        # Must NOT replay gh pr edit after backoff when snapshot drifted during sleep
        self.assertEqual(
            [c.args[0][1:3] for c in mock_run.call_args_list],
            [["pr", "list"], ["pr", "edit"], ["pr", "view"], ["pr", "view"]],
        )
        self.assertEqual(sleeps, [0.5])


class TestPrepareConflictWorktreeRecovery(unittest.TestCase):
    """Round-3 T-001 (F-014): Timeout/failure after reset must restore old_head and check restore return code."""

    def test_prepare_conflict_worktree_restores_old_head_on_merge_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r3-t1-merge-timeout")
            (wt / "README.md").write_text("# Demo\nbranch-line\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "feat(demo): branch change")
            old_head = git_ops.current_head_sha(wt)
            _push_upstream_readme(tmp, origin, "# Demo\nupstream-line\n")

            real_run = git_ops._run_git_bytes

            def _fake_run(cwd: Path | None, args: list[str], *, check: bool = True, timeout_sec: int = 120):
                if list(args[:2]) == ["merge", "--squash"]:
                    raise git_ops.GitError("git merge --squash timed out after 120s")
                return real_run(cwd, args, check=check, timeout_sec=timeout_sec)

            with (
                patch("factory.git_ops._run_git_bytes", side_effect=_fake_run),
                self.assertRaises(git_ops.GitError) as ctx,
            ):
                git_ops.prepare_conflict_worktree(wt, "main")

            self.assertIn("timed out", str(ctx.exception))
            self.assertEqual(git_ops.current_head_sha(wt), old_head)

    def test_prepare_conflict_worktree_restores_old_head_on_diff_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r3-t1-diff-timeout")
            (wt / "README.md").write_text("# Demo\nbranch-line\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "feat(demo): branch change")
            old_head = git_ops.current_head_sha(wt)
            _push_upstream_readme(tmp, origin, "# Demo\nupstream-line\n")

            real_run = git_ops._run_git_bytes

            def _fake_run(cwd: Path | None, args: list[str], *, check: bool = True, timeout_sec: int = 120):
                if list(args[:3]) == ["diff", "--name-only", "--diff-filter=U"]:
                    raise git_ops.GitError("git diff timed out after 120s")
                return real_run(cwd, args, check=check, timeout_sec=timeout_sec)

            with (
                patch("factory.git_ops._run_git_bytes", side_effect=_fake_run),
                self.assertRaises(git_ops.GitError) as ctx,
            ):
                git_ops.prepare_conflict_worktree(wt, "main")

            self.assertIn("git diff timed out", str(ctx.exception))
            self.assertEqual(git_ops.current_head_sha(wt), old_head)

    def test_prepare_conflict_worktree_reports_original_error_and_old_head_when_restore_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo_with_origin(tmp)
            _git(wt, "checkout", "-b", "factory/r3-t1-restore-fail")
            (wt / "README.md").write_text("# Demo\nbranch-line\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "feat(demo): branch change")
            old_head = git_ops.current_head_sha(wt)
            _push_upstream_readme(tmp, origin, "# Demo\nupstream-line\n")

            real_run = git_ops._run_git_bytes

            def _fake_run(cwd: Path | None, args: list[str], *, check: bool = True, timeout_sec: int = 120):
                if list(args[:3]) == ["diff", "--name-only", "--diff-filter=U"]:
                    raise git_ops.GitError("git diff timed out after 120s")
                if list(args[:3]) == ["reset", "--hard", old_head]:
                    if check:
                        raise git_ops.GitError(f"git reset --hard {old_head} failed (rc=128): index.lock exists")
                    return subprocess.CompletedProcess(
                        args=["git", *args], returncode=128, stdout=b"", stderr=b"index.lock exists"
                    )
                return real_run(cwd, args, check=check, timeout_sec=timeout_sec)

            with (
                patch("factory.git_ops._run_git_bytes", side_effect=_fake_run),
                self.assertRaises(git_ops.GitError) as ctx,
            ):
                git_ops.prepare_conflict_worktree(wt, "main")

            msg = str(ctx.exception)
            self.assertIn("git diff timed out after 120s", msg)
            self.assertIn(old_head, msg)
            self.assertIn("index.lock exists", msg)



if __name__ == "__main__":
    unittest.main()
