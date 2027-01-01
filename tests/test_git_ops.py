"""Tests for L1 factory.git_ops (worktree, squash, rebase, redlines, seal, gist)."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

from factory import cmd_runner
from factory.cmd_runner import clean_subprocess_env, run_logged_command
from factory.git_ops import (
    GitError,
    RedlineViolation,
    WorkspaceResult,
    _run_git_bytes,
    changed_files_from_base,
    check_git_credential_for_host,
    check_verify_stamp,
    cleanup_worktree,
    commit_changes,
    current_head_sha,
    current_head_tree,
    delete_merged_branch,
    prepare_worktree,
    push_branch,
    push_files_to_gist_repo,
    rebase_onto_base,
    scan_redlines,
    working_tree_fingerprint,
)
from factory.models import RepoConfig
from factory.repo_identity import (
    fetch_and_check_base_included,
    repo_git_admin_lock,
    repo_identity_lock_key,
    resolve_repo_identity,
    resolve_worktree_branch,
    resolve_worktree_real_path,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr or proc.stdout}"
        )
    return proc.stdout.strip()


def _init_repo_with_origin(tmp: Path) -> tuple[Path, Path]:
    """Create a bare origin repo and a local clone on branch `main` with initial files."""
    origin = tmp / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")

    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "Factory Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "remote", "add", "origin", str(origin))

    (repo / "README.md").write_text("# Demo\nline2\n", encoding="utf-8")
    ratchet = repo / "tests" / "arch" / "ratchet-baseline.json"
    ratchet.parent.mkdir(parents=True, exist_ok=True)
    ratchet.write_text(
        '{\n  "version": 1,\n  "defaultMaxSourceLines": 500,\n  "fileMaxLines": {},\n  "escapeHatchesMax": {}\n}\n',
        encoding="utf-8",
    )

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: initial commit")
    _git(repo, "push", "-u", "origin", "main")
    return origin, repo


class TestGitOps(unittest.TestCase):
    def test_prepare_and_cleanup_worktree_runs_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            log_dir = tmp / "logs"

            sync_script = tmp / "sync-skills.sh"
            sync_script.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "echo \"$*\" > \"${2}/.synced_skills_marker\"\n",
                encoding="utf-8",
            )
            os.chmod(sync_script, 0o755)

            res = prepare_worktree(
                repo,
                "run-001",
                "add-feature",
                "main",
                sync_skills_script=sync_script,
                workspace_setup=[
                    ["python3", "-c", "from pathlib import Path; Path('setup.ok').write_text('ok')"]
                ],
                log_dir=log_dir,
            )

            self.assertIsInstance(res, WorkspaceResult)
            self.assertTrue(res.created_by_factory)
            self.assertEqual(res.branch, "factory/add-feature")
            self.assertEqual(res.worktree_path, (repo / ".worktrees" / "factory-run-001").resolve())
            self.assertTrue((res.worktree_path / "setup.ok").is_file())
            self.assertTrue((res.worktree_path / ".synced_skills_marker").is_file())
            self.assertTrue((log_dir / "workspace-setup-1.log").is_file())
            self.assertEqual(_git(res.worktree_path, "rev-parse", "--abbrev-ref", "HEAD"), "factory/add-feature")

            # .factory/ artifacts must not dirty git status
            factory_probe = res.worktree_path / ".factory" / "probe.txt"
            factory_probe.parent.mkdir(parents=True, exist_ok=True)
            factory_probe.write_text("internal\n", encoding="utf-8")
            self.assertNotIn(".factory", _git(res.worktree_path, "status", "--porcelain"))

            # Clean untracked setup artifacts before testing valid clean-worktree reuse
            (res.worktree_path / "setup.ok").unlink()
            (res.worktree_path / ".synced_skills_marker").unlink()

            # Reusing existing clean feature-branch worktree reports created_by_factory=False
            reused = prepare_worktree(
                repo,
                "run-001",
                "add-feature",
                "main",
                existing_worktree=res.worktree_path,
            )
            self.assertFalse(reused.created_by_factory)
            self.assertEqual(reused.worktree_path, res.worktree_path)
            self.assertEqual(reused.branch, "factory/add-feature")

            # cleanup_worktree must NOT delete non-factory-owned worktree
            cleanup_worktree(repo, res.worktree_path, created_by_factory=False)
            self.assertTrue(res.worktree_path.is_dir())

            # cleanup_worktree removes factory-created worktree cleanly and is idempotent
            cleanup_worktree(repo, res.worktree_path, created_by_factory=True)
            self.assertFalse(res.worktree_path.exists())
            cleanup_worktree(repo, res.worktree_path, created_by_factory=True)

    def test_working_tree_fingerprint_detects_all_mutations_and_stays_stable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            _, repo = _init_repo_with_origin(Path(tmp_str))
            fp0 = working_tree_fingerprint(repo)
            self.assertEqual(len(fp0), 64)
            self.assertEqual(fp0, working_tree_fingerprint(repo))

            # Unstaged tracked edit changes fingerprint
            (repo / "README.md").write_text("# Demo\nline2\nunstaged\n", encoding="utf-8")
            fp_unstaged = working_tree_fingerprint(repo)
            self.assertNotEqual(fp_unstaged, fp0)

            # Staging changes fingerprint vs unstaged
            _git(repo, "add", "README.md")
            fp_staged = working_tree_fingerprint(repo)
            self.assertNotEqual(fp_staged, fp_unstaged)

            # New untracked non-ASCII file changes fingerprint
            unicode_file = repo / "说明文档.md"
            unicode_file.write_text("第一版\n", encoding="utf-8")
            fp_untracked_1 = working_tree_fingerprint(repo)
            self.assertNotEqual(fp_untracked_1, fp_staged)

            # Editing untracked file changes fingerprint again
            unicode_file.write_text("第二版\n", encoding="utf-8")
            fp_untracked_2 = working_tree_fingerprint(repo)
            self.assertNotEqual(fp_untracked_2, fp_untracked_1)

            # Committing changes fingerprint
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: commit changes")
            fp_committed = working_tree_fingerprint(repo)
            self.assertNotEqual(fp_committed, fp_untracked_2)
            self.assertEqual(fp_committed, working_tree_fingerprint(repo))

    def test_commit_changes_appends_commits_and_handles_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-002", "append-demo", "main")
            wt = ws.worktree_path

            # Empty/whitespace commit_message should raise GitError
            for bad_msg in ("", "   \n\t "):
                with self.assertRaises(GitError):
                    commit_changes(wt, "main", bad_msg)

            # Zero net changes vs base branch should raise GitError
            with self.assertRaisesRegex(GitError, "No changes relative to base branch to commit"):
                commit_changes(wt, "main", "feat: nothing changed")

            # First edit + untracked non-ASCII file -> creates commit #1
            (wt / "step_1.txt").write_text("step 1\n", encoding="utf-8")
            (wt / "中文文件.txt").write_text("你好\n", encoding="utf-8")

            msg1 = "feat(core): first append-only commit"
            sha1 = commit_changes(wt, "main", msg1)

            self.assertEqual(sha1, current_head_sha(wt))
            self.assertEqual(_git(wt, "rev-list", "--count", "origin/main..HEAD"), "1")
            self.assertEqual(_git(wt, "log", "-1", "--pretty=%B"), msg1)
            self.assertEqual(_git(wt, "status", "--porcelain"), "")
            self.assertIn("中文文件.txt", changed_files_from_base(wt, "main"))

            # Regular push (no force_with_lease) succeeds
            push_branch(wt, ws.branch, force_with_lease=False)
            self.assertEqual(_git(wt, "rev-parse", f"origin/{ws.branch}"), sha1)

            # Clean working tree with existing branch commits -> returns same sha without new commit
            sha_noop = commit_changes(wt, "main", "feat(core): no-op when clean")
            self.assertEqual(sha_noop, sha1)
            self.assertEqual(_git(wt, "rev-list", "--count", "origin/main..HEAD"), "1")

            # Second edit -> appends commit #2 with parent == sha1, regular push succeeds
            (wt / "step_2.txt").write_text("step 2\n", encoding="utf-8")
            msg2 = "fix(core): second append-only commit"
            sha2 = commit_changes(wt, "main", msg2)

            self.assertNotEqual(sha2, sha1)
            self.assertEqual(sha2, current_head_sha(wt))
            self.assertEqual(_git(wt, "rev-list", "--count", "origin/main..HEAD"), "2")
            self.assertEqual(_git(wt, "rev-parse", "HEAD^"), sha1)
            self.assertEqual(_git(wt, "log", "-1", "--pretty=%B"), msg2)

            push_branch(wt, ws.branch, force_with_lease=False)
            self.assertEqual(_git(wt, "rev-parse", f"origin/{ws.branch}"), sha2)

            # Reverting all edits so tree equals merge_base^{tree} -> raises GitError (fail-closed)
            (wt / "step_1.txt").unlink()
            (wt / "中文文件.txt").unlink()
            (wt / "step_2.txt").unlink()
            with self.assertRaisesRegex(GitError, "No changes relative to base branch to commit"):
                commit_changes(wt, "main", "chore: revert all changes")

    def test_rebase_onto_base_succeeds_clean_and_aborts_on_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-003", "rebase-demo", "main")
            wt = ws.worktree_path

            # Feature commit modifies README.md
            (wt / "README.md").write_text("# Demo\nfeature line\n", encoding="utf-8")
            commit_changes(wt, "main", "feat: update readme")

            # Advance origin/main cleanly on a different file
            (repo / "CHANGELOG.md").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", "CHANGELOG.md")
            _git(repo, "commit", "-m", "docs: add changelog")
            _git(repo, "push", "origin", "main")

            ok, summary = rebase_onto_base(wt, "main")
            self.assertTrue(ok, summary)
            self.assertTrue((wt / "CHANGELOG.md").is_file())
            self.assertEqual(_git(wt, "rev-list", "--count", "origin/main..HEAD"), "1")

            # Now advance origin/main with conflicting change to README.md
            (repo / "README.md").write_text("# Demo\nupstream conflicting line\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs: conflicting upstream edit")
            _git(repo, "push", "origin", "main")

            ok_conflict, conflict_summary = rebase_onto_base(wt, "main")
            self.assertFalse(ok_conflict)
            self.assertIn("README.md", conflict_summary)

            # Worktree must be clean with no leftover rebase state
            git_dir = Path(_git(wt, "rev-parse", "--git-dir"))
            if not git_dir.is_absolute():
                git_dir = (wt / git_dir).resolve()
            self.assertFalse((git_dir / "rebase-merge").exists())
            self.assertFalse((git_dir / "rebase-apply").exists())
            self.assertEqual(_git(wt, "status", "--porcelain"), "")

    def test_rebase_onto_base_strips_origin_prefix_from_base_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-003b", "rebase-origin-prefix", "main")
            wt = ws.worktree_path

            (wt / "FEATURE.txt").write_text("feature\n", encoding="utf-8")
            commit_changes(wt, "main", "feat: add feature")

            (repo / "UPSTREAM.txt").write_text("upstream\n", encoding="utf-8")
            _git(repo, "add", "UPSTREAM.txt")
            _git(repo, "commit", "-m", "docs: advance main")
            _git(repo, "push", "origin", "main")

            ok, summary = rebase_onto_base(wt, "origin/main")
            self.assertTrue(ok, summary)
            self.assertTrue((wt / "UPSTREAM.txt").is_file())
            self.assertEqual(_git(wt, "rev-list", "--count", "origin/main..HEAD"), "1")

    def test_rebase_onto_base_rejects_merge_commits_when_replay_needed_and_preserves_when_ancestor(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-003c", "rebase-merge-commit", "main")
            wt = ws.worktree_path

            # Create a side branch and merge it with an evil/merge-only edit
            _git(wt, "checkout", "-b", "side-branch")
            (wt / "SIDE.txt").write_text("side\n", encoding="utf-8")
            _git(wt, "add", "SIDE.txt")
            _git(wt, "commit", "-m", "feat: side commit")
            _git(wt, "checkout", ws.branch)
            (wt / "MAIN_FEATURE.txt").write_text("main feature\n", encoding="utf-8")
            _git(wt, "add", "MAIN_FEATURE.txt")
            _git(wt, "commit", "-m", "feat: main feature")
            _git(wt, "merge", "--no-ff", "--no-commit", "side-branch")
            (wt / "MERGE_ONLY.txt").write_text("merge only edit\n", encoding="utf-8")
            _git(wt, "add", "MERGE_ONLY.txt")
            _git(wt, "commit", "-m", "merge: combine side with merge-only edit")
            head_with_merge = current_head_sha(wt)

            # Case 1: origin/main is already an ancestor -> succeeds without rewriting history
            ok, summary = rebase_onto_base(wt, "main")
            self.assertTrue(ok, summary)
            self.assertEqual(current_head_sha(wt), head_with_merge)
            self.assertTrue((wt / "MERGE_ONLY.txt").is_file())

            # Case 2: origin/main advances -> replay needed with merge commits -> raises GitError
            (repo / "UPSTREAM_ADV.txt").write_text("advance\n", encoding="utf-8")
            _git(repo, "add", "UPSTREAM_ADV.txt")
            _git(repo, "commit", "-m", "docs: advance main")
            _git(repo, "push", "origin", "main")

            with self.assertRaisesRegex(GitError, "merge commit"):
                rebase_onto_base(wt, "main")
            self.assertEqual(current_head_sha(wt), head_with_merge)
            self.assertTrue((wt / "MERGE_ONLY.txt").is_file())

    def test_rebase_onto_base_raises_git_error_on_non_conflict_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-003d", "rebase-nonconflict", "main")
            wt = ws.worktree_path

            (wt / "FEATURE.txt").write_text("feature\n", encoding="utf-8")
            commit_changes(wt, "main", "feat: feature commit")

            (repo / "UPSTREAM.txt").write_text("upstream\n", encoding="utf-8")
            _git(repo, "add", "UPSTREAM.txt")
            _git(repo, "commit", "-m", "docs: advance main")
            _git(repo, "push", "origin", "main")

            # Disable rebase.autoStash explicitly so global git config cannot mask dirty-worktree failure
            _git(wt, "config", "rebase.autoStash", "false")
            # Dirty tracked file forces `git rebase` to fail without any unmerged conflict files
            (wt / "README.md").write_text("# Dirty unstaged edit\n", encoding="utf-8")
            with self.assertRaisesRegex(GitError, "Rebase failed against origin/main"):
                rebase_onto_base(wt, "main")

    def test_scan_redlines_catches_forbidden_and_ratchet_including_renames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-004", "redline-demo", "main")
            wt = ws.worktree_path

            ratchet_paths = ["tests/arch/ratchet-baseline.json"]
            forbidden_globs = [".env", ".env.*", "**/.env*", "**/.config.json"]

            # Safe .env.example template must NOT trigger forbidden redline
            (wt / ".env.example").write_text("APP_ENV=dev\n", encoding="utf-8")
            (wt / "web").mkdir()
            (wt / "web" / ".env.example").write_text("NEXT_PUBLIC_FOO=bar\n", encoding="utf-8")
            self.assertEqual(
                scan_redlines(
                    wt,
                    "main",
                    ratchet_paths=ratchet_paths,
                    forbidden_globs=forbidden_globs,
                ),
                [],
            )

            # Default RepoConfig forbidden_path_globs blocks root and nested .pem/.key files
            default_globs = RepoConfig(name="demo", root=str(repo)).forbidden_path_globs
            self.assertIn("**/*.pem", default_globs)
            self.assertIn("**/*.key", default_globs)
            (wt / "server.pem").write_text("FAKE-CERT\n", encoding="utf-8")
            (wt / "certs").mkdir(exist_ok=True)
            (wt / "certs" / "private.key").write_text("FAKE-KEY\n", encoding="utf-8")
            v_keys = scan_redlines(
                wt,
                "main",
                ratchet_paths=ratchet_paths,
                forbidden_globs=default_globs,
            )
            key_hits = [p for v in v_keys if v.kind == "forbidden_path" for p in v.paths]
            self.assertIn("server.pem", key_hits)
            self.assertIn("certs/private.key", key_hits)
            (wt / "server.pem").unlink()
            (wt / "certs" / "private.key").unlink()

            # Untracked .env.local triggers forbidden_path
            (wt / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
            violations = scan_redlines(
                wt,
                "main",
                ratchet_paths=ratchet_paths,
                forbidden_globs=forbidden_globs,
            )
            forbidden = [v for v in violations if v.kind == "forbidden_path"]
            self.assertEqual(len(forbidden), 1)
            self.assertIsInstance(forbidden[0], RedlineViolation)
            self.assertIn(".env.local", forbidden[0].paths)

            # Staged .env.local also triggers forbidden_path
            _git(wt, "add", ".env.local")
            violations_staged = scan_redlines(
                wt,
                "main",
                ratchet_paths=ratchet_paths,
                forbidden_globs=forbidden_globs,
            )
            self.assertTrue(
                any(v.kind == "forbidden_path" and ".env.local" in v.paths for v in violations_staged)
            )
            _git(wt, "rm", "-f", ".env.local")

            # Modifying ratchet file triggers ratchet_modified with deterministic fingerprint
            ratchet_file = wt / "tests" / "arch" / "ratchet-baseline.json"
            ratchet_file.write_text(
                '{\n  "version": 1,\n  "defaultMaxSourceLines": 600,\n  "fileMaxLines": {},\n  "escapeHatchesMax": {}\n}\n',
                encoding="utf-8",
            )
            v1 = scan_redlines(
                wt,
                "main",
                ratchet_paths=ratchet_paths,
                forbidden_globs=forbidden_globs,
            )
            ratchet_v1 = [v for v in v1 if v.kind == "ratchet_modified"]
            self.assertEqual(len(ratchet_v1), 1)
            self.assertIn("tests/arch/ratchet-baseline.json", ratchet_v1[0].paths)
            fp1 = ratchet_v1[0].fingerprint
            self.assertTrue(len(fp1) >= 16)

            # Exact allowed_ratchet_fingerprint honors approval once (even after unrelated edit & commit)
            (wt / "README.md").write_text("# Demo\nunrelated\n", encoding="utf-8")
            commit_changes(wt, "main", "chore: update ratchet with approval")
            self.assertEqual(
                scan_redlines(
                    wt,
                    "main",
                    ratchet_paths=ratchet_paths,
                    forbidden_globs=forbidden_globs,
                    allowed_ratchet_fingerprint=fp1,
                ),
                [],
            )

            # Editing ratchet AGAIN changes fingerprint and re-triggers violation
            ratchet_file.write_text(
                '{\n  "version": 1,\n  "defaultMaxSourceLines": 700,\n  "fileMaxLines": {},\n  "escapeHatchesMax": {}\n}\n',
                encoding="utf-8",
            )
            v2 = scan_redlines(
                wt,
                "main",
                ratchet_paths=ratchet_paths,
                forbidden_globs=forbidden_globs,
                allowed_ratchet_fingerprint=fp1,
            )
            ratchet_v2 = [v for v in v2 if v.kind == "ratchet_modified"]
            self.assertEqual(len(ratchet_v2), 1)
            self.assertNotEqual(ratchet_v2[0].fingerprint, fp1)

            # git mv rename of ratchet file MUST be detected (both staged and committed)
            _git(wt, "checkout", "--", "tests/arch/ratchet-baseline.json")
            _git(wt, "mv", "tests/arch/ratchet-baseline.json", "tests/arch/other.json")
            v_mv_staged = scan_redlines(
                wt,
                "main",
                ratchet_paths=ratchet_paths,
                forbidden_globs=forbidden_globs,
            )
            ratchet_mv_staged = [v for v in v_mv_staged if v.kind == "ratchet_modified"]
            self.assertEqual(len(ratchet_mv_staged), 1)
            self.assertIn("tests/arch/ratchet-baseline.json", ratchet_mv_staged[0].paths)

            commit_changes(wt, "main", "refactor: attempt ratchet rename")
            v_mv_committed = scan_redlines(
                wt,
                "main",
                ratchet_paths=ratchet_paths,
                forbidden_globs=forbidden_globs,
            )
            ratchet_mv_committed = [v for v in v_mv_committed if v.kind == "ratchet_modified"]
            self.assertEqual(len(ratchet_mv_committed), 1)
            self.assertIn("tests/arch/ratchet-baseline.json", ratchet_mv_committed[0].paths)
            # Fingerprint stays identical across staging -> commit for the same rename
            self.assertEqual(ratchet_mv_committed[0].fingerprint, ratchet_mv_staged[0].fingerprint)
            self.assertEqual(
                scan_redlines(
                    wt,
                    "main",
                    ratchet_paths=ratchet_paths,
                    forbidden_globs=forbidden_globs,
                    allowed_ratchet_fingerprint=ratchet_mv_committed[0].fingerprint,
                ),
                [],
            )
            # Further editing the renamed ratchet target re-triggers redline violation
            (wt / "tests" / "arch" / "other.json").write_text(
                '{\n  "version": 1,\n  "defaultMaxSourceLines": 900,\n  "fileMaxLines": {},\n  "escapeHatchesMax": {}\n}\n',
                encoding="utf-8",
            )
            v_mv_changed_again = scan_redlines(
                wt,
                "main",
                ratchet_paths=ratchet_paths,
                forbidden_globs=forbidden_globs,
                allowed_ratchet_fingerprint=ratchet_mv_committed[0].fingerprint,
            )
            self.assertEqual(len(v_mv_changed_again), 1)
            self.assertEqual(v_mv_changed_again[0].kind, "ratchet_modified")

    def test_scan_redlines_catches_forbidden_file_added_and_deleted_in_commit_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            _, repo = _init_repo_with_origin(Path(tmp_str))
            ws = prepare_worktree(repo, "run-004b", "redline-history", "main")
            wt = ws.worktree_path

            # Commit 1: introduces a forbidden file
            (wt / "restricted.txt").write_text("dummy non-secret test content\n", encoding="utf-8")
            (wt / "keep.txt").write_text("ok\n", encoding="utf-8")
            commit_changes(wt, "main", "feat: add keep and restricted")

            # Commit 2: deletes the forbidden file so net diff vs main no longer has it
            (wt / "restricted.txt").unlink()
            commit_changes(wt, "main", "fix: remove restricted")

            violations = scan_redlines(
                wt,
                "main",
                ratchet_paths=["tests/arch/ratchet-baseline.json"],
                forbidden_globs=["restricted.txt", ".env*"],
            )
            forbidden = [v for v in violations if v.kind == "forbidden_path"]
            self.assertEqual(len(forbidden), 1)
            self.assertIn("restricted.txt", forbidden[0].paths)

    def test_check_verify_stamp_matches_head_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            _, repo = _init_repo_with_origin(Path(tmp_str))
            ws = prepare_worktree(repo, "run-005", "stamp-demo", "main")
            wt = ws.worktree_path

            # Missing stamp fails
            ok_missing, _ = check_verify_stamp(wt)
            self.assertFalse(ok_missing)

            # Write matching HEAD^{tree} to verify-pass-tree
            stamp_raw = _git(wt, "rev-parse", "--git-path", "verify-pass-tree")
            stamp_path = Path(stamp_raw)
            if not stamp_path.is_absolute():
                stamp_path = (wt / stamp_path).resolve()
            stamp_path.write_text(f"{current_head_tree(wt)}\n", encoding="utf-8")

            ok_match, _ = check_verify_stamp(wt)
            self.assertTrue(ok_match)

            # Uncommitted edit invalidates stamp
            (wt / "README.md").write_text("# Demo\nedited\n", encoding="utf-8")
            ok_dirty, _ = check_verify_stamp(wt)
            self.assertFalse(ok_dirty)

            # Committing edit also fails because HEAD^{tree} changed
            commit_changes(wt, "main", "docs: edit readme")
            ok_stale, _ = check_verify_stamp(wt)
            self.assertFalse(ok_stale)

            # Updating stamp to new tree passes again
            stamp_path.write_text(f"{current_head_tree(wt)}\n", encoding="utf-8")
            ok_fresh, _ = check_verify_stamp(wt)
            self.assertTrue(ok_fresh)

    def test_push_files_to_gist_repo_and_cleans_tempdir_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            gist_remote = tmp / "gist-remote.git"
            gist_remote.mkdir()
            _git(gist_remote, "init", "--bare", "--initial-branch=main")

            png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01binary-payload\xff\x00"
            png_file = tmp / "evidence-01.png"
            png_file.write_bytes(png_bytes)

            commit_sha = push_files_to_gist_repo(
                str(gist_remote),
                [png_file],
                "chore(evidence): upload screenshots",
            )
            self.assertRegex(commit_sha, re.compile(r"^[0-9a-f]{40}$"))

            # Verify binary-identical file arrived in bare gist repo
            verify_clone = tmp / "verify-clone"
            subprocess.run(
                ["git", "clone", str(gist_remote), str(verify_clone)],
                check=True,
                capture_output=True,
            )
            self.assertEqual((verify_clone / "evidence-01.png").read_bytes(), png_bytes)
            self.assertEqual(_git(verify_clone, "rev-parse", "HEAD"), commit_sha)

            # Bad remote URL raises GitError and cleans up temp directory in finally
            created_dirs: list[Path] = []
            real_mkdtemp = tempfile.mkdtemp

            def _spy_mkdtemp(
                suffix: str | None = None,
                prefix: str | None = None,
                dir: str | None = None,
            ) -> str:
                path_str = real_mkdtemp(suffix=suffix, prefix=prefix, dir=dir)
                created_dirs.append(Path(path_str))
                return path_str

            with (
                mock.patch("factory.git_ops.tempfile.mkdtemp", side_effect=_spy_mkdtemp),
                self.assertRaises(GitError),
            ):
                push_files_to_gist_repo(
                    str(tmp / "nonexistent-gist-remote.git"),
                    [png_file],
                    "chore: should fail",
                )

            self.assertEqual(len(created_dirs), 1)
            self.assertFalse(created_dirs[0].exists())

    def test_prepare_existing_worktree_rejects_detached_base_and_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)

            # 1. Reject base branch (both 'main' and 'origin/main')
            with self.assertRaises(GitError) as ctx_base:
                prepare_worktree(repo, "run-e1", "feat", "main", existing_worktree=repo)
            self.assertIn("base branch", str(ctx_base.exception).lower())

            with self.assertRaises(GitError) as ctx_origin_base:
                prepare_worktree(repo, "run-e1b", "feat", "origin/main", existing_worktree=repo)
            self.assertIn("base branch", str(ctx_origin_base.exception).lower())

            # 2. Reject dirty feature worktree
            ws = prepare_worktree(repo, "run-e2", "clean-feat", "main")
            wt = ws.worktree_path
            (wt / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
            with self.assertRaises(GitError) as ctx_dirty:
                prepare_worktree(repo, "run-e2", "clean-feat", "main", existing_worktree=wt)
            self.assertIn("uncommitted", str(ctx_dirty.exception).lower())
            (wt / "dirty.txt").unlink()

            # 3. Reject detached HEAD
            head_sha = current_head_sha(wt)
            _git(wt, "checkout", "--detach", head_sha)
            with self.assertRaises(GitError) as ctx_detached:
                prepare_worktree(repo, "run-e3", "clean-feat", "main", existing_worktree=wt)
            self.assertIn("detached", str(ctx_detached.exception).lower())

            cleanup_worktree(repo, wt, created_by_factory=True)

    def test_delete_merged_branch_removes_remote_and_local_best_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            origin, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-del", "to-delete", "main")
            wt = ws.worktree_path
            (wt / "note.txt").write_text("hi\n", encoding="utf-8")
            commit_changes(wt, "main", "feat: add note")
            push_branch(wt, ws.branch)
            cleanup_worktree(repo, wt, created_by_factory=True)

            # Confirm branch exists on remote and locally before deletion
            self.assertTrue(_git(origin, "branch", "--list", ws.branch))
            self.assertTrue(_git(repo, "branch", "--list", ws.branch))

            delete_merged_branch(repo, ws.branch)
            self.assertEqual(_git(origin, "branch", "--list", ws.branch), "")
            self.assertEqual(_git(repo, "branch", "--list", ws.branch), "")

            # Idempotent best-effort call when already deleted
            delete_merged_branch(repo, ws.branch)

    def test_run_git_bytes_timeout_and_check_git_credential_for_host(self) -> None:
        with (
            mock.patch(
                "factory.git_ops.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["git", "status"], timeout=5),
            ),
            self.assertRaises(GitError) as ctx_to,
        ):
            _run_git_bytes(None, ["status"], timeout_sec=5)
        self.assertIn("timed out", str(ctx_to.exception))

        # Credential probe: success
        with mock.patch(
            "factory.repo_identity.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=["git", "credential", "fill"],
                returncode=0,
                stdout=b"protocol=https\nhost=gist.github.com\nusername=alice\npassword=gho_secret\n",
                stderr=b"",
            ),
        ) as mock_run:
            ok, msg = check_git_credential_for_host("gist.github.com")
            self.assertTrue(ok, msg)
            self.assertEqual(mock_run.call_args.kwargs["input"], b"protocol=https\nhost=gist.github.com\n\n")
            self.assertEqual(mock_run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

        # Credential probe: missing password -> False
        with mock.patch(
            "factory.repo_identity.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=["git", "credential", "fill"],
                returncode=0,
                stdout=b"protocol=https\nhost=gist.github.com\nusername=alice\n",
                stderr=b"",
            ),
        ):
            ok, msg = check_git_credential_for_host("gist.github.com")
            self.assertFalse(ok)
            self.assertIn("gh auth setup-git", msg)

        # Credential probe: non-zero rc -> False
        with mock.patch(
            "factory.repo_identity.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=["git", "credential", "fill"],
                returncode=128,
                stdout=b"",
                stderr=b"terminal prompts disabled",
            ),
        ):
            ok, msg = check_git_credential_for_host("gist.github.com")
            self.assertFalse(ok)
            self.assertIn("gh auth setup-git", msg)

        # Credential probe: timeout -> False
        with mock.patch(
            "factory.repo_identity.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["git", "credential", "fill"], timeout=10),
        ):
            ok, msg = check_git_credential_for_host("gist.github.com")
            self.assertFalse(ok)
            self.assertIn("timed out", msg)

    def test_clean_subprocess_env_strips_only_software_factory_root(self) -> None:
        sf_root = Path(cmd_runner.__file__).resolve().parents[1]

        # 1. Only software-factory root -> PYTHONPATH key removed
        env_only = clean_subprocess_env(base_env={"PATH": "/usr/bin", "PYTHONPATH": str(sf_root)})
        self.assertNotIn("PYTHONPATH", env_only)
        self.assertEqual(env_only["PATH"], "/usr/bin")

        # 2. Trailing slash + empty segments + unrelated entries
        raw_pp = f"{sf_root}/{os.pathsep}/opt/other{os.pathsep}{os.pathsep}/tmp/lib"
        env_mixed = clean_subprocess_env(base_env={"PYTHONPATH": raw_pp})
        self.assertEqual(env_mixed["PYTHONPATH"], f"/opt/other{os.pathsep}/tmp/lib")

        # 3. Relative path resolving to software-factory root
        rel_sf_root = os.path.relpath(sf_root, Path.cwd())
        env_rel = clean_subprocess_env(
            base_env={"PYTHONPATH": f"{rel_sf_root}{os.pathsep}/opt/keep"}
        )
        self.assertEqual(env_rel["PYTHONPATH"], "/opt/keep")

        # 4. ~-prefixed path resolving to software-factory root
        with mock.patch.dict(os.environ, {"HOME": str(sf_root.parent)}):
            env_tilde = clean_subprocess_env(
                base_env={"PYTHONPATH": f"~/{sf_root.name}{os.pathsep}/opt/keep"}
            )
        self.assertEqual(env_tilde["PYTHONPATH"], "/opt/keep")

        # 5. Overrides applied after stripping
        env_over = clean_subprocess_env(
            base_env={"PYTHONPATH": str(sf_root)},
            overrides={"GIT_TERMINAL_PROMPT": "0"},
        )
        self.assertNotIn("PYTHONPATH", env_over)
        self.assertEqual(env_over["GIT_TERMINAL_PROMPT"], "0")

        env_over_pp = clean_subprocess_env(
            base_env={"PYTHONPATH": str(sf_root)},
            overrides={"PYTHONPATH": "/explicit/override"},
        )
        self.assertEqual(env_over_pp["PYTHONPATH"], "/explicit/override")

        # 6. Overrides containing software-factory root are also stripped
        env_over_mixed = clean_subprocess_env(
            base_env={"PATH": "/usr/bin"},
            overrides={"PYTHONPATH": f"/opt/csr{os.pathsep}{sf_root}"},
        )
        self.assertEqual(env_over_mixed["PYTHONPATH"], "/opt/csr")

        env_over_only_sf = clean_subprocess_env(
            base_env={"PATH": "/usr/bin"},
            overrides={"PYTHONPATH": str(sf_root)},
        )
        self.assertNotIn("PYTHONPATH", env_over_only_sf)

    def test_clean_subprocess_env_resolves_relative_pythonpath_against_cwd(self) -> None:
        sf_root = Path(cmd_runner.__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as target_tmp:
            target_dir = Path(target_tmp).resolve()
            # Even when parent cwd is software-factory root, "." for a target repo cwd must be kept
            with mock.patch("pathlib.Path.cwd", return_value=sf_root):
                env_target = clean_subprocess_env(
                    base_env={"PYTHONPATH": f".{os.pathsep}/opt/other"},
                    cwd=target_dir,
                )
                self.assertEqual(env_target["PYTHONPATH"], f".{os.pathsep}/opt/other")

            # When cwd IS software-factory root, "." resolves to sf_root and is stripped
            env_sf = clean_subprocess_env(
                base_env={"PYTHONPATH": f".{os.pathsep}/opt/other"},
                cwd=sf_root,
            )
            self.assertEqual(env_sf["PYTHONPATH"], "/opt/other")

            # End-to-end via run_logged_command from sf_root into target_dir with PYTHONPATH=.
            log_path = target_dir / "rel-pp.log"
            prev_cwd = Path.cwd()
            try:
                os.chdir(sf_root)
                with mock.patch.dict(os.environ, {"PYTHONPATH": "."}):
                    res = run_logged_command(
                        [
                            "python3",
                            "-c",
                            "import os; print(os.environ.get('PYTHONPATH', '<UNSET>'))",
                        ],
                        cwd=target_dir,
                        log_path=log_path,
                    )
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(res.returncode, 0, res.tail)
            self.assertEqual(log_path.read_text(encoding="utf-8").strip(), ".")

    def test_run_logged_command_strips_software_factory_pythonpath(self) -> None:
        sf_root = Path(cmd_runner.__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            log_path = tmp / "pythonpath.log"
            with mock.patch.dict(
                os.environ,
                {"PYTHONPATH": f"{sf_root}{os.pathsep}/opt/unrelated"},
            ):
                res = run_logged_command(
                    [
                        "python3",
                        "-c",
                        "import os; print(os.environ.get('PYTHONPATH', '<UNSET>'))",
                    ],
                    cwd=tmp,
                    log_path=log_path,
                )
            self.assertEqual(res.returncode, 0, res.tail)
            output = log_path.read_text(encoding="utf-8")
            self.assertIn("/opt/unrelated", output)
            self.assertNotIn(str(sf_root), output)

            # When only sf_root is in PYTHONPATH, child sees <UNSET>
            log_unset = tmp / "pythonpath-unset.log"
            with mock.patch.dict(os.environ, {"PYTHONPATH": str(sf_root)}):
                res_unset = run_logged_command(
                    [
                        "python3",
                        "-c",
                        "import os; print(os.environ.get('PYTHONPATH', '<UNSET>'))",
                    ],
                    cwd=tmp,
                    log_path=log_unset,
                )
            self.assertEqual(res_unset.returncode, 0, res_unset.tail)
            self.assertEqual(log_unset.read_text(encoding="utf-8").strip(), "<UNSET>")

    def test_git_ops_subprocess_helpers_use_clean_env(self) -> None:
        sf_root = Path(cmd_runner.__file__).resolve().parents[1]
        with (
            mock.patch.dict(
                os.environ,
                {"PYTHONPATH": f"{sf_root}{os.pathsep}/opt/keep"},
            ),
            mock.patch(
                "factory.git_ops.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=["git"],
                    returncode=0,
                    stdout=b"protocol=https\nhost=github.com\nusername=bot\npassword=tok\n",
                    stderr=b"",
                ),
            ) as mock_run,
        ):
            _run_git_bytes(None, ["status"])
            env_git = mock_run.call_args.kwargs["env"]
            self.assertEqual(env_git["PYTHONPATH"], "/opt/keep")
            self.assertEqual(env_git["GIT_TERMINAL_PROMPT"], "0")

            ok, msg = check_git_credential_for_host("github.com")
            self.assertTrue(ok, msg)
            env_cred = mock_run.call_args.kwargs["env"]
            self.assertEqual(env_cred["PYTHONPATH"], "/opt/keep")
            self.assertEqual(env_cred["GIT_TERMINAL_PROMPT"], "0")

    def test_repo_identity_unifies_main_symlink_and_worktree_and_handles_non_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            symlink_root = tmp / "repo-symlink"
            os.symlink(repo, symlink_root)

            ws = prepare_worktree(repo, "run-id-1", "id-check", "main")
            wt = ws.worktree_path
            symlink_wt = tmp / "wt-symlink"
            os.symlink(wt, symlink_wt)

            id_main, err_main = resolve_repo_identity(repo)
            id_sym, err_sym = resolve_repo_identity(symlink_root)
            id_wt, err_wt = resolve_repo_identity(wt)

            self.assertIsNone(err_main)
            self.assertIsNone(err_sym)
            self.assertIsNone(err_wt)
            self.assertIsNotNone(id_main)
            self.assertEqual(id_main, id_sym)
            self.assertEqual(id_main, id_wt)

            assert id_main is not None
            lock_key = repo_identity_lock_key(id_main)
            self.assertEqual(len(lock_key), 24)
            self.assertRegex(lock_key, r"^[0-9a-f]{24}$")
            self.assertEqual(lock_key, repo_identity_lock_key(id_main))

            self.assertEqual(resolve_worktree_real_path(symlink_wt), str(wt.resolve()))
            self.assertIsNone(resolve_worktree_real_path(None))
            self.assertEqual(resolve_worktree_branch(wt), "factory/id-check")

            # Detached HEAD returns None for branch
            _git(wt, "checkout", "--detach", "HEAD")
            self.assertIsNone(resolve_worktree_branch(wt))

            # Non-git directory returns (None, reason) and admin lock is best-effort no-op
            non_git_dir = tmp / "not-a-repo"
            non_git_dir.mkdir()
            id_bad, err_bad = resolve_repo_identity(non_git_dir)
            self.assertIsNone(id_bad)
            self.assertTrue(err_bad)
            with repo_git_admin_lock(non_git_dir):
                pass

            # Git repo admin lock creates <git-common-dir>/info/.factory-git-admin.lock
            lock_file = Path(id_main) / "info" / ".factory-git-admin.lock"
            with repo_git_admin_lock(repo):
                self.assertTrue(lock_file.is_file())

    def test_fetch_and_check_base_included_detects_remote_advance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            origin, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-anc-1", "anc-check", "main")
            wt = ws.worktree_path

            (wt / "feature.txt").write_text("feature\n", encoding="utf-8")
            commit_changes(wt, "main", "feat: add feature")

            included1, sha1, ref1 = fetch_and_check_base_included(wt, "main")
            self.assertTrue(included1)
            self.assertEqual(ref1, "origin/main")
            self.assertRegex(sha1, r"^[0-9a-f]{40}$")

            # Peer pushes a new commit to origin/main
            peer = tmp / "peer"
            _git(tmp, "clone", str(origin), str(peer))
            _git(peer, "config", "user.name", "Peer")
            _git(peer, "config", "user.email", "peer@example.com")
            (peer / "peer.txt").write_text("peer\n", encoding="utf-8")
            _git(peer, "add", "peer.txt")
            _git(peer, "commit", "-m", "feat: peer advance")
            _git(peer, "push", "origin", "main")

            included2, sha2, ref2 = fetch_and_check_base_included(wt, "main")
            self.assertFalse(included2)
            self.assertEqual(ref2, "origin/main")
            self.assertNotEqual(sha1, sha2)

            with self.assertRaises(RuntimeError):
                fetch_and_check_base_included(wt, "nonexistent-branch")

    def test_restricted_fetch_refspec_updates_remote_tracking_base_for_check_and_rebase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            origin, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-restricted-fetch", "restricted-fetch", "main")
            wt = ws.worktree_path

            (wt / "feature.txt").write_text("feature\n", encoding="utf-8")
            commit_changes(wt, "main", "feat: add feature")

            # Restrict remote.origin.fetch so it does NOT cover refs/heads/main (simulates single-branch/narrow fetch)
            _git(wt, "config", "--replace-all", "remote.origin.fetch", "+refs/heads/unrelated:refs/remotes/origin/unrelated")

            # Peer pushes a new commit to origin/main
            peer = tmp / "peer"
            _git(tmp, "clone", str(origin), str(peer))
            _git(peer, "config", "user.name", "Peer")
            _git(peer, "config", "user.email", "peer@example.com")
            (peer / "peer_restricted.txt").write_text("peer\n", encoding="utf-8")
            _git(peer, "add", "peer_restricted.txt")
            _git(peer, "commit", "-m", "feat: peer advance under restricted fetch")
            _git(peer, "push", "origin", "main")
            peer_sha = _git(peer, "rev-parse", "HEAD")

            # fetch_and_check_base_included must see the new peer_sha even with restricted remote.origin.fetch
            included, base_sha, _base_ref = fetch_and_check_base_included(wt, "main")
            self.assertFalse(included)
            self.assertEqual(base_sha, peer_sha)

            # rebase_onto_base must actually rebase onto peer_sha
            rebased_ok, _detail = rebase_onto_base(wt, "main")
            self.assertTrue(rebased_ok)
            included_after, base_sha_after, _ = fetch_and_check_base_included(wt, "main")
            self.assertTrue(included_after)
            self.assertEqual(base_sha_after, peer_sha)
            self.assertTrue((wt / "peer_restricted.txt").is_file())


class TestGitNetworkTransientRetry(unittest.TestCase):
    def test_is_transient_git_network_error_classification(self) -> None:
        from factory.repo_identity import is_transient_git_network_error

        transient_samples = [
            "fatal: unable to access 'https://github.com/a/b.git/': TLS connect error: unexpected eof while reading",
            "fatal: unable to access '...': OpenSSL SSL_ERROR_SYSCALL",
            "error: RPC failed; curl 56 Recv failure: Connection reset by peer",
            "fatal: unable to access '...': Failed to connect to github.com port 443",
            "fatal: unable to access '...': Could not resolve host: github.com",
            "fatal: early EOF",
            "fatal: the remote end hung up unexpectedly",
            "error: RPC failed; curl 92 HTTP/2 stream 0 was not closed cleanly",
            "fatal: unable to access '...': Operation timed out after 30000 milliseconds",
        ]
        for msg in transient_samples:
            with self.subTest(transient=msg):
                self.assertTrue(is_transient_git_network_error(msg))

        non_transient_samples = [
            "! [rejected] main -> main (non-fast-forward)",
            "fatal: Authentication failed for 'https://github.com/a/b.git/'",
            "fatal: couldn't find remote ref nonexistent",
            "fatal: not a git repository (or any of the parent directories): .git",
            "error: failed to push some refs to 'origin'",
        ]
        for msg in non_transient_samples:
            with self.subTest(non_transient=msg):
                self.assertFalse(is_transient_git_network_error(msg))

    def test_ls_remote_branch_probes_retry_only_transient_errors(self) -> None:
        from factory.engine_helpers import _remote_branch_exists

        real_run = subprocess.run
        tls = "TLS connect error: unexpected eof while reading https://user:secret@example.com/repo"
        with tempfile.TemporaryDirectory() as tmp:
            _, repo = _init_repo_with_origin(Path(tmp))
            for case, failures, delays in (
                ("recover", 2, [1, 2]),
                ("exhaust", 3, [1, 2]),
                ("timeout", 3, [1, 2]),
                ("403", 1, []),
                ("git_ops", 1, [1]),
            ):
                attempts = 0
                sleeps = []

                def flaky_run(cmd, case=case, failures=failures, **kwargs):
                    nonlocal attempts
                    if "ls-remote" in cmd and "--heads" in cmd:
                        attempts += 1
                        if attempts <= failures:
                            if case == "timeout":
                                raise subprocess.TimeoutExpired(cmd, 60)
                            error = "403 Repository is disabled" if case == "403" else tls
                            return subprocess.CompletedProcess(cmd, 128, stderr=error if kwargs.get("text") else error.encode())
                    return real_run(cmd, **kwargs)

                with (
                    self.subTest(case=case),
                    mock.patch("subprocess.run", side_effect=flaky_run),
                    mock.patch("factory.repo_identity.time.sleep", sleeps.append),
                ):
                    if case == "git_ops":
                        proc = _run_git_bytes(repo, ["ls-remote", "--heads", "origin", "refs/heads/main"])
                        self.assertIn(b"refs/heads/main", proc.stdout)
                    elif case == "recover":
                        self.assertTrue(_remote_branch_exists(repo, "main"))
                    else:
                        with self.assertRaises(GitError) as caught:
                            _remote_branch_exists(repo, "main")
                        detail = str(caught.exception)
                        self.assertNotIn("secret", detail)
                        self.assertIn({"exhaust": "https://***@example.com", "timeout": "timed out", "403": "403"}[case], detail)
                    self.assertEqual(attempts, 1 + len(delays))
                    self.assertEqual(sleeps, delays)

    def test_run_git_network_with_retry_retries_up_to_two_times_and_stops_on_non_transient(self) -> None:
        from factory.repo_identity import run_git_network_with_retry

        # Succeeds on 3rd attempt (after 2 retries) with injected sleep_fn
        sleeps: list[float] = []
        calls = 0

        def _flaky_ok() -> subprocess.CompletedProcess[str]:
            nonlocal calls
            calls += 1
            if calls < 3:
                return subprocess.CompletedProcess(
                    args=["git", "fetch"],
                    returncode=128,
                    stdout="",
                    stderr="fatal: TLS connect error: unexpected eof while reading\n",
                )
            return subprocess.CompletedProcess(args=["git", "fetch"], returncode=0, stdout="", stderr="")

        proc = run_git_network_with_retry(_flaky_ok, sleep_fn=sleeps.append)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [1.0, 2.0])

        # Exhausts max 2 retries (total 3 attempts) when transient error persists
        sleeps_exhausted: list[float] = []
        calls_exhausted = 0

        def _always_transient() -> subprocess.CompletedProcess[str]:
            nonlocal calls_exhausted
            calls_exhausted += 1
            return subprocess.CompletedProcess(
                args=["git", "push"],
                returncode=128,
                stdout="",
                stderr="fatal: TLS connect error: unexpected eof while reading\n",
            )

        proc_fail = run_git_network_with_retry(_always_transient, sleep_fn=sleeps_exhausted.append)
        self.assertEqual(proc_fail.returncode, 128)
        self.assertEqual(calls_exhausted, 3)
        self.assertEqual(sleeps_exhausted, [1.0, 2.0])

        # Non-transient error fails immediately without sleeping or retrying
        sleeps_non_net: list[float] = []
        calls_non_net = 0

        def _non_transient() -> subprocess.CompletedProcess[str]:
            nonlocal calls_non_net
            calls_non_net += 1
            return subprocess.CompletedProcess(
                args=["git", "push"],
                returncode=1,
                stdout="",
                stderr="! [rejected] main -> main (non-fast-forward)\n",
            )

        proc_non_net = run_git_network_with_retry(_non_transient, sleep_fn=sleeps_non_net.append)
        self.assertEqual(proc_non_net.returncode, 1)
        self.assertEqual(calls_non_net, 1)
        self.assertEqual(sleeps_non_net, [])

    def test_fetch_and_check_base_included_retries_transient_eof_and_aborts_on_auth_error(self) -> None:
        from factory import repo_identity

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-retry-anc", "retry-anc", "main")
            wt = ws.worktree_path

            real_run_git = repo_identity._run_git
            fetch_calls = 0
            sleeps: list[float] = []

            def _flaky_run_git(cwd: Path, args: Sequence[str], *, timeout_sec: int = 30) -> subprocess.CompletedProcess[str]:
                nonlocal fetch_calls
                if args and args[0] == "fetch":
                    fetch_calls += 1
                    if fetch_calls <= 2:
                        return subprocess.CompletedProcess(
                            args=["git", *args],
                            returncode=128,
                            stdout="",
                            stderr="fatal: unable to access origin: TLS connect error: unexpected eof while reading\n",
                        )
                return real_run_git(cwd, args, timeout_sec=timeout_sec)

            from types import SimpleNamespace

            with (
                mock.patch.object(repo_identity, "_run_git", side_effect=_flaky_run_git),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=sleeps.append)),
            ):
                included, base_sha, base_ref = fetch_and_check_base_included(wt, "main")
            self.assertTrue(included)
            self.assertEqual(base_ref, "origin/main")
            self.assertRegex(base_sha, r"^[0-9a-f]{40}$")
            self.assertEqual(fetch_calls, 3)
            self.assertEqual(sleeps, [1.0, 2.0])

            # Non-network error (Authentication failed) must fail immediately on 1st attempt
            auth_calls = 0
            auth_sleeps: list[float] = []

            def _auth_fail(cwd: Path, args: Sequence[str], *, timeout_sec: int = 30) -> subprocess.CompletedProcess[str]:
                nonlocal auth_calls
                if args and args[0] == "fetch":
                    auth_calls += 1
                    return subprocess.CompletedProcess(
                        args=["git", *args],
                        returncode=128,
                        stdout="",
                        stderr="fatal: Authentication failed for 'https://github.com/a/b.git/'\n",
                    )
                return real_run_git(cwd, args, timeout_sec=timeout_sec)

            with (
                mock.patch.object(repo_identity, "_run_git", side_effect=_auth_fail),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=auth_sleeps.append)),
                self.assertRaises(RuntimeError) as ctx,
            ):
                fetch_and_check_base_included(wt, "main")
            self.assertIn("Authentication failed", str(ctx.exception))
            self.assertEqual(auth_calls, 1)
            self.assertEqual(auth_sleeps, [])

    def test_git_ops_push_and_fetch_entry_points_retry_transient_errors(self) -> None:
        from factory import git_ops, repo_identity

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            real_subproc_run = subprocess.run

            # 1) prepare_worktree fetch retries transient EOF
            prep_fetch_calls = 0
            prep_sleeps: list[float] = []

            def _prep_run(cmd, *args, **kwargs):
                nonlocal prep_fetch_calls
                if isinstance(cmd, list) and "fetch" in cmd:
                    prep_fetch_calls += 1
                    if prep_fetch_calls == 1:
                        return subprocess.CompletedProcess(
                            args=cmd,
                            returncode=128,
                            stdout=b"",
                            stderr=b"fatal: TLS connect error: unexpected eof while reading\n",
                        )
                return real_subproc_run(cmd, *args, **kwargs)

            from types import SimpleNamespace

            with (
                mock.patch.object(git_ops.subprocess, "run", side_effect=_prep_run),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=prep_sleeps.append)),
            ):
                ws = prepare_worktree(repo, "run-retry-ops", "retry-ops", "main")
            self.assertEqual(prep_fetch_calls, 2)
            self.assertEqual(prep_sleeps, [1.0])

            wt = ws.worktree_path
            (wt / "retry.txt").write_text("hello\n", encoding="utf-8")
            commit_changes(wt, "main", "feat: retry test")

            # 2) push_branch retries transient EOF and succeeds
            push_calls = 0
            push_sleeps: list[float] = []

            def _push_run(cmd, *args, **kwargs):
                nonlocal push_calls
                if isinstance(cmd, list) and "push" in cmd:
                    push_calls += 1
                    if push_calls <= 2:
                        return subprocess.CompletedProcess(
                            args=cmd,
                            returncode=128,
                            stdout=b"",
                            stderr=b"fatal: TLS connect error: unexpected eof while reading\n",
                        )
                return real_subproc_run(cmd, *args, **kwargs)

            with (
                mock.patch.object(git_ops.subprocess, "run", side_effect=_push_run),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=push_sleeps.append)),
            ):
                push_branch(wt, ws.branch)
            self.assertEqual(push_calls, 3)
            self.assertEqual(push_sleeps, [1.0, 2.0])

            # 3) push_branch fails immediately on non-fast-forward without retrying
            nff_calls = 0
            nff_sleeps: list[float] = []

            def _nff_run(cmd, *args, **kwargs):
                nonlocal nff_calls
                if isinstance(cmd, list) and "push" in cmd:
                    nff_calls += 1
                    return subprocess.CompletedProcess(
                        args=cmd,
                        returncode=1,
                        stdout=b"",
                        stderr=b"! [rejected] HEAD -> branch (non-fast-forward)\n",
                    )
                return real_subproc_run(cmd, *args, **kwargs)

            with (
                mock.patch.object(git_ops.subprocess, "run", side_effect=_nff_run),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=nff_sleeps.append)),
                self.assertRaises(GitError) as ctx,
            ):
                push_branch(wt, ws.branch)
            self.assertIn("non-fast-forward", str(ctx.exception))
            self.assertEqual(nff_calls, 1)
            self.assertEqual(nff_sleeps, [])

            # 4) _fetch_target_base retries transient EOF
            base_fetch_calls = 0
            base_sleeps: list[float] = []

            def _base_fetch_run(cmd, *args, **kwargs):
                nonlocal base_fetch_calls
                if isinstance(cmd, list) and "fetch" in cmd:
                    base_fetch_calls += 1
                    if base_fetch_calls == 1:
                        return subprocess.CompletedProcess(
                            args=cmd,
                            returncode=128,
                            stdout=b"",
                            stderr=b"fatal: TLS connect error: unexpected eof while reading\n",
                        )
                return real_subproc_run(cmd, *args, **kwargs)

            with (
                mock.patch.object(git_ops.subprocess, "run", side_effect=_base_fetch_run),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=base_sleeps.append)),
            ):
                target_ref, target_sha = git_ops._fetch_target_base(wt, "main")
            self.assertEqual(target_ref, "origin/main")
            self.assertRegex(target_sha, r"^[0-9a-f]{40}$")
            self.assertEqual(base_fetch_calls, 2)
            self.assertEqual(base_sleeps, [1.0])

    def test_fast_forward_main_repo_retries_transient_eof_and_aborts_on_non_network_error(self) -> None:
        from factory import queue_store, repo_identity

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            real_run_git = queue_store._run_git

            pull_calls = 0
            sleeps: list[float] = []

            def _flaky_pull(repo_root: Path, args: list[str], timeout_sec: int) -> subprocess.CompletedProcess[str]:
                nonlocal pull_calls
                if args and args[0] == "pull":
                    pull_calls += 1
                    if pull_calls <= 2:
                        return subprocess.CompletedProcess(
                            args=["git", *args],
                            returncode=128,
                            stdout="",
                            stderr="fatal: TLS connect error: unexpected eof while reading\n",
                        )
                return real_run_git(repo_root, args, timeout_sec)

            from types import SimpleNamespace

            with (
                mock.patch.object(queue_store, "_run_git", side_effect=_flaky_pull),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=sleeps.append)),
            ):
                ok, _detail = queue_store.fast_forward_main_repo(repo, "main")
            self.assertTrue(ok)
            self.assertEqual(pull_calls, 3)
            self.assertEqual(sleeps, [1.0, 2.0])

            # Non-network error (diverged branches / not possible to fast-forward) does not retry
            non_net_calls = 0
            non_net_sleeps: list[float] = []

            def _non_net_pull(repo_root: Path, args: list[str], timeout_sec: int) -> subprocess.CompletedProcess[str]:
                nonlocal non_net_calls
                if args and args[0] == "pull":
                    non_net_calls += 1
                    return subprocess.CompletedProcess(
                        args=["git", *args],
                        returncode=128,
                        stdout="",
                        stderr="fatal: Not possible to fast-forward, aborting.\n",
                    )
                return real_run_git(repo_root, args, timeout_sec)

            with (
                mock.patch.object(queue_store, "_run_git", side_effect=_non_net_pull),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=non_net_sleeps.append)),
            ):
                ok_fail, detail_fail = queue_store.fast_forward_main_repo(repo, "main")
            self.assertFalse(ok_fail)
            self.assertIn("Not possible to fast-forward", detail_fail)
            self.assertEqual(non_net_calls, 1)
            self.assertEqual(non_net_sleeps, [])

    def test_delete_merged_branch_does_not_retry_transient_push_delete_error(self) -> None:
        from types import SimpleNamespace

        from factory import git_ops, repo_identity

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-del-noretry", "del-noretry", "main")
            wt = ws.worktree_path
            (wt / "f.txt").write_text("x\n", encoding="utf-8")
            head = commit_changes(wt, "main", "feat: del noretry")
            push_branch(wt, ws.branch)
            cleanup_worktree(repo, wt, created_by_factory=True, expected_branch=ws.branch)

            real_subproc_run = subprocess.run
            delete_calls = 0
            sleeps: list[float] = []

            def _flaky_delete(cmd, *args, **kwargs):
                nonlocal delete_calls
                if isinstance(cmd, list) and "push" in cmd and "--delete" in cmd:
                    delete_calls += 1
                    return subprocess.CompletedProcess(
                        args=cmd,
                        returncode=128,
                        stdout=b"",
                        stderr=b"fatal: TLS connect error: unexpected eof while reading\n",
                    )
                return real_subproc_run(cmd, *args, **kwargs)

            with (
                mock.patch.object(git_ops.subprocess, "run", side_effect=_flaky_delete),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=sleeps.append)),
                self.assertRaises(GitError),
            ):
                delete_merged_branch(repo, ws.branch, expected_head=head)
            self.assertEqual(delete_calls, 1)
            self.assertEqual(sleeps, [])

    def test_fast_forward_main_repo_aborts_retry_when_branch_changes_during_backoff(self) -> None:
        from types import SimpleNamespace

        from factory import queue_store, repo_identity

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            real_run_git = queue_store._run_git
            pull_calls = 0
            sleeps: list[float] = []

            def _flaky_pull(repo_root: Path, args: list[str], timeout_sec: int) -> subprocess.CompletedProcess[str]:
                nonlocal pull_calls
                if args and args[0] == "pull":
                    pull_calls += 1
                    return subprocess.CompletedProcess(
                        args=["git", *args],
                        returncode=128,
                        stdout="",
                        stderr="fatal: TLS connect error: unexpected eof while reading\n",
                    )
                return real_run_git(repo_root, args, timeout_sec)

            def _switch_branch_on_sleep(delay: float) -> None:
                sleeps.append(delay)
                if len(sleeps) == 1:
                    _git(repo, "checkout", "-b", "other-branch")

            with (
                mock.patch.object(queue_store, "_run_git", side_effect=_flaky_pull),
                mock.patch.object(repo_identity, "time", SimpleNamespace(sleep=_switch_branch_on_sleep)),
            ):
                ok, detail = queue_store.fast_forward_main_repo(repo, "main")
            self.assertFalse(ok)
            self.assertIn("skipped: current branch 'other-branch' != 'main'", detail)
            self.assertEqual(pull_calls, 1)
            self.assertEqual(sleeps, [1.0])


if __name__ == "__main__":
    unittest.main()
