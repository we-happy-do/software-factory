"""End-to-end tests for L4 phase-aware concurrency, serial MERGING, and rework metrics."""

from __future__ import annotations

import json
import multiprocessing
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

from factory import engine_concurrency, git_ops
from factory.cmd_runner import run_logged_command
from factory.concurrency_models import PhaseWaitState
from factory.engine import FactoryEngine
from factory.engine_concurrency import (
    hold_verify_slot,
    record_auto_rebase,
    record_baseline_rereview,
    record_baseline_reverify,
    record_conflict_escalation,
    record_queued_wait,
    run_pre_verify_merge_wait,
)
from factory.engine_stages import StageContext, handle_merging
from factory.git_ops import current_head_sha, current_head_tree
from factory.machine import apply_resume
from factory.models import (
    ActiveAgentRef,
    AgentLaunchSpec,
    AgentStatus,
    BudgetsConfig,
    CIStatus,
    DesignRef,
    IntakeSource,
    IntakeSpec,
    PRSnapshot,
    QueueConfig,
    RepoConfig,
    RunnerConfig,
    RunState,
    TargetRepoRef,
    UIEvidenceConfig,
    UploadedAsset,
)
from factory.operation_locks import acquire_operation, probe_operation_locks
from factory.phase_locks import PhaseLockManager
from factory.repo_identity import resolve_repo_identity
from factory.states import State
from factory.store import RunStore
from tests import ui_fixtures


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write_exec(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _extract_result_path(prompt: str) -> Path:
    marker = "结束前必须将合法 UTF-8 JSON 写入 `"
    idx = prompt.find(marker)
    assert idx != -1, f"Prompt missing result_path marker:\n{prompt}"
    start = idx + len(marker)
    end = prompt.find("`", start)
    assert end != -1, "Prompt missing closing backtick for result_path"
    return Path(prompt[start:end])


def _create_git_env(tmp: Path) -> tuple[Path, Path, Path]:
    origin_bare = tmp / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin_bare)], check=True, capture_output=True)
    repo = tmp / "repo"
    subprocess.run(["git", "clone", str(origin_bare), str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "bot@example.com")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo / "shared.txt").write_text("line1\n", encoding="utf-8")
    _write_exec(repo / "scripts" / "verify.sh", "#!/usr/bin/env bash\nset -euo pipefail\nexit 0\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: init")
    _git(repo, "push", "-u", "origin", "main")
    csr_home = tmp / "csr-home"
    csr_home.mkdir(parents=True, exist_ok=True)
    return origin_bare, repo, csr_home


def _push_commit_to_origin_main(origin_bare: Path, tmp: Path, rel_path: str, content: str, msg: str) -> str:
    peer = tmp / f"peer-{time.monotonic_ns()}"
    subprocess.run(["git", "clone", str(origin_bare), str(peer)], check=True, capture_output=True)
    _git(peer, "config", "user.name", "Peer Bot")
    _git(peer, "config", "user.email", "peer@example.com")
    target = peer / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(peer, "add", ".")
    _git(peer, "commit", "-m", msg)
    _git(peer, "push", "origin", "main")
    return _git(peer, "rev-parse", "HEAD")


def _make_repo_cfg(
    repo: Path,
    csr_home: Path,
    *,
    verify_cmd: list[str] | None = None,
    queue_cfg: QueueConfig | None = None,
    budgets: BudgetsConfig | None = None,
) -> RepoConfig:
    return RepoConfig(
        name="demo",
        root=str(repo),
        base_branch="main",
        merge_method="squash",
        delete_branch_on_merge=True,
        commands={"verify": verify_cmd or ["bash", "scripts/verify.sh"]},
        runner=RunnerConfig(default_provider="codex", stage_timeout_sec=120),
        csr_home=str(csr_home),
        budgets=budgets or BudgetsConfig(max_rebase_rounds=2, ci_poll_interval_sec=1, ci_timeout_sec=30),
        queue=queue_cfg or QueueConfig(max_concurrent_verifications=2, pre_verify_merge_wait_sec=60),
        desktop_notify=False,
        paseo_notify_events=[],
    )


def _seed_run(repo: Path, run_id: str, *, title: str = "Demo feature", state_val: State = State.DESIGN_FROZEN) -> tuple[RunStore, IntakeSpec, RunState]:
    run_dir = repo / ".factory" / "runs" / run_id
    store = RunStore(run_dir)
    spec_path = run_dir / "design.md"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(f"# {title}\n", encoding="utf-8")
    intake = IntakeSpec(
        run_id=run_id,
        created_at="2026-12-29T00:00:00Z",
        source=IntakeSource(type="conversation", ref="conv-1", author="dev"),
        target_repo=TargetRepoRef(name="demo", root=str(repo), base_branch="main"),
        title=title,
        summary=title,
        design=DesignRef(spec_path=str(spec_path), frozen=True),
        risk_tier="tier_b",
    )
    state = RunState(run_id=run_id, repo_name="demo", state=state_val, base_branch="main")
    store.save_intake(intake)
    store.save_state(state)
    return store, intake, state


class _StubRunner:
    def __init__(self, handler: Callable[[AgentLaunchSpec, Path, str], dict[str, Any]]) -> None:
        self.handler = handler
        self.launches: list[tuple[str, AgentLaunchSpec]] = []
        self.agents: dict[str, AgentStatus] = {}
        self._seq = 0

    def launch(self, spec: AgentLaunchSpec) -> str:
        self._seq += 1
        aid = f"agt-{self._seq}"
        self.launches.append((aid, spec))
        res_path = _extract_result_path(spec.prompt)
        payload = self.handler(spec, res_path, aid)
        res_path.parent.mkdir(parents=True, exist_ok=True)
        res_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.agents[aid] = AgentStatus(agent_id=aid, status="idle", exit_code=0)
        return aid

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        del timeout_sec
        return self.agents[agent_id]

    def inspect(self, agent_id: str) -> AgentStatus:
        return self.agents[agent_id]

    def logs(self, agent_id: str, tail: int = 40) -> str:
        del tail
        return f"[logs:{agent_id}]"

    def stop(self, agent_id: str) -> None:
        self.agents[agent_id] = AgentStatus(agent_id=agent_id, status="stopped")

    def archive(self, agent_id: str) -> None:
        del agent_id

    def launch_count_for_stage(self, stage: str) -> int:
        return sum(1 for _, spec in self.launches if spec.labels.get("factory_stage") == stage)


