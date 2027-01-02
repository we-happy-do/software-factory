"""Regression tests covering all 21 findings from the CSR full-repository audit (F-001..F-021)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from factory import cli, context_pack, git_ops, machine
from factory.cmd_runner import _parse_env_template_text, run_logged_command
from factory.csr_bridge import CSRVerificationError, evaluate_csr_review, parse_csr_resolve_result
from factory.engine import FactoryEngine
from factory.engine_stages import (
    StageContext,
    _matches_glob,
    _run_gates_and_redlines,
    handle_reverifying,
)
from factory.models import (
    ActiveAgentRef,
    AgentLaunchSpec,
    AgentStatus,
    BudgetsConfig,
    CIStatus,
    CSRReviewOutcome,
    DesignRef,
    EscalationInfo,
    IntakeSource,
    IntakeSpec,
    PRSnapshot,
    RepoConfig,
    RunnerConfig,
    RunState,
    TargetRepoRef,
    UIEvidenceConfig,
)
from factory.runner.base import RunnerError
from factory.scm.base import SCMError
from factory.scm.github import GitHubAdapter
from factory.states import ReverifyOrigin, State, VerifySubstep
from factory.store import RunStore, ensure_factory_excluded
from scripts import check as check_script

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(path, "init", "-b", "main")
    _run_git(path, "config", "user.name", "Test Bot")
    _run_git(path, "config", "user.email", "test@example.com")
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    (path / "tests" / "arch").mkdir(parents=True, exist_ok=True)
    (path / "tests" / "arch" / "ratchet-baseline.json").write_text(
        '{"limit": 500}\n', encoding="utf-8"
    )
    _run_git(path, "add", "-A")
    _run_git(path, "commit", "-m", "chore: init")
    ensure_factory_excluded(path)
    return path


def _make_intake(
    repo_root: Path, run_id: str = "run-audit-1", *, ui_touched: bool = False
) -> IntakeSpec:
    design_p = repo_root / ".factory" / "runs" / run_id / "design.md"
    return IntakeSpec(
        run_id=run_id,
        created_at="2026-01-01T00:00:00Z",
        source=IntakeSource(type="conversation"),
        target_repo=TargetRepoRef(name="demo", root=str(repo_root), base_branch="main"),
        title="Audit regression test",
        summary="Verify audit fixes",
        design=DesignRef(
            spec_path=str(design_p),
            frozen=True,
            frozen_by="human",
            frozen_at="2026-01-01T00:00:00Z",
        ),
        ui_touched=ui_touched,
    )


def _make_repo_cfg(repo_root: Path, **kwargs: Any) -> RepoConfig:
    defaults: dict[str, Any] = {
        "name": "demo",
        "root": str(repo_root),
        "base_branch": "main",
        "commands": {
            "check": None,
            "verify": None,
            "wiki_index_check": None,
            "pr_docs_check": None,
        },
        "runner": RunnerConfig(stage_timeout_sec=30),
        "budgets": BudgetsConfig(ci_poll_interval_sec=0, ci_timeout_sec=10),
        "desktop_notify": False,
    }
    defaults.update(kwargs)
    return RepoConfig(**defaults)


def _invoke_cli(argv: list[str]) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(argv)
    return rc, json.loads(buf.getvalue())


class _FakeRunner:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.launched: list[AgentLaunchSpec] = []
        self.stopped: list[str] = []
        self._seq = 0
        self._last_spec: AgentLaunchSpec | None = None

    def launch(self, spec: AgentLaunchSpec) -> str:
        self._seq += 1
        self.launched.append(spec)
        self._last_spec = spec
        return f"agent-{self._seq}"

    def inspect(self, agent_id: str) -> AgentStatus:
        return self.handler("inspect", agent_id, self._last_spec)

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        del timeout_sec
        return self.handler("wait", agent_id, self._last_spec)

    def logs(self, agent_id: str, tail: int = 40) -> str:
        return f"logs for {agent_id} (tail={tail})\n"

    def stop(self, agent_id: str) -> None:
        self.stopped.append(agent_id)

    def archive(self, agent_id: str) -> None:
        del agent_id


class _FakeSCM:
    def __init__(self, pr: PRSnapshot, ci: CIStatus | None = None) -> None:
        self.pr = pr
        self.ci = ci or CIStatus(
            head_sha=pr.head_sha, state="SUCCESS", total_checks=1, passed_checks=1
        )
        self.merge_called = False

    def find_open_pr(self, repo_root: Path, head_branch: str) -> PRSnapshot | None:
        del repo_root, head_branch
        return self.pr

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
        del repo_root, base_branch, head_branch, title, body, expected_pr, create_only, attachments
        return self.pr

    def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
        del repo_root, pr_number
        return self.pr

    def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> CIStatus:
        del repo_root, pr_number, head_sha
        return self.ci

    def merge_pr(
        self,
        repo_root: Path,
        pr_number: int,
        method: str,
        delete_branch: bool,
        expected_head_sha: str | None = None,
    ) -> str:
        del repo_root, pr_number, method, delete_branch, expected_head_sha
        self.merge_called = True
        return "9" * 40


class TestAuditRegressions(unittest.TestCase):
    def test_f001_run_logged_command_kills_grandchild_process_group_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            pid_file = tmp_p / "grandchild.pid"
            res = run_logged_command(
                [
                    "sh",
                    "-c",
                    'sleep 60 & p=$!; printf "%s\\n" "$p" > "$1.tmp" && mv "$1.tmp" "$1"; wait',
                    "_",
                    str(pid_file),
                ],
                cwd=tmp_p,
                log_path=tmp_p / "timeout.log",
                timeout_sec=2,
            )
            self.assertTrue(res.timed_out)
            self.assertEqual(res.returncode, 124)
            self.assertTrue(pid_file.is_file())
            gpid = int(pid_file.read_text(encoding="utf-8").strip())
            # Allow brief kernel reap window
            alive = True
            for _ in range(20):
                try:
                    os.kill(gpid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                    break
            self.assertFalse(alive, f"Grandchild pid {gpid} survived command timeout")

    def test_run_logged_command_kills_background_descendants_on_normal_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            for expected_rc in (0, 7):
                with self.subTest(expected_rc=expected_rc):
                    pid_file = tmp_p / f"bg-{expected_rc}.pid"
                    marker_file = tmp_p / f"bg-{expected_rc}.stale"
                    script = (
                        '(sleep 0.4; echo stale > "$2") >/dev/null 2>&1 & '
                        'p=$!; printf "%s\\n" "$p" > "$1.tmp" && mv "$1.tmp" "$1"; '
                        f"echo leader-done; exit {expected_rc}"
                    )
                    res = run_logged_command(
                        ["sh", "-c", script, "_", str(pid_file), str(marker_file)],
                        cwd=tmp_p,
                        log_path=tmp_p / f"normal-{expected_rc}.log",
                        timeout_sec=5,
                    )
                    self.assertFalse(res.timed_out)
                    self.assertEqual(res.returncode, expected_rc)
                    self.assertIn("leader-done", res.tail)
                    self.assertTrue(pid_file.is_file())
                    gpid = int(pid_file.read_text(encoding="utf-8").strip())
                    alive = True
                    for _ in range(20):
                        try:
                            os.kill(gpid, 0)
                            time.sleep(0.05)
                        except ProcessLookupError:
                            alive = False
                            break
                    self.assertFalse(alive, f"Background pid {gpid} survived normal exit")
                    time.sleep(0.5)
                    self.assertFalse(
                        marker_file.exists(), "Background descendant wrote after command exit"
                    )

    def test_f002_missing_command_and_engine_runtime_errors_escalate_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            res = run_logged_command(
                ["/nonexistent/binary/software-factory-missing"],
                cwd=tmp_p,
                log_path=tmp_p / "missing.log",
                timeout_sec=5,
            )
            self.assertEqual(res.returncode, 127)
            self.assertFalse(res.timed_out)
            self.assertIn("Failed to execute command", res.tail)

            repo = _init_repo(tmp_p / "repo")
            intake = _make_intake(repo)
            store = RunStore(repo / ".factory" / "runs" / intake.run_id)
            store.ensure_layout()
            (store.run_dir / "design.md").write_text("# Design\n", encoding="utf-8")
            store.save_intake(intake)
            store.save_state(
                RunState(
                    run_id=intake.run_id,
                    repo_name="demo",
                    state=State.IMPLEMENTING,
                    worktree_path=str(repo),
                    branch="factory/demo",
                )
            )
            cfg = _make_repo_cfg(repo)
            eng = FactoryEngine(
                store,
                cfg,
                _FakeRunner(lambda *_a: AgentStatus("a", "idle")),
                _FakeSCM(PRSnapshot(1, "https://example/pr/1", "OPEN", "a" * 40)),
            )
            with mock.patch.object(eng, "_step", side_effect=OSError("disk unavailable")):
                out = eng.run_until_pause()
            self.assertEqual(out.state, State.ESCALATED)
            self.assertIsNotNone(out.escalation)
            assert out.escalation is not None
            self.assertEqual(out.escalation.code, "RUNTIME_ERROR")
            self.assertTrue((store.run_dir / "escalation-report.md").is_file())

    def test_f003_env_template_quoted_values_with_inline_comments(self) -> None:
        parsed = _parse_env_template_text(
            "\n".join(
                [
                    'A="v" # trailing comment',
                    'B="a" # "b"',
                    "C='x # y' # comment after single quotes",
                    'D="keep # inside"',
                    "E=plain # inline",
                    'F="" # empty',
                    r'G="say \"hi\" \\ end" # escaped',
                ]
            )
        )
        self.assertEqual(
            parsed,
            {
                "A": "v",
                "B": "a",
                "C": "x # y",
                "D": "keep # inside",
                "E": "plain",
                "F": "",
                "G": 'say "hi" \\ end',
            },
        )

    def test_f004_cli_init_strictly_validates_intake_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = _init_repo(tmp_p / "repo")
            base_intake = {
                "schema_version": 1,
                "target_repo": {"name": "repo", "root": str(repo)},
                "title": "Demo",
            }
            bad_cases = [
                {**base_intake, "schema_version": 2},
                {**base_intake, "ui_touched": "false"},
                {**base_intake, "acceptance_criteria": "single-string"},
                {**base_intake, "acceptance_criteria": 123},
                {**base_intake, "acceptance_criteria": ["ok", 42]},
                {**base_intake, "design": {"frozen": "true"}},
            ]
            for idx, payload in enumerate(bad_cases):
                intake_p = tmp_p / f"bad-{idx}.json"
                intake_p.write_text(json.dumps(payload), encoding="utf-8")
                rc, out = _invoke_cli(["init", "--intake", str(intake_p)])
                self.assertEqual(rc, 1, f"case {idx}: {out}")
                self.assertFalse(out["ok"])
                self.assertEqual(out["error_code"], "INVALID_INTAKE")

    def test_f005_cli_status_includes_escalation_evidence_paths_and_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = _init_repo(tmp_p / "repo")
            intake = _make_intake(repo)
            store = RunStore(repo / ".factory" / "runs" / intake.run_id)
            store.ensure_layout()
            store.save_intake(intake)
            st = RunState(
                run_id=intake.run_id,
                repo_name="demo",
                state=State.ESCALATED,
                escalation=EscalationInfo(
                    code="STAGE_TIMEOUT",
                    reason="timed out",
                    paused_from_state=State.VERIFYING,
                    evidence_paths=["/tmp/timeout.log"],
                    suggested_actions=["Run resume"],
                ),
            )
            store.save_state(st)
            rc, out = _invoke_cli(["status", "--run", str(store.run_dir)])
            self.assertEqual(rc, 0, out)
            self.assertEqual(out["escalation"]["evidence_paths"], ["/tmp/timeout.log"])
            self.assertEqual(out["escalation"]["suggested_actions"], ["Run resume"])

    def test_f006_merging_persists_merged_state_before_worktree_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = _init_repo(tmp_p / "repo")
            head = git_ops.current_head_sha(repo)
            tree = git_ops.current_head_tree(repo)
            intake = _make_intake(repo)
            store = RunStore(repo / ".factory" / "runs" / intake.run_id)
            store.ensure_layout()
            store.save_intake(intake)
            store.save_state(
                RunState(
                    run_id=intake.run_id,
                    repo_name="demo",
                    state=State.MERGING,
                    worktree_path=str(repo),
                    branch="factory/demo",
                    created_worktree_by_factory=True,
                    pr_number=9,
                    pr_url="https://example/pr/9",
                    head_sha=head,
                    last_verified_head_sha=head,
                    last_verified_tree_sha=tree,
                    last_review_head_sha=head,
                    last_review_merge_allowed=True,
                )
            )
            pr = PRSnapshot(
                number=9,
                url="https://example/pr/9",
                state="OPEN",
                head_sha=head,
                head_branch="factory/demo",
                base_branch="main",
                mergeable="MERGEABLE",
                merge_state_status="CLEAN",
            )
            eng = FactoryEngine(
                store,
                _make_repo_cfg(repo),
                _FakeRunner(lambda *_a: AgentStatus("a", "idle")),
                _FakeSCM(pr),
            )
            observed_state_on_disk: list[State] = []

            def _spy_cleanup(*_args: Any, **_kwargs: Any) -> None:
                observed_state_on_disk.append(store.load_state().state)
                raise OSError("cleanup io failure")

            with (
                mock.patch(
                    "factory.engine_stages.git_ops.cleanup_worktree", side_effect=_spy_cleanup
                ),
                mock.patch(
                    "factory.engine_stages.git_ops.delete_merged_branch",
                    side_effect=OSError("branch io failure"),
                ),
                mock.patch.object(store, "write_log", side_effect=OSError("log disk full")),
            ):
                final = eng.run_until_pause()
            self.assertEqual(final.state, State.MERGED)
            self.assertEqual(store.load_state().state, State.MERGED)
            self.assertEqual(observed_state_on_disk, [State.MERGED])

    def test_pr1_create_pr_strips_origin_prefix_from_base_branch(self) -> None:
        adapter = GitHubAdapter()
        created_pr = {
            "number": 12,
            "url": "https://github.com/o/r/pull/12",
            "state": "OPEN",
            "headRefOid": "a" * 40,
            "headRefName": "factory/demo",
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
        }
        with mock.patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess(["gh"], 0, stdout="[]", stderr=""),
                subprocess.CompletedProcess(
                    ["gh"], 0, stdout="https://github.com/o/r/pull/12\n", stderr=""
                ),
                subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(created_pr), stderr=""),
            ],
        ) as mock_run:
            snap = adapter.create_or_update_pr(
                Path("/tmp"), "origin/main", "factory/demo", "title", "body"
            )
        self.assertEqual(snap.number, 12)
        create_cmd = mock_run.call_args_list[1].args[0]
        self.assertIn("--base", create_cmd)
        self.assertEqual(create_cmd[create_cmd.index("--base") + 1], "main")

    def test_f007_merge_gate_and_create_pr_reject_base_branch_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = _init_repo(tmp_p / "repo")
            head = git_ops.current_head_sha(repo)
            tree = git_ops.current_head_tree(repo)
            intake = _make_intake(repo)
            store = RunStore(repo / ".factory" / "runs" / intake.run_id)
            store.ensure_layout()
            store.save_intake(intake)
            store.save_state(
                RunState(
                    run_id=intake.run_id,
                    repo_name="demo",
                    state=State.MERGING,
                    base_branch="main",
                    worktree_path=str(repo),
                    branch="factory/demo",
                    pr_number=11,
                    pr_url="https://example/pr/11",
                    head_sha=head,
                    last_verified_head_sha=head,
                    last_verified_tree_sha=tree,
                    last_review_head_sha=head,
                    last_review_merge_allowed=True,
                )
            )
            wrong_base_pr = PRSnapshot(
                number=11,
                url="https://example/pr/11",
                state="OPEN",
                head_sha=head,
                head_branch="factory/demo",
                base_branch="release/v2",
                mergeable="MERGEABLE",
                merge_state_status="CLEAN",
            )
            scm = _FakeSCM(wrong_base_pr)
            eng = FactoryEngine(
                store, _make_repo_cfg(repo), _FakeRunner(lambda *_a: AgentStatus("a", "idle")), scm
            )
            out = eng.run_until_pause()
            self.assertEqual(out.state, State.ESCALATED)
            assert out.escalation is not None
            self.assertEqual(out.escalation.code, "MERGE_GATE_BASE_MISMATCH")
            self.assertFalse(scm.merge_called)

            # GitHubAdapter.create_or_update_pr also rejects reusing a PR targeting another base
            adapter = GitHubAdapter()
            with mock.patch.object(adapter, "find_open_pr", return_value=wrong_base_pr):
                with self.assertRaises(SCMError) as ctx:
                    adapter.create_or_update_pr(repo, "main", "factory/demo", "feat: x", "body")
                self.assertEqual(ctx.exception.code, "PR_BASE_MISMATCH")

    def test_f008_capture_and_check_ui_forwards_human_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = _init_repo(tmp_p / "repo")
            intake = _make_intake(repo, ui_touched=True)
            intake.acceptance_criteria = ["panel"]
            store = RunStore(repo / ".factory" / "runs" / intake.run_id)
            store.ensure_layout()
            store.save_intake(intake)
            store.save_state(
                RunState(
                    run_id=intake.run_id,
                    repo_name="demo",
                    state=State.VERIFYING,
                    verify_substep=VerifySubstep.CAPTURE_AND_CHECK_UI,
                    worktree_path=str(repo),
                    branch="factory/demo",
                    pending_human_decision="Approve slightly taller header",
                    last_verified_head_sha=git_ops.current_head_sha(repo),
                    last_verified_tree_sha=git_ops.current_head_tree(repo),
                )
            )
            cfg = _make_repo_cfg(
                repo,
                ui_evidence=UIEvidenceConfig(protocol_version=1, embed_in_pr_body=False),
            )
            captured_prompts: list[str] = []

            def _handler(op: str, aid: str, spec: AgentLaunchSpec) -> AgentStatus:
                del op
                captured_prompts.append(spec.prompt)
                res_p = store.results_dir / "verifying_visual-r1.json"
                res_p.write_text(
                    json.dumps({"status": "needs_human", "needs_human_reason": "stop after check"}),
                    encoding="utf-8",
                )
                return AgentStatus(aid, "idle")

            eng = FactoryEngine(
                store,
                cfg,
                _FakeRunner(_handler),
                _FakeSCM(PRSnapshot(1, "https://e/1", "OPEN", "a" * 40)),
            )
            out = eng.run_until_pause()
            self.assertEqual(out.state, State.WAITING_HUMAN)
            self.assertTrue(captured_prompts)
            self.assertIn("Approve slightly taller header", captured_prompts[0])

    def test_f009_verifying_handles_needs_human_status(self) -> None:
        cfg = _make_repo_cfg(Path("/tmp/demo"))
        st_ver = RunState(
            run_id="r2",
            repo_name="demo",
            state=State.VERIFYING,
            verify_substep=VerifySubstep.CAPTURE_AND_CHECK_UI,
        )
        paused_ver = machine.on_verifying_step_done(
            st_ver,
            substep=VerifySubstep.CAPTURE_AND_CHECK_UI,
            passed=False,
            repo_cfg=cfg,
            needs_human_reason="Confirm breaking copy change",
            evidence_paths=["/tmp/v.json"],
        )
        self.assertEqual(paused_ver.state, State.WAITING_HUMAN)
        self.assertEqual(paused_ver.budgets.dev_fix_rounds, 0)
        self.assertEqual(paused_ver.verify_substep, VerifySubstep.CAPTURE_AND_CHECK_UI)
        assert paused_ver.escalation is not None
        self.assertEqual(paused_ver.escalation.reason, "Confirm breaking copy change")

    def test_f010_matches_glob_preserves_dot_prefixed_directories(self) -> None:
        self.assertTrue(_matches_glob(".storybook/preview.tsx", ".storybook/**"))
        self.assertTrue(_matches_glob("./.storybook/preview.tsx", ".storybook/**"))
        self.assertFalse(_matches_glob(".storybook/preview.tsx", "storybook/**"))

    def test_f011_implementing_round_num_increments_after_escalation_preserving_evidence(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = _init_repo(tmp_p / "repo")
            intake = _make_intake(repo)
            store = RunStore(repo / ".factory" / "runs" / intake.run_id)
            store.ensure_layout()
            store.save_intake(intake)
            store.save_state(
                RunState(
                    run_id=intake.run_id,
                    repo_name="demo",
                    state=State.IMPLEMENTING,
                    worktree_path=str(repo),
                    branch="factory/demo",
                )
            )
            cfg = _make_repo_cfg(repo)
            calls = {"n": 0}

            def _handler(op: str, aid: str, spec: AgentLaunchSpec) -> AgentStatus:
                del op, spec
                calls["n"] += 1
                return AgentStatus(aid, "timeout")

            eng = FactoryEngine(
                store,
                cfg,
                _FakeRunner(_handler),
                _FakeSCM(PRSnapshot(1, "https://e/1", "OPEN", "a" * 40)),
            )
            esc1 = eng.run_until_pause()
            self.assertEqual(esc1.state, State.ESCALATED)
            self.assertTrue((store.prompts_dir / "implementing-r1-brief.md").is_file())
            self.assertTrue((store.logs_dir / "implementing-r1-timeout.log").is_file())

            resumed = machine.apply_resume(esc1, cfg)
            store.save_state(resumed)
            esc2 = eng.run_until_pause()
            self.assertEqual(esc2.state, State.ESCALATED)
            self.assertTrue((store.prompts_dir / "implementing-r1-brief.md").is_file())
            self.assertTrue((store.logs_dir / "implementing-r1-timeout.log").is_file())
            self.assertTrue((store.prompts_dir / "implementing-r2-brief.md").is_file())
            self.assertTrue((store.logs_dir / "implementing-r2-timeout.log").is_file())

    def test_f012_scan_redlines_ignores_reverted_historical_ratchet_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            _run_git(repo, "checkout", "-b", "factory/revert-test")
            ratchet = repo / "tests" / "arch" / "ratchet-baseline.json"
            orig = ratchet.read_text(encoding="utf-8")
            ratchet.write_text('{"limit": 600}\n', encoding="utf-8")
            _run_git(repo, "add", "-A")
            _run_git(repo, "commit", "-m", "chore: bump ratchet")
            # Now revert ratchet back to base content in working tree
            ratchet.write_text(orig, encoding="utf-8")
            hits = git_ops.scan_redlines(
                repo,
                "main",
                ratchet_paths=["tests/arch/ratchet-baseline.json"],
                forbidden_globs=[".env*"],
            )
            self.assertEqual(hits, [])
            self.assertNotIn(
                "tests/arch/ratchet-baseline.json", git_ops.changed_files_from_base(repo, "main")
            )

    def test_f013_runner_error_during_wait_or_inspect_stops_orphan_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = _init_repo(tmp_p / "repo")
            intake = _make_intake(repo)
            store = RunStore(repo / ".factory" / "runs" / intake.run_id)
            store.ensure_layout()
            store.save_intake(intake)
            store.save_state(
                RunState(
                    run_id=intake.run_id,
                    repo_name="demo",
                    state=State.IMPLEMENTING,
                    worktree_path=str(repo),
                    branch="factory/demo",
                )
            )
            cfg = _make_repo_cfg(repo)

            def _raise_on_wait(op: str, aid: str, spec: AgentLaunchSpec) -> AgentStatus:
                del op, aid, spec
                raise RunnerError("socket dropped", code="PASEO_WAIT_FAILED")

            runner = _FakeRunner(_raise_on_wait)
            eng = FactoryEngine(
                store, cfg, runner, _FakeSCM(PRSnapshot(1, "https://e/1", "OPEN", "a" * 40))
            )
            esc = eng.run_until_pause()
            self.assertEqual(esc.state, State.ESCALATED)
            self.assertEqual(runner.stopped, ["agent-1"])
            assert esc.escalation is not None
            self.assertIn("agent-1", esc.escalation.reason)

            # Also verify reusing active_agent path stops on inspect RunnerError
            st2 = RunState(
                run_id=intake.run_id,
                repo_name="demo",
                state=State.IMPLEMENTING,
                worktree_path=str(repo),
                branch="factory/demo",
                active_agent=ActiveAgentRef(
                    agent_id="agent-existing", state=State.IMPLEMENTING, round_num=1
                ),
            )
            store.save_state(st2)
            runner2 = _FakeRunner(_raise_on_wait)
            eng2 = FactoryEngine(
                store, cfg, runner2, _FakeSCM(PRSnapshot(1, "https://e/1", "OPEN", "a" * 40))
            )
            esc2 = eng2.run_until_pause()
            self.assertEqual(esc2.state, State.ESCALATED)
            self.assertEqual(runner2.stopped, ["agent-existing"])

    def test_f014_review_rejects_cross_dir_final_json_and_round_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = _init_repo(tmp_p / "repo")
            head = git_ops.current_head_sha(repo)
            intake = _make_intake(repo)
            store = RunStore(repo / ".factory" / "runs" / intake.run_id)
            store.ensure_layout()
            store.save_intake(intake)
            store.save_state(
                RunState(
                    run_id=intake.run_id,
                    repo_name="demo",
                    state=State.REVIEWING,
                    worktree_path=str(repo),
                    branch="factory/demo",
                    pr_number=5,
                    head_sha=head,
                )
            )
            old_dir = tmp_p / "old-round"
            cur_dir = tmp_p / "cur-round"
            old_dir.mkdir()
            cur_dir.mkdir()
            (cur_dir / "preflight.json").write_text(
                json.dumps(
                    {"round": 2, "pr_info": {"head_sha": head}, "config": {"strictness": 2}}
                ),
                encoding="utf-8",
            )
            old_final = old_dir / "final.json"
            old_final.write_text(
                json.dumps(
                    {
                        "round": 1,
                        "strictness": 2,
                        "score_result": {
                            "score": 5,
                            "merge_allowed": True,
                            "blocking_counts": {"P0": 0, "P1": 0, "P2": 0},
                        },
                        "findings": [],
                    }
                ),
                encoding="utf-8",
            )

            def _handler(op: str, aid: str, spec: AgentLaunchSpec) -> AgentStatus:
                del op, spec
                (store.results_dir / "reviewing-r1.json").write_text(
                    json.dumps(
                        {
                            "status": "completed",
                            "csr_run_dir": str(cur_dir),
                            "final_json_path": str(old_final),
                        }
                    ),
                    encoding="utf-8",
                )
                return AgentStatus(aid, "idle")

            eng = FactoryEngine(
                store,
                _make_repo_cfg(repo),
                _FakeRunner(_handler),
                _FakeSCM(PRSnapshot(5, "https://e/5", "OPEN", head)),
            )
            esc = eng.run_until_pause()
            self.assertEqual(esc.state, State.ESCALATED)
            assert esc.escalation is not None
            self.assertEqual(esc.escalation.code, "CSR_VERIFICATION_FAILED")
            self.assertIn("outside csr_run_dir", esc.escalation.reason)

            # Same-dir round mismatch and strictness mismatch also fail closed in csr_bridge
            with self.assertRaises(CSRVerificationError):
                evaluate_csr_review(
                    {"status": "completed"},
                    {"round": 2, "pr_info": {"head_sha": head}},
                    {
                        "round": 1,
                        "strictness": 2,
                        "score_result": {"score": 5, "merge_allowed": True, "blocking_counts": {}},
                        "findings": [],
                    },
                    expected_head_sha=head,
                )
            with self.assertRaises(CSRVerificationError):
                evaluate_csr_review(
                    {"status": "completed"},
                    {"round": 1, "pr_info": {"head_sha": head}, "config": {"strictness": 1}},
                    {
                        "round": 1,
                        "strictness": 2,
                        "score_result": {"score": 5, "merge_allowed": True, "blocking_counts": {}},
                        "findings": [],
                    },
                    expected_head_sha=head,
                )

    def test_f015_and_f016_resolving_brief_schema_and_shlex_commands(self) -> None:
        cfg = _make_repo_cfg(
            Path("/tmp/tb"),
            commands={"check": ["bash", "-lc", "fnm exec --using=24 -- npm run check"]},
        )
        intake = _make_intake(Path("/tmp/tb"))
        state = RunState(
            run_id=intake.run_id,
            repo_name="demo",
            state=State.RESOLVING,
            pr_number=3,
            head_sha="a" * 40,
        )
        brief = context_pack.render_stage_brief(
            stage=State.RESOLVING,
            substep=None,
            intake=intake,
            state=state,
            repo_cfg=cfg,
            result_path="/tmp/res.json",
        )
        self.assertIn('"comments"', brief)
        self.assertIn('"decisions"', brief)
        self.assertIn('"resolutions"', brief)
        self.assertNotIn('"optional"', brief)
        self.assertIn("bash -lc 'fnm exec --using=24 -- npm run check'", brief)
        with self.assertRaises(CSRVerificationError):
            parse_csr_resolve_result(
                {"status": "resolved", "csr_post_push_resolve": {"optional": "bad"}}
            )

    def test_f017_github_ci_fetches_failed_job_log_while_sibling_pending(self) -> None:
        adapter = GitHubAdapter(log_tail_lines=3)
        head_sha = "c" * 40
        rollup = {
            "headRefOid": head_sha,
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "name": "fast-fail-job",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/o/r/actions/runs/555/job/999",
                },
                {
                    "__typename": "CheckRun",
                    "name": "slow-sibling-job",
                    "status": "IN_PROGRESS",
                    "conclusion": None,
                    "detailsUrl": "https://github.com/o/r/actions/runs/555/job/1000",
                },
            ],
        }
        with mock.patch(
            "factory.scm.github.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(rollup), stderr=""),
                subprocess.CompletedProcess(["gh"], 0, stdout="a\nb\nc\nd\n", stderr=""),
            ],
        ) as mock_run:
            ci = adapter.get_ci_status(Path("/tmp"), 4, head_sha)
        self.assertEqual(ci.state, "FAILURE")
        self.assertEqual(ci.failed_checks[0]["job_id"], "999")
        self.assertEqual(ci.failed_checks[0]["log_tail"], "b\nc\nd")
        self.assertEqual(
            mock_run.call_args_list[1].args[0],
            ["gh", "run", "view", "--job", "999", "--log-failed"],
        )

    def test_f019_verifying_and_reviewing_clear_pending_human_decision(self) -> None:
        cfg = _make_repo_cfg(Path("/tmp/demo"))
        st_v = RunState(
            run_id="r2",
            repo_name="demo",
            state=State.VERIFYING,
            verify_substep=VerifySubstep.CAPTURE_AND_CHECK_UI,
            pending_human_decision="visual note",
        )
        v_next = machine.on_verifying_step_done(
            st_v, substep=VerifySubstep.CAPTURE_AND_CHECK_UI, passed=True, repo_cfg=cfg
        )
        self.assertIsNone(v_next.pending_human_decision)

        st_r = RunState(
            run_id="r3",
            repo_name="demo",
            state=State.REVIEWING,
            head_sha="a" * 40,
            pending_human_decision="review note",
        )
        r_fail = machine.on_review_done(
            st_r,
            CSRReviewOutcome(
                head_sha="a" * 40,
                merge_allowed=False,
                score=2,
                open_blocking_fps=["fp1"],
                blocking_count=1,
            ),
            cfg,
        )
        self.assertEqual(r_fail.state, State.RESOLVING)
        self.assertIsNone(r_fail.pending_human_decision)

        r_pass = machine.on_review_done(
            st_r,
            CSRReviewOutcome(
                head_sha="a" * 40,
                merge_allowed=True,
                score=5,
                open_blocking_fps=[],
                blocking_count=0,
            ),
            cfg,
        )
        self.assertEqual(r_pass.state, State.CI_WAITING)
        self.assertIsNone(r_pass.pending_human_decision)

    def test_f021_check_py_compile_catches_syntax_warning_without_writing_pyc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "factory").mkdir()
            (root / "factory" / "valid_mod.py").write_text("x = 1\n", encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                self.assertEqual(check_script._check_py_compile(root), 0)
            self.assertFalse((root / "factory" / "__pycache__").exists())

            (root / "factory" / "bad_escape.py").write_text('x = "\\d"\n', encoding="utf-8")
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = check_script._check_py_compile(root)
            self.assertEqual(rc, 1)
            self.assertFalse((root / "factory" / "__pycache__").exists())

            (root / "factory" / "bad_escape.py").unlink()
            (root / "factory" / "bad_return.py").write_text("return 1\n", encoding="utf-8")
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc_compile = check_script._check_py_compile(root)
            self.assertEqual(rc_compile, 1)
            self.assertFalse((root / "factory" / "__pycache__").exists())

    def test_reverify_push_policy_and_legacy_pr_commits_check_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            _run_git(repo, "checkout", "-b", "factory/reverify-policy")
            (repo / "README.md").write_text("# Demo\nchange\n", encoding="utf-8")
            _run_git(repo, "add", "-A")
            _run_git(repo, "commit", "-m", "feat(demo): initial change")

            intake = _make_intake(repo, run_id="run-reverify-policy")
            store = RunStore(repo / ".factory" / "runs" / intake.run_id)
            store.ensure_layout()
            cfg = _make_repo_cfg(
                repo,
                commands={
                    "check": None,
                    "verify": None,
                    "wiki_index_check": None,
                    "pr_docs_check": None,
                    "pr_commits_check": ["false"],
                },
            )
            ctx = StageContext(
                store=store,
                repo_cfg=cfg,
                intake=intake,
                runner=_FakeRunner(lambda *_a: AgentStatus("a", "idle")),
                scm=_FakeSCM(PRSnapshot(1, "https://e/1", "OPEN", git_ops.current_head_sha(repo))),
                sleep_fn=lambda _: None,
                clock_fn=lambda: 0.0,
                sync_skills_script=None,
                dispatch_agent=lambda *_a, **_kw: (_ for _ in ()).throw(
                    AssertionError("unexpected agent dispatch")
                ),
                save_state=store.save_state,
            )

            # 1) Legacy pr_commits_check is ignored by _run_gates_and_redlines and context_pack.render_stage_brief
            base_state = RunState(
                run_id=intake.run_id,
                repo_name="demo",
                state=State.REVERIFYING,
                base_branch="main",
                worktree_path=str(repo),
                branch="factory/reverify-policy",
                commit_message="feat(demo): initial change",
            )
            ok, err, logs, esc_code = _run_gates_and_redlines(
                ctx, repo, "main", base_state, "legacy-gate"
            )
            self.assertTrue(ok, err)
            self.assertEqual(err, "")
            self.assertEqual(logs, [])
            self.assertIsNone(esc_code)

            brief = context_pack.render_stage_brief(
                stage=State.IMPLEMENTING,
                substep=None,
                intake=intake,
                state=base_state,
                repo_cfg=cfg,
                result_path="/tmp/res.json",
            )
            self.assertNotIn("pr_commits_check", brief)

            # 2) handle_reverifying force-pushes ONLY for MERGING_REBASE
            cases = [
                (ReverifyOrigin.RESOLVING, False),
                (ReverifyOrigin.CI_FIXING, False),
                (ReverifyOrigin.MERGING_REBASE, True),
            ]
            for origin, expected_force in cases:
                st = RunState(
                    run_id=intake.run_id,
                    repo_name="demo",
                    state=State.REVERIFYING,
                    reverify_origin=origin,
                    base_branch="main",
                    worktree_path=str(repo),
                    branch="factory/reverify-policy",
                    commit_message="feat(demo): initial change",
                )
                with mock.patch("factory.engine_stages.git_ops.push_branch") as mock_push:
                    out = handle_reverifying(ctx, st)
                self.assertEqual(out.state, State.REVIEWING, f"origin={origin}")
                mock_push.assert_called_once_with(
                    repo, "factory/reverify-policy", force_with_lease=expected_force
                )


if __name__ == "__main__":
    unittest.main()
