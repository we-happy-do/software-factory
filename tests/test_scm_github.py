"""Unit tests for L3 GitHubAdapter and SCM adapter factory (100% mocked subprocess)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

from factory.models import CIStatus, PRSnapshot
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
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                _completed(json.dumps([_pr_payload()])),
                _completed(json.dumps([current])),
                _completed(),
                _completed(json.dumps(dict(current, body="new"))),
            ],
        ) as run:
            original = adapter.find_open_pr(Path("/tmp"), "factory/demo")
            adapter.create_or_update_pr(
                Path("/tmp"), "main", "factory/demo", "auto", "new", expected_pr=original
            )
        self.assertEqual(run.call_args_list[2].args[0][1:], ["pr", "edit", "42", "--body", "new"])

    def test_guarded_update_never_creates_or_retargets(self):
        adapter = GitHubAdapter()
        original = PRSnapshot(
            number=42,
            url="url",
            state="OPEN",
            head_sha="a" * 40,
            head_branch="factory/demo",
            body="PR body",
        )
        for result in (
            [],
            [_pr_payload(head_sha="b" * 40)],
            [_pr_payload(number=44)],
            [_pr_payload(body="user edit")],
            [_pr_payload(state="CLOSED")],
        ):
            with (
                self.subTest(result=result),
                patch(
                    "factory.scm.github.subprocess.run",
                    return_value=_completed(stdout=json.dumps(result)),
                ) as run,
            ):
                with self.assertRaises(SCMError):
                    adapter.create_or_update_pr(
                        Path("/tmp"), "main", "factory/demo", "title", "body", expected_pr=original
                    )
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
            self.assertEqual(
                mock_run.call_args_list[0].args[0], ["gh", "pr", "merge", "7", "--rebase"]
            )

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
                adapter.merge_pr(
                    repo_root, 7, "squash", delete_branch=True, expected_head_sha=expected_sha
                ),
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
            adapter.merge_pr(
                repo_root, 7, "squash", delete_branch=True, expected_head_sha=expected_sha
            )
        self.assertEqual(ctx_open_fail.exception.code, "PR_MERGE_FAILED")

        with self.assertRaises(SCMError) as ctx_bad:
            adapter.merge_pr(repo_root, 7, "fast-forward", delete_branch=True)
        self.assertEqual(ctx_bad.exception.code, "INVALID_MERGE_METHOD")

    def test_blocked_green_rollup_reports_missing_required_names(self):
        head = "a" * 40
        data = {
            "headRefOid": head,
            "baseRefName": "release/v2",
            "mergeStateStatus": "BLOCKED",
            "statusCheckRollup": [
                {"name": "tests / engine", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"context": "lint", "state": "SUCCESS"},
            ],
        }
        with patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                _completed(stdout=json.dumps(data)),
                _completed(stdout=json.dumps(["lint", "tests", "tests"])),
            ],
        ) as run:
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
            data = {
                "headRefOid": "abc",
                "baseRefName": "main",
                "mergeStateStatus": merge_state,
                "statusCheckRollup": [
                    {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}
                ],
            }
            outputs = [_completed(stdout=json.dumps(data))] + ([response] if response else [])
            with (
                self.subTest(state=merge_state, response=response),
                patch(
                    "factory.scm.github.subprocess.run",
                    side_effect=outputs,
                ),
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
                {
                    "__typename": "CheckRun",
                    "name": "lint",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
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
                {
                    "__typename": "CheckRun",
                    "name": "tests",
                    "status": "IN_PROGRESS",
                    "conclusion": "",
                },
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
                    [
                        "gh",
                        "pr",
                        "view",
                        "12",
                        "--json",
                        "statusCheckRollup,headRefOid,mergeStateStatus,baseRefName",
                    ],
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

    def test_github_create_and_edit_pr_with_attachments(self) -> None:
        adapter = GitHubAdapter()
        repo_root = Path("/tmp/fake-repo")
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "01-board.png"
            p2 = Path(tmp) / "02-ui.png"
            p1.write_bytes(b"\x89PNG\r\n\x1a\n1")
            p2.write_bytes(b"\x89PNG\r\n\x1a\n2")

            # 1. Create PR with attachments passes repeated --attach flags and validates rewritten body
            body_create = (
                "## Summary\nhi\n\n"
                "<!-- factory-design-diagrams:start -->\n## 设计图\n\n"
                f"![board]({p1.resolve()})\n<!-- factory-design-diagrams:end -->\n\n"
                "<!-- factory-ui:start -->\n## UI 视觉验证证据\n\n"
                f"![ui]({p2.resolve()})\n<!-- factory-ui:end -->\n"
            )
            rewritten_create = (
                "## Summary\nhi\n\n"
                "<!-- factory-design-diagrams:start -->\n## 设计图\n\n"
                "![board](https://github.com/user-attachments/assets/aaa)\n<!-- factory-design-diagrams:end -->\n\n"
                "<!-- factory-ui:start -->\n## UI 视觉验证证据\n\n"
                "![ui](https://github.com/user-attachments/assets/bbb)\n<!-- factory-ui:end -->\n"
            )
            with patch(
                "factory.scm.github.subprocess.run",
                side_effect=[
                    _completed(stdout="[]"),
                    _completed(stdout="https://github.com/owner/repo/pull/77\n"),
                    _completed(stdout=json.dumps(_pr_payload(number=77, body=rewritten_create))),
                ],
            ) as mock_run:
                pr = adapter.create_or_update_pr(
                    repo_root,
                    "main",
                    "factory/demo",
                    "feat(demo): attach",
                    body_create,
                    attachments=[p1, p2],
                )
                self.assertEqual(pr.number, 77)
                create_cmd = mock_run.call_args_list[1].args[0]
                self.assertEqual(
                    create_cmd[-4:],
                    ["--attach", str(p1.resolve()), "--attach", str(p2.resolve())],
                )

            # 2. Edit PR with attachments passes --attach and tolerates rewritten asset URLs on transient readback
            existing_body = "## Summary\nhi\n"
            existing = PRSnapshot(
                number=77,
                url="https://github.com/owner/repo/pull/77",
                state="OPEN",
                head_sha="a" * 40,
                head_branch="factory/demo",
                base_branch="main",
                body=existing_body,
            )
            body_edit = (
                "## Summary\nhi\n\n"
                "<!-- factory-ui:start -->\n## UI 视觉验证证据\n\n"
                f"![ui]({p2.resolve()})\n<!-- factory-ui:end -->\n"
            )
            rewritten_edit = (
                "## Summary\nhi\n\n"
                "<!-- factory-ui:start -->\n## UI 视觉验证证据\n\n"
                "![ui](https://github.com/user-attachments/assets/ccc)\n<!-- factory-ui:end -->\n"
            )
            with patch(
                "factory.scm.github.subprocess.run",
                side_effect=[
                    _completed(stdout=json.dumps([_pr_payload(number=77, body=existing_body)])),
                    _completed(stderr="unexpected EOF", returncode=1),
                    _completed(stdout=json.dumps(_pr_payload(number=77, body=rewritten_edit))),
                ],
            ) as mock_run:
                updated = adapter.create_or_update_pr(
                    repo_root,
                    "main",
                    "factory/demo",
                    "feat(demo): attach",
                    body_edit,
                    expected_pr=existing,
                    attachments=[p2],
                )
                self.assertEqual(updated.body, rewritten_edit)
                edit_cmd = mock_run.call_args_list[1].args[0]
                self.assertEqual(edit_cmd[-2:], ["--attach", str(p2.resolve())])

            # 3. Missing attachment file fails fast before invoking gh
            missing = Path(tmp) / "missing.png"
            with (
                patch("factory.scm.github.subprocess.run") as mock_run_missing,
                self.assertRaises(SCMError) as ctx_missing,
            ):
                adapter.create_or_update_pr(
                    repo_root, "main", "factory/demo", "feat: t", "body", attachments=[missing]
                )
            self.assertEqual(ctx_missing.exception.code, "ATTACHMENT_NOT_FOUND")
            mock_run_missing.assert_not_called()

            # 4. Readback rejects unreplaced local path after partial attachment failure on create
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    side_effect=[
                        _completed(stdout="[]"),
                        _completed(stderr="unexpected EOF", returncode=1),
                        _completed(stdout=json.dumps([_pr_payload(number=78, body=body_create)])),
                        _completed(stderr="failed to attach", returncode=1),
                    ],
                ),
                patch.object(adapter, "_sleep"),
                self.assertRaises(SCMError) as ctx_partial,
            ):
                adapter.create_or_update_pr(
                    repo_root,
                    "main",
                    "factory/demo",
                    "feat(demo): attach",
                    body_create,
                    attachments=[p1, p2],
                )
            self.assertEqual(ctx_partial.exception.code, "PR_CREATE_FAILED")

    def test_reverify_edit_transient_error_rejects_unchanged_old_screenshot(self) -> None:
        adapter = GitHubAdapter()
        repo_root = Path("/tmp/fake-repo")
        with tempfile.TemporaryDirectory() as tmp:
            shot = Path(tmp) / "shot-0.png"
            shot.write_bytes(b"\x89PNG\r\n\x1a\nnew")
            design_block = (
                "<!-- factory-design-diagrams:start -->\n## 设计图\n\n"
                "![arch](https://github.com/user-attachments/assets/design-1)\n"
                "<!-- factory-design-diagrams:end -->\n\n"
            )
            old_body = (
                f"## Summary\nhi\n\n{design_block}"
                "<!-- factory-ui:start -->\n## UI 视觉验证证据\n\n"
                "### `shot-0.png`\n![shot-0.png](https://github.com/user-attachments/assets/old-ui)\n\n"
                "<!-- factory-ui:end -->\n"
            )
            new_body_local = (
                f"## Summary\nhi\n\n{design_block}"
                "<!-- factory-ui:start -->\n## UI 视觉验证证据\n\n"
                f"### `shot-0.png`\n![shot-0.png]({shot.resolve()})\n\n"
                "<!-- factory-ui:end -->\n"
            )
            new_body_remote = new_body_local.replace(
                str(shot.resolve()), "https://github.com/user-attachments/assets/new-ui"
            )
            existing = PRSnapshot(
                number=77,
                url="https://github.com/owner/repo/pull/77",
                state="OPEN",
                head_sha="a" * 40,
                head_branch="factory/demo",
                base_branch="main",
                body=old_body,
            )
            # 1. Transient error + unchanged old body must NOT be accepted; retries and succeeds on new URL
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    side_effect=[
                        _completed(stdout=json.dumps([_pr_payload(number=77, body=old_body)])),
                        _completed(stderr="unexpected EOF", returncode=1),
                        _completed(stdout=json.dumps(_pr_payload(number=77, body=old_body))),
                        _completed(stdout=json.dumps(_pr_payload(number=77, body=old_body))),
                        _completed(stdout=""),
                        _completed(stdout=json.dumps(_pr_payload(number=77, body=new_body_remote))),
                    ],
                ) as mock_run,
                patch.object(adapter, "_sleep"),
            ):
                updated = adapter.create_or_update_pr(
                    repo_root,
                    "main",
                    "factory/demo",
                    "feat(demo): ui",
                    new_body_local,
                    expected_pr=existing,
                    attachments=[shot],
                )
            self.assertEqual(updated.body, new_body_remote)
            edit_calls = [c for c in mock_run.call_args_list if c.args[0][1:3] == ["pr", "edit"]]
            self.assertEqual(len(edit_calls), 2)

            # 2. Concurrent human edit during transient readback still aborts via _check_expected
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    side_effect=[
                        _completed(stdout=json.dumps([_pr_payload(number=77, body=old_body)])),
                        _completed(stderr="unexpected EOF", returncode=1),
                        _completed(stdout=json.dumps(_pr_payload(number=77, body="human edited"))),
                    ],
                ) as mock_run_conflict,
                patch.object(adapter, "_sleep"),
                self.assertRaises(SCMError) as ctx_conflict,
            ):
                adapter.create_or_update_pr(
                    repo_root,
                    "main",
                    "factory/demo",
                    "feat(demo): ui",
                    new_body_local,
                    expected_pr=existing,
                    attachments=[shot],
                )
            self.assertEqual(ctx_conflict.exception.code, "PR_UPDATE_FAILED")
            edit_calls_conflict = [
                c for c in mock_run_conflict.call_args_list if c.args[0][1:3] == ["pr", "edit"]
            ]
            self.assertEqual(len(edit_calls_conflict), 1)

    def test_create_and_edit_zero_exit_validates_attachment_readback(self) -> None:
        adapter = GitHubAdapter()
        repo_root = Path("/tmp/fake-repo")
        with tempfile.TemporaryDirectory() as tmp:
            diag = Path(tmp) / "01-arch.png"
            diag.write_bytes(b"\x89PNG\r\n\x1a\nd")
            body_create = (
                "## Summary\nhi\n\n"
                "<!-- factory-design-diagrams:start -->\n## 设计图\n\n"
                f"![arch]({diag.resolve()})\n<!-- factory-design-diagrams:end -->\n"
            )
            # 1. Zero exit on create but readback misses design section -> PR_CREATE_FAILED
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    side_effect=[
                        _completed(stdout="[]"),
                        _completed(stdout="https://github.com/owner/repo/pull/81\n"),
                        _completed(
                            stdout=json.dumps(_pr_payload(number=81, body="## Summary\nhi\n"))
                        ),
                    ],
                ),
                self.assertRaises(SCMError) as ctx_missing_block,
            ):
                adapter.create_or_update_pr(
                    repo_root,
                    "main",
                    "factory/demo",
                    "feat(demo): diag",
                    body_create,
                    attachments=[diag],
                )
            self.assertEqual(ctx_missing_block.exception.code, "PR_CREATE_FAILED")

            # 2. Zero exit on create but readback still has unreplaced local path -> PR_CREATE_FAILED
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    side_effect=[
                        _completed(stdout="[]"),
                        _completed(stdout="https://github.com/owner/repo/pull/82\n"),
                        _completed(stdout=json.dumps(_pr_payload(number=82, body=body_create))),
                    ],
                ),
                self.assertRaises(SCMError) as ctx_unreplaced,
            ):
                adapter.create_or_update_pr(
                    repo_root,
                    "main",
                    "factory/demo",
                    "feat(demo): diag",
                    body_create,
                    attachments=[diag],
                )
            self.assertEqual(ctx_unreplaced.exception.code, "PR_CREATE_FAILED")

            # 3. Zero exit on edit but readback still has stale old URL -> PR_UPDATE_FAILED
            old_body = (
                "## Summary\nhi\n\n"
                "<!-- factory-ui:start -->\n## UI 视觉验证证据\n\n"
                "![shot](https://github.com/user-attachments/assets/old-shot)\n"
                "<!-- factory-ui:end -->\n"
            )
            body_edit = (
                "## Summary\nhi\n\n"
                "<!-- factory-ui:start -->\n## UI 视觉验证证据\n\n"
                f"![shot]({diag.resolve()})\n"
                "<!-- factory-ui:end -->\n"
            )
            existing = PRSnapshot(
                number=83,
                url="https://github.com/owner/repo/pull/83",
                state="OPEN",
                head_sha="a" * 40,
                head_branch="factory/demo",
                base_branch="main",
                body=old_body,
            )
            with (
                patch(
                    "factory.scm.github.subprocess.run",
                    side_effect=[
                        _completed(stdout=json.dumps([_pr_payload(number=83, body=old_body)])),
                        _completed(stdout=""),
                        _completed(stdout=json.dumps(_pr_payload(number=83, body=old_body))),
                    ],
                ),
                self.assertRaises(SCMError) as ctx_stale_edit,
            ):
                adapter.create_or_update_pr(
                    repo_root,
                    "main",
                    "factory/demo",
                    "feat(demo): ui",
                    body_edit,
                    expected_pr=existing,
                    attachments=[diag],
                )
            self.assertEqual(ctx_stale_edit.exception.code, "PR_UPDATE_FAILED")

    def test_github_check_auth_health(self) -> None:
        adapter = GitHubAdapter()
        auth_ok = (
            "github.com\n"
            "  ✓ Logged in to github.com account alice\n"
            "  - Token scopes: 'read:org', 'repo'\n"
        )
        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stdout=auth_ok),
        ):
            ok, detail = adapter.check_auth_health()
            self.assertTrue(ok)
            self.assertIn("authenticated", detail)

        with patch(
            "factory.scm.github.subprocess.run",
            return_value=_completed(stderr="not logged in", returncode=1),
        ):
            ok, msg = adapter.check_auth_health()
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
                self,
                repo_root: Path,
                base_branch: str,
                head_branch: str,
                title: str,
                body: str,
                *,
                expected_pr: PRSnapshot | None = None,
                create_only: bool = False,
                attachments: Sequence[Path] = (),
            ) -> PRSnapshot:
                del expected_pr, create_only, attachments
                return PRSnapshot(
                    number=1, url="https://example/1", state="OPEN", head_sha="a" * 40
                )

            def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
                return PRSnapshot(
                    number=pr_number, url="https://example/1", state="OPEN", head_sha="a" * 40
                )

            def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> CIStatus:
                return CIStatus(head_sha=head_sha, state="SUCCESS")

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