class _GitBackedSCM:
    """SCMAdapter backed by a real bare origin repo with controllable PR status/merge hooks."""

    def __init__(self, origin_bare: Path, tmp_dir: Path) -> None:
        self.origin_bare = origin_bare
        self.tmp_dir = tmp_dir
        self.prs: dict[int, PRSnapshot] = {}
        self.pr_status_hook: Callable[[PRSnapshot, int], PRSnapshot] | None = None
        self.pr_status_calls = 0
        self.merge_calls: list[tuple[int, str | None]] = []
        self._next_pr = 10

    def _branch_sha(self, branch: str) -> str:
        return _git(self.origin_bare, "rev-parse", f"refs/heads/{branch}")

    def find_open_pr(self, repo_root: Path, head_branch: str) -> PRSnapshot | None:
        del repo_root
        pr = next((p for p in self.prs.values() if p.head_branch == head_branch and p.state == "OPEN"), None)
        if pr:
            pr.head_sha = self._branch_sha(head_branch)
        return pr

    def create_or_update_pr(
        self, repo_root: Path, base_branch: str, head_branch: str, title: str, body: str,
        *, expected_pr: PRSnapshot | None = None, create_only: bool = False,
    ) -> PRSnapshot:
        del repo_root
        head_sha = self._branch_sha(head_branch)
        existing = self.find_open_pr(self.origin_bare, head_branch)
        if (create_only and existing) or (expected_pr and expected_pr != existing):
            raise AssertionError("Unexpected PR identity")
        if existing is not None:
            upd = PRSnapshot(
                number=existing.number, url=existing.url, state="OPEN", head_sha=head_sha,
                head_branch=head_branch, base_branch=base_branch, is_draft=False,
                mergeable="MERGEABLE", merge_state_status="CLEAN", title=title, body=body,
            )
            self.prs[existing.number] = upd
            return upd
        self._next_pr += 1
        num = self._next_pr
        pr = PRSnapshot(
            number=num, url=f"https://example.test/pr/{num}", state="OPEN", head_sha=head_sha,
            head_branch=head_branch, base_branch=base_branch, is_draft=False,
            mergeable="MERGEABLE", merge_state_status="CLEAN", title=title, body=body,
        )
        self.prs[num] = pr
        return pr

    def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
        del repo_root
        self.pr_status_calls += 1
        pr = self.prs[pr_number]
        if pr.state == "OPEN":
            head_sha = self._branch_sha(pr.head_branch)
            pr = PRSnapshot(
                number=pr.number, url=pr.url, state=pr.state, head_sha=head_sha,
                head_branch=pr.head_branch, base_branch=pr.base_branch, is_draft=pr.is_draft,
                mergeable=pr.mergeable, merge_state_status=pr.merge_state_status,
                title=pr.title, body=pr.body,
            )
            self.prs[pr_number] = pr
        if self.pr_status_hook is not None:
            pr = self.pr_status_hook(pr, self.pr_status_calls)
            self.prs[pr_number] = pr
        return pr

    def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> CIStatus:
        del repo_root, pr_number
        return CIStatus(head_sha=head_sha, state="SUCCESS", total_checks=1, passed_checks=1, summary="green")

    def merge_pr(
        self,
        repo_root: Path,
        pr_number: int,
        method: str,
        delete_branch: bool,
        *,
        expected_head_sha: str | None = None,
    ) -> str:
        del repo_root, method, delete_branch
        self.merge_calls.append((pr_number, expected_head_sha))
        pr = self.prs[pr_number]
        # Perform a real fast-forward / merge commit onto origin/main in a temp clone
        merger = self.tmp_dir / f"merger-{pr_number}-{time.monotonic_ns()}"
        subprocess.run(["git", "clone", str(self.origin_bare), str(merger)], check=True, capture_output=True)
        _git(merger, "config", "user.name", "Merger")
        _git(merger, "config", "user.email", "merger@example.com")
        _git(merger, "fetch", "origin", pr.head_branch)
        _git(merger, "merge", "--no-ff", "FETCH_HEAD", "-m", f"merge PR #{pr_number}")
        _git(merger, "push", "origin", "main")
        merge_sha = _git(merger, "rev-parse", "HEAD")
        self.prs[pr_number] = PRSnapshot(
            number=pr.number, url=pr.url, state="MERGED", head_sha=pr.head_sha,
            head_branch=pr.head_branch, base_branch=pr.base_branch,
            mergeable="UNKNOWN", merge_state_status="UNKNOWN", title=pr.title, body=pr.body,
        )
        return merge_sha

    def upload_evidence(self, files: list[Path], *, gist_id: str | None = None, description: str = "") -> tuple[str, list[Any]]:
        del description
        gid, sha = gist_id or "gist-1", "a" * 40
        return gid, [
            UploadedAsset(p.name, f"https://gist.githubusercontent.com/test/{gid}/raw/{sha}/{p.name}", sha, gid)
            for p in files
        ]


def _write_passing_csr(out_root: Path, head_sha: str, round_tag: str) -> dict[str, Any]:
    csr_dir = out_root / f"csr-{round_tag}"
    csr_dir.mkdir(parents=True, exist_ok=True)
    (csr_dir / "preflight.json").write_text(
        json.dumps({"pr_info": {"head_sha": head_sha}}), encoding="utf-8"
    )
    final_p = csr_dir / "final.json"
    final_p.write_text(
        json.dumps({
            "strictness": 2,
            "score_result": {
                "score": 96,
                "merge_allowed": True,
                "blocking_counts": {"P1": 0},
                "verdict": "APPROVE",
            },
            "findings": [],
        }),
        encoding="utf-8",
    )
    return {
        "status": "completed",
        "summary": "CSR approved",
        "csr_run_dir": str(csr_dir),
        "final_json_path": str(final_p),
    }


def _make_standard_handler(file_name: str, content: str) -> Callable[[AgentLaunchSpec, Path, str], dict[str, Any]]:
    def _handle(spec: AgentLaunchSpec, res_path: Path, aid: str) -> dict[str, Any]:
        del aid
        stage = spec.labels["factory_stage"]
        wt = Path(spec.cwd)
        if stage == "planning":
            return {"status": "passed", "summary": "planned", "commit_message": f"feat(demo): add {file_name}"}
        if stage == "implementing":
            (wt / file_name).write_text(content, encoding="utf-8")
            return {"status": "passed", "summary": "implemented", "modified_working_tree": True}
        if stage == "verifying_audit":
            return {"status": "passed", "summary": "audit ok", "commit_message": f"feat(demo): add {file_name}"}
        if stage == "reviewing":
            head = current_head_sha(wt)
            return _write_passing_csr(res_path.parent, head, f"r{spec.labels['factory_round']}-{head[:8]}")
        raise AssertionError(f"Unexpected stage {stage}")

    return _handle


def _child_hold_verify_slot(queue_dir_str: str, max_slots: int, run_id: str, repo_id: str, ready_q: Any, release_ev: Any) -> None:
    mgr = PhaseLockManager(Path(queue_dir_str))
    with mgr.acquire_verify_slot(max_slots, run_id=run_id, repo_name="demo", repo_identity=repo_id):
        ready_q.put(run_id)
        release_ev.wait(timeout=10.0)


def _child_hold_merge_lock(queue_dir_str: str, repo_id: str, run_id: str, base_branch: str, ready_q: Any, release_ev: Any) -> None:
    mgr = PhaseLockManager(Path(queue_dir_str))
    with mgr.acquire_merge_lock(repo_id, run_id=run_id, repo_name="demo", base_branch=base_branch):
        ready_q.put(run_id)
        release_ev.wait(timeout=10.0)


