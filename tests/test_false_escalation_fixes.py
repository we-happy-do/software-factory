"""Consolidated regression tests for false-escalation fixes, conflict auto-heal, and GitHub retry safety."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from factory import git_ops, machine, repo_identity
from factory.engine import FactoryEngine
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


def _git(cwd: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="t@example.com",
    )
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env
    )
    return proc.stdout.strip()


def _init_repo(tmp: Path) -> tuple[Path, Path]:
    origin = tmp / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    wt = tmp / "wt"
    subprocess.run(["git", "clone", str(origin), str(wt)], check=True, capture_output=True)
    _git(wt, "config", "user.name", "Test")
    _git(wt, "config", "user.email", "t@example.com")
    (wt / "README.md").write_text("# Demo\nbase-line\n", encoding="utf-8")
    _git(wt, "add", "README.md")
    _git(wt, "commit", "-m", "chore: init")
    _git(wt, "push", "-u", "origin", "main")
    return origin, wt


def _push_upstream(
    tmp: Path, origin: Path, content: str, extra: tuple[str, str] | None = None
) -> str:
    up = tmp / f"up-{abs(hash((content, extra))) % 100000}"
    subprocess.run(["git", "clone", str(origin), str(up)], check=True, capture_output=True)
    (up / "README.md").write_text(content, encoding="utf-8")
    if extra is not None:
        (up / extra[0]).write_text(extra[1], encoding="utf-8")
    _git(up, "add", "-A")
    _git(up, "commit", "-m", "docs: upstream update")
    _git(up, "push", "origin", "main")
    return _git(up, "rev-parse", "HEAD")


def _make_cfg(
    root: Path | str = "/tmp/demo",
    *,
    max_dev_fix_rounds: int = 2,
    max_local_fix_rounds: int = 2,
    max_ci_fix_rounds: int = 2,
    default_thinking: str = "medium",
    verify_cmd: list[str] | None = None,
) -> RepoConfig:
    return RepoConfig(
        name="demo",
        root=str(root),
        base_branch="main",
        commands={"verify": verify_cmd} if verify_cmd else {},
        runner=RunnerConfig(
            default_provider="codex", default_model="gpt-5", default_thinking=default_thinking
        ),
        budgets=BudgetsConfig(
            max_dev_fix_rounds=max_dev_fix_rounds,
            max_local_fix_rounds=max_local_fix_rounds,
            max_ci_fix_rounds=max_ci_fix_rounds,
        ),
    )


def _make_intake(root: Path | str = "/tmp/demo", run_id: str = "run-1") -> IntakeSpec:
    return IntakeSpec(
        run_id=run_id,
        created_at="2026-12-30T10:00:00Z",
        source=IntakeSource(type="conversation", ref="c1"),
        target_repo=TargetRepoRef(name="demo", root=str(root), base_branch="main"),
        title="fix false escalations",
        summary="summary",
        design=DesignRef(spec_path=f"{root}/design.md", frozen=True),
    )


class _StubSCM:
    def __init__(self, pr: PRSnapshot, ci_state: str = "SUCCESS") -> None:
        self._pr = pr
        self._ci_state = ci_state
        self.merge_called = False

    def get_pr_status(self, _wt: Path, _num: int) -> PRSnapshot:
        return self._pr

    def get_ci_status(self, _wt: Path, _num: int, sha: str) -> CIStatus:
        return CIStatus(head_sha=sha, state=self._ci_state, summary=f"ci={self._ci_state}")

    def merge_pr(self, *_a: object, **_kw: object) -> str:
        self.merge_called = True
        return "c" * 40


def _make_ctx(
    store: RunStore, cfg: RepoConfig, state: RunState, *, scm: object | None = None
) -> StageContext:
    return StageContext(
        store=store,
        repo_cfg=cfg,
        intake=_make_intake(cfg.root, state.run_id),
        runner=object(),  # type: ignore[arg-type]
        scm=scm if scm is not None else object(),  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
        clock_fn=lambda: 0.0,
        sync_skills_script=None,
        dispatch_agent=lambda *a, **kw: state,
        save_state=lambda _: None,
    )


def _merging_state(wt: Path, run_id: str, pr_number: int, head: str, tree: str) -> RunState:
    return RunState(
        run_id=run_id,
        repo_name="demo",
        state=State.MERGING,
        worktree_path=str(wt),
        branch=f"factory/{run_id}",
        pr_number=pr_number,
        head_sha=head,
        last_review_head_sha=head,
        last_review_merge_allowed=True,
        last_verified_head_sha=head,
        last_verified_tree_sha=tree,
    )


def _pr_snap(
    number: int,
    head: str,
    branch: str,
    *,
    mergeable: str = "MERGEABLE",
    merge_state_status: str = "CLEAN",
    body: str = "old body",
) -> PRSnapshot:
    return PRSnapshot(
        number=number,
        url=f"https://github.com/o/r/pull/{number}",
        state="OPEN",
        head_sha=head,
        head_branch=branch,
        base_branch="main",
        is_draft=False,
        mergeable=mergeable,
        merge_state_status=merge_state_status,
        title="feat(demo): x",
        body=body,
    )


class TestConflictAndAutoHeal(unittest.TestCase):
    def test_merging_transitions_and_local_fix_budget_exhaustion(self) -> None:
        self.assertTrue(can_transition(State.MERGING, State.CI_WAITING))
        self.assertTrue(can_transition(State.MERGING, State.LOCAL_FIXING))
        cfg = _make_cfg(max_local_fix_rounds=1)

        st = RunState(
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
            st,
            repo_cfg=cfg,
            tree_fp="fp1",
            conflict=True,
            failure_summary="Rebase conflict on README.md",
            evidence_paths=["/tmp/conflict.log"],
        )
        self.assertEqual(
            (nxt.state, nxt.budgets.local_fix_rounds, nxt.reverify_origin),
            (State.LOCAL_FIXING, 1, ReverifyOrigin.MERGING_REBASE),
        )

        rv = machine.on_local_fix_done(nxt, tree_fp="fp2", status="completed")
        self.assertEqual(
            (rv.state, rv.reverify_origin), (State.REVERIFYING, ReverifyOrigin.MERGING_REBASE)
        )

        esc = machine.on_merge_behind_rebased(
            replace(st, budgets=replace(st.budgets, local_fix_rounds=1)),
            repo_cfg=cfg,
            tree_fp="fp1",
            conflict=True,
            failure_summary="Rebase conflict again",
        )
        self.assertEqual((esc.state, esc.escalation.code), (State.ESCALATED, "BUDGET_EXHAUSTED"))

        # Post-rebase verify failure routes to LOCAL_FIXING and escalates when budget exhausted
        rv_base = RunState(
            run_id="r2",
            repo_name="demo",
            state=State.REVERIFYING,
            reverify_origin=ReverifyOrigin.MERGING_REBASE,
            pr_number=8,
            head_sha="sha2",
            last_stage_tree_fp="fp2",
        )
        fix = machine.on_reverify_done(
            rv_base, passed=False, repo_cfg=cfg, failure_summary="test fail", tree_fp="fp2"
        )
        self.assertEqual(
            (fix.state, fix.budgets.local_fix_rounds, fix.reverify_origin),
            (State.LOCAL_FIXING, 1, ReverifyOrigin.MERGING_REBASE),
        )
        esc2 = machine.on_reverify_done(
            replace(rv_base, budgets=replace(rv_base.budgets, local_fix_rounds=1)),
            passed=False,
            repo_cfg=cfg,
            failure_summary="still failing",
            tree_fp="fp2",
        )
        self.assertEqual((esc2.state, esc2.escalation.code), (State.ESCALATED, "BUDGET_EXHAUSTED"))

        # Resuming paused LOCAL_FIXING with MERGING_REBASE preserves reverify_origin
        paused = RunState(
            run_id="r4",
            repo_name="demo",
            state=State.WAITING_HUMAN,
            pr_number=30,
            head_sha="sha1",
            reverify_origin=ReverifyOrigin.MERGING_REBASE,
            escalation=EscalationInfo(
                code="NEEDS_HUMAN", reason="need guidance", paused_from_state=State.LOCAL_FIXING
            ),
        )
        resumed = machine.apply_resume(paused, cfg, decision_note="proceed")
        self.assertEqual(
            (resumed.state, resumed.reverify_origin),
            (State.LOCAL_FIXING, ReverifyOrigin.MERGING_REBASE),
        )

    def test_pre_verify_conflict_resolution_and_routing_real_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo(tmp)
            _git(wt, "checkout", "-b", "factory/r1")
            (wt / "README.md").write_text("# Demo\nfeature-line\n", encoding="utf-8")
            (wt / "keep.txt").write_text("keep-me\n", encoding="utf-8")
            upstream_sha = _push_upstream(
                tmp, origin, "# Demo\nupstream-line\n", ("upstream_only.txt", "from-main\n")
            )

            store = RunStore(tmp / "run")
            cfg = _make_cfg(wt, verify_cmd=["python3", "-c", "print('ok')"])
            state = RunState(
                run_id="r1",
                repo_name="demo",
                state=State.VERIFYING,
                verify_substep=VerifySubstep.COMMIT_AND_VERIFY,
                worktree_path=str(wt),
                branch="factory/r1",
            )
            ctx = _make_ctx(store, cfg, state)

            ok1, _msg1, err1, logs1, esc1 = commit_and_verify(
                ctx, wt, "main", state, "verify-r1.log", rebase_before_verify=True
            )
            self.assertFalse(ok1)
            self.assertIsNone(esc1)
            self.assertIn("README.md", err1)
            self.assertEqual(git_ops.current_head_sha(wt), upstream_sha)
            self.assertEqual((wt / "keep.txt").read_text(encoding="utf-8"), "keep-me\n")
            self.assertIn("<<<<<<<", (wt / "README.md").read_text(encoding="utf-8"))

            routed = machine.on_verifying_step_done(
                state,
                substep=VerifySubstep.COMMIT_AND_VERIFY,
                passed=ok1,
                repo_cfg=cfg,
                failure_summary=err1,
                tree_fp="fp1",
                evidence_paths=logs1,
                escalation_code=esc1,
            )
            self.assertEqual((routed.state, routed.budgets.dev_fix_rounds), (State.IMPLEMENTING, 1))

            # Agent edits working tree only -> round 2 succeeds on top of upstream_sha
            (wt / "README.md").write_text("# Demo\nupstream-line\nfeature-line\n", encoding="utf-8")
            ok2, _msg2, err2, _logs2, esc2 = commit_and_verify(
                ctx, wt, "main", state, "verify-r2.log", rebase_before_verify=True
            )
            self.assertTrue(ok2, f"err={err2!r} esc={esc2!r}")
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(wt), "merge-base", "--is-ancestor", upstream_sha, "HEAD"]
                ).returncode,
                0,
            )
            self.assertEqual((wt / "upstream_only.txt").read_text(encoding="utf-8"), "from-main\n")

    def test_remote_conflicting_routes_when_behind_and_escalates_when_up_to_date(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo(tmp)
            _git(wt, "checkout", "-b", "factory/r2")
            (wt / "README.md").write_text("# Demo\nfeature-line\n", encoding="utf-8")
            (wt / "keep.txt").write_text("keep-me\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "feat(demo): branch change")
            _git(wt, "push", "-u", "origin", "factory/r2")
            local_head, local_tree = git_ops.current_head_sha(wt), git_ops.current_head_tree(wt)

            store = RunStore(tmp / "run")
            cfg = _make_cfg(wt)
            state = _merging_state(wt, "r2", 21, local_head, local_tree)
            pr = _pr_snap(
                21, local_head, "factory/r2", mergeable="CONFLICTING", merge_state_status="DIRTY"
            )
            ctx = _make_ctx(store, cfg, state, scm=_StubSCM(pr))

            # Base already included -> still escalates MERGE_CONFLICT
            with patch(
                "factory.engine_merge._run_gates_and_redlines", return_value=(True, "", [], None)
            ):
                esc = _execute_merging_under_lock(ctx, wt, "main", state)
            self.assertEqual((esc.state, esc.escalation.code), (State.ESCALATED, "MERGE_CONFLICT"))

            # Upstream advances -> routes to LOCAL_FIXING on top of upstream_sha, then REVERIFYING -> REVIEWING
            upstream_sha = _push_upstream(tmp, origin, "# Demo\nupstream-line\n")
            with patch(
                "factory.engine_merge._run_gates_and_redlines", return_value=(True, "", [], None)
            ):
                nxt = _execute_merging_under_lock(ctx, wt, "main", state)
            self.assertEqual(
                (nxt.state, nxt.reverify_origin),
                (State.LOCAL_FIXING, ReverifyOrigin.MERGING_REBASE),
            )
            self.assertEqual(git_ops.current_head_sha(wt), upstream_sha)
            self.assertIn("<<<<<<<", (wt / "README.md").read_text(encoding="utf-8"))

            (wt / "README.md").write_text("# Demo\nupstream-line\nfeature-line\n", encoding="utf-8")
            rv = machine.on_local_fix_done(
                nxt, tree_fp=git_ops.working_tree_fingerprint(wt), status="completed"
            )
            with patch(
                "factory.engine_stages._run_gates_and_redlines", return_value=(True, "", [], None)
            ):
                done = handle_reverifying(ctx, rv)
            self.assertEqual(done.state, State.REVIEWING)
            self.assertEqual(
                _git(origin, "rev-parse", "refs/heads/factory/r2"), git_ops.current_head_sha(wt)
            )

    def test_reverifying_merging_rebase_rejects_head_missing_target_base(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo(tmp)
            _git(wt, "checkout", "-b", "factory/r3")
            (wt / "feature.txt").write_text("f\n", encoding="utf-8")
            _git(wt, "add", "feature.txt")
            _git(wt, "commit", "-m", "feat(demo): stale base")
            _push_upstream(tmp, origin, "# Demo\nnewer-main\n")
            _git(wt, "fetch", "origin", "main")

            rv = RunState(
                run_id="r3",
                repo_name="demo",
                state=State.REVERIFYING,
                reverify_origin=ReverifyOrigin.MERGING_REBASE,
                worktree_path=str(wt),
                branch="factory/r3",
                pr_number=23,
            )
            out = handle_reverifying(_make_ctx(RunStore(tmp / "run"), _make_cfg(wt), rv), rv)
            self.assertEqual(
                (out.state, out.escalation.code), (State.ESCALATED, "MERGE_REBASE_FAILED")
            )

    def test_review_diff_checks_binary_and_mode(self):
        with tempfile.TemporaryDirectory() as td:
            origin, wt = _init_repo(Path(td))
            _git(wt, "checkout", "-b", "topic")
            binary = wt / "bin\nfile"
            binary.write_bytes(b"\0payload")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "feat: binary")
            head = git_ops.current_head_sha(wt)
            base = _push_upstream(Path(td), origin, "upstream\n")
            _git(wt, "fetch", "origin")
            pre = repo_identity.rebase_review_diff(wt, base, head, before=True)
            self.assertTrue(pre)
            self.assertTrue(git_ops.rebase_onto_base(wt, "main")[0])
            self.assertEqual(repo_identity.rebase_review_diff(wt, base, "HEAD", before=False), pre)
            for mode in (True, False):
                if mode:
                    binary.chmod(0o755)
                else:
                    binary.chmod(0o644)
                    binary.write_bytes(b"\0changed")
                _git(wt, "commit", "-am", "test: change net diff")
                self.assertNotEqual(
                    repo_identity.rebase_review_diff(wt, base, "HEAD", before=False), pre
                )
            self.assertIsNone(
                repo_identity.rebase_review_diff(wt, "missing-ref", head, before=True)
            )
            self.assertIsNone(repo_identity.rebase_review_diff(wt, base, base, before=True))

    def test_overlapping_clean_rebase_requires_review(self):
        for rename in (False, True):
            with self.subTest(rename=rename), tempfile.TemporaryDirectory() as td:
                _, wt = _init_repo(Path(td))
                _git(wt, "branch", "topic")
                if rename:
                    _git(wt, "mv", "README.md", "renamed.md")
                else:
                    (wt / "README.md").write_text("upstream\n# Demo\nbase-line\n", encoding="utf-8")
                _git(wt, "commit", "-am", "docs: move base")
                _git(wt, "push", "origin", "main")
                _git(wt, "checkout", "topic")
                (wt / "README.md").write_text("# Demo\nbase-line\ntopic\n", encoding="utf-8")
                _git(wt, "commit", "-am", "docs: topic")
                head = git_ops.current_head_sha(wt)
                state = _merging_state(wt, "r", 1, head, git_ops.current_head_tree(wt))
                ctx = _make_ctx(
                    RunStore(Path(td) / "run"),
                    _make_cfg(wt),
                    state,
                    scm=_StubSCM(_pr_snap(1, head, "topic")),
                )
                with patch(
                    "factory.engine_merge._run_gates_and_redlines",
                    return_value=(True, "", [], None),
                ):
                    pending = _execute_merging_under_lock(ctx, wt, "main", state)
                self.assertEqual(pending.state, State.REVERIFYING)
                self.assertIsNone(pending.review_carryover_head_sha)
                done = machine.on_reverify_done(
                    pending, passed=True, repo_cfg=ctx.repo_cfg, head_sha=pending.head_sha
                )
                self.assertEqual(done.state, State.REVIEWING)

    def test_clean_squash_routing_with_net_changes_and_empty_diff(self) -> None:
        for empty_net in (False, True):
            with self.subTest(empty_net=empty_net), tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                origin, wt = _init_repo(tmp)
                rid = "r10b" if empty_net else "r10"
                _git(wt, "checkout", "-b", f"factory/{rid}")
                (wt / "README.md").write_text("# Demo\ntemp-branch-edit\n", encoding="utf-8")
                _git(wt, "add", "README.md")
                _git(wt, "commit", "-m", "feat(demo): temp edit")
                if empty_net:
                    (wt / "README.md").write_text("# Demo\nupstream-line\n", encoding="utf-8")
                else:
                    (wt / "README.md").write_text("# Demo\nbase-line\n", encoding="utf-8")
                    (wt / "feature.txt").write_text("clean-feature\n", encoding="utf-8")
                _git(wt, "add", "-A")
                _git(wt, "commit", "-m", "feat(demo): net commit")
                _git(wt, "push", "-u", "origin", f"factory/{rid}")
                head, tree = git_ops.current_head_sha(wt), git_ops.current_head_tree(wt)
                upstream_sha = _push_upstream(tmp, origin, "# Demo\nupstream-line\n")

                pr = _pr_snap(101, head, f"factory/{rid}", merge_state_status="BEHIND")
                st = _merging_state(wt, rid, 101, head, tree)
                ctx = _make_ctx(RunStore(tmp / "run"), _make_cfg(wt), st, scm=_StubSCM(pr))
                with patch(
                    "factory.engine_merge._run_gates_and_redlines",
                    return_value=(True, "", [], None),
                ):
                    nxt = _execute_merging_under_lock(ctx, wt, "main", st)
                if empty_net:
                    self.assertEqual(
                        (nxt.state, nxt.escalation.code),
                        (State.ESCALATED, "PRE_VERIFY_REBASE_NO_CHANGES"),
                    )
                else:
                    self.assertEqual(
                        (nxt.state, nxt.reverify_origin, nxt.budgets.local_fix_rounds),
                        (State.REVERIFYING, ReverifyOrigin.MERGING_REBASE, 0),
                    )
                    with patch(
                        "factory.engine_stages._run_gates_and_redlines",
                        return_value=(True, "", [], None),
                    ):
                        done = handle_reverifying(ctx, nxt)
                    self.assertEqual(done.state, State.REVIEWING)
                    self.assertEqual(
                        subprocess.run(
                            [
                                "git",
                                "-C",
                                str(wt),
                                "merge-base",
                                "--is-ancestor",
                                upstream_sha,
                                "HEAD",
                            ]
                        ).returncode,
                        0,
                    )

    def test_prepare_conflict_worktree_safety_gitignore_and_recovery(self) -> None:
        # 1. Tracked file preserved even if main added .gitignore; untracked conflict markers rejected
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo(tmp)
            _git(wt, "checkout", "-b", "factory/r8")
            (wt / "README.md").write_text("# Demo\nbranch-line\n", encoding="utf-8")
            (wt / "artifact.log").write_text("tracked-before-ignore\n", encoding="utf-8")
            _git(wt, "add", "-f", "--", "README.md", "artifact.log")
            _git(wt, "commit", "-m", "feat(demo): add tracked log")
            _push_upstream(tmp, origin, "# Demo\nupstream-line\n", (".gitignore", "*.log\n"))

            _sha, conflicted = git_ops.prepare_conflict_worktree(wt, "main")
            self.assertIn("README.md", conflicted)
            self.assertIn("artifact.log", _git(wt, "ls-files", "artifact.log"))
            (wt / "README.md").write_text("# Demo\nupstream-line\nbranch-line\n", encoding="utf-8")
            # Untracked file with conflict markers blocks commit_changes
            (wt / "untracked_conflict.txt").write_text(
                "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> x\n", encoding="utf-8"
            )
            with self.assertRaises(git_ops.GitError) as ctx_err:
                git_ops.commit_changes(wt, "main", "feat(demo): should fail")
            self.assertIn("untracked_conflict.txt", str(ctx_err.exception))
            (wt / "untracked_conflict.txt").unlink()
            git_ops.commit_changes(wt, "main", "feat(demo): resolved with tracked log")
            self.assertIn(
                "artifact.log", _git(wt, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
            )

        # 2. Failure/timeout during squash or diff restores old_head; restore failure surfaces original error + old_head
        for mode in ("squash_rc", "merge_timeout", "diff_timeout", "restore_fail"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                origin, wt = _init_repo(tmp)
                _git(wt, "checkout", "-b", f"factory/{mode}")
                (wt / "README.md").write_text("# Demo\nbranch-line\n", encoding="utf-8")
                (wt / "feature.txt").write_text("important\n", encoding="utf-8")
                _git(wt, "add", "-A")
                _git(wt, "commit", "-m", "feat(demo): branch work")
                old_head = git_ops.current_head_sha(wt)
                _push_upstream(tmp, origin, "# Demo\nupstream-line\n")

                real_run = git_ops._run_git_bytes

                def _fake(
                    cwd: Path | None,
                    args: list[str],
                    *,
                    check: bool = True,
                    timeout_sec: int = 120,
                    _mode: str = mode,
                    _old_head: str = old_head,
                    _real_run=real_run,
                ):
                    if _mode == "squash_rc" and list(args[:2]) == ["merge", "--squash"]:
                        return subprocess.CompletedProcess(
                            ["git", *args], 128, b"", b"unrelated histories"
                        )
                    if _mode == "merge_timeout" and list(args[:2]) == ["merge", "--squash"]:
                        raise git_ops.GitError("git merge --squash timed out after 120s")
                    if _mode in {"diff_timeout", "restore_fail"} and list(args[:3]) == [
                        "diff",
                        "--name-only",
                        "--diff-filter=U",
                    ]:
                        raise git_ops.GitError("git diff timed out after 120s")
                    if _mode == "restore_fail" and list(args[:3]) == ["reset", "--hard", _old_head]:
                        if check:
                            raise git_ops.GitError(
                                f"git reset --hard {_old_head} failed: index.lock exists"
                            )
                        return subprocess.CompletedProcess(
                            ["git", *args], 128, b"", b"index.lock exists"
                        )
                    return _real_run(cwd, args, check=check, timeout_sec=timeout_sec)

                with (
                    patch("factory.git_ops._run_git_bytes", side_effect=_fake),
                    self.assertRaises(git_ops.GitError) as exc,
                ):
                    git_ops.prepare_conflict_worktree(wt, "main")
                if mode == "restore_fail":
                    self.assertIn("git diff timed out after 120s", str(exc.exception))
                    self.assertIn(old_head, str(exc.exception))
                    self.assertIn("index.lock exists", str(exc.exception))
                else:
                    self.assertEqual(git_ops.current_head_sha(wt), old_head)
                    self.assertEqual(
                        (wt / "feature.txt").read_text(encoding="utf-8"), "important\n"
                    )

    def test_callers_escalate_git_error_from_prepare_conflict_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            origin, wt = _init_repo(tmp)
            _git(wt, "checkout", "-b", "factory/r7b")
            (wt / "README.md").write_text("# Demo\nbranch-line\n", encoding="utf-8")
            _push_upstream(tmp, origin, "# Demo\nupstream-line\n")

            store, cfg = RunStore(tmp / "run"), _make_cfg(wt)
            state_v = RunState(
                run_id="r7b",
                repo_name="demo",
                state=State.VERIFYING,
                verify_substep=VerifySubstep.COMMIT_AND_VERIFY,
                worktree_path=str(wt),
                branch="factory/r7b",
            )
            with patch(
                "factory.git_ops.prepare_conflict_worktree",
                side_effect=git_ops.GitError("squash exploded"),
            ):
                ok, _msg, err, logs, esc = commit_and_verify(
                    _make_ctx(store, cfg, state_v),
                    wt,
                    "main",
                    state_v,
                    "verify-r1.log",
                    rebase_before_verify=True,
                )
            self.assertEqual((ok, esc, bool(logs)), (False, "PRE_VERIFY_REBASE_FAILED", True))
            self.assertIn("squash exploded", err)

            head, tree = git_ops.current_head_sha(wt), git_ops.current_head_tree(wt)
            pr = _pr_snap(
                77, head, "factory/r7b", mergeable="CONFLICTING", merge_state_status="DIRTY"
            )
            state_m = _merging_state(wt, "r7b", 77, head, tree)
            with (
                patch(
                    "factory.engine_merge._run_gates_and_redlines",
                    return_value=(True, "", [], None),
                ),
                patch(
                    "factory.git_ops.prepare_conflict_worktree",
                    side_effect=git_ops.GitError("squash exploded"),
                ) as prep_m,
            ):
                esc_m = _execute_merging_under_lock(
                    _make_ctx(store, cfg, state_m, scm=_StubSCM(pr)), wt, "main", state_m
                )
            prep_m.assert_called_once()
            self.assertEqual(
                (esc_m.state, esc_m.escalation.code), (State.ESCALATED, "MERGE_REBASE_FAILED")
            )
            self.assertIn("squash exploded", esc_m.escalation.reason)


class TestMergingCiAndLastRoundThinking(unittest.TestCase):
    def test_merging_ci_pending_returns_to_ci_waiting_while_failure_escalates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, cfg = RunStore(root / "run"), _make_cfg(root)
            head, tree = "a" * 40, "b" * 40
            pr = _pr_snap(12, head, "factory/r4")
            base_state = _merging_state(root, "r4", 12, head, tree)

            for ci_state, exp_state, exp_event_or_code in (
                ("PENDING", State.CI_WAITING, "merge_ci_pending"),
                ("FAILURE", State.ESCALATED, "MERGE_GATE_CI_NOT_GREEN"),
            ):
                scm = _StubSCM(pr, ci_state=ci_state)
                ctx = _make_ctx(store, cfg, base_state, scm=scm)
                with (
                    patch("factory.engine_merge.git_stdout", side_effect=[(0, ""), (0, "")]),
                    patch("factory.engine_merge.git_ops.current_head_sha", return_value=head),
                    patch("factory.engine_merge.git_ops.current_head_tree", return_value=tree),
                    patch(
                        "factory.engine_merge._run_gates_and_redlines",
                        return_value=(True, "", [], None),
                    ),
                    patch(
                        "factory.engine_merge.fetch_and_check_base_included",
                        return_value=(True, head, "origin/main"),
                    ),
                ):
                    out = _execute_merging_under_lock(ctx, root, "main", base_state)
                self.assertEqual(out.state, exp_state)
                self.assertFalse(scm.merge_called)
                if ci_state == "PENDING":
                    self.assertEqual(out.history[-1]["event"], exp_event_or_code)
                else:
                    self.assertEqual(out.escalation.code, exp_event_or_code)

    def test_fix_stages_switch_to_high_on_final_budget_round(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root, max_dev_fix_rounds=2, max_local_fix_rounds=2, max_ci_fix_rounds=2)
            intake = _make_intake(root)
            engine = FactoryEngine(
                RunStore(root / "run"), cfg, object(), object(), sleep_fn=lambda _: None
            )  # type: ignore[arg-type]

            st = RunState(run_id="r5", repo_name="demo", state=State.IMPLEMENTING)
            self.assertEqual(
                engine._resolve_runner_params(intake, "implementing", state=st)[2], "medium"
            )
            st.budgets.dev_fix_rounds = 2
            self.assertEqual(
                engine._resolve_runner_params(intake, "implementing", state=st)[2], "high"
            )
            st.extra_budgets.dev_fix_rounds = 1
            self.assertEqual(
                engine._resolve_runner_params(intake, "implementing", state=st)[2], "medium"
            )
            st.budgets.dev_fix_rounds = 3
            self.assertEqual(
                engine._resolve_runner_params(intake, "implementing", state=st)[2], "high"
            )

            for stage_name, st_enum, field in (
                ("local_fixing", State.LOCAL_FIXING, "local_fix_rounds"),
                ("ci_fixing", State.CI_FIXING, "ci_fix_rounds"),
            ):
                s = RunState(run_id="r5", repo_name="demo", state=st_enum)
                setattr(s.budgets, field, 1)
                self.assertEqual(
                    engine._resolve_runner_params(intake, stage_name, state=s)[2], "medium"
                )
                setattr(s.budgets, field, 2)
                self.assertEqual(
                    engine._resolve_runner_params(intake, stage_name, state=s)[2], "high"
                )

            st_rev = RunState(run_id="r5", repo_name="demo", state=State.REVIEWING)
            st_rev.budgets.review_rounds = 3
            self.assertEqual(
                engine._resolve_runner_params(intake, "reviewing", state=st_rev)[2], "medium"
            )


class TestGitHubRetryAndReadback(unittest.TestCase):
    @staticmethod
    def _proc(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["gh"], returncode=rc, stdout=stdout, stderr=stderr)

    @staticmethod
    def _pr_json(
        *,
        number: int = 99,
        state: str = "OPEN",
        title: str = "feat(demo): x",
        body: str = "old body",
    ) -> str:
        return json.dumps(
            {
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
            }
        )

    def test_read_gh_retries_transient_eof_and_fails_fast_on_non_transient(self) -> None:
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
            self.assertEqual(adapter.get_pr_status(Path("/tmp"), 99).number, 99)
        self.assertEqual((mock_run.call_count, len(sleeps)), (3, 2))

        sleeps.clear()
        with (
            patch(
                "factory.scm.github.subprocess.run",
                side_effect=[self._proc(stderr="HTTP 404: Not Found", rc=1)],
            ) as m2,
            self.assertRaises(SCMError),
        ):
            adapter.get_pr_status(Path("/tmp"), 99)
        self.assertEqual((m2.call_count, sleeps), (1, []))

    def test_create_and_merge_pr_readback_and_retry(self) -> None:
        sleeps: list[float] = []
        adapter = GitHubAdapter(sleep_fn=sleeps.append)
        created_json = self._pr_json(number=101, title="feat(demo): new", body="new body")
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                self._proc(stdout="[]"),
                self._proc(stderr="unexpected EOF", rc=1),
                self._proc(stdout=f"[{created_json}]"),
            ],
        ) as mock_run:
            self.assertEqual(
                adapter.create_or_update_pr(
                    Path("/tmp"), "main", "factory/r6", "feat(demo): new", "new body"
                ).number,
                101,
            )
        self.assertEqual(
            [c.args[0][1:3] for c in mock_run.call_args_list],
            [["pr", "list"], ["pr", "create"], ["pr", "list"]],
        )

        # Merge timeout -> read-back MERGED returns mergeCommit sha without retrying
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                subprocess.TimeoutExpired(cmd=["gh", "pr", "merge"], timeout=120),
                self._proc(stdout=self._pr_json(number=99, state="MERGED")),
                self._proc(stdout=json.dumps({"mergeCommit": {"oid": "f" * 40}})),
            ],
        ) as m_merge:
            self.assertEqual(
                adapter.merge_pr(Path("/tmp"), 99, "squash", True, expected_head_sha="a" * 40),
                "f" * 40,
            )
        self.assertEqual(
            [c.args[0][1:3] for c in m_merge.call_args_list],
            [["pr", "merge"], ["pr", "view"], ["pr", "view"]],
        )

        # Merge EOF while still OPEN -> retries after backoff and succeeds
        sleeps.clear()
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                self._proc(stderr="Post https://api.github.com/graphql: EOF", rc=1),
                self._proc(stdout=self._pr_json(number=99, state="OPEN")),
                self._proc(stdout="Merged\n", rc=0),
                self._proc(stdout=json.dumps({"mergeCommit": {"oid": "e" * 40}})),
            ],
        ) as m_retry:
            self.assertEqual(
                adapter.merge_pr(Path("/tmp"), 99, "squash", True, expected_head_sha="a" * 40),
                "e" * 40,
            )
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(
            [c.args[0][1:3] for c in m_retry.call_args_list],
            [["pr", "merge"], ["pr", "view"], ["pr", "merge"], ["pr", "view"]],
        )

    def test_expected_pr_edit_aborts_on_drift_or_readback_error(self) -> None:
        expected = _pr_snap(50, "a" * 40, "factory/r6", body="old body")
        cases = (
            (
                "immediate_drift",
                [
                    self._proc(stdout=f"[{self._pr_json(number=50, body='old body')}]"),
                    self._proc(stderr="Post https://api.github.com/graphql: EOF", rc=1),
                    self._proc(stdout=self._pr_json(number=50, body="human edited")),
                ],
                [["pr", "list"], ["pr", "edit"], ["pr", "view"]],
                [],
            ),
            (
                "readback_error",
                [
                    self._proc(stdout=f"[{self._pr_json(number=50, body='old body')}]"),
                    self._proc(stderr="Post https://api.github.com/graphql: EOF", rc=1),
                    self._proc(stderr="HTTP 500 Internal Server Error", rc=1),
                ],
                [["pr", "list"], ["pr", "edit"], ["pr", "view"]],
                [],
            ),
            (
                "post_backoff_drift",
                [
                    self._proc(stdout=f"[{self._pr_json(number=50, body='old body')}]"),
                    self._proc(stderr="Post https://api.github.com/graphql: EOF", rc=1),
                    self._proc(stdout=self._pr_json(number=50, body="old body")),
                    self._proc(stdout=self._pr_json(number=50, body="edited during sleep")),
                ],
                [["pr", "list"], ["pr", "edit"], ["pr", "view"], ["pr", "view"]],
                [0.5],
            ),
        )
        for name, side_effect, expected_cmds, expected_sleeps in cases:
            with self.subTest(case=name):
                sleeps: list[float] = []
                adapter = GitHubAdapter(sleep_fn=sleeps.append)
                with (
                    patch("factory.scm.github.subprocess.run", side_effect=side_effect) as mock_run,
                    self.assertRaises(SCMError) as ctx,
                ):
                    adapter.create_or_update_pr(
                        Path("/tmp"),
                        "main",
                        "factory/r6",
                        "feat(demo): x",
                        "new ui body",
                        expected_pr=expected,
                    )
                self.assertEqual(ctx.exception.code, "PR_UPDATE_FAILED")
                self.assertEqual([c.args[0][1:3] for c in mock_run.call_args_list], expected_cmds)
                self.assertEqual(sleeps, expected_sleeps)


if __name__ == "__main__":
    unittest.main()
