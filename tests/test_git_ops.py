"""Tests for L1 factory.git_ops (worktree, squash, rebase, redlines, seal, gist)."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory.git_ops import (
    GitError,
    RedlineViolation,
    WorkspaceResult,
    changed_files_from_base,
    check_verify_stamp,
    cleanup_worktree,
    current_head_sha,
    current_head_tree,
    prepare_worktree,
    push_branch,
    push_files_to_gist_repo,
    rebase_onto_base,
    scan_redlines,
    soft_reset_single_commit,
    working_tree_fingerprint,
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

            # Reusing existing worktree reports created_by_factory=False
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

    def test_soft_reset_single_commit_collapses_accidental_agent_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-002", "squash-demo", "main")
            wt = ws.worktree_path

            # No changes vs base branch should raise GitError
            with self.assertRaises(GitError):
                soft_reset_single_commit(wt, "main", "feat: nothing changed")

            # Create 3 accidental commits + unstaged tracked edit + untracked non-ASCII file
            for idx in range(1, 4):
                (wt / f"step_{idx}.txt").write_text(f"step {idx}\n", encoding="utf-8")
                _git(wt, "add", "-A")
                _git(wt, "commit", "-m", f"wip: accidental commit {idx}")

            (wt / "step_1.txt").write_text("step 1 updated\n", encoding="utf-8")
            (wt / "中文文件.txt").write_text("你好\n", encoding="utf-8")

            commit_msg = "feat(core): squash accidental commits into one"
            new_sha = soft_reset_single_commit(wt, "main", commit_msg)

            self.assertEqual(new_sha, current_head_sha(wt))
            self.assertEqual(_git(wt, "rev-list", "--count", "origin/main..HEAD"), "1")
            self.assertEqual(_git(wt, "log", "-1", "--pretty=%B"), commit_msg)
            self.assertEqual(_git(wt, "status", "--porcelain"), "")
            self.assertEqual((wt / "step_1.txt").read_text(encoding="utf-8"), "step 1 updated\n")
            self.assertIn("中文文件.txt", changed_files_from_base(wt, "main"))

            # Push branch and verify force-with-lease works after re-squashing
            push_branch(wt, ws.branch)
            (wt / "step_2.txt").write_text("step 2 revised\n", encoding="utf-8")
            revised_sha = soft_reset_single_commit(wt, "main", "feat(core): revised single commit")
            self.assertNotEqual(revised_sha, new_sha)
            push_branch(wt, ws.branch, force_with_lease=True)
            self.assertEqual(_git(wt, "rev-parse", f"origin/{ws.branch}"), revised_sha)

    def test_rebase_onto_base_succeeds_clean_and_aborts_on_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            _, repo = _init_repo_with_origin(tmp)
            ws = prepare_worktree(repo, "run-003", "rebase-demo", "main")
            wt = ws.worktree_path

            # Feature commit modifies README.md
            (wt / "README.md").write_text("# Demo\nfeature line\n", encoding="utf-8")
            soft_reset_single_commit(wt, "main", "feat: update readme")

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
            soft_reset_single_commit(wt, "main", "chore: update ratchet with approval")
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

            soft_reset_single_commit(wt, "main", "refactor: attempt ratchet rename")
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
            soft_reset_single_commit(wt, "main", "docs: edit readme")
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


if __name__ == "__main__":
    unittest.main()