class TestOperationStages(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.origin, repo, csr = _create_git_env(self.tmp)
        self.store, intake, _ = _seed_run(repo, "commands")
        intake.ui_touched = True
        intake.acceptance_criteria = ["panel"]
        self.store.save_intake(intake)
        self.cfg = _make_repo_cfg(repo, csr, queue_cfg=QueueConfig(concurrency_group="heavy-web"))
        shots = self.tmp / "shots"
        shots.mkdir()
        self.shot = shots / "screen.png"
        self.cfg.ui_evidence = UIEvidenceConfig(protocol_version=1, output_dir=str(shots), embed_in_pr_body=True)
        self.cfg.commands["ui_evidence"] = [sys.executable, ui_fixtures.__file__, "ok"]
        self.mgr = PhaseLockManager(self.tmp / "queue")
        self.scm = _GitBackedSCM(self.origin, self.tmp)
        self.handler = _make_standard_handler("feature.txt", "feature")
        self.runner = _StubRunner(self._handle)

    def _handle(self, spec, path, agent_id):
        if spec.labels["factory_stage"] == "verifying_visual":
            return ui_fixtures.visual_result(spec.prompt)
        result = self.handler(spec, path, agent_id)
        if spec.labels["factory_stage"] == "verifying_audit":
            result["ui_scope"] = ui_fixtures.scope()
        return result

    def _engine(self, sleep_fn=time.sleep):
        return FactoryEngine(
            self.store, self.cfg, self.runner, self.scm,
            sleep_fn=sleep_fn, phase_locks=self.mgr, queue_dir=self.mgr.queue_dir,
        )

    def _visual_path(self):
        prompt = self.runner.launches[-1][1].prompt
        data = json.loads(Path(prompt.split("审查输入引用：`")[1].split("`")[0]).read_text())
        return Path(data["snapshot_root"]) / data["batch"]["files"][0]["path"]

    def test_shared_output_excludes_untouched_peer_screenshots(self):
        peer = self.shot.with_name("peer.png")
        peer.write_text("peer")
        self.shot.write_text("old")
        original_upload = self.scm.upload_evidence
        uploaded = []

        def upload(files, **kwargs):
            uploaded.extend(p.read_bytes() for p in files)
            return original_upload(files, **kwargs)

        with mock.patch.object(self.scm, "upload_evidence", upload):
            final = self._engine().run_until_pause()
        self.assertEqual(final.state, State.MERGED, final.escalation)
        self.assertCountEqual(uploaded, [ui_fixtures.png(i) for i in range(6)])
        self.assertEqual(peer.read_text(), "peer")

    def test_shared_output_without_fresh_screenshots_fails_verification(self):
        self.shot.write_text("peer")
        self.cfg.commands["ui_evidence"] = ["true"]
        self.cfg.budgets.max_dev_fix_rounds = 0
        final = self._engine().run_until_pause()
        self.assertEqual(final.state, State.ESCALATED)
        self.assertIn("plan.json", final.escalation.reason)
        self.assertEqual(self.runner.launch_count_for_stage("verifying_visual"), 0)

    def test_shared_output_overwritten_immediately_after_unlock(self):
        uploaded = []
        original_upload = self.scm.upload_evidence

        @contextmanager
        def overwrite_after_unlock(*args):
            with engine_concurrency.hold_operation(*args) as fds:
                yield fds
            if args[-1] == "ui_evidence":
                for shot in self.store.run_dir.glob("ui/*/*/a0/out/open-a.png"):
                    shot.write_text("peer")
                self.shot.write_text("peer")

        def upload(files, **kwargs):
            uploaded.append((files[0], files[0].read_bytes()))
            if len(uploaded) == 1:
                _push_commit_to_origin_main(self.origin, self.tmp, "peer", "peer", "feat: peer")
            return original_upload(files, **kwargs)

        with (
            mock.patch("factory.engine_ui.hold_operation", overwrite_after_unlock),
            mock.patch.object(self.scm, "upload_evidence", upload),
        ):
            final = self._engine().run_until_pause()
        self.assertEqual(final.state, State.MERGED, final.escalation)
        self.assertEqual(self.shot.read_text(), "peer")
        self.assertEqual([data for _, data in uploaded], [ui_fixtures.png(0)] * 2)
        self.assertNotEqual(uploaded[0][0], uploaded[1][0])

    def test_missing_visual_file_prevents_reusing_agent(self):
        wait = self.runner.wait

        def interrupt(agent_id, timeout_sec):
            if self.runner.launches[-1][1].labels["factory_stage"] == "verifying_visual":
                raise KeyboardInterrupt
            return wait(agent_id, timeout_sec)

        with mock.patch.object(self.runner, "wait", interrupt), self.assertRaises(KeyboardInterrupt):
            self._engine().run_until_pause()
        self._visual_path().unlink()
        with mock.patch.object(self.runner, "inspect") as inspect:
            paused = self._engine().run_until_pause()
            inspect.assert_not_called()
        self.assertEqual(paused.escalation.code, "INVALID_STAGE_OUTPUT")
        self.assertFalse(self.scm.prs)
        self.store.save_state(apply_resume(paused, self.cfg, reverify=True))
        final = self._engine().run_until_pause()
        self.assertEqual(final.state, State.MERGED, final.escalation)
        self.assertEqual(self.runner.launch_count_for_stage("verifying_visual"), 2)

    def test_pr_opening_requires_visual_files(self):
        from factory.engine_stages import handle_pr_opening

        def remove_evidence(ctx, state):
            self._visual_path().unlink()
            return handle_pr_opening(ctx, state)

        with mock.patch("factory.engine.handle_pr_opening", remove_evidence):
            final = self._engine().run_until_pause()
        self.assertEqual(final.state, State.ESCALATED)
        self.assertEqual(final.escalation.code, "INVALID_STAGE_OUTPUT")
        self.assertFalse(self.scm.prs)

    def test_command_boundaries(self):
        self.cfg.workspace_setup = [["true"], ["true"]]
        self.cfg.commands.update(wiki_index_check=["true"], pr_docs_check=["true"])
        groups_seen, verify_slots, missing_claims, held_during_light_steps = [], [], [], []
        pushed = []
        rebase_states = []
        original_rebase = git_ops.rebase_onto_base

        def rebase(*args):
            rebase_states.append(self.store.load_state().state)
            return original_rebase(*args)

        def observe_light(name):
            if probe_operation_locks(self.mgr) or self.mgr.probe_verify_slots(2):
                held_during_light_steps.append(name)

        def observe_command(cmd, cwd, log, **kw):
            def snapshot():
                return [m["operation"] for m in probe_operation_locks(self.mgr)], len(self.mgr.probe_verify_slots(2))

            if "wiki_index_check" in log.name or "pr_docs_check" in log.name:
                observe_light(log.name)
            else:
                groups, slots = snapshot()
                groups_seen.extend(groups)
                verify_slots.append(slots)
                if len(groups) != 1 or len(kw.get("guard_fds", ())) != 1 + slots:
                    missing_claims.append(log.name)
                self.assertFalse(self.mgr.probe_all_merge_locks())
            result = run_logged_command(cmd, cwd, log, **kw)
            if "wiki_index_check" in log.name or "pr_docs_check" in log.name:
                observe_light(log.name)
            elif snapshot() != (groups, slots):
                missing_claims.append(log.name)
            return result

        def handle(spec, path, agent_id):
            stage = spec.labels["factory_stage"]
            observe_light(stage)
            if stage == "reviewing" and not pushed:
                pushed.append(_push_commit_to_origin_main(self.origin, self.tmp, "peer", "peer", "feat: peer"))
            return self._handle(spec, path, agent_id)

        def light_step(fn):
            def wrapped(*args, **kwargs):
                observe_light(fn.__name__)
                return fn(*args, **kwargs)
            return wrapped

        self.runner.handler = handle
        with (
            mock.patch.object(git_ops, "rebase_onto_base", rebase),
            mock.patch("factory.git_ops.run_logged_command", observe_command),
            mock.patch("factory.engine_helpers.run_logged_command", observe_command),
            mock.patch.object(self.scm, "upload_evidence", light_step(self.scm.upload_evidence)),
            mock.patch.object(self.scm, "get_ci_status", light_step(self.scm.get_ci_status)),
            mock.patch.object(git_ops, "commit_changes", light_step(git_ops.commit_changes)),
            mock.patch.object(git_ops, "push_branch", light_step(git_ops.push_branch)),
            mock.patch.object(git_ops, "working_tree_fingerprint", light_step(git_ops.working_tree_fingerprint)),
        ):
            final = self._engine().run_until_pause()
        self.assertEqual(final.state, State.MERGED, final.escalation)
        self.assertEqual(final.budgets.rebase_rounds, 1)
        self.assertEqual(groups_seen, ["workspace_setup", "workspace_setup", "verify", "ui_evidence", "verify", "ui_evidence"])
        self.assertEqual(verify_slots, [0, 0, 1, 0, 1, 0])
        self.assertEqual(held_during_light_steps, [])
        self.assertEqual(missing_claims, [])
        self.assertEqual(rebase_states, [State.VERIFYING, State.MERGING])

    def test_verify_after_wait_and_visual_reconnect(self):
        events, inspected = [], []
        self.cfg.commands["verify"] = ["test", "-e", "peer"]
        orig_rebase, orig_wait, orig_inspect = git_ops.rebase_onto_base, self.runner.wait, self.runner.inspect

        def advance(_):
            self.assertEqual(self.store.load_state().phase_wait.kind, "WAITING_GROUP_LOCK")
            self.assertFalse(self.mgr.probe_verify_slots(2))
            _push_commit_to_origin_main(self.origin, self.tmp, "peer", "peer", "feat: peer")
            events.append("advance")
            blocker.close()

        def rebase(*args):
            if probe_operation_locks(self.mgr)[0]["run_id"] == "commands" and self.mgr.probe_verify_slots(2):
                events.append("both_claimed")
            events.append("rebase")
            return orig_rebase(*args)

        def command(cmd, *args, **kw):
            if cmd == self.cfg.commands["verify"]:
                events.append("verify")
            return run_logged_command(cmd, *args, **kw)

        def interrupt_visual(agent_id, timeout_sec):
            if self.runner.launches[-1][1].labels["factory_stage"] == "verifying_visual":
                raise KeyboardInterrupt
            return orig_wait(agent_id, timeout_sec)

        def inspect(agent_id):
            inspected.append(agent_id)
            return orig_inspect(agent_id)

        with ExitStack() as blocker:
            blocker.enter_context(acquire_operation(
                self.mgr, group="heavy-web", operation="workspace_setup", run_id="peer",
                repo_name="peer", repo_identity="peer", max_slots=2,
                on_wait=lambda *_: self.fail("unexpected contention"), sleep_fn=time.sleep,
            ))
            with (
                mock.patch.object(git_ops, "rebase_onto_base", rebase),
                mock.patch("factory.engine_helpers.run_logged_command", command),
                mock.patch.object(self.runner, "wait", interrupt_visual),
                self.assertRaises(KeyboardInterrupt),
            ):
                self._engine(advance).run_until_pause()
        self.assertEqual(events, ["advance", "both_claimed", "rebase", "verify"])
        active = self.store.load_state().active_agent
        self.assertIsNotNone(active)
        captures = list(self.store.run_dir.glob("ui/*/*/*/out/called"))
        self.assertEqual(len(captures), 1)
        with mock.patch.object(self.runner, "inspect", inspect):
            final = self._engine().run_until_pause()
        self.assertEqual(final.state, State.MERGED, final.escalation)
        self.assertEqual(list(self.store.run_dir.glob("ui/*/*/*/out/called")), captures)
        self.assertEqual(self.runner.launch_count_for_stage("verifying_visual"), 1)
        self.assertEqual(inspected, [active.agent_id])

    def test_no_verify_or_ui_skips_claims_but_syncs_base(self):
        intake = self.store.load_intake()
        intake.ui_touched = False
        self.store.save_intake(intake)
        self.cfg.commands.clear()
        active_during_rebase = []
        original = git_ops.rebase_onto_base

        def rebase(*args):
            active_during_rebase.append((self.mgr.probe_verify_slots(2), probe_operation_locks(self.mgr)))
            return original(*args)

        with mock.patch.object(git_ops, "rebase_onto_base", rebase):
            final = self._engine().run_until_pause()
        self.assertEqual(final.state, State.MERGED, final.escalation)
        self.assertEqual(active_during_rebase, [([], [])])
        self.assertFalse(list(self.store.run_dir.glob("ui/*/*/*/out/called")))


class TestPhaseConcurrencyE2E(unittest.TestCase):
    def test_pre_verify_merge_wait_avoids_repeat_csr_after_peer_merge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pce-prewait-") as td:
            tmp = Path(td)
            origin_bare, repo, csr_home = _create_git_env(tmp)
            queue_dir = tmp / "queue"
            phase_locks = PhaseLockManager(queue_dir)
            repo_id, err = resolve_repo_identity(repo)
            self.assertIsNone(err)
            assert repo_id is not None

            repo_cfg = _make_repo_cfg(repo, csr_home, queue_cfg=QueueConfig(pre_verify_merge_wait_sec=10))
            store, _intake, _state = _seed_run(repo, "run-b", title="Feature B")
            scm = _GitBackedSCM(origin_bare, tmp)
            runner = _StubRunner(_make_standard_handler("feature_b.txt", "from B\n"))

            # Run A holds merge lock in a child process, pushes a commit onto origin/main, then releases.
            ctx_mp = multiprocessing.get_context("spawn")
            ready_q: Any = ctx_mp.Queue()
            release_ev = ctx_mp.Event()
            holder = ctx_mp.Process(
                target=_child_hold_merge_lock,
                args=(str(queue_dir), repo_id, "run-a", "main", ready_q, release_ev),
            )
            holder.start()
            self.assertEqual(ready_q.get(timeout=5.0), "run-a")

            seen_verify_slots_during_wait: list[int] = []
            real_sleep = time.sleep
            pushed_peer_sha: list[str] = []

            def _sleep_and_release_peer(sec: float) -> None:
                # While B is waiting in PRE_VERIFY_MERGE_WAIT, verify 0 verify slots are held!
                st_disk = store.load_state()
                if st_disk.phase_wait and st_disk.phase_wait.kind == "PRE_VERIFY_MERGE_WAIT":
                    seen_verify_slots_during_wait.append(len(phase_locks.probe_verify_slots(2)))
                    if not pushed_peer_sha:
                        sha = _push_commit_to_origin_main(origin_bare, tmp, "peer_a.txt", "from A\n", "feat: peer A")
                        pushed_peer_sha.append(sha)
                        release_ev.set()
                        holder.join(timeout=5.0)
                real_sleep(min(sec, 0.02))

            try:
                engine = FactoryEngine(
                    store, repo_cfg, runner, scm,
                    sleep_fn=_sleep_and_release_peer,
                    queue_dir=queue_dir,
                    phase_locks=phase_locks,
                )
                final = engine.run_until_pause()
            finally:
                release_ev.set()
                holder.join(timeout=5.0)

            self.assertEqual(final.state, State.MERGED)
            self.assertEqual(runner.launch_count_for_stage("reviewing"), 1)
            self.assertTrue(seen_verify_slots_during_wait)
            self.assertTrue(all(c == 0 for c in seen_verify_slots_during_wait))
            m = final.concurrency_metrics
            self.assertTrue(m.pre_verify_merge_waited)
            self.assertTrue(m.pre_verify_merge_wait_completed)
            self.assertEqual(m.pre_verify_merge_wait_reason, "holder_released")
            self.assertEqual(m.auto_rebase_count, 1)
            self.assertEqual(m.baseline_reverify_count, 0)
            self.assertEqual(m.baseline_rereview_count, 0)
            self.assertIsNone(final.phase_wait)

    def test_pre_verify_merge_wait_timeout_disabled_no_active_holder_swap_and_no_rewait_on_resume(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pce-prewait-cases-") as td:
            tmp = Path(td)
            origin_bare, repo, csr_home = _create_git_env(tmp)
            queue_dir = tmp / "queue"
            phase_locks = PhaseLockManager(queue_dir)
            repo_id, _ = resolve_repo_identity(repo)
            assert repo_id is not None

            def _make_ctx(run_id: str, wait_sec: int, clock_ref: list[float], sleep_hook: Callable[[float], None]) -> tuple[StageContext, RunState, RunStore]:
                cfg = _make_repo_cfg(repo, csr_home, queue_cfg=QueueConfig(pre_verify_merge_wait_sec=wait_sec))
                st_store, intake, st = _seed_run(repo, run_id, state_val=State.VERIFYING)
                st.worktree_path = str(repo)
                st_store.save_state(st)
                ctx = StageContext(
                    store=st_store, repo_cfg=cfg, intake=intake,
                    runner=_StubRunner(lambda *_: {}), scm=_GitBackedSCM(origin_bare, tmp),
                    sleep_fn=sleep_hook, clock_fn=lambda: clock_ref[0], sync_skills_script=None,
                    dispatch_agent=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no agent")),
                    save_state=st_store.save_state, phase_locks=phase_locks,
                )
                return ctx, st, st_store

            # 1) Disabled (pre_verify_merge_wait_sec=0)
            clk = [100.0]
            ctx1, st1, _ = _make_ctx("run-disabled", 0, clk, lambda s: clk.__setitem__(0, clk[0] + s))
            r1 = run_pre_verify_merge_wait(ctx1, repo, "main", st1)
            self.assertFalse(r1.waited)
            self.assertEqual(r1.reason, "disabled")

            # 2) No active merge
            clk = [100.0]
            ctx2, st2, _ = _make_ctx("run-noactive", 30, clk, lambda s: clk.__setitem__(0, clk[0] + s))
            r2 = run_pre_verify_merge_wait(ctx2, repo, "main", st2)
            self.assertFalse(r2.waited)
            self.assertEqual(r2.reason, "no_active_merge")

            # 3) Timeout (does NOT escalate, persists completed=True, never re-waits on retry/resume)
            ctx_mp = multiprocessing.get_context("spawn")
            ready_q: Any = ctx_mp.Queue()
            release_ev = ctx_mp.Event()
            holder = ctx_mp.Process(
                target=_child_hold_merge_lock,
                args=(str(queue_dir), repo_id, "run-holder-1", "main", ready_q, release_ev),
            )
            holder.start()
            self.assertEqual(ready_q.get(timeout=5.0), "run-holder-1")
            try:
                clk = [0.0]
                ctx3, st3, store3 = _make_ctx("run-timeout", 5, clk, lambda s: clk.__setitem__(0, clk[0] + 3.0))
                r3 = run_pre_verify_merge_wait(ctx3, repo, "main", st3)
                self.assertTrue(r3.waited)
                self.assertEqual(r3.reason, "timeout")
                self.assertEqual(st3.state, State.VERIFYING)  # NEVER escalates
                self.assertTrue(st3.concurrency_metrics.pre_verify_merge_wait_completed)
                self.assertTrue(st3.concurrency_metrics.pre_verify_merge_waited)
                self.assertEqual(st3.concurrency_metrics.pre_verify_merge_wait_reason, "timeout")
                self.assertIsNone(st3.phase_wait)

                # Retry/resume with persisted state -> returns immediately without re-waiting!
                reloaded = store3.load_state()
                sleep_called = False

                def _fail_if_slept(_s: float) -> None:
                    nonlocal sleep_called
                    sleep_called = True

                ctx3.sleep_fn = _fail_if_slept
                r3_again = run_pre_verify_merge_wait(ctx3, repo, "main", reloaded)
                self.assertFalse(r3_again.waited)
                self.assertEqual(r3_again.reason, "already_completed")
                self.assertFalse(sleep_called)

                # 4) Holder swap -> exits immediately on holder_changed without renewing for new holder
                clk4 = [0.0]
                swapped = [False]
                holder2_ref: list[Any] = []
                release2_ev = ctx_mp.Event()

                def _swap_on_sleep(s: float) -> None:
                    clk4[0] += s
                    if not swapped[0]:
                        swapped[0] = True
                        release_ev.set()
                        holder.join(timeout=5.0)
                        q2: Any = ctx_mp.Queue()
                        h2 = ctx_mp.Process(
                            target=_child_hold_merge_lock,
                            args=(str(queue_dir), repo_id, "run-holder-2", "main", q2, release2_ev),
                        )
                        h2.start()
                        self.assertEqual(q2.get(timeout=5.0), "run-holder-2")
                        holder2_ref.append(h2)

                ctx4, st4, _ = _make_ctx("run-swap", 60, clk4, _swap_on_sleep)
                try:
                    r4 = run_pre_verify_merge_wait(ctx4, repo, "main", st4)
                finally:
                    release2_ev.set()
                    for h in holder2_ref:
                        h.join(timeout=5.0)
                self.assertTrue(r4.waited)
                self.assertEqual(r4.reason, "holder_changed")
                self.assertLess(clk4[0], 5.0)
            finally:
                release_ev.set()
                holder.join(timeout=5.0)

    def test_two_same_repo_prs_arrive_at_merging_second_sees_new_base_and_revalidates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pce-serial-merge-") as td:
            tmp = Path(td)
            origin_bare, repo, csr_home = _create_git_env(tmp)
            queue_dir = tmp / "queue"
            phase_locks = PhaseLockManager(queue_dir)
            repo_cfg = _make_repo_cfg(repo, csr_home, queue_cfg=QueueConfig(pre_verify_merge_wait_sec=0))
            scm = _GitBackedSCM(origin_bare, tmp)

            # Prepare PR A and PR B both at MERGING against the same initial origin/main
            def _prepare_at_merging(run_id: str, fname: str, text: str) -> tuple[RunStore, RunState]:
                store, _intake, state = _seed_run(repo, run_id, title=f"Feature {fname}")
                ws = git_ops.prepare_worktree(repo, run_id, f"feat-{run_id}", "main")
                (ws.worktree_path / fname).write_text(text, encoding="utf-8")
                git_ops.commit_changes(ws.worktree_path, "main", f"feat(demo): {fname}")
                git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)
                head = current_head_sha(ws.worktree_path)
                tree = current_head_tree(ws.worktree_path)
                pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, f"feat(demo): {fname}", "body")
                state.state = State.MERGING
                state.worktree_path = str(ws.worktree_path)
                state.branch = ws.branch
                state.created_worktree_by_factory = True
                state.pr_number = pr.number
                state.pr_url = pr.url
                state.head_sha = head
                state.last_verified_head_sha = head
                state.last_verified_tree_sha = tree
                state.last_review_head_sha = head
                state.last_review_merge_allowed = True
                store.save_state(state)
                return store, state

            store_a, _ = _prepare_at_merging("run-a", "a.txt", "alpha\n")
            store_b, st_b_init = _prepare_at_merging("run-b", "b.txt", "beta\n")
            old_b_head = st_b_init.head_sha

            # PR A merges first and updates origin/main
            eng_a = FactoryEngine(
                store_a, repo_cfg, _StubRunner(_make_standard_handler("a.txt", "alpha\n")), scm,
                sleep_fn=lambda _: None, queue_dir=queue_dir, phase_locks=phase_locks,
            )
            final_a = eng_a.run_until_pause()
            self.assertEqual(final_a.state, State.MERGED)

            # Even though PR B's SCM snapshot STILL reports stale merge_state_status="CLEAN",
            # fresh fetch_and_check_base_included inside hold_merge_lock detects PR A's merge!
            runner_b = _StubRunner(_make_standard_handler("b.txt", "beta\n"))
            merge_locks_observed_during_reverify: list[int] = []
            orig_reverify_cmd = repo_cfg.commands["verify"]

            eng_b = FactoryEngine(
                store_b, repo_cfg, runner_b, scm,
                sleep_fn=lambda _: None, queue_dir=queue_dir, phase_locks=phase_locks,
            )
            # Spy on CSR review launch to confirm merge lock is NOT held during REVERIFYING/REVIEWING
            orig_launch = runner_b.launch

            def _spy_launch(spec: AgentLaunchSpec) -> str:
                merge_locks_observed_during_reverify.append(len(phase_locks.probe_all_merge_locks()))
                return orig_launch(spec)

            runner_b.launch = _spy_launch  # type: ignore[method-assign]
            final_b = eng_b.run_until_pause()

            self.assertIsNotNone(orig_reverify_cmd)
            self.assertEqual(final_b.state, State.MERGED)
            self.assertNotEqual(final_b.head_sha, old_b_head)
            self.assertEqual(final_b.budgets.rebase_rounds, 1)
            self.assertEqual(runner_b.launch_count_for_stage("reviewing"), 1)
            self.assertEqual(merge_locks_observed_during_reverify, [0])
            mb = final_b.concurrency_metrics
            self.assertEqual(mb.auto_rebase_count, 1)
            self.assertEqual(mb.baseline_reverify_count, 1)
            self.assertEqual(mb.baseline_rereview_count, 1)
            self.assertFalse(mb.awaiting_baseline_rereview)
            # Merged with new HEAD, never old HEAD
            b_merges = [sha for num, sha in scm.merge_calls if num == final_b.pr_number]
            self.assertEqual(b_merges, [final_b.head_sha])

    def test_stale_behind_signal_refreshes_and_avoids_noop_rebase_and_budget_loss(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pce-stale-behind-") as td:
            tmp = Path(td)
            origin_bare, repo, csr_home = _create_git_env(tmp)
            queue_dir = tmp / "queue"
            phase_locks = PhaseLockManager(queue_dir)
            repo_cfg = _make_repo_cfg(repo, csr_home)

            def _setup(run_id: str, fname: str) -> tuple[RunStore, _GitBackedSCM, RunState]:
                scm = _GitBackedSCM(origin_bare, tmp)
                store, _intake, state = _seed_run(repo, run_id, title=f"Stale {run_id}")
                ws = git_ops.prepare_worktree(repo, run_id, f"br-{run_id}", "main")
                (ws.worktree_path / fname).write_text("ok\n", encoding="utf-8")
                git_ops.commit_changes(ws.worktree_path, "main", f"feat(demo): {fname}")
                git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)
                head, tree = current_head_sha(ws.worktree_path), current_head_tree(ws.worktree_path)
                pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, f"feat(demo): {fname}", "body")
                state.state = State.MERGING
                state.worktree_path = str(ws.worktree_path)
                state.branch = ws.branch
                state.created_worktree_by_factory = True
                state.pr_number, state.pr_url = pr.number, pr.url
                state.head_sha = state.last_verified_head_sha = state.last_review_head_sha = head
                state.last_verified_tree_sha = tree
                state.last_review_merge_allowed = True
                store.save_state(state)
                return store, scm, state

            # (a) First call reports BEHIND, refresh returns CLEAN -> merges with 0 rebase_rounds & 0 auto_rebase_count
            store_a, scm_a, _ = _setup("stale-clean", "s1.txt")
            scm_a.pr_status_hook = lambda pr, call_n: PRSnapshot(
                number=pr.number, url=pr.url, state=pr.state, head_sha=pr.head_sha,
                head_branch=pr.head_branch, base_branch=pr.base_branch,
                mergeable="MERGEABLE", merge_state_status=("BEHIND" if call_n == 1 else "CLEAN"),
            )
            sleeps_a: list[float] = []
            eng_a = FactoryEngine(
                store_a, repo_cfg, _StubRunner(lambda *_: {}), scm_a,
                sleep_fn=sleeps_a.append, queue_dir=queue_dir, phase_locks=phase_locks,
            )
            res_a = eng_a.run_until_pause()
            self.assertEqual(res_a.state, State.MERGED)
            self.assertEqual(res_a.budgets.rebase_rounds, 0)
            self.assertEqual(res_a.concurrency_metrics.auto_rebase_count, 0)
            self.assertEqual(sleeps_a, [1.0])

            # (b) Refresh remains BEHIND while base_included is True -> escalates MERGE_GATE_STALE_BEHIND
            # without rebasing or deducting rebase_rounds.
            store_b, scm_b, _ = _setup("stale-stuck", "s2.txt")
            # Advance local branch to include merged s1 so base_included is True
            ws_b = Path(store_b.load_state().worktree_path or "")
            _git(ws_b, "fetch", "origin", "main")
            _git(ws_b, "rebase", "origin/main")
            git_ops.push_branch(ws_b, store_b.load_state().branch or "", force_with_lease=True)
            st_b = store_b.load_state()
            st_b.head_sha = st_b.last_verified_head_sha = st_b.last_review_head_sha = current_head_sha(ws_b)
            st_b.last_verified_tree_sha = current_head_tree(ws_b)
            store_b.save_state(st_b)

            scm_b.pr_status_hook = lambda pr, _n: PRSnapshot(
                number=pr.number, url=pr.url, state=pr.state, head_sha=pr.head_sha,
                head_branch=pr.head_branch, base_branch=pr.base_branch,
                mergeable="MERGEABLE", merge_state_status="BEHIND",
            )
            sleeps_b: list[float] = []
            eng_b = FactoryEngine(
                store_b, repo_cfg, _StubRunner(lambda *_: {}), scm_b,
                sleep_fn=sleeps_b.append, queue_dir=queue_dir, phase_locks=phase_locks,
            )
            res_b = eng_b.run_until_pause()
            self.assertEqual(res_b.state, State.ESCALATED)
            assert res_b.escalation is not None
            self.assertEqual(res_b.escalation.code, "MERGE_GATE_STALE_BEHIND")
            self.assertEqual(res_b.budgets.rebase_rounds, 0)
            self.assertEqual(res_b.concurrency_metrics.auto_rebase_count, 0)
            self.assertEqual(sleeps_b, [1.0, 1.0])

    def test_verify_slot_shared_between_commit_and_verify_and_reverifying_and_released_during_csr_ci(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pce-vslot-") as td:
            tmp = Path(td)
            origin_bare, repo, csr_home = _create_git_env(tmp)
            queue_dir = tmp / "queue"
            phase_locks = PhaseLockManager(queue_dir)
            repo_id, _ = resolve_repo_identity(repo)
            assert repo_id is not None

            # Occupy both global verify slots in child processes
            ctx_mp = multiprocessing.get_context("spawn")
            q: Any = ctx_mp.Queue()
            rel_ev = ctx_mp.Event()
            p1 = ctx_mp.Process(target=_child_hold_verify_slot, args=(str(queue_dir), 2, "holder-1", repo_id, q, rel_ev))
            p2 = ctx_mp.Process(target=_child_hold_verify_slot, args=(str(queue_dir), 2, "holder-2", repo_id, q, rel_ev))
            p1.start()
            p2.start()
            self.assertEqual({q.get(timeout=5.0), q.get(timeout=5.0)}, {"holder-1", "holder-2"})

            repo_cfg = _make_repo_cfg(repo, csr_home, queue_cfg=QueueConfig(max_concurrent_verifications=2, pre_verify_merge_wait_sec=0))
            store, _intake, _state = _seed_run(repo, "run-vslot", title="Verify slot test")
            scm = _GitBackedSCM(origin_bare, tmp)
            runner = _StubRunner(_make_standard_handler("vslot.txt", "ok\n"))

            observed_wait_kind: list[str] = []
            slots_in_non_verify_stages: list[tuple[str, int, int]] = []
            real_sleep = time.sleep

            def _sleep_release(sec: float) -> None:
                st = store.load_state()
                if st.phase_wait and st.phase_wait.kind == "WAITING_VERIFY_SLOT":
                    observed_wait_kind.append(st.phase_wait.kind)
                    rel_ev.set()
                    p1.join(timeout=5.0)
                    p2.join(timeout=5.0)
                real_sleep(min(sec, 0.02))

            orig_launch = runner.launch

            def _spy_launch(spec: AgentLaunchSpec) -> str:
                own_v = sum(
                    1 for e in phase_locks.probe_verify_slots(2) if e.get("run_id") == "run-vslot"
                )
                own_m = sum(
                    1 for e in phase_locks.probe_all_merge_locks() if e.get("run_id") == "run-vslot"
                )
                slots_in_non_verify_stages.append((spec.labels["factory_stage"], own_v, own_m))
                return orig_launch(spec)

            runner.launch = _spy_launch  # type: ignore[method-assign]
            try:
                eng = FactoryEngine(
                    store, repo_cfg, runner, scm,
                    sleep_fn=_sleep_release, queue_dir=queue_dir, phase_locks=phase_locks,
                )
                final = eng.run_until_pause()
            finally:
                rel_ev.set()
                p1.join(timeout=5.0)
                p2.join(timeout=5.0)

            self.assertEqual(final.state, State.MERGED)
            self.assertIn("WAITING_VERIFY_SLOT", observed_wait_kind)
            self.assertEqual(final.budgets.dev_fix_rounds, 0)
            self.assertEqual(final.budgets.review_rounds, 0)
            # AUDIT_AND_WIKI, PLANNING, IMPLEMENTING, REVIEWING hold 0 verify slots and 0 merge locks
            self.assertTrue(slots_in_non_verify_stages)
            for stage_name, v_cnt, m_cnt in slots_in_non_verify_stages:
                if stage_name in {"verifying_audit", "reviewing", "resolving"}:
                    self.assertEqual((v_cnt, m_cnt), (0, 0), f"Stage {stage_name} held locks!")

    def test_conflict_dispatches_zero_csr_and_metrics_dedup_across_resume_and_git_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pce-metrics-") as td:
            tmp = Path(td)
            origin_bare, repo, csr_home = _create_git_env(tmp)
            queue_dir = tmp / "queue"
            phase_locks = PhaseLockManager(queue_dir)
            repo_cfg = _make_repo_cfg(repo, csr_home, queue_cfg=QueueConfig(pre_verify_merge_wait_sec=0))

            # 1) Pre-verify conflict: 0 CSR dispatched, conflict_escalation_count == 1
            store_c, _intake_c, _ = _seed_run(repo, "run-conflict", title="Conflict test")
            scm_c = _GitBackedSCM(origin_bare, tmp)
            # Advance origin/main on shared.txt AFTER worktree creation? Use runner hook on implementing!
            pushed = [False]

            def _conflict_handler(spec: AgentLaunchSpec, res_p: Path, aid: str) -> dict[str, Any]:
                del res_p, aid
                stage = spec.labels["factory_stage"]
                wt = Path(spec.cwd)
                if stage == "planning":
                    return {"status": "passed", "summary": "plan", "commit_message": "feat(demo): conflict"}
                if stage == "implementing":
                    (wt / "shared.txt").write_text("my-side\n", encoding="utf-8")
                    if not pushed[0]:
                        pushed[0] = True
                        _push_commit_to_origin_main(origin_bare, tmp, "shared.txt", "peer-side\n", "feat: peer conflict")
                    return {"status": "passed", "summary": "impl", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "summary": "audit", "commit_message": "feat(demo): conflict"}
                raise AssertionError(f"Unexpected stage {stage} (CSR must not be dispatched!)")

            runner_c = _StubRunner(_conflict_handler)
            prev_dev_rounds = repo_cfg.budgets.max_dev_fix_rounds
            repo_cfg.budgets.max_dev_fix_rounds = 0
            try:
                eng_c = FactoryEngine(
                    store_c, repo_cfg, runner_c, scm_c,
                    sleep_fn=lambda _: None, queue_dir=queue_dir, phase_locks=phase_locks,
                )
                esc_c = eng_c.run_until_pause()
            finally:
                repo_cfg.budgets.max_dev_fix_rounds = prev_dev_rounds
            self.assertEqual(esc_c.state, State.ESCALATED)
            assert esc_c.escalation is not None
            self.assertEqual(esc_c.escalation.code, "BUDGET_EXHAUSTED")
            self.assertEqual(runner_c.launch_count_for_stage("reviewing"), 0)
            self.assertEqual(esc_c.concurrency_metrics.conflict_escalation_count, 1)
            self.assertEqual(esc_c.concurrency_metrics.auto_rebase_count, 0)

            # 2) GitError during MERGING rebase -> MERGE_REBASE_FAILED, NOT counted as conflict or rebase_rounds
            store_g, intake_g, st_g = _seed_run(repo, "run-giterr", state_val=State.MERGING)
            ws_g = git_ops.prepare_worktree(repo, "run-giterr", "br-giterr", "main")
            (ws_g.worktree_path / "g.txt").write_text("g\n", encoding="utf-8")
            git_ops.commit_changes(ws_g.worktree_path, "main", "feat(demo): g")
            git_ops.push_branch(ws_g.worktree_path, ws_g.branch, force_with_lease=False)
            head_g, tree_g = current_head_sha(ws_g.worktree_path), current_head_tree(ws_g.worktree_path)
            scm_g = _GitBackedSCM(origin_bare, tmp)
            pr_g = scm_g.create_or_update_pr(ws_g.worktree_path, "main", ws_g.branch, "feat(demo): g", "body")
            _push_commit_to_origin_main(origin_bare, tmp, "other.txt", "peer\n", "feat: peer advance")
            st_g.worktree_path, st_g.branch = str(ws_g.worktree_path), ws_g.branch
            st_g.pr_number, st_g.pr_url = pr_g.number, pr_g.url
            st_g.head_sha = st_g.last_verified_head_sha = st_g.last_review_head_sha = head_g
            st_g.last_verified_tree_sha = tree_g
            st_g.last_review_merge_allowed = True
            store_g.save_state(st_g)
            ctx_g = StageContext(
                store=store_g, repo_cfg=repo_cfg, intake=intake_g,
                runner=_StubRunner(lambda *_: {}), scm=scm_g,
                sleep_fn=lambda _: None, clock_fn=time.monotonic, sync_skills_script=None,
                dispatch_agent=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no agent")),
                save_state=store_g.save_state, phase_locks=phase_locks,
            )
            with mock.patch("factory.engine_stages.git_ops.rebase_onto_base", side_effect=git_ops.GitError("network down")):
                res_g = handle_merging(ctx_g, st_g)
            self.assertEqual(res_g.state, State.ESCALATED)
            assert res_g.escalation is not None
            self.assertEqual(res_g.escalation.code, "MERGE_REBASE_FAILED")
            self.assertEqual(res_g.budgets.rebase_rounds, 0)
            self.assertEqual(res_g.concurrency_metrics.conflict_escalation_count, 0)
            self.assertEqual(res_g.concurrency_metrics.auto_rebase_count, 0)

            # 3) Metric dedup & no-op guard (RF-5)
            st_m = RunState(run_id="run-m", repo_name="demo", state=State.MERGING, queued_at="2026-12-29T00:00:00Z")
            # No-op rebase (same SHA) never increments
            self.assertFalse(record_auto_rebase(st_m, old_sha="aaa", new_sha="aaa", kind="pre_verify"))
            self.assertEqual(st_m.concurrency_metrics.auto_rebase_count, 0)
            # Duplicate events never double-count across crash/resume
            self.assertTrue(record_auto_rebase(st_m, old_sha="aaa", new_sha="bbb", kind="pre_verify"))
            self.assertFalse(record_auto_rebase(st_m, old_sha="aaa", new_sha="bbb", kind="pre_verify"))
            self.assertEqual(st_m.concurrency_metrics.auto_rebase_count, 1)

            self.assertTrue(record_baseline_reverify(st_m, head_sha="bbb"))
            self.assertFalse(record_baseline_reverify(st_m, head_sha="bbb"))
            self.assertEqual(st_m.concurrency_metrics.baseline_reverify_count, 1)

            st_m.concurrency_metrics.awaiting_baseline_rereview = True
            self.assertTrue(record_baseline_rereview(st_m, head_sha="bbb"))
            self.assertFalse(record_baseline_rereview(st_m, head_sha="bbb"))
            self.assertEqual(st_m.concurrency_metrics.baseline_rereview_count, 1)
            self.assertFalse(st_m.concurrency_metrics.awaiting_baseline_rereview)

            self.assertTrue(record_conflict_escalation(st_m, key="merging_pr:1:bbb"))
            self.assertFalse(record_conflict_escalation(st_m, key="merging_pr:1:bbb"))
            self.assertEqual(st_m.concurrency_metrics.conflict_escalation_count, 1)

            record_queued_wait(st_m, now_iso="2026-12-29T00:01:30Z")
            record_queued_wait(st_m, now_iso="2026-12-29T00:05:00Z")
            self.assertAlmostEqual(st_m.concurrency_metrics.queued_wait_sec, 90.0, places=3)

            # 4) Agent reconnect in REVIEWING never increments baseline_rereview_count
            store_r, _intake_r, st_r = _seed_run(repo, "run-reconnect", state_val=State.REVIEWING)
            ws_r = git_ops.prepare_worktree(repo, "run-reconnect", "br-reconnect", "main")
            (ws_r.worktree_path / "r.txt").write_text("r\n", encoding="utf-8")
            git_ops.commit_changes(ws_r.worktree_path, "main", "feat(demo): r")
            head_r = current_head_sha(ws_r.worktree_path)
            res_json_p = store_r.results_dir / "reviewing-r1.json"
            res_json_p.parent.mkdir(parents=True, exist_ok=True)
            res_json_p.write_text(json.dumps(_write_passing_csr(store_r.results_dir, head_r, "r1")), encoding="utf-8")
            st_r.worktree_path, st_r.branch, st_r.head_sha = str(ws_r.worktree_path), ws_r.branch, head_r
            st_r.concurrency_metrics.awaiting_baseline_rereview = True
            st_r.active_agent = ActiveAgentRef(
                agent_id="agt-existing", state=State.REVIEWING, substep=None, round_num=1,
                provider="codex", result_path=str(res_json_p), launched_at="2026-12-29T00:00:00Z",
            )
            store_r.save_state(st_r)
            runner_r = _StubRunner(lambda *_: (_ for _ in ()).throw(AssertionError("must reconnect, not launch")))
            runner_r.agents["agt-existing"] = AgentStatus(agent_id="agt-existing", status="idle", exit_code=0)
            eng_r = FactoryEngine(
                store_r, repo_cfg, runner_r, _GitBackedSCM(origin_bare, tmp),
                sleep_fn=lambda _: None, queue_dir=queue_dir, phase_locks=phase_locks,
            )
            next_r = eng_r._handle_reviewing(store_r.load_intake(), store_r.load_state())
            self.assertEqual(next_r.state, State.CI_WAITING)
            self.assertEqual(next_r.concurrency_metrics.baseline_rereview_count, 0)

    def test_phase_wait_switch_and_recovery(self) -> None:
        from contextlib import ExitStack
        from types import SimpleNamespace

        from factory.operation_locks import acquire_operation

        with tempfile.TemporaryDirectory() as td, ExitStack() as blockers:
            repo = Path(td)
            store, _, state = _seed_run(repo, "waiting", state_val=State.VERIFYING)
            before = state.budgets.to_dict()
            mgr = PhaseLockManager(repo / "queue")
            queue = QueueConfig(concurrency_group="heavy-web", max_concurrent_verifications=1)
            now = 0
            waits = []

            def block(run_id):
                blockers.enter_context(acquire_operation(
                    mgr, group="heavy-web", operation="workspace_setup", run_id=run_id,
                    repo_name="other", repo_identity="other", max_slots=1,
                    on_wait=lambda *_: self.fail("unexpected contention"), sleep_fn=time.sleep,
                ))

            def advance(_):
                nonlocal now
                waits.append(store.load_state().phase_wait)
                blockers.close()
                if now == 0:
                    block("B")
                    now = 1
                elif now == 1:
                    blockers.enter_context(mgr.acquire_verify_slot(
                        1, run_id="C", repo_name="other", repo_identity="other",
                    ))
                    now = 2
                elif now == 2:
                    now = 5
                else:
                    self.fail("unexpected extra wait")

            ctx = SimpleNamespace(
                phase_locks=mgr, repo_cfg=RepoConfig("demo", td, queue=queue),
                clock_fn=lambda: now, sleep_fn=advance, save_state=store.save_state,
            )
            block("A")
            with (
                mock.patch.object(engine_concurrency, "_utc_now_iso", side_effect=lambda: str(now)),
                engine_concurrency.hold_operation(ctx, repo, state, "verify") as fds,
            ):
                self.assertEqual(len(fds), 2)
                self.assertIsNone(store.load_state().phase_wait)
            first, pw, slot = waits
            self.assertEqual(first.holders, ["A"])
            self.assertEqual((pw.kind, pw.group, pw.operation, pw.holders),
                             ("WAITING_GROUP_LOCK", "heavy-web", "verify", ["B"]))
            self.assertEqual((first.started_at, pw.started_at, slot.started_at), ("0", "0", "2"))
            self.assertEqual((pw.resource_key, slot.resource_key), ("heavy-web", "verify_slot"))
            self.assertEqual((slot.kind, slot.holders), ("WAITING_VERIFY_SLOT", ["C"]))
            saved = store.load_state()
            m = saved.concurrency_metrics
            self.assertEqual((m.group_lock_wait_sec, m.verify_slot_wait_sec, m.queued_wait_sec), (2, 3, 0))
            self.assertEqual(saved.state, State.VERIFYING)
            self.assertEqual(saved.budgets.to_dict(), before)
            self.assertIsNone(state.phase_wait)

            def interrupt(_):
                nonlocal now
                now += 4
                raise KeyboardInterrupt

            block("A")
            ctx.sleep_fn = interrupt
            with self.assertRaises(KeyboardInterrupt), engine_concurrency.hold_operation(ctx, repo, state, "ui_evidence"):
                self.fail("blocked")
            self.assertIsNone(store.load_state().phase_wait)
            self.assertEqual(store.load_state().concurrency_metrics.group_lock_wait_sec, 6)
            writes = []

            def fail_on_holder_change(st):
                nonlocal now
                writes.append(st.phase_wait.holders if st.phase_wait else None)
                if st.phase_wait and st.phase_wait.holders == ["B"]:
                    now += 1
                    raise OSError("save interrupted")
                store.save_state(st)

            def repeat_then_replace(_):
                nonlocal now
                now += 1
                if now == 11:
                    blockers.close()
                    block("B")
                elif now > 11:
                    self.fail("missing holder change")

            ctx.save_state = fail_on_holder_change
            ctx.sleep_fn = repeat_then_replace
            with self.assertRaises(OSError), engine_concurrency.hold_operation(ctx, repo, state, "verify"):
                self.fail("blocked")
            self.assertEqual(writes, [["A"], ["B"], None])
            self.assertIsNone(store.load_state().phase_wait)
            self.assertEqual(store.load_state().concurrency_metrics.group_lock_wait_sec, 9)
            ctx.phase_locks = None
            with self.assertRaises(ValueError), engine_concurrency.hold_operation(ctx, repo, state, "verify"):
                self.fail("unprotected")

    def test_resume_settles_legacy_slot_before_first_step(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            store, _, state = _seed_run(repo, "resume", state_val=State.VERIFYING)
            state.phase_wait = PhaseWaitState("WAITING_VERIFY_SLOT", "2026-12-29T10:00:00Z")
            store.save_state(state)
            eng = FactoryEngine(store, RepoConfig("demo", td), _StubRunner(lambda *_: {}),
                                _GitBackedSCM(repo, repo), queue_dir=repo / "queue")
            with (
                mock.patch("factory.engine._utc_now_iso", return_value="2026-12-29T10:00:05Z"),
                mock.patch.object(eng, "_step", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                eng.run_until_pause()
            saved = store.load_state()
            self.assertIsNone(saved.phase_wait)
            self.assertEqual(saved.concurrency_metrics.verify_slot_wait_sec, 5)

    def test_abort_while_waiting_for_verify_slot_or_merge_lock_releases_cleanly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pce-abort-") as td:
            tmp = Path(td)
            origin_bare, repo, csr_home = _create_git_env(tmp)
            queue_dir = tmp / "queue"
            phase_locks = PhaseLockManager(queue_dir)
            repo_id, _ = resolve_repo_identity(repo)
            assert repo_id is not None

            repo_cfg = _make_repo_cfg(repo, csr_home, queue_cfg=QueueConfig(max_concurrent_verifications=1))
            store, intake, st = _seed_run(repo, "run-abort-wait", state_val=State.VERIFYING)
            st.worktree_path = str(repo)
            store.save_state(st)

            # Hold the single verify slot in a child process
            ctx_mp = multiprocessing.get_context("spawn")
            q: Any = ctx_mp.Queue()
            rel_ev = ctx_mp.Event()
            holder = ctx_mp.Process(
                target=_child_hold_verify_slot, args=(str(queue_dir), 1, "holder-1", repo_id, q, rel_ev)
            )
            holder.start()
            self.assertEqual(q.get(timeout=5.0), "holder-1")

            def _interrupt_on_sleep(_sec: float) -> None:
                raise KeyboardInterrupt("aborted while waiting")

            ctx = StageContext(
                store=store, repo_cfg=repo_cfg, intake=intake,
                runner=_StubRunner(lambda *_: {}), scm=_GitBackedSCM(origin_bare, tmp),
                sleep_fn=_interrupt_on_sleep, clock_fn=time.monotonic, sync_skills_script=None,
                dispatch_agent=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no agent")),
                save_state=store.save_state, phase_locks=phase_locks,
            )
            try:
                with self.assertRaises(KeyboardInterrupt), hold_verify_slot(ctx, repo, st):
                    pass
            finally:
                rel_ev.set()
                holder.join(timeout=5.0)

            self.assertIsNone(st.phase_wait)
            self.assertEqual(phase_locks.probe_verify_slots(1), [])

            # Also verify FactoryEngine.abort clears phase_wait and transitions to ABORTED
            st_abort = store.load_state()
            st_abort.phase_wait = PhaseWaitState("WAITING_GROUP_LOCK", "2026-12-29T10:00:00Z")
            store.save_state(st_abort)
            eng = FactoryEngine(
                store, repo_cfg, _StubRunner(lambda *_: {}), _GitBackedSCM(origin_bare, tmp),
                queue_dir=queue_dir, phase_locks=phase_locks,
            )
            with mock.patch("factory.engine_cleanup._utc_now_iso", return_value="2026-12-29T10:00:03Z"):
                aborted = eng.abort("user requested abort")
            self.assertEqual(aborted.concurrency_metrics.group_lock_wait_sec, 3)
            self.assertEqual(aborted.state, State.ABORTED)
            self.assertIsNone(aborted.phase_wait)
            self.assertEqual(phase_locks.probe_verify_slots(1), [])
            self.assertEqual(phase_locks.probe_all_merge_locks(), [])

    def test_merging_behind_refresh_revalidates_base_branch_draft_and_head_sha(self) -> None:
        from dataclasses import replace

        for case, mutator, expected_code in (
            ("base_changed", lambda pr: replace(pr, base_branch="release", merge_state_status="CLEAN"), "MERGE_GATE_BASE_MISMATCH"),
            ("draft_changed", lambda pr: replace(pr, is_draft=True, merge_state_status="CLEAN"), "MERGE_GATE_PR_DRAFT"),
            ("head_changed", lambda pr: replace(pr, head_sha="f" * 40, merge_state_status="CLEAN"), "MERGE_GATE_SHA_MISMATCH"),
        ):
            with (
                self.subTest(case=case),
                tempfile.TemporaryDirectory(prefix=f"factory-pce-refresh-{case}-") as td,
            ):
                tmp = Path(td)
                origin_bare, repo, csr_home = _create_git_env(tmp)
                queue_dir = tmp / "queue"
                phase_locks = PhaseLockManager(queue_dir)
                repo_cfg = _make_repo_cfg(repo, csr_home)
                store, intake, st = _seed_run(repo, f"run-ref-{case}", state_val=State.MERGING)
                ws = git_ops.prepare_worktree(repo, f"run-ref-{case}", f"br-{case}", "main")
                (ws.worktree_path / "f.txt").write_text("ok\n", encoding="utf-8")
                git_ops.commit_changes(ws.worktree_path, "main", "feat(demo): ok")
                git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)
                head, tree = current_head_sha(ws.worktree_path), current_head_tree(ws.worktree_path)

                scm = _GitBackedSCM(origin_bare, tmp)
                pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, "feat(demo): ok", "body")
                calls = [0]
                orig_get = scm.get_pr_status

                def _hook_get_pr(repo_root: Path, pr_num: int, _orig: Any = orig_get, _mut: Any = mutator, _c: list[int] = calls) -> PRSnapshot:
                    _c[0] += 1
                    snap = _orig(repo_root, pr_num)
                    if _c[0] == 1:
                        return replace(snap, merge_state_status="BEHIND")
                    return _mut(snap)

                scm.get_pr_status = _hook_get_pr  # type: ignore[method-assign]
                st.worktree_path, st.branch = str(ws.worktree_path), ws.branch
                st.pr_number, st.pr_url = pr.number, pr.url
                st.head_sha = st.last_verified_head_sha = st.last_review_head_sha = head
                st.last_verified_tree_sha = tree
                st.last_review_merge_allowed = True
                store.save_state(st)

                ctx = StageContext(
                    store=store, repo_cfg=repo_cfg, intake=intake,
                    runner=_StubRunner(lambda *_: {}), scm=scm,
                    sleep_fn=lambda _: None, clock_fn=time.monotonic, sync_skills_script=None,
                    dispatch_agent=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no agent")),
                    save_state=store.save_state, phase_locks=phase_locks,
                )
                res = handle_merging(ctx, st)
                self.assertEqual(res.state, State.ESCALATED)
                assert res.escalation is not None
                self.assertEqual(res.escalation.code, expected_code)


if __name__ == "__main__":
    unittest.main()
