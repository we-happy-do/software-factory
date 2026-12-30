"""Unit tests for L3 GitHubAdapter and SCM adapter factory (100% mocked subprocess)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.git_ops import GitError
from factory.models import CIStatus, PRSnapshot, UploadedAsset
from factory.scm import (
    create_scm_adapter,
    register_scm_adapter,
    unregister_scm_adapter,
)
from factory.scm.base import SCMAdapter, SCMError
from factory.scm.github import GitHubAdapter


def _completed(
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
    args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=args or ["gh"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _pr_payload(
    *,
    number: int = 42,
    state: str = "OPEN",
    head_sha: str = "a" * 40,
    head_branch: str = "factory/demo",
    base_branch: str = "main",
    mergeable: str = "MERGEABLE",
    merge_state_status: str = "CLEAN",
    title: str = "feat(demo): add thing",
    body: str = "PR body",
) -> dict[str, object]:
    return {
        "number": number,
        "url": f"https://github.com/owner/repo/pull/{number}",
        "state": state,
        "isDraft": False,
        "headRefName": head_branch,
        "baseRefName": base_branch,
        "headRefOid": head_sha,
        "mergeable": mergeable,
        "mergeStateStatus": merge_state_status,
        "title": title,
        "body": body,
    }


class TestGitHubAdapter(unittest.TestCase):
    def test_evidence_edit_does_not_write_title(self):
        adapter = GitHubAdapter()
        current = _pr_payload(title="manual")
        with patch("factory.scm.github.subprocess.run", side_effect=[
            _completed(json.dumps([_pr_payload()])), _completed(json.dumps([current])),
            _completed(), _completed(json.dumps(dict(current, body="new"))),
        ]) as run:
            original = adapter.find_open_pr(Path("/tmp"), "factory/demo")
            adapter.create_or_update_pr(Path("/tmp"), "main", "factory/demo", "auto", "new", expected_pr=original)
        self.assertEqual(run.call_args_list[2].args[0][1:], ["pr", "edit", "42", "--body", "new"])

    def test_guarded_update_never_creates_or_retargets(self):
        adapter = GitHubAdapter()
        original = PRSnapshot(number=42, url="url", state="OPEN", head_sha="a"*40,
                              head_branch="factory/demo", body="PR body")
        for result in ([], [_pr_payload(head_sha="b"*40)], [_pr_payload(number=44)], [_pr_payload(body="user edit")], [_pr_payload(state="CLOSED")]):
            with self.subTest(result=result), patch("factory.scm.github.subprocess.run",
                                                   return_value=_completed(stdout=json.dumps(result))) as run:
                with self.assertRaises(SCMError):
                    adapter.create_or_update_pr(Path("/tmp"), "main", "factory/demo", "title", "body",
                                                expected_pr=original)
                self.assertEqual([c.args[0][1:3] for c in run.call_args_list], [["pr", "list"]])


    def test_github_find_open_pr_and_idempotent_create_or_update(self) -> None:
        adapter = GitHubAdapter()
        repo_root = Path("/tmp/fake-repo")

        # 1. find_open_pr returns None when empty
        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stdout="[]"),
        ):
            self.assertIsNone(adapter.find_open_pr(repo_root, "factory/demo"))

        # 2. create_or_update_pr edits existing PR instead of creating a duplicate
        existing = _pr_payload(number=42, title="old title")
        updated = _pr_payload(number=42, title="new title", body="new body")
        responses = [
            _completed(stdout=json.dumps([existing])),  # find_open_pr -> gh pr list
            _completed(stdout="https://github.com/owner/repo/pull/42\n"),  # gh pr edit
            _completed(stdout=json.dumps(updated)),  # get_pr_status -> gh pr view
        ]
        with patch("factory.scm.github.subprocess.run", side_effect=responses) as mock_run:
            snap = adapter.create_or_update_pr(
                repo_root,
                "main",
                "factory/demo",
                "new title",
                "new body",
            )
            self.assertEqual(snap.number, 42)
            self.assertEqual(snap.title, "new title")
            cmds = [call.args[0] for call in mock_run.call_args_list]
            self.assertEqual(cmds[0][:3], ["gh", "pr", "list"])
            self.assertEqual(
                cmds[1],
                ["gh", "pr", "edit", "42", "--title", "new title", "--body", "new body"],
            )
            self.assertEqual(cmds[2][:4], ["gh", "pr", "view", "42"])

        # 3. create_or_update_pr creates PR when absent
        created = _pr_payload(number=99, title="fresh", body="body")
        create_responses = [
            _completed(stdout="[]"),  # find_open_pr
            _completed(stdout="https://github.com/owner/repo/pull/99\n"),  # gh pr create
            _completed(stdout=json.dumps(created)),  # get_pr_status
        ]
        with patch("factory.scm.github.subprocess.run", side_effect=create_responses) as mock_run:
            snap = adapter.create_or_update_pr(
                repo_root,
                "main",
                "factory/demo",
                "fresh",
                "body",
            )
            self.assertEqual(snap.number, 99)
            cmds = [call.args[0] for call in mock_run.call_args_list]
            self.assertEqual(
                cmds[1],
                [
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    "main",
                    "--head",
                    "factory/demo",
                    "--title",
                    "fresh",
                    "--body",
                    "body",
                ],
            )

    def test_github_get_pr_status_maps_behind_and_merge_pr_passes_method(self) -> None:
        adapter = GitHubAdapter()
        repo_root = Path("/tmp/fake-repo")

        behind_payload = _pr_payload(
            number=7,
            mergeable="MERGEABLE",
            merge_state_status="BEHIND",
        )
        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stdout=json.dumps(behind_payload)),
        ):
            snap = adapter.get_pr_status(repo_root, 7)
            self.assertEqual(snap.number, 7)
            self.assertEqual(snap.merge_state_status, "BEHIND")
            self.assertEqual(snap.mergeable, "MERGEABLE")

        merge_sha = "b" * 40
        expected_sha = "a" * 40
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                _completed(stdout="Merged pull request #7\n"),
                _completed(stdout=json.dumps({"mergeCommit": {"oid": merge_sha}})),
            ],
        ) as mock_run:
            sha = adapter.merge_pr(
                repo_root, 7, "squash", delete_branch=True, expected_head_sha=expected_sha
            )
            self.assertEqual(sha, merge_sha)
            cmds = [call.args[0] for call in mock_run.call_args_list]
            # Must NOT pass --delete-branch (breaks in linked worktrees); MUST pass --match-head-commit
            self.assertEqual(
                cmds[0],
                ["gh", "pr", "merge", "7", "--squash", "--match-head-commit", expected_sha],
            )
            self.assertNotIn("--delete-branch", cmds[0])
            self.assertEqual(cmds[1], ["gh", "pr", "view", "7", "--json", "mergeCommit"])

        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                _completed(stdout="Merged\n"),
                _completed(stdout=json.dumps({"mergeCommit": {"oid": merge_sha}})),
            ],
        ) as mock_run:
            adapter.merge_pr(repo_root, 7, "rebase", delete_branch=False)
            self.assertEqual(mock_run.call_args_list[0].args[0], ["gh", "pr", "merge", "7", "--rebase"])

        # Non-zero exit from gh pr merge when PR is already MERGED avoids false escalation
        merged_snap = _pr_payload(number=7, state="MERGED")
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                _completed(stderr="local branch deletion failed in worktree", returncode=1),
                _completed(stdout=json.dumps(merged_snap)),
                _completed(stdout=json.dumps({"mergeCommit": {"oid": merge_sha}})),
            ],
        ):
            self.assertEqual(
                adapter.merge_pr(repo_root, 7, "squash", delete_branch=True, expected_head_sha=expected_sha),
                merge_sha,
            )

        # Non-zero exit when PR is still OPEN still raises PR_MERGE_FAILED
        open_snap = _pr_payload(number=7, state="OPEN")
        with (
            patch(
                "factory.scm.github.subprocess.run",
                side_effect=[
                    _completed(stderr="Head branch was modified", returncode=1),
                    _completed(stdout=json.dumps(open_snap)),
                ],
            ),
            self.assertRaises(SCMError) as ctx_open_fail,
        ):
            adapter.merge_pr(repo_root, 7, "squash", delete_branch=True, expected_head_sha=expected_sha)
        self.assertEqual(ctx_open_fail.exception.code, "PR_MERGE_FAILED")

        with self.assertRaises(SCMError) as ctx_bad:
            adapter.merge_pr(repo_root, 7, "fast-forward", delete_branch=True)
        self.assertEqual(ctx_bad.exception.code, "INVALID_MERGE_METHOD")

    def test_blocked_green_rollup_reports_missing_required_names(self):
        head = "a" * 40
        data = {
            "headRefOid": head, "baseRefName": "release/v2", "mergeStateStatus": "BLOCKED",
            "statusCheckRollup": [
                {"name": "tests / engine", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"context": "lint", "state": "SUCCESS"},
            ],
        }
        with patch("factory.scm.github.subprocess.run", side_effect=[
            _completed(stdout=json.dumps(data)), _completed(stdout=json.dumps(["lint", "tests", "tests"])),
        ]) as run:
            ci = GitHubAdapter().get_ci_status(Path("/tmp"), 24, head)
        self.assertEqual(ci.state, "PENDING")
        self.assertEqual(ci.pending_checks, ["tests"])
        self.assertEqual((ci.passed_checks, ci.total_checks), (2, 3))
        self.assertIn("tests", ci.summary)
        self.assertIn("BLOCKED", ci.summary)
        self.assertIn("repos/{owner}/{repo}/rules/branches/release%2Fv2", run.call_args.args[0])

    def test_merge_policy_cannot_pass_on_green_checks_alone(self):
        for merge_state, response in (
            ("BLOCKED", _completed(stdout='["tests"]')),
            ("BLOCKED", _completed(returncode=1, stderr="403")),
            ("BLOCKED", _completed(stdout="invalid")),
            ("UNKNOWN", None),
        ):
            data = {"headRefOid": "abc", "baseRefName": "main", "mergeStateStatus": merge_state,
                    "statusCheckRollup": [{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
            outputs = [_completed(stdout=json.dumps(data))] + ([response] if response else [])
            with self.subTest(state=merge_state, response=response), patch(
                "factory.scm.github.subprocess.run", side_effect=outputs,
            ):
                ci = GitHubAdapter().get_ci_status(Path("/tmp"), 24, "abc")
                self.assertEqual(ci.state, "PENDING")
                self.assertIn(merge_state, ci.summary)
                self.assertEqual(ci.pending_checks, [])

    def test_github_get_ci_status_success_pending_and_failure_log_tail(self) -> None:
        adapter = GitHubAdapter(log_tail_lines=3)
        repo_root = Path("/tmp/fake-repo")
        head_sha = "c" * 40

        # Success
        success_rollup = {
            "headRefOid": head_sha,
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "StatusContext", "context": "deploy-preview", "state": "SUCCESS"},
            ],
        }
        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stdout=json.dumps(success_rollup)),
        ):
            ci = adapter.get_ci_status(repo_root, 12, head_sha)
            self.assertEqual(ci.state, "SUCCESS")
            self.assertEqual(ci.total_checks, 2)
            self.assertEqual(ci.passed_checks, 2)
            self.assertEqual(ci.failed_checks, [])
            self.assertEqual(ci.pending_checks, [])

        # Pending
        pending_rollup = {
            "headRefOid": head_sha,
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "tests", "status": "IN_PROGRESS", "conclusion": ""},
            ],
        }
        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stdout=json.dumps(pending_rollup)),
        ):
            ci = adapter.get_ci_status(repo_root, 12, head_sha)
            self.assertEqual(ci.state, "PENDING")
            self.assertEqual(ci.pending_checks, ["tests"])

        # Stale headRefOid -> PENDING
        stale_rollup = {"headRefOid": "d" * 40, "statusCheckRollup": []}
        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stdout=json.dumps(stale_rollup)),
        ):
            ci = adapter.get_ci_status(repo_root, 12, head_sha)
            self.assertEqual(ci.state, "PENDING")

        # Empty rollup with BLOCKED or UNKNOWN mergeStateStatus -> PENDING (not false SUCCESS)
        for merge_state in ("BLOCKED", "UNKNOWN"):
            with (
                self.subTest(merge_state=merge_state),
                patch(
                    "factory.scm.github.subprocess.run",
                    return_value=_completed(
                        stdout=json.dumps(
                            {
                                "headRefOid": head_sha,
                                "statusCheckRollup": [],
                                "mergeStateStatus": merge_state,
                            }
                        )
                    ),
                ) as mock_run,
            ):
                ci = adapter.get_ci_status(repo_root, 12, head_sha)
                self.assertEqual(ci.state, "PENDING")
                self.assertIn(merge_state, ci.summary)
                self.assertEqual(
                    mock_run.call_args.args[0],
                    ["gh", "pr", "view", "12", "--json", "statusCheckRollup,headRefOid,mergeStateStatus,baseRefName"],
                )

        # Empty rollup with CLEAN or omitted mergeStateStatus -> SUCCESS
        for payload in (
            {"headRefOid": head_sha, "statusCheckRollup": [], "mergeStateStatus": "CLEAN"},
            {"headRefOid": head_sha, "statusCheckRollup": []},
        ):
            with patch(
                "factory.scm.github.subprocess.run",
                return_value=_completed(stdout=json.dumps(payload)),
            ):
                ci = adapter.get_ci_status(repo_root, 12, head_sha)
                self.assertEqual(ci.state, "SUCCESS")

        # Failure fetches failed run log tail and truncates to last 3 lines
        fail_rollup = {
            "headRefOid": head_sha,
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "name": "unit-tests",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/owner/repo/actions/runs/987654321/job/111",
                }
            ],
        }
        long_log = "\n".join([f"log line {i}" for i in range(1, 11)])
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                _completed(stdout=json.dumps(fail_rollup)),
                _completed(stdout=long_log),
            ],
        ) as mock_run:
            ci = adapter.get_ci_status(repo_root, 12, head_sha)
            self.assertEqual(ci.state, "FAILURE")
            self.assertEqual(len(ci.failed_checks), 1)
            self.assertEqual(ci.failed_checks[0]["name"], "unit-tests")
            self.assertEqual(ci.failed_checks[0]["log_tail"], "log line 8\nlog line 9\nlog line 10")
            self.assertEqual(
                mock_run.call_args_list[1].args[0],
                ["gh", "run", "view", "--job", "111", "--log-failed"],
            )

    def test_github_upload_evidence_gist_git_creates_and_reuses_gist_id(self) -> None:
        adapter = GitHubAdapter()
        commit_sha_1 = "1" * 40
        commit_sha_2 = "2" * 40

        with tempfile.TemporaryDirectory() as tmp:
            png = Path(tmp) / "shot.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\nfake")

            # 1. First upload creates secret gist and pushes via git_ops.push_files_to_gist_repo
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    return_value=_completed(stdout="https://gist.github.com/alice/abcdef123456\n"),
                ) as mock_gh,
                patch(
                    "factory.scm.github.push_files_to_gist_repo",
                    return_value=commit_sha_1,
                ) as mock_push,
            ):
                gist_id, assets = adapter.upload_evidence([png], gist_id=None, description="UI evidence")
                self.assertEqual(gist_id, "abcdef123456")
                self.assertEqual(len(assets), 1)
                self.assertEqual(assets[0].filename, "shot.png")
                self.assertEqual(
                    assets[0].raw_url,
                    f"https://gist.githubusercontent.com/alice/abcdef123456/raw/{commit_sha_1}/shot.png",
                )
                self.assertEqual(assets[0].commit_sha, commit_sha_1)
                self.assertEqual(assets[0].gist_id, "abcdef123456")
                gh_cmd = mock_gh.call_args.args[0]
                self.assertEqual(gh_cmd[:4], ["gh", "gist", "create", "--desc"])
                self.assertNotIn("--public", gh_cmd)
                self.assertEqual(
                    mock_push.call_args.args[0],
                    "https://gist.github.com/abcdef123456.git",
                )

            # 2. Second upload with existing gist_id skips gh gist create
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    return_value=_completed(stdout="alice\n"),
                ) as mock_gh,
                patch(
                    "factory.scm.github.push_files_to_gist_repo",
                    return_value=commit_sha_2,
                ) as mock_push,
            ):
                gist_id_2, assets_2 = adapter.upload_evidence(
                    [png], gist_id="abcdef123456", description="UI evidence r2"
                )
                self.assertEqual(gist_id_2, "abcdef123456")
                self.assertEqual(
                    assets_2[0].raw_url,
                    f"https://gist.githubusercontent.com/alice/abcdef123456/raw/{commit_sha_2}/shot.png",
                )
                self.assertEqual(mock_gh.call_args.args[0], ["gh", "api", "user", "--jq", ".login"])
                self.assertEqual(
                    mock_push.call_args.args[0],
                    "https://gist.github.com/abcdef123456.git",
                )

            # 3. No-owner gist URL falls back to gh api user --jq .login
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    side_effect=[
                        _completed(stdout="https://gist.github.com/112233445566\n"),
                        _completed(stdout="bob\n"),
                    ],
                ),
                patch(
                    "factory.scm.github.push_files_to_gist_repo",
                    return_value=commit_sha_1,
                ),
            ):
                gist_id_3, assets_3 = adapter.upload_evidence([png], gist_id=None, description="UI")
                self.assertEqual(gist_id_3, "112233445566")
                self.assertEqual(
                    assets_3[0].raw_url,
                    f"https://gist.githubusercontent.com/bob/112233445566/raw/{commit_sha_1}/shot.png",
                )

            # 4. Failure in push_files_to_gist_repo after gist creation preserves gist_id on SCMError
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    return_value=_completed(stdout="https://gist.github.com/alice/deadbeef9999\n"),
                ),
                patch(
                    "factory.scm.github.push_files_to_gist_repo",
                    side_effect=GitError("push rejected"),
                ),
                self.assertRaises(SCMError) as ctx_fail,
            ):
                adapter.upload_evidence([png], gist_id=None, description="UI evidence")
            self.assertEqual(ctx_fail.exception.code, "EVIDENCE_UPLOAD_FAILED")
            self.assertEqual(getattr(ctx_fail.exception, "gist_id", None), "deadbeef9999")

            # 5. Timeout/SCMError in _resolve_login after gh gist create preserves created gist_id
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    side_effect=[
                        _completed(stdout="https://gist.github.com/cafebabe7777\n"),
                        subprocess.TimeoutExpired(cmd=["gh", "api", "user"], timeout=30),
                    ],
                ),
                self.assertRaises(SCMError) as ctx_login_timeout,
            ):
                adapter.upload_evidence([png], gist_id=None, description="UI evidence")
            self.assertEqual(ctx_login_timeout.exception.code, "EVIDENCE_UPLOAD_FAILED")
            self.assertEqual(getattr(ctx_login_timeout.exception, "gist_id", None), "cafebabe7777")

            # 6. Missing file or duplicate basename fails fast BEFORE calling gh gist create
            missing_png = Path(tmp) / "does-not-exist.png"
            with (
                patch("factory.scm.github.subprocess.run") as mock_gh_missing,
                self.assertRaises(SCMError) as ctx_missing,
            ):
                adapter.upload_evidence([missing_png], gist_id=None, description="UI evidence")
            self.assertEqual(ctx_missing.exception.code, "EVIDENCE_UPLOAD_FAILED")
            self.assertIsNone(getattr(ctx_missing.exception, "gist_id", None))
            mock_gh_missing.assert_not_called()

            dup_dir = Path(tmp) / "sub"
            dup_dir.mkdir()
            dup_png = dup_dir / "shot.png"
            dup_png.write_bytes(b"\x89PNG\r\n\x1a\nfake2")
            with (
                patch("factory.scm.github.subprocess.run") as mock_gh_dup,
                self.assertRaises(SCMError) as ctx_dup,
            ):
                adapter.upload_evidence([png, dup_png], gist_id="existing999", description="UI")
            self.assertEqual(ctx_dup.exception.code, "EVIDENCE_UPLOAD_FAILED")
            self.assertEqual(getattr(ctx_dup.exception, "gist_id", None), "existing999")
            mock_gh_dup.assert_not_called()

    def test_github_check_auth_health(self) -> None:
        adapter = GitHubAdapter()
        auth_ok_with_gist = (
            "github.com\n"
            "  ✓ Logged in to github.com account alice\n"
            "  - Token scopes: 'gist', 'read:org', 'repo'\n"
        )
        auth_ok_no_gist = (
            "github.com\n"
            "  ✓ Logged in to github.com account alice\n"
            "  - Token scopes: 'read:org', 'repo'\n"
        )

        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stdout=auth_ok_no_gist),
        ):
            ok, _ = adapter.check_auth_health(require_gist_push=False)
            self.assertTrue(ok)

        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stdout=auth_ok_no_gist),
        ):
            ok, msg = adapter.check_auth_health(require_gist_push=True)
            self.assertFalse(ok)
            self.assertIn("gist", msg.lower())

        with (
            patch(
                "factory.scm.github.subprocess.run",
                side_effect=[
                    _completed(stdout=auth_ok_with_gist),
                    _completed(stdout="alice\n"),
                ],
            ),
            patch(
                "factory.scm.github.check_git_credential_for_host",
                return_value=(True, "git credential ready for gist.github.com"),
            ) as mock_cred,
        ):
            ok, msg = adapter.check_auth_health(require_gist_push=True)
            self.assertTrue(ok)
            self.assertIn("alice", msg)
            mock_cred.assert_called_once_with("gist.github.com")

        # Multi-account: inactive account has 'gist', active account lacks 'gist' -> MUST fail
        multi_acct_active_no_gist = (
            "github.com\n"
            "  ✓ Logged in to github.com account work-acct (keyring)\n"
            "  - Active account: false\n"
            "  - Token scopes: 'gist', 'read:org', 'repo'\n\n"
            "  ✓ Logged in to github.com account personal-acct (keyring)\n"
            "  - Active account: true\n"
            "  - Token scopes: 'read:org', 'repo'\n"
        )
        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stdout=multi_acct_active_no_gist),
        ):
            ok, msg = adapter.check_auth_health(require_gist_push=True)
            self.assertFalse(ok)
            self.assertIn("gist", msg.lower())

        # Multi-account: active account has 'gist', but git credential probe fails -> MUST fail
        multi_acct_active_with_gist = (
            "github.com\n"
            "  ✓ Logged in to github.com account work-acct (keyring)\n"
            "  - Active account: false\n"
            "  - Token scopes: 'read:org', 'repo'\n\n"
            "  ✓ Logged in to github.com account personal-acct (keyring)\n"
            "  - Active account: true\n"
            "  - Token scopes: 'gist', 'read:org', 'repo'\n"
        )
        with (
            patch(
                "factory.scm.github.subprocess.run",
                side_effect=[
                    _completed(stdout=multi_acct_active_with_gist),
                    _completed(stdout="personal-acct\n"),
                ],
            ),
            patch(
                "factory.scm.github.check_git_credential_for_host",
                return_value=(False, "git credential fill failed for gist.github.com; run `gh auth setup-git`"),
            ),
        ):
            ok, msg = adapter.check_auth_health(require_gist_push=True)
            self.assertFalse(ok)
            self.assertIn("gh auth setup-git", msg)

        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stderr="not logged in", returncode=1),
        ):
            ok, msg = adapter.check_auth_health(require_gist_push=False)
            self.assertFalse(ok)
            self.assertIn("not logged in", msg)

    def test_scm_factory_and_protocol_conformance(self) -> None:
        adapter = create_scm_adapter("github")
        self.assertIsInstance(adapter, GitHubAdapter)
        self.assertIsInstance(adapter, SCMAdapter)

        class _StubSCM:
            def find_open_pr(self, repo_root: Path, head_branch: str) -> PRSnapshot | None:
                return None

            def create_or_update_pr(
                self, repo_root: Path, base_branch: str, head_branch: str, title: str, body: str
            ) -> PRSnapshot:
                return PRSnapshot(number=1, url="https://example/1", state="OPEN", head_sha="a" * 40)

            def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
                return PRSnapshot(number=pr_number, url="https://example/1", state="OPEN", head_sha="a" * 40)

            def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> CIStatus:
                return CIStatus(head_sha=head_sha, state="SUCCESS")

            def upload_evidence(
                self, png_paths: list[Path], gist_id: str | None = None, description: str = ""
            ) -> tuple[str, list[UploadedAsset]]:
                return "g1", []

            def merge_pr(
                self,
                repo_root: Path,
                pr_number: int,
                method: str,
                delete_branch: bool,
                expected_head_sha: str | None = None,
            ) -> str:
                return "e" * 40

        register_scm_adapter("stub_scm", lambda **_: _StubSCM())
        try:
            stub = create_scm_adapter("stub_scm")
            self.assertIsInstance(stub, SCMAdapter)
            self.assertEqual(stub.merge_pr(Path("."), 1, "squash", True), "e" * 40)
        finally:
            unregister_scm_adapter("stub_scm")

        with self.assertRaises(SCMError) as ctx:
            create_scm_adapter("gitlab")
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_SCM")


if __name__ == "__main__":
    unittest.main()
