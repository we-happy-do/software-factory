"""End-to-end orchestration tests for L4 FactoryEngine (with real temp Git repos)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

from factory import engine_helpers, git_ops
from factory.engine import FactoryEngine
from factory.engine_stages import StageContext, handle_reverifying, handle_verifying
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
    RepoConfig,
    RunnerConfig,
    RunState,
    TargetRepoRef,
    UIEvidenceConfig,
    UploadedAsset,
)
from factory.queue_scheduler import park_resumed_in_queue
from factory.runner.base import RunnerError
from factory.scm.base import SCMError
from factory.scm.github import EvidenceUploadError
from factory.states import ReverifyOrigin, State, VerifySubstep
from factory.store import RunStore

_MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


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


class StubRunner:
    """Deterministic in-memory AgentRunner for E2E engine tests."""

    def __init__(
        self,
        handler: Callable[[AgentLaunchSpec, Path, str], dict[str, Any] | str | None],
    ) -> None:
        self.handler = handler
        self.launches: list[tuple[str, AgentLaunchSpec]] = []
        self.stopped: list[str] = []
        self.archived: list[str] = []
        self.agents: dict[str, AgentStatus] = {}
        self.agent_logs: dict[str, str] = {}
        self.wait_hooks: dict[str, Callable[[], AgentStatus]] = {}
        self.wait_calls: list[tuple[str, int]] = []
        self.sent_messages: list[tuple[str, str, str]] = []
        self.send_error: Exception | None = None
        self.send_hook: Callable[[str, str, str], None] | None = None
        self._seq = 0

    def launch(self, spec: AgentLaunchSpec) -> str:
        self._seq += 1
        agent_id = f"stub-agent-{self._seq}"
        self.launches.append((agent_id, spec))
        result_path = _extract_result_path(spec.prompt)
        outcome = self.handler(spec, result_path, agent_id)
        if outcome == "timeout":
            self.agents[agent_id] = AgentStatus(agent_id=agent_id, status="timeout")
            self.agent_logs[agent_id] = f"[timeout] agent {agent_id} exceeded deadline"
        elif outcome == "missing_result":
            self.agents[agent_id] = AgentStatus(agent_id=agent_id, status="idle", exit_code=0)
            self.agent_logs[agent_id] = f"[logs] agent {agent_id} exited without writing result"
        elif isinstance(outcome, dict):
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding="utf-8")
            self.agents[agent_id] = AgentStatus(agent_id=agent_id, status="idle", exit_code=0)
            self.agent_logs[agent_id] = f"[ok] agent {agent_id} wrote {result_path.name}"
        else:
            self.agents[agent_id] = AgentStatus(agent_id=agent_id, status="idle", exit_code=0)
            self.agent_logs[agent_id] = f"[ok] agent {agent_id} settled"
        return agent_id

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        self.wait_calls.append((agent_id, timeout_sec))
        if agent_id in self.wait_hooks:
            status = self.wait_hooks.pop(agent_id)()
            self.agents[agent_id] = status
            return status
        return self.agents[agent_id]

    def inspect(self, agent_id: str) -> AgentStatus:
        return self.agents[agent_id]

    def logs(self, agent_id: str, tail: int = 40) -> str:
        del tail
        return self.agent_logs.get(agent_id, f"[stub logs for {agent_id}]")

    def stop(self, agent_id: str) -> None:
        self.stopped.append(agent_id)
        self.agents[agent_id] = AgentStatus(agent_id=agent_id, status="stopped")

    def archive(self, agent_id: str) -> None:
        self.archived.append(agent_id)

    def send_message(self, agent_id: str, message: str, *, behavior: str = "queue") -> None:
        self.sent_messages.append((agent_id, message, behavior))
        if self.send_hook is not None:
            self.send_hook(agent_id, message, behavior)
        if self.send_error is not None:
            raise self.send_error

    def launch_count_for_stage(self, stage_label: str) -> int:
        return sum(1 for _, spec in self.launches if spec.labels.get("factory_stage") == stage_label)


class StubSCM:
    """Deterministic SCMAdapter wired against a real temp bare Git origin."""

    def __init__(self, origin_bare: Path) -> None:
        self.origin_bare = origin_bare
        self.prs: dict[int, PRSnapshot] = {}
        self.pr_create_calls = 0
        self.pr_update_calls = 0
        self.pr_status_calls = 0
        self.ci_success_seen = False
        self.behind_wait_for_ci_success = False
        self.pr_status_hook: Callable[[PRSnapshot, int], PRSnapshot] | None = None
        self.gist_uploads: list[tuple[str | None, list[str]]] = []
        self.ci_queue: list[Callable[[str], CIStatus]] = []
        self.behind_once_hook: Callable[[], None] | None = None
        self.upload_error_once: Exception | None = None
        self.merged_calls: list[tuple[int, str, bool]] = []
        self._next_pr = 100
        self._gist_seq = 0
        self._gist_commit_seq = 0

    def _remote_branch_sha(self, branch: str) -> str:
        return _git(self.origin_bare, "rev-parse", f"refs/heads/{branch}")

    def find_open_pr(self, repo_root: Path, head_branch: str) -> PRSnapshot | None:
        del repo_root
        for pr in self.prs.values():
            if pr.head_branch == head_branch and pr.state == "OPEN":
                return pr
        return None

    def create_or_update_pr(
        self,
        repo_root: Path,
        base_branch: str,
        head_branch: str,
        title: str,
        body: str,
    ) -> PRSnapshot:
        del repo_root
        head_sha = self._remote_branch_sha(head_branch)
        existing = self.find_open_pr(self.origin_bare, head_branch)
        if existing is not None:
            self.pr_update_calls += 1
            updated = PRSnapshot(
                number=existing.number,
                url=existing.url,
                state="OPEN",
                head_sha=head_sha,
                head_branch=head_branch,
                base_branch=base_branch,
                is_draft=False,
                mergeable="MERGEABLE",
                merge_state_status="CLEAN",
                title=title,
                body=body,
            )
            self.prs[existing.number] = updated
            return updated

        self.pr_create_calls += 1
        self._next_pr += 1
        num = self._next_pr
        pr = PRSnapshot(
            number=num,
            url=f"https://github.com/example/demo/pull/{num}",
            state="OPEN",
            head_sha=head_sha,
            head_branch=head_branch,
            base_branch=base_branch,
            is_draft=False,
            mergeable="MERGEABLE",
            merge_state_status="CLEAN",
            title=title,
            body=body,
        )
        self.prs[num] = pr
        return pr

    def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
        del repo_root
        self.pr_status_calls += 1
        pr = self.prs[pr_number]
        if pr.state == "OPEN":
            head_sha = self._remote_branch_sha(pr.head_branch)
            if self.behind_once_hook is not None and (
                not self.behind_wait_for_ci_success or self.ci_success_seen
            ):
                hook = self.behind_once_hook
                self.behind_once_hook = None
                hook()
                pr = PRSnapshot(
                    number=pr.number,
                    url=pr.url,
                    state=pr.state,
                    head_sha=head_sha,
                    head_branch=pr.head_branch,
                    base_branch=pr.base_branch,
                    is_draft=pr.is_draft,
                    mergeable="MERGEABLE",
                    merge_state_status="BEHIND",
                    title=pr.title,
                    body=pr.body,
                )
            else:
                pr = PRSnapshot(
                    number=pr.number,
                    url=pr.url,
                    state=pr.state,
                    head_sha=head_sha,
                    head_branch=pr.head_branch,
                    base_branch=pr.base_branch,
                    is_draft=pr.is_draft,
                    mergeable=pr.mergeable,
                    merge_state_status="CLEAN",
                    title=pr.title,
                    body=pr.body,
                )
            self.prs[pr_number] = pr
        if self.pr_status_hook is not None:
            pr = self.pr_status_hook(pr, self.pr_status_calls)
        return pr

    def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> CIStatus:
        del repo_root, pr_number
        if self.ci_queue:
            ci = self.ci_queue.pop(0)(head_sha)
        else:
            ci = CIStatus(
                head_sha=head_sha,
                state="SUCCESS",
                total_checks=2,
                passed_checks=2,
                summary="All 2 checks passed",
            )
        if ci.state.strip().upper() == "SUCCESS":
            self.ci_success_seen = True
        return ci

    def upload_evidence(
        self,
        png_paths: list[Path],
        gist_id: str | None = None,
        description: str = "",
    ) -> tuple[str, list[UploadedAsset]]:
        del description
        if self.upload_error_once is not None:
            err = self.upload_error_once
            self.upload_error_once = None
            raise err
        self.gist_uploads.append((gist_id, [p.name for p in png_paths]))
        if not gist_id:
            self._gist_seq += 1
            gist_id = f"gist-{self._gist_seq:04d}"
        self._gist_commit_seq += 1
        sha = f"{self._gist_commit_seq:040x}"
        assets = [
            UploadedAsset(
                filename=p.name,
                raw_url=f"https://gist.githubusercontent.com/tester/{gist_id}/raw/{sha}/{p.name}",
                commit_sha=sha,
                gist_id=gist_id,
            )
            for p in png_paths
        ]
        return gist_id, assets

    def merge_pr(
        self,
        repo_root: Path,
        pr_number: int,
        method: str,
        delete_branch: bool,
        expected_head_sha: str | None = None,
    ) -> str:
        del repo_root
        self.merged_calls.append((pr_number, method, delete_branch, expected_head_sha))
        pr = self.prs[pr_number]
        head_sha = self._remote_branch_sha(pr.head_branch)
        if expected_head_sha is not None and head_sha != expected_head_sha:
            raise SCMError(
                f"Head SHA mismatch: expected {expected_head_sha}, actual {head_sha}",
                code="PR_MERGE_FAILED",
            )
        self.prs[pr_number] = PRSnapshot(
            number=pr.number,
            url=pr.url,
            state="MERGED",
            head_sha=head_sha,
            head_branch=pr.head_branch,
            base_branch=pr.base_branch,
            is_draft=False,
            mergeable="UNKNOWN",
            merge_state_status="CLEAN",
            title=pr.title,
            body=pr.body,
        )
        return head_sha


def _create_temp_git_env(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a real bare origin, a target repo clone with mock scripts, and a mock CSR dir."""
    origin_bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin_bare)], check=True, capture_output=True)

    target_repo = tmp_path / "target-repo"
    subprocess.run(["git", "clone", str(origin_bare), str(target_repo)], check=True, capture_output=True)
    _git(target_repo, "config", "user.name", "Factory Test")
    _git(target_repo, "config", "user.email", "factory-test@example.com")

    (target_repo / ".gitignore").write_text("test-results/\n.setup-done\n", encoding="utf-8")
    (target_repo / ".env.example").write_text("DEMO_MODE=test\n", encoding="utf-8")
    (target_repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    (target_repo / "tests" / "arch").mkdir(parents=True, exist_ok=True)
    (target_repo / "tests" / "arch" / "ratchet-baseline.json").write_text(
        '{"defaultMaxSourceLines": 500}\n', encoding="utf-8"
    )
    (target_repo / "src" / "ui").mkdir(parents=True, exist_ok=True)
    (target_repo / "src" / "ui" / "toolbar.tsx").write_text("export const Toolbar = () => 'v0';\n", encoding="utf-8")

    # Mock verify script: fails if `.fail-verify` exists in worktree; otherwise writes verify-pass-tree stamp.
    _write_exec(
        target_repo / "scripts" / "verify.py",
        """#!/usr/bin/env python3
import os, subprocess, sys
from pathlib import Path
if os.environ.get("DEMO_MODE") != "test":
    print("missing DEMO_MODE from .env.example", file=sys.stderr)
    sys.exit(2)
if Path(".fail-verify").exists():
    print("mock verify failure: failing test_toolbar_edge_case", file=sys.stderr)
    sys.exit(1)
tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], text=True).strip()
stamp = Path(subprocess.check_output(["git", "rev-parse", "--git-path", "verify-pass-tree"], text=True).strip())
stamp.write_text(tree + "\\n", encoding="utf-8")
print(f"verify passed and stamped {tree}")
""",
    )
    _write_exec(
        target_repo / "scripts" / "wiki_check.py",
        "#!/usr/bin/env python3\nprint('wiki ok')\n",
    )
    _write_exec(
        target_repo / "scripts" / "pr_docs_check.py",
        "#!/usr/bin/env python3\nprint('pr docs ok')\n",
    )
    _write_exec(
        target_repo / "scripts" / "ui_evidence.py",
        f"""#!/usr/bin/env python3
from pathlib import Path
out = Path("test-results/evidence")
out.mkdir(parents=True, exist_ok=True)
data = {_MINIMAL_PNG!r}
(out / "toolbar-1280x800.png").write_bytes(data)
(out / "toolbar-1920x1080.png").write_bytes(data)
print("captured 2 png screenshots")
""",
    )

    _git(target_repo, "add", "-A")
    _git(target_repo, "commit", "-m", "chore: initial repo")
    _git(target_repo, "push", "-u", "origin", "main")

    # Mock CSR home supporting `python3 -m core.cli resolve-comments ...`
    csr_home = tmp_path / "mock-csr"
    (csr_home / "core").mkdir(parents=True, exist_ok=True)
    (csr_home / "core" / "__init__.py").write_text("", encoding="utf-8")
    (csr_home / "core" / "cli.py").write_text(
        """import json, sys
from pathlib import Path
args = sys.argv[1:]
assert args and args[0] == "resolve-comments", f"unexpected args: {args}"
marker = Path(args[args.index("--resolutions") + 1]).parent / "resolve-comments-called.json"
marker.write_text(json.dumps({"argv": args}), encoding="utf-8")
print(json.dumps({"resolved_count": 1}))
""",
        encoding="utf-8",
    )
    return origin_bare, target_repo, csr_home


def _make_repo_cfg(target_repo: Path, csr_home: Path, *, ui: bool = True) -> RepoConfig:
    return RepoConfig(
        name="demo",
        root=str(target_repo),
        base_branch="main",
        merge_method="squash",
        delete_branch_on_merge=True,
        workspace_setup=[["python3", "-c", "from pathlib import Path; Path('.setup-done').write_text('ok')"]],
        command_env_template_files=[".env.example"],
        commands={
            "verify": ["python3", "scripts/verify.py"],
            "wiki_index_check": ["python3", "scripts/wiki_check.py"],
            "pr_docs_check": ["python3", "scripts/pr_docs_check.py"],
            "ui_evidence": ["python3", "scripts/ui_evidence.py"] if ui else None,
        },
        ui_evidence=UIEvidenceConfig(
            path_globs=["src/ui/**"],
            output_dir="test-results/evidence",
            embed_in_pr_body=True,
            upload_strategy="gist_git",
        )
        if ui
        else None,
        runner=RunnerConfig(default_provider="codex", stage_timeout_sec=120),
        csr_home=str(csr_home),
        budgets=BudgetsConfig(ci_poll_interval_sec=1, ci_timeout_sec=30),
        desktop_notify=False,
    )


def _seed_frozen_run(
    target_repo: Path,
    run_id: str = "20261228-100000-toolbar",
    *,
    ui_touched: bool = True,
) -> tuple[RunStore, IntakeSpec, RunState]:
    RunStore.ensure_factory_excluded(target_repo)
    run_dir = target_repo / ".factory" / "runs" / run_id
    store = RunStore(run_dir)
    store.ensure_layout()
    design_path = run_dir / "design.md"
    design_path.write_text("# Design\nAdd toolbar filter presets.\n", encoding="utf-8")
    intake = IntakeSpec(
        run_id=run_id,
        created_at="2026-12-28T10:00:00Z",
        source=IntakeSource(type="conversation", ref="session:test", author="tester"),
        target_repo=TargetRepoRef(name="demo", root=str(target_repo), base_branch="main"),
        title="Add toolbar filter presets",
        summary="Support preset buttons on toolbar.",
        design=DesignRef(
            spec_path=str(design_path),
            frozen=True,
            frozen_by="human",
            frozen_at="2026-12-28T10:05:00Z",
        ),
        ui_touched=ui_touched,
        acceptance_criteria=["Toolbar renders presets cleanly at 1280x800 and 1920x1080"],
    )
    state = RunState(
        run_id=run_id,
        repo_name="demo",
        state=State.DESIGN_FROZEN,
        base_branch="main",
        created_at="2026-12-28T10:00:00Z",
        updated_at="2026-12-28T10:05:00Z",
    )
    store.save_intake(intake)
    store.save_state(state)
    return store, intake, state


def _write_csr_artifacts(
    csr_dir: Path,
    *,
    head_sha: str,
    merge_allowed: bool,
    blocking_fps: list[str] | None = None,
) -> tuple[Path, Path]:
    csr_dir.mkdir(parents=True, exist_ok=True)
    preflight = csr_dir / "preflight.json"
    final = csr_dir / "final.json"
    preflight.write_text(json.dumps({"pr_info": {"head_sha": head_sha}}), encoding="utf-8")
    fps = blocking_fps or []
    findings = [{"fp": fp, "severity": "P1", "status": "open"} for fp in fps]
    final_data = {
        "strictness": 2,
        "score_result": {
            "score": 96 if merge_allowed else 72,
            "merge_allowed": merge_allowed,
            "blocking_counts": {"P1": len(fps)},
            "verdict": "APPROVE" if merge_allowed else "REQUEST_CHANGES",
        },
        "findings": findings,
    }
    final.write_text(json.dumps(final_data), encoding="utf-8")
    return preflight, final


class TestFactoryEngineE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._isolated_queue_tmp = tempfile.TemporaryDirectory(prefix="factory-e2e-queue-")
        self.addCleanup(self._isolated_queue_tmp.cleanup)
        self._queue_env_patcher = mock.patch.dict(
            os.environ,
            {"FACTORY_QUEUE_DIR": str(Path(self._isolated_queue_tmp.name) / "queue")},
        )
        self._queue_env_patcher.start()
        self.addCleanup(self._queue_env_patcher.stop)

    def test_e2e_golden_ui_path_with_review_fix_and_behind_rebase(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-golden-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=True)
            store, _, _ = _seed_frozen_run(target_repo, ui_touched=True)

            review_calls = 0
            resolve_comments_marker: Path | None = None

            def push_upstream_commit() -> None:
                upstream = tmp / "upstream-clone"
                subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
                _git(upstream, "config", "user.name", "Upstream")
                _git(upstream, "config", "user.email", "upstream@example.com")
                (upstream / "UPSTREAM.md").write_text("main advanced\n", encoding="utf-8")
                _git(upstream, "add", "UPSTREAM.md")
                _git(upstream, "commit", "-m", "docs: advance main")
                _git(upstream, "push", "origin", "main")

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                nonlocal review_calls, resolve_comments_marker
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    self.assertTrue((wt / ".setup-done").is_file())
                    return {"status": "completed", "commit_message": "feat(ui): add toolbar filter presets"}
                if stage == "implementing":
                    (wt / "src" / "ui" / "toolbar.tsx").write_text(
                        "export const Toolbar = () => 'presets-v1';\n", encoding="utf-8"
                    )
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {
                        "status": "passed",
                        "commit_message": "feat(ui): add toolbar filter presets",
                        "summary": "Audit and wiki checks passed",
                    }
                if stage == "verifying_visual":
                    self.assertIn("toolbar-1280x800.png", spec.prompt)
                    return {"status": "passed", "summary": "Both desktop viewports look clean"}
                if stage == "reviewing":
                    review_calls += 1
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / f"csr-r{review_calls}"
                    if review_calls == 1:
                        _, final_p = _write_csr_artifacts(
                            csr_dir, head_sha=head, merge_allowed=False, blocking_fps=["fp-null-guard"]
                        )
                    else:
                        _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {
                        "status": "completed",
                        "csr_run_dir": str(csr_dir),
                        "final_json_path": str(final_p),
                        "summary": f"CSR review round {review_calls}",
                    }
                if stage == "resolving":
                    (wt / "src" / "ui" / "toolbar.tsx").write_text(
                        "export const Toolbar = () => 'presets-v2-null-safe';\n", encoding="utf-8"
                    )
                    res_dir = result_path.parent / "csr-resolve"
                    res_dir.mkdir(parents=True, exist_ok=True)
                    comments_p = res_dir / "comments.json"
                    triage_p = res_dir / "triage.json"
                    resolutions_p = res_dir / "resolutions.json"
                    comments_p.write_text('{"items": []}', encoding="utf-8")
                    triage_p.write_text('{"decisions": []}', encoding="utf-8")
                    resolutions_p.write_text('{"resolved": []}', encoding="utf-8")
                    resolve_comments_marker = res_dir / "resolve-comments-called.json"
                    return {
                        "status": "resolved",
                        "modified_working_tree": True,
                        "csr_post_push_resolve": {
                            "comments": str(comments_p),
                            "decisions": str(triage_p),
                            "resolutions": str(resolutions_p),
                        },
                        "summary": "Applied null guard fix",
                    }
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            scm.behind_wait_for_ci_success = True
            scm.behind_once_hook = push_upstream_commit
            scm.ci_queue = [
                lambda sha: CIStatus(head_sha=sha, state="PENDING", summary="ci running"),
                lambda sha: CIStatus(head_sha=sha, state="SUCCESS", total_checks=2, passed_checks=2),
            ]
            runner = StubRunner(handle_agent)
            sleeps: list[float] = []
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=sleeps.append)

            real_push_branch = git_ops.push_branch
            push_force_flags: list[bool] = []

            def _spy_push_branch(
                wt_path: Path, branch: str, *, force_with_lease: bool = False
            ) -> None:
                push_force_flags.append(force_with_lease)
                real_push_branch(wt_path, branch, force_with_lease=force_with_lease)

            with mock.patch("factory.engine_stages.git_ops.push_branch", side_effect=_spy_push_branch):
                final_state = engine.run_until_pause()

            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(runner.archived, [aid for aid, _ in runner.launches])
            self.assertEqual(final_state.budgets.review_rounds, 1)
            self.assertEqual(final_state.budgets.rebase_rounds, 1)
            self.assertEqual(review_calls, 3)  # fail -> pass -> post-rebase pass
            self.assertGreaterEqual(len(sleeps), 1)
            self.assertIsNotNone(final_state.pr_number)
            pr = scm.prs[final_state.pr_number]
            self.assertIn("<img ", pr.body)
            self.assertIn(final_state.ui_evidence_gist_id, pr.body)
            # Same Gist reused on REVERIFYING (PR_OPENING + resolve REVERIFYING + rebase REVERIFYING)
            self.assertEqual(len(scm.gist_uploads), 3)
            self.assertIsNone(scm.gist_uploads[0][0])
            self.assertEqual(scm.gist_uploads[1][0], final_state.ui_evidence_gist_id)
            self.assertEqual(scm.gist_uploads[2][0], final_state.ui_evidence_gist_id)
            # Append-only commits relative to main (implement + resolve; rebase reverify adds 0)
            self.assertEqual(push_force_flags, [False, False, True])
            self.assertEqual(len(scm.merged_calls), 1)
            self.assertEqual(scm.merged_calls[0][3], final_state.head_sha)
            base = _git(target_repo, "merge-base", "refs/remotes/origin/main", final_state.head_sha)
            commit_count = int(_git(target_repo, "rev-list", "--count", f"{base}..{final_state.head_sha}"))
            self.assertEqual(commit_count, 2)
            self.assertEqual(_git(origin_bare, "branch", "--list", final_state.branch), "")
            self.assertEqual(_git(target_repo, "branch", "--list", final_state.branch), "")
            # Post-push CSR resolve-comments invoked
            self.assertIsNotNone(resolve_comments_marker)
            self.assertTrue(resolve_comments_marker.is_file())
            # Worktree cleaned up & delivery-report written
            self.assertIsNotNone(final_state.worktree_path)
            self.assertFalse(Path(final_state.worktree_path).exists())
            report = store.run_dir / "delivery-report.md"
            self.assertTrue(report.is_file())
            self.assertIn(pr.url, report.read_text(encoding="utf-8"))

    def test_e2e_human_triage_local_fix_and_ci_fix_resume(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-resume-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(target_repo, run_id="20261228-100100-resume", ui_touched=False)

            review_calls = 0
            resolve_calls = 0
            seen_human_decision: list[str] = []
            seen_local_fix_prompt: list[str] = []
            seen_ci_fix_prompt: list[str] = []

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                nonlocal review_calls, resolve_calls
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "fix(core): stabilize parser"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\nv1\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "fix(core): stabilize parser"}
                if stage == "reviewing":
                    review_calls += 1
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / f"csr-r{review_calls}"
                    if review_calls == 1:
                        _, final_p = _write_csr_artifacts(
                            csr_dir, head_sha=head, merge_allowed=False, blocking_fps=["fp-edge"]
                        )
                    else:
                        _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                if stage == "resolving":
                    resolve_calls += 1
                    if resolve_calls == 1:
                        triage_md = result_path.parent / "triage-report.md"
                        triage_md.write_text("# Triage\n- T-001: up?\n", encoding="utf-8")
                        return {
                            "status": "needs_human",
                            "modified_working_tree": False,
                            "triage_report_path": str(triage_md),
                            "summary": "Waiting for human approval of triage table",
                        }
                    seen_human_decision.append(spec.prompt)
                    (wt / "README.md").write_text("# Demo Repo\nv2-needs-local-fix\n", encoding="utf-8")
                    # Trigger local verify failure during REVERIFYING -> LOCAL_FIXING
                    (wt / ".fail-verify").write_text("boom\n", encoding="utf-8")
                    return {"status": "resolved", "modified_working_tree": True, "summary": "Applied fix"}
                if stage == "local_fixing":
                    seen_local_fix_prompt.append(spec.prompt)
                    (wt / ".fail-verify").unlink()
                    (wt / "README.md").write_text("# Demo Repo\nv3-local-fixed\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "ci_fixing":
                    seen_ci_fix_prompt.append(spec.prompt)
                    (wt / "README.md").write_text("# Demo Repo\nv4-ci-fixed\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            scm.ci_queue = [
                lambda sha: CIStatus(
                    head_sha=sha,
                    state="FAILURE",
                    total_checks=1,
                    passed_checks=0,
                    failed_checks=[{"name": "unit-tests", "status": "FAILURE", "log_tail": "AssertionError: ci flake"}],
                    summary="1/1 checks failed: unit-tests",
                ),
                lambda sha: CIStatus(head_sha=sha, state="SUCCESS", total_checks=1, passed_checks=1),
            ]
            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            paused = engine.run_until_pause()
            self.assertEqual(paused.state, State.WAITING_HUMAN)
            self.assertTrue((store.run_dir / "escalation-report.md").is_file())

            self.assertNotIn(runner.launches[-1][0], runner.archived)
            resumed = apply_resume(paused, repo_cfg, decision_note="Approve T-001 fix")
            store.save_state(resumed)

            final_state = engine.run_until_pause()
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(final_state.budgets.review_rounds, 1)
            self.assertEqual(final_state.budgets.local_fix_rounds, 1)
            self.assertEqual(final_state.budgets.ci_fix_rounds, 1)
            self.assertEqual(len(seen_human_decision), 1)
            self.assertIn("Approve T-001 fix", seen_human_decision[0])
            self.assertEqual(len(seen_local_fix_prompt), 1)
            self.assertIn("test_toolbar_edge_case", seen_local_fix_prompt[0])
            self.assertEqual(len(seen_ci_fix_prompt), 1)
            self.assertIn("AssertionError: ci flake", seen_ci_fix_prompt[0])

    def test_e2e_crash_recovery_reuses_active_agent_without_relaunch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-crash-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(target_repo, run_id="20261228-100200-crash", ui_touched=False)

            # Seed worktree directly on a feature branch
            _git(target_repo, "checkout", "-b", "factory/crash-test")
            (target_repo / "README.md").write_text("# Demo Repo\npre-crash edit\n", encoding="utf-8")

            result_path = store.results_dir / "implementing-r1.json"
            result_path.write_text(json.dumps({"status": "completed", "modified_working_tree": True}), encoding="utf-8")

            state.state = State.IMPLEMENTING
            state.worktree_path = str(target_repo)
            state.branch = "factory/crash-test"
            state.created_worktree_by_factory = False
            state.commit_message = "fix(core): crash recovery"
            state.active_agent = ActiveAgentRef(
                agent_id="preexisting-agent-42",
                state=State.IMPLEMENTING,
                substep=None,
                round_num=1,
                provider="codex",
                result_path=str(result_path),
                launched_at="2026-12-28T10:06:00Z",
            )
            store.save_state(state)

            def handle_agent(spec: AgentLaunchSpec, res_p: Path, agent_id: str) -> dict[str, Any]:
                del agent_id
                stage = spec.labels["factory_stage"]
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "fix(core): crash recovery"}
                if stage == "reviewing":
                    head = current_head_sha(Path(spec.cwd))
                    csr_dir = res_p.parent / "csr-r1"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected launch for stage {stage}")

            runner = StubRunner(handle_agent)
            runner.agents["preexisting-agent-42"] = AgentStatus(
                agent_id="preexisting-agent-42", status="idle", exit_code=0
            )
            scm = StubSCM(origin_bare)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            final_state = engine.run_until_pause()
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(runner.launch_count_for_stage("implementing"), 0)

    def test_e2e_missing_result_json_escalates_with_logs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-missing-res-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(target_repo, run_id="20261228-100300-missing", ui_touched=False)

            runner = StubRunner(lambda spec, res_p, aid: "missing_result")
            scm = StubSCM(origin_bare)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            escalated = engine.run_until_pause()
            self.assertEqual(escalated.state, State.ESCALATED)
            self.assertIsNotNone(escalated.escalation)
            self.assertEqual(escalated.escalation.code, "INVALID_STAGE_OUTPUT")
            self.assertEqual(escalated.escalation.paused_from_state, State.PLANNING)
            self.assertIsNone(escalated.active_agent)
            self.assertTrue(escalated.escalation.evidence_paths)
            log_file = Path(escalated.escalation.evidence_paths[0])
            self.assertTrue(log_file.is_file())
            self.assertIn("without writing result", log_file.read_text(encoding="utf-8"))
            self.assertTrue((store.run_dir / "escalation-report.md").is_file())

    def test_e2e_pr_opening_retry_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-pr-idem-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=True)
            store, _, state = _seed_frozen_run(target_repo, run_id="20261228-100400-idem", ui_touched=True)

            _git(target_repo, "checkout", "-b", "factory/idem-branch")
            (target_repo / "src" / "ui" / "toolbar.tsx").write_text("export const T = 1;\n", encoding="utf-8")
            _git(target_repo, "add", "-A")
            _git(target_repo, "commit", "-m", "feat(ui): idempotent pr open")
            _git(target_repo, "push", "-u", "origin", "factory/idem-branch")
            head = current_head_sha(target_repo)
            tree = current_head_tree(target_repo)
            raw_stamp = Path(_git(target_repo, "rev-parse", "--git-path", "verify-pass-tree"))
            stamp = raw_stamp if raw_stamp.is_absolute() else (target_repo / raw_stamp)
            stamp.write_text(tree + "\n", encoding="utf-8")

            scm = StubSCM(origin_bare)
            # Pre-seed an existing open PR for this branch (simulating crash between gh pr create & save_state)
            scm.prs[77] = PRSnapshot(
                number=77,
                url="https://github.com/example/demo/pull/77",
                state="OPEN",
                head_sha=head,
                head_branch="factory/idem-branch",
                base_branch="main",
                title="Old title",
                body="Old body",
            )
            # First upload fails AFTER creating gist_id -> must persist ui_evidence_gist_id before escalating
            scm.upload_error_once = EvidenceUploadError("git push to gist failed", gist_id="persisted-gist-77")

            state.state = State.VERIFYING
            state.verify_substep = VerifySubstep.CAPTURE_AND_CHECK_UI
            state.worktree_path = str(target_repo)
            state.branch = "factory/idem-branch"
            state.created_worktree_by_factory = False
            state.commit_message = "feat(ui): idempotent pr open"
            state.head_sha = head
            state.last_verified_head_sha = head
            state.last_verified_tree_sha = tree
            store.save_state(state)

            def handle_agent(spec: AgentLaunchSpec, res_p: Path, aid: str) -> dict[str, Any]:
                del aid
                if spec.labels["factory_stage"] == "verifying_visual":
                    return {"status": "passed"}
                if spec.labels["factory_stage"] == "reviewing":
                    csr_dir = res_p.parent / "csr-r1"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage {spec.labels['factory_stage']}")

            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            # First run fails on gist push, persisting gist_id
            esc = engine.run_until_pause()
            self.assertEqual(esc.state, State.ESCALATED)
            self.assertEqual(esc.ui_evidence_gist_id, "persisted-gist-77")

            # Resume re-enters PR_OPENING, reuses persisted gist_id AND existing PR #77
            resumed = apply_resume(esc, repo_cfg)
            store.save_state(resumed)
            final_state = engine.run_until_pause()

            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(final_state.pr_number, 77)
            self.assertEqual(scm.pr_create_calls, 0)
            self.assertEqual(scm.pr_update_calls, 1)
            self.assertEqual(scm.gist_uploads[0][0], "persisted-gist-77")
            self.assertIn("<img ", scm.prs[77].body)

    def test_timeout_runner_error_and_abort_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-ctrl-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)

            # 1) Timeout -> runner.stop + logs + STAGE_TIMEOUT
            store1, _, _ = _seed_frozen_run(target_repo, run_id="20261228-100500-timeout", ui_touched=False)
            runner1 = StubRunner(lambda spec, res_p, aid: "timeout")
            scm1 = StubSCM(origin_bare)
            eng1 = FactoryEngine(store1, repo_cfg, runner1, scm1, sleep_fn=lambda _: None)
            s1 = eng1.run_until_pause()
            self.assertEqual(s1.state, State.ESCALATED)
            self.assertEqual(s1.escalation.code, "STAGE_TIMEOUT")
            self.assertEqual(len(runner1.stopped), 1)
            self.assertEqual(runner1.archived, [])
            self.assertTrue(Path(s1.escalation.evidence_paths[0]).is_file())

            # 2) Abort stops active_agent and removes factory-created worktree
            wt1 = Path(s1.worktree_path)
            self.assertTrue(wt1.exists())
            s1.active_agent = ActiveAgentRef(agent_id="live-99", state=State.PLANNING)
            store1.save_state(s1)
            aborted = eng1.abort("user cancelled")
            self.assertEqual(aborted.state, State.ABORTED)
            self.assertIn("live-99", runner1.stopped)
            self.assertFalse(wt1.exists())

            # 3) RunnerError(RUNNER_UNAVAILABLE) -> ESCALATED(RUNNER_UNAVAILABLE)
            store2, _, _ = _seed_frozen_run(target_repo, run_id="20261228-100600-down", ui_touched=False)

            class FailingRunner(StubRunner):
                def launch(self, spec: AgentLaunchSpec) -> str:
                    del spec
                    raise RunnerError("paseo daemon unreachable", code="RUNNER_UNAVAILABLE")

            eng2 = FactoryEngine(store2, repo_cfg, FailingRunner(lambda *_: None), StubSCM(origin_bare), sleep_fn=lambda _: None)
            s2 = eng2.run_until_pause()
            self.assertEqual(s2.state, State.ESCALATED)
            self.assertEqual(s2.escalation.code, "RUNNER_UNAVAILABLE")
            eng2.abort("cleanup")

    def test_merging_fail_closed_on_stale_stamp(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-gates-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(target_repo, run_id="20261228-100700-gate", ui_touched=False)

            _git(target_repo, "checkout", "-b", "factory/gate-branch")
            (target_repo / "README.md").write_text("# Demo Repo\ngate test\n", encoding="utf-8")
            _git(target_repo, "add", "-A")
            _git(target_repo, "commit", "-m", "chore: gate test")
            _git(target_repo, "push", "-u", "origin", "factory/gate-branch")
            head = current_head_sha(target_repo)
            tree = current_head_tree(target_repo)
            # Corrupt verify-pass-tree stamp
            raw_stamp = Path(_git(target_repo, "rev-parse", "--git-path", "verify-pass-tree"))
            stamp = raw_stamp if raw_stamp.is_absolute() else (target_repo / raw_stamp)
            stamp.write_text("0" * 40 + "\n", encoding="utf-8")

            scm = StubSCM(origin_bare)
            scm.prs[88] = PRSnapshot(
                number=88,
                url="https://github.com/example/demo/pull/88",
                state="OPEN",
                head_sha=head,
                head_branch="factory/gate-branch",
                base_branch="main",
                mergeable="MERGEABLE",
                merge_state_status="CLEAN",
            )
            state.state = State.MERGING
            state.worktree_path = str(target_repo)
            state.branch = "factory/gate-branch"
            state.created_worktree_by_factory = False
            state.pr_number = 88
            state.pr_url = scm.prs[88].url
            state.head_sha = head
            state.last_verified_head_sha = head
            state.last_verified_tree_sha = tree
            state.last_review_head_sha = head
            state.last_review_merge_allowed = True
            store.save_state(state)

            eng = FactoryEngine(store, repo_cfg, StubRunner(lambda *_: None), scm, sleep_fn=lambda _: None)
            esc = eng.run_until_pause()
            self.assertEqual(esc.state, State.ESCALATED)
            self.assertEqual(esc.escalation.code, "MERGE_GATE_STAMP_INVALID")
            self.assertEqual(scm.merged_calls, [])

    def test_crash_recovery_waits_running_agent_and_csr_head_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-csr-fc-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(target_repo, run_id="20261228-100800-csr", ui_touched=False)

            _git(target_repo, "checkout", "-b", "factory/csr-fc")
            (target_repo / "README.md").write_text("# Demo Repo\ncsr fc\n", encoding="utf-8")
            _git(target_repo, "add", "-A")
            _git(target_repo, "commit", "-m", "chore: csr fc")
            _git(target_repo, "push", "-u", "origin", "factory/csr-fc")
            head = current_head_sha(target_repo)

            res_path = store.results_dir / "reviewing-r1.json"
            csr_dir = store.results_dir / "csr-mismatch"
            _, final_p = _write_csr_artifacts(csr_dir, head_sha="f" * 40, merge_allowed=True)

            waited: list[str] = []

            def on_wait() -> AgentStatus:
                waited.append("running-review-7")
                res_path.write_text(
                    json.dumps({"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}),
                    encoding="utf-8",
                )
                return AgentStatus(agent_id="running-review-7", status="idle", exit_code=0)

            runner = StubRunner(lambda *_: None)
            runner.agents["running-review-7"] = AgentStatus(agent_id="running-review-7", status="running")
            runner.wait_hooks["running-review-7"] = on_wait

            state.state = State.REVIEWING
            state.worktree_path = str(target_repo)
            state.branch = "factory/csr-fc"
            state.created_worktree_by_factory = False
            state.pr_number = 91
            state.pr_url = "https://github.com/example/demo/pull/91"
            state.head_sha = head
            state.active_agent = ActiveAgentRef(
                agent_id="running-review-7",
                state=State.REVIEWING,
                substep=None,
                round_num=1,
                provider="codex",
                result_path=str(res_path),
                launched_at="2026-12-28T10:08:00Z",
            )
            store.save_state(state)

            eng = FactoryEngine(store, repo_cfg, runner, StubSCM(origin_bare), sleep_fn=lambda _: None)
            esc = eng.run_until_pause()
            self.assertEqual(waited, ["running-review-7"])
            self.assertEqual(runner.launch_count_for_stage("reviewing"), 0)
            self.assertEqual(esc.state, State.ESCALATED)
            self.assertEqual(esc.escalation.code, "CSR_VERIFICATION_FAILED")
            self.assertFalse(esc.last_review_merge_allowed)

    def test_merging_behind_budget_exhausted_preserves_head_for_resume(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-rebase-bgt-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            repo_cfg.budgets.max_rebase_rounds = 0
            store, _, state = _seed_frozen_run(target_repo, run_id="20261228-100900-rb", ui_touched=False)

            _git(target_repo, "checkout", "-b", "factory/rb-branch")
            (target_repo / "README.md").write_text("# Demo Repo\nrb change\n", encoding="utf-8")
            _git(target_repo, "add", "-A")
            _git(target_repo, "commit", "-m", "feat(demo): rb change")
            _git(target_repo, "push", "-u", "origin", "factory/rb-branch")
            orig_head = current_head_sha(target_repo)
            orig_tree = current_head_tree(target_repo)
            raw_stamp = Path(_git(target_repo, "rev-parse", "--git-path", "verify-pass-tree"))
            (raw_stamp if raw_stamp.is_absolute() else (target_repo / raw_stamp)).write_text(
                orig_tree + "\n", encoding="utf-8"
            )

            # Advance origin/main so PR is genuinely BEHIND
            upstream = tmp / "upstream-rb"
            subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
            _git(upstream, "config", "user.name", "Upstream")
            _git(upstream, "config", "user.email", "upstream@example.com")
            (upstream / "UPSTREAM_RB.md").write_text("main moved\n", encoding="utf-8")
            _git(upstream, "add", "UPSTREAM_RB.md")
            _git(upstream, "commit", "-m", "docs: move main")
            _git(upstream, "push", "origin", "main")

            class ScriptedBehindSCM(StubSCM):
                def __init__(self, bare: Path) -> None:
                    super().__init__(bare)
                    self.behind_remaining = 2

                def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
                    snap = super().get_pr_status(repo_root, pr_number)
                    if self.behind_remaining > 0:
                        self.behind_remaining -= 1
                        snap.merge_state_status = "BEHIND"
                    return snap

            scm = ScriptedBehindSCM(origin_bare)
            scm.prs[92] = PRSnapshot(
                number=92,
                url="https://github.com/example/demo/pull/92",
                state="OPEN",
                head_sha=orig_head,
                head_branch="factory/rb-branch",
                base_branch="main",
                mergeable="MERGEABLE",
                merge_state_status="BEHIND",
            )

            def handle_agent(spec: AgentLaunchSpec, res_p: Path, aid: str) -> dict[str, Any]:
                del aid
                if spec.labels["factory_stage"] == "reviewing":
                    head = current_head_sha(Path(spec.cwd))
                    csr_dir = res_p.parent / "csr-post-rb"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage {spec.labels['factory_stage']}")

            state.state = State.MERGING
            state.worktree_path = str(target_repo)
            state.branch = "factory/rb-branch"
            state.created_worktree_by_factory = False
            state.commit_message = "feat(demo): rb change"
            state.pr_number = 92
            state.pr_url = scm.prs[92].url
            state.head_sha = orig_head
            state.last_verified_head_sha = orig_head
            state.last_verified_tree_sha = orig_tree
            state.last_review_head_sha = orig_head
            state.last_review_merge_allowed = True
            store.save_state(state)

            eng = FactoryEngine(store, repo_cfg, StubRunner(handle_agent), scm, sleep_fn=lambda _: None)
            esc = eng.run_until_pause()
            self.assertEqual(esc.state, State.ESCALATED)
            self.assertEqual(esc.escalation.code, "BUDGET_EXHAUSTED")
            self.assertEqual(esc.escalation.paused_from_state, State.MERGING)
            # Local HEAD must NOT have been mutated before checking budget
            self.assertEqual(current_head_sha(target_repo), orig_head)

            # Resume with extra_rounds=1 cleanly re-enters MERGING, rebases, reverifies, and merges
            resumed = apply_resume(esc, repo_cfg, extra_rounds=1)
            store.save_state(resumed)
            merged = eng.run_until_pause()
            self.assertEqual(merged.state, State.MERGED)
            self.assertEqual(merged.budgets.rebase_rounds, 1)
            self.assertNotEqual(merged.head_sha, orig_head)

    def test_stage_archive_after_successful_transition(self) -> None:
        def check(enabled: bool | None, result: str, expected: State) -> None:
            with tempfile.TemporaryDirectory() as td:
                origin, repo, csr_home = _create_temp_git_env(Path(td))
                cfg = _make_repo_cfg(repo, csr_home, ui=False)
                if enabled is not None:
                    cfg.runner.archive_agent_on_done = enabled
                store, _, _ = _seed_frozen_run(repo, ui_touched=False)
                archived_at: list[State] = []

                class RecordingRunner(StubRunner):
                    def archive(self, agent_id: str) -> None:
                        archived_at.append(store.load_state().state)
                        super().archive(agent_id)

                runner = RecordingRunner(lambda spec, path, aid: {
                    "status": "completed" if spec.labels["factory_stage"] == "planning" else result,
                })
                final = FactoryEngine(store, cfg, runner, StubSCM(origin), sleep_fn=lambda _: None).run_until_pause()
                self.assertEqual(final.state, expected)
                self.assertEqual(len(runner.launches), 2)
                self.assertEqual(runner.archived, [] if enabled is False else [runner.launches[0][0]])
                self.assertEqual(archived_at, [] if enabled is False else [State.IMPLEMENTING])

        for enabled, result, expected in (
            (None, "needs_human", State.WAITING_HUMAN),
            (True, "failed", State.ESCALATED),
            (False, "needs_human", State.WAITING_HUMAN),
        ):
            with self.subTest(enabled=enabled, result=result):
                check(enabled, result, expected)

    def test_failed_audit_and_pending_permission_are_not_archived(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin, repo, csr_home = _create_temp_git_env(Path(td))
            cfg = _make_repo_cfg(repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(repo, ui_touched=False)

            def handle(spec: AgentLaunchSpec, path: Path, aid: str) -> dict[str, Any]:
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    runner.wait_hooks[aid] = lambda: AgentStatus(agent_id=aid, status="permission")
                    return {"status": "completed"}
                if stage == "verifying_audit":
                    return {"status": "failed", "summary": "Rework needed"}
                return {"status": "completed" if len(runner.launches) == 2 else "needs_human"}

            runner = StubRunner(handle)
            final = FactoryEngine(store, cfg, runner, StubSCM(origin), sleep_fn=lambda _: None).run_until_pause()
            self.assertEqual(final.state, State.WAITING_HUMAN)
            self.assertEqual(final.budgets.dev_fix_rounds, 1)
            self.assertEqual(runner.archived, [runner.launches[1][0]])

    def test_schema_invalid_resolving_and_verifying_capture_logs_without_archiving(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-schema-inv-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            repo_cfg.runner.archive_agent_on_done = True

            # Case 1: RESOLVING writes valid JSON with invalid schema
            store1, _, st1 = _seed_frozen_run(target_repo, run_id="20261228-101000-inv1", ui_touched=False)
            st1.state = State.RESOLVING
            st1.worktree_path = str(target_repo)
            st1.branch = "main"
            st1.created_worktree_by_factory = False
            store1.save_state(st1)

            runner1 = StubRunner(lambda spec, res_p, aid: {"status": "bogus_resolve_status"})
            eng1 = FactoryEngine(store1, repo_cfg, runner1, StubSCM(origin_bare), sleep_fn=lambda _: None)
            esc1 = eng1.run_until_pause()
            self.assertEqual(esc1.state, State.ESCALATED)
            self.assertEqual(esc1.escalation.code, "INVALID_STAGE_OUTPUT")
            self.assertEqual(runner1.archived, [])
            log1 = Path(esc1.escalation.evidence_paths[0])
            self.assertTrue(log1.is_file())
            self.assertIn("stub-agent-1", log1.read_text(encoding="utf-8"))

            # Case 2: VERIFYING(AUDIT_AND_WIKI) writes valid JSON missing required `status`
            store2, _, st2 = _seed_frozen_run(target_repo, run_id="20261228-101001-inv2", ui_touched=False)
            st2.state = State.VERIFYING
            st2.verify_substep = VerifySubstep.AUDIT_AND_WIKI
            st2.worktree_path = str(target_repo)
            st2.branch = "main"
            st2.created_worktree_by_factory = False
            store2.save_state(st2)

            runner2 = StubRunner(lambda spec, res_p, aid: {"summary": "forgot status field"})
            eng2 = FactoryEngine(store2, repo_cfg, runner2, StubSCM(origin_bare), sleep_fn=lambda _: None)
            esc2 = eng2.run_until_pause()
            self.assertEqual(esc2.state, State.ESCALATED)
            self.assertEqual(esc2.escalation.code, "INVALID_STAGE_OUTPUT")
            self.assertEqual(runner2.archived, [])
            log2 = Path(esc2.escalation.evidence_paths[0])
            self.assertTrue(log2.is_file())
            self.assertIn("stub-agent-1", log2.read_text(encoding="utf-8"))

    def test_verifying_gates_does_not_overwrite_last_verified_refs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-gates-pin-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(target_repo, run_id="20261228-101100-pin", ui_touched=False)

            _git(target_repo, "checkout", "-b", "factory/pin-branch")
            (target_repo / "README.md").write_text("# Demo Repo\nverified-v1\n", encoding="utf-8")
            _git(target_repo, "add", "-A")
            _git(target_repo, "commit", "-m", "feat(demo): verified commit")
            verified_head = current_head_sha(target_repo)
            verified_tree = current_head_tree(target_repo)

            # Mutate tracked file & amend commit AFTER COMMIT_AND_VERIFY without re-running verify
            (target_repo / "README.md").write_text("# Demo Repo\nunverified-tamper\n", encoding="utf-8")
            _git(target_repo, "add", "-A")
            _git(target_repo, "commit", "--amend", "-m", "feat(demo): tampered commit")
            tampered_head = current_head_sha(target_repo)
            tampered_tree = current_head_tree(target_repo)
            self.assertNotEqual(tampered_head, verified_head)
            self.assertNotEqual(tampered_tree, verified_tree)

            state.state = State.VERIFYING
            state.verify_substep = VerifySubstep.GATES
            state.worktree_path = str(target_repo)
            state.branch = "factory/pin-branch"
            state.created_worktree_by_factory = False
            state.commit_message = "feat(demo): verified commit"
            state.head_sha = verified_head
            state.last_verified_head_sha = verified_head
            state.last_verified_tree_sha = verified_tree
            store.save_state(state)

            def handle_agent(spec: AgentLaunchSpec, res_p: Path, aid: str) -> dict[str, Any]:
                del aid
                if spec.labels["factory_stage"] == "reviewing":
                    csr_dir = res_p.parent / "csr-tampered"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=tampered_head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage {spec.labels['factory_stage']}")

            scm = StubSCM(origin_bare)
            eng = FactoryEngine(store, repo_cfg, StubRunner(handle_agent), scm, sleep_fn=lambda _: None)
            esc = eng.run_until_pause()

            # GATES must NOT have overwritten last_verified_* to the tampered commit/tree;
            # therefore MERGING Gate 3 must fail closed with MERGE_GATE_VERIFY_STALE.
            self.assertEqual(esc.last_verified_head_sha, verified_head)
            self.assertEqual(esc.last_verified_tree_sha, verified_tree)
            self.assertEqual(esc.state, State.ESCALATED)
            self.assertEqual(esc.escalation.code, "MERGE_GATE_VERIFY_STALE")
            self.assertEqual(scm.merged_calls, [])

    def test_e2e_csr_post_push_resolve_does_not_leak_into_ci_fix_reverify(self) -> None:
        """RESOLVING(dismissed_only + payload) -> REVIEWING(pass) -> CI_FIXING -> REVERIFYING must NOT invoke resolve-comments."""
        with tempfile.TemporaryDirectory(prefix="factory-e2e-noleak-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(target_repo, run_id="20261228-101200-noleak", ui_touched=False)

            review_calls = 0
            ci_fix_calls = 0
            resolve_marker: Path | None = None

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                nonlocal review_calls, ci_fix_calls, resolve_marker
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): add clean module"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\nv1\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): add clean module"}
                if stage == "reviewing":
                    review_calls += 1
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / f"csr-r{review_calls}"
                    if review_calls == 1:
                        _, final_p = _write_csr_artifacts(
                            csr_dir, head_sha=head, merge_allowed=False, blocking_fps=["fp-dismissable"]
                        )
                    else:
                        _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                if stage == "resolving":
                    res_dir = result_path.parent / "csr-dismissed"
                    res_dir.mkdir(parents=True, exist_ok=True)
                    comments_p, triage_p, res_p = res_dir / "c.json", res_dir / "d.json", res_dir / "r.json"
                    for p in (comments_p, triage_p, res_p):
                        p.write_text("{}", encoding="utf-8")
                    resolve_marker = res_dir / "resolve-comments-called.json"
                    return {
                        "status": "dismissed_only",
                        "modified_working_tree": False,
                        "csr_post_push_resolve": {
                            "comments": str(comments_p),
                            "decisions": str(triage_p),
                            "resolutions": str(res_p),
                        },
                        "summary": "Dismissed false positive without code edits",
                    }
                if stage == "ci_fixing":
                    ci_fix_calls += 1
                    (wt / "README.md").write_text("# Demo Repo\nv2-ci-fixed\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            scm.ci_queue = [
                lambda sha: CIStatus(
                    head_sha=sha,
                    state="FAILURE",
                    total_checks=1,
                    failed_checks=[{"name": "ci-unit", "status": "FAILURE", "log_tail": "flaky test"}],
                    summary="1/1 check failed",
                ),
                lambda sha: CIStatus(head_sha=sha, state="SUCCESS", total_checks=1, passed_checks=1),
            ]
            eng = FactoryEngine(store, repo_cfg, StubRunner(handle_agent), scm, sleep_fn=lambda _: None)
            final_state = eng.run_until_pause()

            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(ci_fix_calls, 1)
            self.assertEqual(review_calls, 3)  # fail -> dismissed pass -> post-ci-fix pass
            self.assertIsNotNone(resolve_marker)
            self.assertFalse(resolve_marker.exists(), "resolve-comments must NOT leak into CI_FIXING REVERIFYING")

    def test_e2e_paseo_callbacks_for_merged_pr_opened_and_paused_states(self) -> None:
        def _happy_handler(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
            del agent_id
            wt = Path(spec.cwd)
            stage = spec.labels["factory_stage"]
            if stage == "planning":
                return {"status": "completed", "commit_message": "feat(demo): callback test"}
            if stage == "implementing":
                (wt / "README.md").write_text("# Demo Repo\ncallback change\n", encoding="utf-8")
                return {"status": "completed", "modified_working_tree": True}
            if stage == "verifying_audit":
                return {"status": "passed", "commit_message": "feat(demo): callback test"}
            if stage == "reviewing":
                head = current_head_sha(wt)
                csr_dir = result_path.parent / "csr-r1"
                _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
            raise AssertionError(f"Unexpected stage: {stage}")

        # Subcase A: MERGED with default paseo_notify_events (PR_OPENED not enabled)
        with tempfile.TemporaryDirectory(prefix="factory-e2e-cb-merged-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(target_repo, run_id="20261229-010000-cb-merged", ui_touched=False)
            state.caller_agent_id = "agt-caller-1"
            store.save_state(state)

            runner = StubRunner(_happy_handler)
            scm = StubSCM(origin_bare)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            final_state = engine.run_until_pause()
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(len(runner.sent_messages), 1)
            caller_id, msg, behavior = runner.sent_messages[0]
            self.assertEqual(caller_id, "agt-caller-1")
            self.assertEqual(behavior, "queue")
            self.assertTrue(msg.startswith("[factory-notify] MERGED"))
            self.assertIn(str(store.run_dir / "delivery-report.md"), msg)
            self.assertIn(final_state.pr_url or "", msg)
            self.assertIn("操作纪律（只读汇报）", msg)
            self.assertIn("严禁未经用户确认自动执行", msg)

        # Subcase B: PR_OPENED enabled -> 2 callbacks in order (PR_OPENED then MERGED)
        with tempfile.TemporaryDirectory(prefix="factory-e2e-cb-pr-opened-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            repo_cfg.paseo_notify_events = [*repo_cfg.paseo_notify_events, "PR_OPENED"]
            store, _, state = _seed_frozen_run(target_repo, run_id="20261229-010100-cb-pr", ui_touched=False)
            state.caller_agent_id = "agt-caller-2"
            store.save_state(state)

            runner = StubRunner(_happy_handler)
            scm = StubSCM(origin_bare)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            final_state = engine.run_until_pause()
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(len(runner.sent_messages), 2)
            pr_caller, pr_msg, pr_beh = runner.sent_messages[0]
            merge_caller, merge_msg, merge_beh = runner.sent_messages[1]
            self.assertEqual((pr_caller, pr_beh), ("agt-caller-2", "queue"))
            self.assertEqual((merge_caller, merge_beh), ("agt-caller-2", "queue"))
            self.assertTrue(pr_msg.startswith("[factory-notify] PR_OPENED"))
            self.assertIn(final_state.pr_url or "", pr_msg)
            self.assertTrue(merge_msg.startswith("[factory-notify] MERGED"))
            self.assertIn(str(store.run_dir / "delivery-report.md"), merge_msg)

        # Subcase C: WAITING_HUMAN & ESCALATED fire after escalation-report.md is written
        with tempfile.TemporaryDirectory(prefix="factory-e2e-cb-paused-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)

            # C1: WAITING_HUMAN
            store_wh, _, state_wh = _seed_frozen_run(target_repo, run_id="20261229-010200-cb-wh", ui_touched=False)
            state_wh.caller_agent_id = "agt-caller-wh"
            store_wh.save_state(state_wh)
            report_exists_at_send_wh: list[bool] = []

            class ReportCheckingRunner(StubRunner):
                def __init__(self, handler: Callable[[AgentLaunchSpec, Path, str], dict[str, Any] | str | None], report_p: Path, sink: list[bool]) -> None:
                    super().__init__(handler)
                    self._report_p = report_p
                    self._sink = sink

                def send_message(self, agent_id: str, message: str, *, behavior: str = "queue") -> None:
                    self._sink.append(self._report_p.is_file())
                    super().send_message(agent_id, message, behavior=behavior)

            wh_report = store_wh.run_dir / "escalation-report.md"
            runner_wh = ReportCheckingRunner(
                lambda spec, res_p, aid: {
                    "status": "needs_human",
                    "needs_human_reason": "Need product decision on scope",
                    "summary": "Ambiguous scope",
                },
                wh_report,
                report_exists_at_send_wh,
            )
            eng_wh = FactoryEngine(store_wh, repo_cfg, runner_wh, StubSCM(origin_bare), sleep_fn=lambda _: None)
            paused_wh = eng_wh.run_until_pause()
            self.assertEqual(paused_wh.state, State.WAITING_HUMAN)
            self.assertEqual(report_exists_at_send_wh, [True])
            self.assertEqual(len(runner_wh.sent_messages), 1)
            wh_caller, wh_msg, _ = runner_wh.sent_messages[0]
            self.assertEqual(wh_caller, "agt-caller-wh")
            self.assertTrue(wh_msg.startswith("[factory-notify] WAITING_HUMAN"))
            self.assertIn(str(wh_report), wh_msg)
            eng_wh.abort("cleanup")

            # C2: ESCALATED
            store_esc, _, state_esc = _seed_frozen_run(target_repo, run_id="20261229-010300-cb-esc", ui_touched=False)
            state_esc.caller_agent_id = "agt-caller-esc"
            store_esc.save_state(state_esc)
            report_exists_at_send_esc: list[bool] = []
            esc_report = store_esc.run_dir / "escalation-report.md"
            runner_esc = ReportCheckingRunner(
                lambda spec, res_p, aid: "missing_result",
                esc_report,
                report_exists_at_send_esc,
            )
            eng_esc = FactoryEngine(store_esc, repo_cfg, runner_esc, StubSCM(origin_bare), sleep_fn=lambda _: None)
            paused_esc = eng_esc.run_until_pause()
            self.assertEqual(paused_esc.state, State.ESCALATED)
            self.assertEqual(report_exists_at_send_esc, [True])
            self.assertEqual(len(runner_esc.sent_messages), 1)
            esc_caller, esc_msg, _ = runner_esc.sent_messages[0]
            self.assertEqual(esc_caller, "agt-caller-esc")
            self.assertTrue(esc_msg.startswith("[factory-notify] ESCALATED"))
            self.assertIn(str(esc_report), esc_msg)
            eng_esc.abort("cleanup")

    def test_e2e_paseo_callback_skipped_when_no_caller_and_tolerates_send_failure(self) -> None:
        def _happy_handler(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
            del agent_id
            wt = Path(spec.cwd)
            stage = spec.labels["factory_stage"]
            if stage == "planning":
                return {"status": "completed", "commit_message": "feat(demo): notify resilience"}
            if stage == "implementing":
                (wt / "README.md").write_text("# Demo Repo\nnotify resilience\n", encoding="utf-8")
                return {"status": "completed", "modified_working_tree": True}
            if stage == "verifying_audit":
                return {"status": "passed", "commit_message": "feat(demo): notify resilience"}
            if stage == "reviewing":
                head = current_head_sha(wt)
                csr_dir = result_path.parent / "csr-r1"
                _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
            raise AssertionError(f"Unexpected stage: {stage}")

        # Case 1: caller_agent_id=None -> zero send_message calls
        with tempfile.TemporaryDirectory(prefix="factory-e2e-cb-nocaller-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(target_repo, run_id="20261229-010400-nocaller", ui_touched=False)
            self.assertIsNone(state.caller_agent_id)

            runner = StubRunner(_happy_handler)
            engine = FactoryEngine(store, repo_cfg, runner, StubSCM(origin_bare), sleep_fn=lambda _: None)
            final_state = engine.run_until_pause()
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(runner.sent_messages, [])

        # Case 2: send_message raises RunnerError -> state machine completes normally & logs/notify.log records error
        with tempfile.TemporaryDirectory(prefix="factory-e2e-cb-err-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(target_repo, run_id="20261229-010500-senderr", ui_touched=False)
            state.caller_agent_id = "agt-caller-err"
            store.save_state(state)

            runner = StubRunner(_happy_handler)
            runner.send_error = RunnerError("paseo offline", code="RUNNER_UNAVAILABLE")
            engine = FactoryEngine(store, repo_cfg, runner, StubSCM(origin_bare), sleep_fn=lambda _: None)
            final_state = engine.run_until_pause()

            self.assertEqual(final_state.state, State.MERGED)
            self.assertTrue((store.run_dir / "delivery-report.md").is_file())
            self.assertEqual(len(runner.sent_messages), 1)
            notify_log = store.logs_dir / "notify.log"
            self.assertTrue(notify_log.is_file())
            log_text = notify_log.read_text(encoding="utf-8")
            self.assertIn("event=MERGED", log_text)
            self.assertIn("caller_agent_id=agt-caller-err", log_text)
            self.assertIn("paseo offline", log_text)

    def test_engine_catches_unexpected_exceptions_into_runtime_error_and_notifies(self) -> None:
        cases: list[tuple[str, Exception, str]] = [
            ("runner_error", RunnerError("runner crashed", code="RUNNER_CRASH"), "runner crashed"),
            ("scm_error", SCMError("github 502", code="SCM_502"), "github 502"),
            ("runtime_error", RuntimeError("boom"), "boom"),
        ]
        for label, exc_to_raise, expected_msg in cases:
            with (
                self.subTest(case=label),
                tempfile.TemporaryDirectory(prefix=f"factory-e2e-exc-{label}-") as td,
            ):
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                store, _, state = _seed_frozen_run(
                    target_repo,
                    run_id=f"20261229-034000-exc-{label}",
                    ui_touched=False,
                )
                state.caller_agent_id = "agt-caller-err"
                store.save_state(state)

                runner = StubRunner(lambda spec, res_p, aid: {"status": "completed"})
                scm = StubSCM(origin_bare)
                engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

                with (
                    mock.patch.object(engine, "_step", side_effect=exc_to_raise),
                    mock.patch("factory.reporting.send_desktop_notification") as mock_desktop,
                ):
                    final_state = engine.run_until_pause()

                self.assertEqual(final_state.state, State.ESCALATED)
                persisted = store.load_state()
                self.assertEqual(persisted.state, State.ESCALATED)
                self.assertIsNotNone(final_state.escalation)
                assert final_state.escalation is not None
                self.assertEqual(final_state.escalation.code, "RUNTIME_ERROR")
                self.assertIn(type(exc_to_raise).__name__, final_state.escalation.reason)
                self.assertIn(expected_msg, final_state.escalation.reason)

                log_path = store.logs_dir / "runtime-error.log"
                self.assertTrue(log_path.is_file())
                log_text = log_path.read_text(encoding="utf-8")
                self.assertIn("Traceback (most recent call last):", log_text)
                self.assertIn(expected_msg, log_text)
                self.assertIn(str(log_path), final_state.escalation.evidence_paths)

                report_path = store.run_dir / "escalation-report.md"
                self.assertTrue(report_path.is_file())
                self.assertIn("RUNTIME_ERROR", report_path.read_text(encoding="utf-8"))

                mock_desktop.assert_called_once()
                self.assertEqual(len(runner.sent_messages), 1)
                caller_id, msg, behavior = runner.sent_messages[0]
                self.assertEqual(caller_id, "agt-caller-err")
                self.assertEqual(behavior, "queue")
                self.assertTrue(msg.startswith("[factory-notify] ESCALATED"))

    def test_engine_does_not_swallow_keyboard_interrupt_or_system_exit(self) -> None:
        cases: list[tuple[str, BaseException]] = [
            ("keyboard_interrupt", KeyboardInterrupt("ctrl-c")),
            ("system_exit", SystemExit(143)),
        ]
        for label, exc_to_raise in cases:
            with (
                self.subTest(case=label),
                tempfile.TemporaryDirectory(prefix=f"factory-e2e-sysexc-{label}-") as td,
            ):
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                store, _, state = _seed_frozen_run(
                    target_repo,
                    run_id=f"20261229-034100-sysexc-{label}",
                    ui_touched=False,
                )
                state.caller_agent_id = "agt-caller-sys"
                store.save_state(state)

                runner = StubRunner(lambda spec, res_p, aid: {"status": "completed"})
                scm = StubSCM(origin_bare)
                engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

                with (
                    mock.patch.object(engine, "_step", side_effect=exc_to_raise),
                    mock.patch("factory.reporting.send_desktop_notification") as mock_desktop,
                    self.assertRaises(type(exc_to_raise)) as ctx,
                ):
                    engine.run_until_pause()

                self.assertIs(ctx.exception, exc_to_raise)
                persisted = store.load_state()
                self.assertEqual(persisted.state, State.DESIGN_FROZEN)
                self.assertFalse((store.logs_dir / "runtime-error.log").exists())
                self.assertFalse((store.run_dir / "escalation-report.md").exists())
                mock_desktop.assert_not_called()
                self.assertEqual(runner.sent_messages, [])

    def test_engine_rejects_designing_state_without_escalating_or_notifying(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-designing-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(
                target_repo,
                run_id="20261229-035900-designing",
                ui_touched=False,
            )
            state.state = State.DESIGNING
            state.caller_agent_id = "agt-caller-designing"
            store.save_state(state)

            runner = StubRunner(lambda spec, res_p, aid: {"status": "completed"})
            scm = StubSCM(origin_bare)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            with (
                mock.patch("factory.reporting.send_desktop_notification") as mock_desktop,
                self.assertRaises(ValueError),
            ):
                engine.run_until_pause()

            persisted = store.load_state()
            self.assertEqual(persisted.state, State.DESIGNING)
            self.assertIsNone(persisted.escalation)
            self.assertFalse((store.logs_dir / "runtime-error.log").exists())
            self.assertFalse((store.run_dir / "escalation-report.md").exists())
            mock_desktop.assert_not_called()
            self.assertEqual(runner.sent_messages, [])

    def test_pre_verify_rebase_clean_advance_merges_without_merging_rebase(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-preverify-clean-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-070001-preverify-clean", ui_touched=False
            )

            upstream_sha = ""
            review_calls = 0
            verified_ancestor_ok = False

            def push_upstream_early() -> str:
                upstream = tmp / "upstream-early"
                subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
                _git(upstream, "config", "user.name", "Upstream")
                _git(upstream, "config", "user.email", "upstream@example.com")
                (upstream / "UPSTREAM_EARLY.md").write_text("early advance\n", encoding="utf-8")
                _git(upstream, "add", "UPSTREAM_EARLY.md")
                _git(upstream, "commit", "-m", "docs: early upstream advance")
                _git(upstream, "push", "origin", "main")
                return _git(upstream, "rev-parse", "HEAD")

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                nonlocal upstream_sha, review_calls, verified_ancestor_ok
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): pre-verify rebase"}
                if stage == "implementing":
                    upstream_sha = push_upstream_early()
                    (wt / "README.md").write_text("# Demo Repo\nfeature change\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): pre-verify rebase"}
                if stage == "reviewing":
                    review_calls += 1
                    head = current_head_sha(wt)
                    proc = subprocess.run(
                        ["git", "-C", str(wt), "merge-base", "--is-ancestor", upstream_sha, head],
                        capture_output=True,
                        check=False,
                    )
                    verified_ancestor_ok = proc.returncode == 0
                    csr_dir = result_path.parent / f"csr-r{review_calls}"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            real_push_branch = git_ops.push_branch
            push_force_flags: list[bool] = []

            def _spy_push_branch(wt_path: Path, branch: str, *, force_with_lease: bool = False) -> None:
                push_force_flags.append(force_with_lease)
                real_push_branch(wt_path, branch, force_with_lease=force_with_lease)

            with mock.patch("factory.engine_stages.git_ops.push_branch", side_effect=_spy_push_branch):
                final_state = engine.run_until_pause()

            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(final_state.budgets.rebase_rounds, 0)
            self.assertEqual(final_state.budgets.dev_fix_rounds, 0)
            self.assertEqual(review_calls, 1)
            self.assertEqual(push_force_flags, [False])
            self.assertTrue(upstream_sha)
            self.assertTrue(verified_ancestor_ok)

        # Subtest: local-only repository without `origin` remote (Review Focus #2)
        with (
            self.subTest(case="local_only_repo_without_origin"),
            tempfile.TemporaryDirectory(prefix="factory-e2e-preverify-local-") as td,
        ):
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            _git(target_repo, "remote", "remove", "origin")
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, intake, state = _seed_frozen_run(
                target_repo, run_id="20261229-070002-local-only", ui_touched=False
            )
            ws = git_ops.prepare_worktree(
                target_repo, intake.run_id, "local-only", "main", workspace_setup=repo_cfg.workspace_setup
            )
            (ws.worktree_path / "README.md").write_text("# Demo Repo\nlocal feature\n", encoding="utf-8")
            (target_repo / "LOCAL_MAIN.md").write_text("local main advanced\n", encoding="utf-8")
            _git(target_repo, "add", "LOCAL_MAIN.md")
            _git(target_repo, "commit", "-m", "docs: advance local main")

            state.state = State.VERIFYING
            state.verify_substep = VerifySubstep.COMMIT_AND_VERIFY
            state.worktree_path = str(ws.worktree_path)
            state.branch = ws.branch
            state.commit_message = "feat(demo): local only rebase"
            ctx = StageContext(
                store=store,
                repo_cfg=repo_cfg,
                intake=intake,
                runner=StubRunner(lambda spec, res_p, aid: {"status": "completed"}),
                scm=StubSCM(origin_bare),
                sleep_fn=lambda _: None,
                clock_fn=lambda: 0.0,
                sync_skills_script=None,
                dispatch_agent=lambda *args, **kwargs: state,
                save_state=store.save_state,
            )
            nxt = handle_verifying(ctx, state)
            self.assertEqual(nxt.state, State.VERIFYING)
            self.assertEqual(nxt.verify_substep, VerifySubstep.GATES)
            self.assertIsNone(nxt.escalation)
            self.assertTrue((ws.worktree_path / "LOCAL_MAIN.md").is_file())

    def test_pre_verify_rebase_conflict_escalates_cleanly_and_resumes_via_reverify(self) -> None:
        for leave_uncommitted in (False, True):
            case_name = "uncommitted_resolution" if leave_uncommitted else "committed_resolution"
            with (
                self.subTest(case=case_name),
                tempfile.TemporaryDirectory(prefix=f"factory-e2e-preverify-conflict-{case_name}-") as td,
            ):
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                store, _, _ = _seed_frozen_run(
                    target_repo, run_id=f"20261229-070003-conflict-{case_name}", ui_touched=False
                )

                review_calls = 0

                def push_conflicting_upstream(
                    _tmp: Path = tmp, _origin_bare: Path = origin_bare
                ) -> None:
                    upstream = _tmp / "upstream-conflict"
                    subprocess.run(["git", "clone", str(_origin_bare), str(upstream)], check=True, capture_output=True)
                    _git(upstream, "config", "user.name", "Upstream")
                    _git(upstream, "config", "user.email", "upstream@example.com")
                    (upstream / "README.md").write_text("# Demo Repo\nupstream conflict line\n", encoding="utf-8")
                    _git(upstream, "add", "README.md")
                    _git(upstream, "commit", "-m", "docs: conflicting readme edit")
                    _git(upstream, "push", "origin", "main")

                def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                    nonlocal review_calls
                    del agent_id
                    wt = Path(spec.cwd)
                    stage = spec.labels["factory_stage"]
                    if stage == "planning":
                        return {"status": "completed", "commit_message": "feat(demo): edit readme"}
                    if stage == "implementing":
                        push_conflicting_upstream()
                        (wt / "README.md").write_text("# Demo Repo\nfeature conflict line\n", encoding="utf-8")
                        return {"status": "completed", "modified_working_tree": True}
                    if stage == "verifying_audit":
                        return {"status": "passed", "commit_message": "feat(demo): edit readme"}
                    if stage == "reviewing":
                        review_calls += 1
                        head = current_head_sha(wt)
                        csr_dir = result_path.parent / f"csr-r{review_calls}"
                        _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                        return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                    raise AssertionError(f"Unexpected stage: {stage}")

                scm = StubSCM(origin_bare)
                runner = StubRunner(handle_agent)
                engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

                real_push_branch = git_ops.push_branch
                push_force_flags: list[bool] = []

                def _spy_push_branch(
                    wt_path: Path,
                    branch: str,
                    *,
                    force_with_lease: bool = False,
                    _flags: list[bool] = push_force_flags,
                    _real: Callable[..., None] = real_push_branch,
                ) -> None:
                    _flags.append(force_with_lease)
                    _real(wt_path, branch, force_with_lease=force_with_lease)

                with mock.patch("factory.engine_stages.git_ops.push_branch", side_effect=_spy_push_branch):
                    esc = engine.run_until_pause()

                self.assertEqual(esc.state, State.ESCALATED)
                self.assertIsNotNone(esc.escalation)
                assert esc.escalation is not None
                self.assertEqual(esc.escalation.code, "MERGE_CONFLICT")
                self.assertEqual(esc.escalation.paused_from_state, State.VERIFYING)
                self.assertEqual(esc.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)
                self.assertEqual(esc.budgets.dev_fix_rounds, 0)
                self.assertEqual(esc.budgets.rebase_rounds, 0)
                self.assertEqual(scm.pr_create_calls, 0)
                self.assertEqual(runner.launch_count_for_stage("reviewing"), 0)

                conflict_log = store.logs_dir / "pre-verify-rebase-r1.log"
                self.assertTrue(conflict_log.is_file())
                self.assertIn(str(conflict_log), esc.escalation.evidence_paths)

                assert esc.worktree_path is not None
                wt = Path(esc.worktree_path)
                self.assertEqual(_git(wt, "status", "--porcelain"), "")
                for marker in ("rebase-merge", "rebase-apply"):
                    raw_marker = _git(wt, "rev-parse", "--git-path", marker)
                    marker_path = Path(raw_marker) if Path(raw_marker).is_absolute() else (wt / raw_marker)
                    self.assertFalse(marker_path.exists())

                # Simulate human conflict resolution in worktree
                proc = subprocess.run(["git", "-C", str(wt), "rebase", "origin/main"], capture_output=True, check=False)
                self.assertNotEqual(proc.returncode, 0)
                (wt / "README.md").write_text(
                    "# Demo Repo\nupstream conflict line\nfeature conflict line\n", encoding="utf-8"
                )
                _git(wt, "add", "README.md")
                subprocess.run(
                    ["git", "-C", str(wt), "-c", "core.editor=true", "rebase", "--continue"],
                    check=True,
                    capture_output=True,
                    env={**os.environ, "GIT_EDITOR": "true"},
                )
                if leave_uncommitted:
                    (wt / "README.md").write_text(
                        "# Demo Repo\nupstream conflict line\nfeature conflict line\nhuman extra edit\n",
                        encoding="utf-8",
                    )

                resumed = apply_resume(esc, repo_cfg, reverify=True)
                self.assertEqual(resumed.state, State.VERIFYING)
                self.assertEqual(resumed.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)
                store.save_state(resumed)

                with mock.patch("factory.engine_stages.git_ops.push_branch", side_effect=_spy_push_branch):
                    final_state = engine.run_until_pause()

                self.assertEqual(final_state.state, State.MERGED)
                self.assertEqual(review_calls, 1)
                self.assertEqual(push_force_flags, [False])
                self.assertIsNotNone(final_state.head_sha)
                merged_readme = subprocess.run(
                    ["git", "-C", str(origin_bare), "show", f"{final_state.head_sha}:README.md"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
                expected_readme = (
                    "# Demo Repo\nupstream conflict line\nfeature conflict line\nhuman extra edit\n"
                    if leave_uncommitted
                    else "# Demo Repo\nupstream conflict line\nfeature conflict line\n"
                )
                self.assertEqual(merged_readme, expected_readme)

    def test_pre_verify_rebase_git_error_escalates_and_plain_resume_retries_in_place(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-preverify-giterr-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-070004-preverify-giterr", ui_touched=False
            )

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): transient fetch failure"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\ntransient error test\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): transient fetch failure"}
                if stage == "reviewing":
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / "csr-r1"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            with mock.patch(
                "factory.git_ops.rebase_onto_base",
                side_effect=git_ops.GitError("git fetch origin main failed: network down"),
            ):
                esc = engine.run_until_pause()

            self.assertEqual(esc.state, State.ESCALATED)
            self.assertIsNotNone(esc.escalation)
            assert esc.escalation is not None
            self.assertEqual(esc.escalation.code, "PRE_VERIFY_REBASE_FAILED")
            self.assertEqual(esc.budgets.dev_fix_rounds, 0)
            self.assertEqual(scm.pr_create_calls, 0)
            err_log = store.logs_dir / "pre-verify-rebase-r1.log"
            self.assertTrue(err_log.is_file())
            self.assertIn(str(err_log), esc.escalation.evidence_paths)

            resumed = apply_resume(esc, repo_cfg, reverify=False)
            self.assertEqual(resumed.state, State.VERIFYING)
            self.assertEqual(resumed.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)
            store.save_state(resumed)

            final_state = engine.run_until_pause()
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(runner.launch_count_for_stage("verifying_audit"), 1)

    def test_pre_verify_rebase_no_net_changes_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-preverify-nochange-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-070005-nochange", ui_touched=False
            )

            identical_readme = "# Demo Repo\nidentical upstream and feature edit\n"

            def push_identical_upstream() -> None:
                upstream = tmp / "upstream-identical"
                subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
                _git(upstream, "config", "user.name", "Upstream")
                _git(upstream, "config", "user.email", "upstream@example.com")
                (upstream / "README.md").write_text(identical_readme, encoding="utf-8")
                _git(upstream, "add", "README.md")
                _git(upstream, "commit", "-m", "docs: same edit on main")
                _git(upstream, "push", "origin", "main")

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del result_path, agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): duplicate change"}
                if stage == "implementing":
                    push_identical_upstream()
                    (wt / "README.md").write_text(identical_readme, encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): duplicate change"}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            esc = engine.run_until_pause()
            self.assertEqual(esc.state, State.ESCALATED)
            self.assertIsNotNone(esc.escalation)
            assert esc.escalation is not None
            self.assertEqual(esc.escalation.code, "PRE_VERIFY_REBASE_NO_CHANGES")
            self.assertEqual(esc.budgets.dev_fix_rounds, 0)
            self.assertEqual(scm.pr_create_calls, 0)
            nochange_log = store.logs_dir / "pre-verify-rebase-r1.log"
            self.assertTrue(nochange_log.is_file())
            self.assertIn(str(nochange_log), esc.escalation.evidence_paths)

    def test_pre_verify_rebase_clean_then_verify_failure_retries_implementing_without_no_progress(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-preverify-semantic-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-070006-semantic", ui_touched=False
            )

            impl_calls = 0
            saw_fail_verify_on_round_2 = False

            def push_fail_verify_upstream() -> None:
                upstream = tmp / "upstream-semantic"
                subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
                _git(upstream, "config", "user.name", "Upstream")
                _git(upstream, "config", "user.email", "upstream@example.com")
                (upstream / ".fail-verify").write_text("upstream broke tests\n", encoding="utf-8")
                _git(upstream, "add", ".fail-verify")
                _git(upstream, "commit", "-m", "chore: add failing verify marker")
                _git(upstream, "push", "origin", "main")

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                nonlocal impl_calls, saw_fail_verify_on_round_2
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): handle semantic rebase break"}
                if stage == "implementing":
                    impl_calls += 1
                    if impl_calls == 1:
                        push_fail_verify_upstream()
                        (wt / "README.md").write_text("# Demo Repo\nround 1 feature\n", encoding="utf-8")
                    else:
                        saw_fail_verify_on_round_2 = (wt / ".fail-verify").is_file()
                        if (wt / ".fail-verify").exists():
                            (wt / ".fail-verify").unlink()
                        (wt / "README.md").write_text("# Demo Repo\nround 2 fixed\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): handle semantic rebase break"}
                if stage == "reviewing":
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / "csr-r1"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            final_state = engine.run_until_pause()
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(final_state.budgets.dev_fix_rounds, 1)
            self.assertEqual(impl_calls, 2)
            self.assertTrue(saw_fail_verify_on_round_2)

    def test_reverifying_never_invokes_rebase_onto_base(self) -> None:
        for origin in (ReverifyOrigin.RESOLVING, ReverifyOrigin.CI_FIXING, ReverifyOrigin.MERGING_REBASE):
            with (
                self.subTest(origin=origin.value),
                tempfile.TemporaryDirectory(prefix=f"factory-e2e-reverify-{origin.value}-") as td,
            ):
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                store, intake, state = _seed_frozen_run(
                    target_repo, run_id=f"20261229-070007-reverify-{origin.value}", ui_touched=False
                )
                ws = git_ops.prepare_worktree(
                    target_repo, intake.run_id, f"reverify-{origin.value}", "main", workspace_setup=repo_cfg.workspace_setup
                )
                (ws.worktree_path / "README.md").write_text(f"# Demo Repo\n{origin.value}\n", encoding="utf-8")

                state.state = State.REVERIFYING
                state.reverify_origin = origin
                state.worktree_path = str(ws.worktree_path)
                state.branch = ws.branch
                state.commit_message = f"fix(demo): {origin.value}"
                ctx = StageContext(
                    store=store,
                    repo_cfg=repo_cfg,
                    intake=intake,
                    runner=StubRunner(lambda spec, res_p, aid: {"status": "completed"}),
                    scm=StubSCM(origin_bare),
                    sleep_fn=lambda _: None,
                    clock_fn=lambda: 0.0,
                    sync_skills_script=None,
                    dispatch_agent=lambda *args, _st=state, **kwargs: _st,
                    save_state=store.save_state,
                )

                with (
                    mock.patch("factory.git_ops.rebase_onto_base") as mock_rebase,
                    mock.patch("factory.engine_stages.git_ops.push_branch") as mock_push,
                ):
                    nxt = handle_reverifying(ctx, state)

                self.assertEqual(nxt.state, State.REVIEWING)
                mock_rebase.assert_not_called()
                mock_push.assert_called_once_with(
                    ws.worktree_path,
                    ws.branch,
                    force_with_lease=(origin == ReverifyOrigin.MERGING_REBASE),
                )

    def test_pre_review_pr_conflict_escalates_zero_csr_and_resumes_via_merging_rebase(self) -> None:
        cases = [
            ("CONFLICTING", "UNKNOWN"),
            ("UNKNOWN", "DIRTY"),
            (" conflicting ", " unknown "),
            (" unknown ", " dirty "),
        ]
        for idx, (mergeable_val, merge_st_val) in enumerate(cases, start=1):
            with (
                self.subTest(mergeable=mergeable_val, merge_state_status=merge_st_val),
                tempfile.TemporaryDirectory(prefix=f"factory-e2e-prereview-conflict-{idx}-") as td,
            ):
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                store, intake, state = _seed_frozen_run(
                    target_repo, run_id=f"20261229-071500-prereview-conflict-{idx}", ui_touched=False
                )
                ws = git_ops.prepare_worktree(
                    target_repo, intake.run_id, f"prereview-conflict-{idx}", "main", workspace_setup=repo_cfg.workspace_setup
                )
                (ws.worktree_path / "README.md").write_text("# Demo Repo\nfeature change\n", encoding="utf-8")
                git_ops.commit_changes(ws.worktree_path, "main", "feat(demo): feature change")
                git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)

                scm = StubSCM(origin_bare)
                pr = scm.create_or_update_pr(
                    ws.worktree_path, "main", ws.branch, "feat(demo): feature change", "body"
                )

                # Advance origin/main with a real conflicting edit on README.md
                upstream = tmp / "upstream-conflict"
                subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
                _git(upstream, "config", "user.name", "Upstream")
                _git(upstream, "config", "user.email", "upstream@example.com")
                (upstream / "README.md").write_text("# Demo Repo\nupstream conflicting change\n", encoding="utf-8")
                _git(upstream, "add", "README.md")
                _git(upstream, "commit", "-m", "docs: conflicting upstream change")
                _git(upstream, "push", "origin", "main")

                state.state = State.REVIEWING
                state.worktree_path = str(ws.worktree_path)
                state.branch = ws.branch
                state.created_worktree_by_factory = ws.created_by_factory
                state.pr_number = pr.number
                state.pr_url = pr.url
                state.head_sha = pr.head_sha
                state.commit_message = "feat(demo): feature change"
                store.save_state(state)

                scm.pr_status_hook = (
                    lambda snap, call_num, m=mergeable_val, ms=merge_st_val: (
                        replace(snap, mergeable=m, merge_state_status=ms) if call_num == 1 else snap
                    )
                )

                def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                    del agent_id
                    stage = spec.labels["factory_stage"]
                    if stage == "reviewing":
                        head = current_head_sha(Path(spec.cwd))
                        csr_dir = result_path.parent / "csr-r1"
                        _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                        return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                    raise AssertionError(f"Unexpected stage: {stage}")

                runner = StubRunner(handle_agent)
                engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

                esc = engine.run_until_pause()
                self.assertEqual(esc.state, State.ESCALATED)
                self.assertIsNotNone(esc.escalation)
                assert esc.escalation is not None
                self.assertEqual(esc.escalation.code, "MERGE_CONFLICT")
                self.assertEqual(esc.escalation.paused_from_state, State.REVIEWING)
                self.assertEqual(runner.launch_count_for_stage("reviewing"), 0)
                self.assertEqual(esc.budgets.review_rounds, 0)

                # Human resolves conflict in worktree
                _git(ws.worktree_path, "fetch", "origin", "main")
                rebase_proc = subprocess.run(
                    ["git", "-C", str(ws.worktree_path), "rebase", "origin/main"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(rebase_proc.returncode, 0)
                (ws.worktree_path / "README.md").write_text(
                    "# Demo Repo\nresolved upstream + feature\n", encoding="utf-8"
                )
                _git(ws.worktree_path, "add", "README.md")
                subprocess.run(
                    ["git", "-C", str(ws.worktree_path), "rebase", "--continue"],
                    env={**os.environ, "GIT_EDITOR": "true"},
                    capture_output=True,
                    text=True,
                    check=True,
                )

                resumed = apply_resume(esc, repo_cfg, reverify=True)
                self.assertEqual(resumed.state, State.REVERIFYING)
                self.assertEqual(resumed.reverify_origin, ReverifyOrigin.MERGING_REBASE)
                store.save_state(resumed)

                real_push_branch = git_ops.push_branch
                push_force_flags: list[bool] = []

                def _spy_push_branch(
                    wt_path: Path,
                    branch: str,
                    *,
                    force_with_lease: bool = False,
                    _flags: list[bool] = push_force_flags,
                    _real: Callable[..., None] = real_push_branch,
                ) -> None:
                    _flags.append(force_with_lease)
                    _real(wt_path, branch, force_with_lease=force_with_lease)

                with (
                    mock.patch("factory.engine_stages.git_ops.push_branch", side_effect=_spy_push_branch),
                    mock.patch("factory.git_ops.rebase_onto_base") as mock_rebase,
                ):
                    final_state = engine.run_until_pause()

                self.assertEqual(push_force_flags, [True])
                mock_rebase.assert_not_called()
                self.assertEqual(runner.launch_count_for_stage("reviewing"), 1)
                self.assertEqual(final_state.state, State.MERGED)

    def test_pre_review_pr_non_open_and_scm_error_fail_closed_zero_csr(self) -> None:
        for pr_state in ("CLOSED", "MERGED", " closed "):
            with (
                self.subTest(pr_state=pr_state),
                tempfile.TemporaryDirectory(prefix="factory-e2e-prereview-nonopen-") as td,
            ):
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                store, intake, state = _seed_frozen_run(
                    target_repo, run_id="20261229-071501-nonopen", ui_touched=False
                )
                ws = git_ops.prepare_worktree(
                    target_repo, intake.run_id, "prereview-nonopen", "main", workspace_setup=repo_cfg.workspace_setup
                )
                (ws.worktree_path / "README.md").write_text("# Demo Repo\nnonopen\n", encoding="utf-8")
                git_ops.commit_changes(ws.worktree_path, "main", "feat(demo): nonopen")
                git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)

                scm = StubSCM(origin_bare)
                pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, "feat(demo): nonopen", "body")
                scm.pr_status_hook = lambda snap, _n, st=pr_state: replace(snap, state=st)

                state.state = State.REVIEWING
                state.worktree_path = str(ws.worktree_path)
                state.branch = ws.branch
                state.pr_number = pr.number
                state.pr_url = pr.url
                state.head_sha = pr.head_sha
                store.save_state(state)

                runner = StubRunner(lambda spec, res_p, aid: (_ for _ in ()).throw(AssertionError("CSR should not run")))
                engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

                esc = engine.run_until_pause()
                self.assertEqual(esc.state, State.ESCALATED)
                self.assertIsNotNone(esc.escalation)
                assert esc.escalation is not None
                self.assertEqual(esc.escalation.code, "REVIEW_GATE_PR_NOT_OPEN")
                self.assertEqual(runner.launch_count_for_stage("reviewing"), 0)
                self.assertEqual(esc.budgets.review_rounds, 0)

        with (
            self.subTest(case="scm_error"),
            tempfile.TemporaryDirectory(prefix="factory-e2e-prereview-scmerr-") as td,
        ):
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, intake, state = _seed_frozen_run(
                target_repo, run_id="20261229-071502-scmerr", ui_touched=False
            )
            ws = git_ops.prepare_worktree(
                target_repo, intake.run_id, "prereview-scmerr", "main", workspace_setup=repo_cfg.workspace_setup
            )
            (ws.worktree_path / "README.md").write_text("# Demo Repo\nscmerr\n", encoding="utf-8")
            git_ops.commit_changes(ws.worktree_path, "main", "feat(demo): scmerr")
            git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)

            scm = StubSCM(origin_bare)
            pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, "feat(demo): scmerr", "body")

            def _raise_scm_err(snap: PRSnapshot, call_num: int) -> PRSnapshot:
                del snap, call_num
                raise SCMError("gh api 503", code="PR_STATUS_FAILED")

            scm.pr_status_hook = _raise_scm_err

            state.state = State.REVIEWING
            state.worktree_path = str(ws.worktree_path)
            state.branch = ws.branch
            state.pr_number = pr.number
            state.pr_url = pr.url
            state.head_sha = pr.head_sha
            store.save_state(state)

            runner = StubRunner(lambda spec, res_p, aid: (_ for _ in ()).throw(AssertionError("CSR should not run")))
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            esc = engine.run_until_pause()
            self.assertEqual(esc.state, State.ESCALATED)
            self.assertIsNotNone(esc.escalation)
            assert esc.escalation is not None
            self.assertEqual(esc.escalation.code, "PR_STATUS_FAILED")
            self.assertEqual(runner.launch_count_for_stage("reviewing"), 0)

    def test_pre_review_allows_clean_behind_unknown_and_blocked_pr_states(self) -> None:
        cases = [
            ("OPEN", "MERGEABLE", "CLEAN"),
            ("OPEN", "MERGEABLE", "BEHIND"),
            ("OPEN", "UNKNOWN", "UNKNOWN"),
            ("OPEN", "MERGEABLE", "BLOCKED"),
            ("open", "MERGEABLE", "UNSTABLE"),
        ]
        for idx, (pr_state, mergeable_val, merge_st_val) in enumerate(cases, start=1):
            with (
                self.subTest(state=pr_state, mergeable=mergeable_val, merge_state_status=merge_st_val),
                tempfile.TemporaryDirectory(prefix=f"factory-e2e-prereview-allow-{idx}-") as td,
            ):
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                store, intake, state = _seed_frozen_run(
                    target_repo, run_id=f"20261229-071503-allow-{idx}", ui_touched=False
                )
                ws = git_ops.prepare_worktree(
                    target_repo, intake.run_id, f"prereview-allow-{idx}", "main", workspace_setup=repo_cfg.workspace_setup
                )
                (ws.worktree_path / "README.md").write_text(f"# Demo Repo\nallow-{idx}\n", encoding="utf-8")
                git_ops.commit_changes(ws.worktree_path, "main", f"feat(demo): allow {idx}")
                git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)

                scm = StubSCM(origin_bare)
                pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, f"feat(demo): allow {idx}", "body")
                scm.pr_status_hook = (
                    lambda snap, _n, st=pr_state, m=mergeable_val, ms=merge_st_val: replace(
                        snap, state=st, mergeable=m, merge_state_status=ms
                    )
                )

                state.state = State.REVIEWING
                state.worktree_path = str(ws.worktree_path)
                state.branch = ws.branch
                state.pr_number = pr.number
                state.pr_url = pr.url
                state.head_sha = pr.head_sha
                store.save_state(state)

                def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                    del agent_id
                    head = current_head_sha(Path(spec.cwd))
                    csr_dir = result_path.parent / "csr-r1"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}

                runner = StubRunner(handle_agent)
                engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

                with mock.patch("factory.git_ops.rebase_onto_base") as mock_rebase:
                    nxt = engine._handle_reviewing(intake, state)

                self.assertEqual(nxt.state, State.CI_WAITING)
                self.assertEqual(runner.launch_count_for_stage("reviewing"), 1)
                self.assertEqual(scm.pr_status_calls, 1)
                mock_rebase.assert_not_called()

    def test_pre_review_skips_probe_on_matching_active_agent_but_probes_on_stale_active_agent(self) -> None:
        # Subtest A: matching active_agent skips PR status probe and waits on existing agent
        with (
            self.subTest(case="matching_active_agent"),
            tempfile.TemporaryDirectory(prefix="factory-e2e-prereview-match-") as td,
        ):
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, intake, state = _seed_frozen_run(
                target_repo, run_id="20261229-071504-match", ui_touched=False
            )
            ws = git_ops.prepare_worktree(
                target_repo, intake.run_id, "prereview-match", "main", workspace_setup=repo_cfg.workspace_setup
            )
            (ws.worktree_path / "README.md").write_text("# Demo Repo\nmatch\n", encoding="utf-8")
            git_ops.commit_changes(ws.worktree_path, "main", "feat(demo): match")
            git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)

            scm = StubSCM(origin_bare)
            pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, "feat(demo): match", "body")
            scm.pr_status_hook = lambda snap, _n: (_ for _ in ()).throw(
                SCMError("probe should not run for matching active_agent", code="UNEXPECTED")
            )

            csr_dir = store.results_dir / "csr-preexisting"
            _, final_p = _write_csr_artifacts(csr_dir, head_sha=pr.head_sha, merge_allowed=True)
            res_path = store.results_dir / "reviewing-r1.json"
            res_path.write_text(
                json.dumps({"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}),
                encoding="utf-8",
            )

            state.state = State.REVIEWING
            state.worktree_path = str(ws.worktree_path)
            state.branch = ws.branch
            state.pr_number = pr.number
            state.pr_url = pr.url
            state.head_sha = pr.head_sha
            state.active_agent = ActiveAgentRef(
                agent_id="preexisting-csr-1",
                state=State.REVIEWING,
                substep=None,
                round_num=1,
                provider="codex",
                result_path=str(res_path),
                launched_at="2026-12-29T07:10:00Z",
            )
            store.save_state(state)

            runner = StubRunner(lambda spec, res_p, aid: (_ for _ in ()).throw(AssertionError("should not relaunch")))
            runner.agents["preexisting-csr-1"] = AgentStatus(
                agent_id="preexisting-csr-1", status="idle", exit_code=0
            )
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            nxt = engine._handle_reviewing(intake, state)
            self.assertEqual(scm.pr_status_calls, 0)
            self.assertEqual(runner.launch_count_for_stage("reviewing"), 0)
            self.assertEqual(nxt.state, State.CI_WAITING)

        # Subtest B: stale active_agent (wrong round_num or wrong state) still probes PR status
        stale_refs = [
            ("wrong_round", ActiveAgentRef(
                agent_id="stale-csr-99", state=State.REVIEWING, substep=None, round_num=99,
                provider="codex", result_path="", launched_at="2026-12-29T07:10:00Z",
            )),
            ("wrong_stage", ActiveAgentRef(
                agent_id="stale-plan-1", state=State.PLANNING, substep=None, round_num=1,
                provider="codex", result_path="", launched_at="2026-12-29T07:10:00Z",
            )),
        ]
        for label, stale_ref in stale_refs:
            with (
                self.subTest(case=f"stale_{label}"),
                tempfile.TemporaryDirectory(prefix=f"factory-e2e-prereview-stale-{label}-") as td,
            ):
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                store, intake, state = _seed_frozen_run(
                    target_repo, run_id=f"20261229-071505-stale-{label}", ui_touched=False
                )
                ws = git_ops.prepare_worktree(
                    target_repo, intake.run_id, f"prereview-stale-{label}", "main", workspace_setup=repo_cfg.workspace_setup
                )
                (ws.worktree_path / "README.md").write_text("# Demo Repo\nstale\n", encoding="utf-8")
                git_ops.commit_changes(ws.worktree_path, "main", "feat(demo): stale")
                git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)

                scm = StubSCM(origin_bare)
                pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, "feat(demo): stale", "body")
                scm.pr_status_hook = lambda snap, _n: replace(
                    snap, mergeable="CONFLICTING", merge_state_status="DIRTY"
                )

                state.state = State.REVIEWING
                state.worktree_path = str(ws.worktree_path)
                state.branch = ws.branch
                state.pr_number = pr.number
                state.pr_url = pr.url
                state.head_sha = pr.head_sha
                state.active_agent = stale_ref
                store.save_state(state)

                runner = StubRunner(lambda spec, res_p, aid: (_ for _ in ()).throw(AssertionError("CSR should not run")))
                engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

                esc = engine._handle_reviewing(intake, state)
                self.assertEqual(scm.pr_status_calls, 1)
                self.assertEqual(esc.state, State.ESCALATED)
                self.assertIsNotNone(esc.escalation)
                assert esc.escalation is not None
                self.assertEqual(esc.escalation.code, "MERGE_CONFLICT")
                self.assertEqual(runner.launch_count_for_stage("reviewing"), 0)

        # Subtest C: state.pr_number is None -> check_pr_before_review returns None without calling SCM
        with (
            self.subTest(case="no_pr_number"),
            tempfile.TemporaryDirectory(prefix="factory-e2e-prereview-nopr-") as td,
        ):
            tmp = Path(td)
            origin_bare, target_repo, _ = _create_temp_git_env(tmp)
            _, _, state = _seed_frozen_run(target_repo, run_id="20261229-071506-nopr", ui_touched=False)
            state.state = State.REVIEWING
            state.pr_number = None
            scm = StubSCM(origin_bare)
            res = engine_helpers.check_pr_before_review(scm, target_repo, state)
            self.assertIsNone(res)
            self.assertEqual(scm.pr_status_calls, 0)

    def test_pre_verify_rebase_skips_when_branch_already_published_on_origin(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-preverify-published-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, intake, state = _seed_frozen_run(
                target_repo, run_id="20261229-072001-published", ui_touched=False
            )
            # Simulate --use-existing-worktree with an already-pushed feature branch
            ws = git_ops.prepare_worktree(
                target_repo, intake.run_id, "existing-published", "main", workspace_setup=repo_cfg.workspace_setup
            )
            (ws.worktree_path / "published.txt").write_text("initial published work\n", encoding="utf-8")
            git_ops.commit_changes(ws.worktree_path, "main", "feat(demo): initial published commit")
            git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)
            published_sha = current_head_sha(ws.worktree_path)

            # Advance origin/main cleanly while the branch is already published
            upstream = tmp / "upstream-advance"
            subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
            _git(upstream, "config", "user.name", "Upstream")
            _git(upstream, "config", "user.email", "upstream@example.com")
            (upstream / "UPSTREAM_ONLY.md").write_text("upstream advance\n", encoding="utf-8")
            _git(upstream, "add", "UPSTREAM_ONLY.md")
            _git(upstream, "commit", "-m", "docs: advance main")
            _git(upstream, "push", "origin", "main")

            # Add one more local edit in the existing worktree and enter VERIFYING(COMMIT_AND_VERIFY)
            (ws.worktree_path / "followup.txt").write_text("followup work\n", encoding="utf-8")
            state.state = State.VERIFYING
            state.verify_substep = VerifySubstep.COMMIT_AND_VERIFY
            state.worktree_path = str(ws.worktree_path)
            state.branch = ws.branch
            state.created_worktree_by_factory = False
            state.commit_message = "feat(demo): followup commit"
            store.save_state(state)

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del agent_id
                stage = spec.labels["factory_stage"]
                if stage == "reviewing":
                    head = current_head_sha(Path(spec.cwd))
                    round_num = spec.labels.get("factory_round", "1")
                    csr_dir = result_path.parent / f"csr-r{round_num}"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            rebase_states: list[State] = []
            orig_rebase = git_ops.rebase_onto_base

            def _spy_rebase(wt: Path, base: str) -> tuple[bool, str]:
                rebase_states.append(store.load_state().state)
                return orig_rebase(wt, base)

            # Spy on pre-PR_OPENING HEAD ancestry before MERGING's fresh-baseline rebase runs
            published_ancestor_at_pr_open: list[int] = []
            orig_create_pr = scm.create_or_update_pr

            def _spy_create_pr(repo_root: Path, base_branch: str, head_branch: str, title: str, body: str) -> PRSnapshot:
                if scm.pr_create_calls == 0:
                    anc = subprocess.run(
                        ["git", "-C", str(ws.worktree_path), "merge-base", "--is-ancestor", published_sha, "HEAD"],
                        capture_output=True,
                        check=False,
                    )
                    published_ancestor_at_pr_open.append(anc.returncode)
                return orig_create_pr(repo_root, base_branch, head_branch, title, body)

            scm.create_or_update_pr = _spy_create_pr  # type: ignore[method-assign]
            with mock.patch("factory.git_ops.rebase_onto_base", side_effect=_spy_rebase):
                final_state = engine.run_until_pause()

            # Pre-verify rebase was skipped (never called in VERIFYING); MERGING caught upstream advance via RF-4
            self.assertEqual(rebase_states, [State.MERGING])
            self.assertEqual(published_ancestor_at_pr_open, [0])
            skip_log = (store.logs_dir / "pre-verify-rebase-r1.log").read_text(encoding="utf-8")
            self.assertIn("Skipped pre-verify rebase", skip_log)
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(scm.pr_create_calls, 1)
            self.assertEqual(final_state.budgets.rebase_rounds, 1)

    def test_pre_review_pr_head_sha_retry_recovers_and_persistent_mismatch_escalates(self) -> None:
        # Subtest A: transient stale head_sha with stale CONFLICTING/DIRTY recovers on retry
        with (
            self.subTest(case="transient_stale_sha_recovers"),
            tempfile.TemporaryDirectory(prefix="factory-e2e-prereview-sha-retry-") as td,
        ):
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, intake, state = _seed_frozen_run(
                target_repo, run_id="20261229-072002-sha-retry", ui_touched=False
            )
            ws = git_ops.prepare_worktree(
                target_repo, intake.run_id, "prereview-sha-retry", "main", workspace_setup=repo_cfg.workspace_setup
            )
            (ws.worktree_path / "README.md").write_text("# Demo Repo\nsha-retry\n", encoding="utf-8")
            git_ops.commit_changes(ws.worktree_path, "main", "feat(demo): sha retry")
            git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)

            scm = StubSCM(origin_bare)
            pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, "feat(demo): sha retry", "body")
            stale_sha = "0" * 40
            scm.pr_status_hook = (
                lambda snap, call_num: (
                    replace(snap, head_sha=stale_sha, mergeable="CONFLICTING", merge_state_status="DIRTY")
                    if call_num == 1
                    else replace(snap, mergeable="MERGEABLE", merge_state_status="CLEAN")
                )
            )

            state.state = State.REVIEWING
            state.worktree_path = str(ws.worktree_path)
            state.branch = ws.branch
            state.pr_number = pr.number
            state.pr_url = pr.url
            state.head_sha = pr.head_sha
            store.save_state(state)

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del agent_id
                head = current_head_sha(Path(spec.cwd))
                csr_dir = result_path.parent / "csr-r1"
                _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}

            sleeps: list[float] = []
            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=sleeps.append)

            nxt = engine._handle_reviewing(intake, state)
            self.assertEqual(nxt.state, State.CI_WAITING)
            self.assertEqual(scm.pr_status_calls, 2)
            self.assertEqual(len(sleeps), 1)
            self.assertEqual(runner.launch_count_for_stage("reviewing"), 1)

        # Subtest B: persistent stale head_sha fails closed with REVIEW_GATE_SHA_MISMATCH and zero CSR
        with (
            self.subTest(case="persistent_stale_sha_escalates"),
            tempfile.TemporaryDirectory(prefix="factory-e2e-prereview-sha-mismatch-") as td,
        ):
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, intake, state = _seed_frozen_run(
                target_repo, run_id="20261229-072003-sha-mismatch", ui_touched=False
            )
            ws = git_ops.prepare_worktree(
                target_repo, intake.run_id, "prereview-sha-mismatch", "main", workspace_setup=repo_cfg.workspace_setup
            )
            (ws.worktree_path / "README.md").write_text("# Demo Repo\nsha-mismatch\n", encoding="utf-8")
            git_ops.commit_changes(ws.worktree_path, "main", "feat(demo): sha mismatch")
            git_ops.push_branch(ws.worktree_path, ws.branch, force_with_lease=False)

            scm = StubSCM(origin_bare)
            pr = scm.create_or_update_pr(ws.worktree_path, "main", ws.branch, "feat(demo): sha mismatch", "body")
            stale_sha = "1" * 40
            scm.pr_status_hook = lambda snap, _n: replace(
                snap, head_sha=stale_sha, mergeable="MERGEABLE", merge_state_status="CLEAN"
            )

            state.state = State.REVIEWING
            state.worktree_path = str(ws.worktree_path)
            state.branch = ws.branch
            state.pr_number = pr.number
            state.pr_url = pr.url
            state.head_sha = pr.head_sha
            store.save_state(state)

            sleeps2: list[float] = []
            runner = StubRunner(lambda spec, res_p, aid: (_ for _ in ()).throw(AssertionError("CSR should not run")))
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=sleeps2.append)

            esc = engine._handle_reviewing(intake, state)
            self.assertEqual(esc.state, State.ESCALATED)
            self.assertIsNotNone(esc.escalation)
            assert esc.escalation is not None
            self.assertEqual(esc.escalation.code, "REVIEW_GATE_SHA_MISMATCH")
            self.assertGreaterEqual(scm.pr_status_calls, 2)
            self.assertEqual(len(sleeps2), scm.pr_status_calls - 1)
            self.assertEqual(runner.launch_count_for_stage("reviewing"), 0)

    def test_remote_branch_exists_uses_push_urls_and_redacts_credentials(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-pushurl-") as td:
            tmp = Path(td)
            origin_bare, target_repo, _ = _create_temp_git_env(tmp)
            push_bare = tmp / "push-target.git"
            subprocess.run(["git", "init", "--bare", str(push_bare)], check=True, capture_output=True)

            ws = git_ops.prepare_worktree(target_repo, "20261229-073001-pushurl", "pushurl-demo", "main")
            wt = ws.worktree_path
            (wt / "PUSHURL.txt").write_text("pushurl test\n", encoding="utf-8")
            git_ops.commit_changes(wt, "main", "feat(demo): pushurl test")

            # Configure a separate pushurl where the branch IS published (while fetch origin does NOT have it)
            _git(wt, "remote", "set-url", "--push", "origin", str(push_bare))
            git_ops.push_branch(wt, ws.branch, force_with_lease=False)

            # Verify fetch origin does not have the branch, but _remote_branch_exists detects it on pushurl
            fetch_heads = _git(origin_bare, "for-each-ref", "--format=%(refname)", f"refs/heads/{ws.branch}")
            self.assertEqual(fetch_heads, "")
            self.assertTrue(engine_helpers._remote_branch_exists(wt, ws.branch))

            # T-001 (F-008): HTTP(S) pushurl with embedded credentials (including explicit Git remote-helper
            # syntax such as https::https://... or https::user:token@...) must be rejected BEFORE invoking ls-remote
            for cred_url in (
                "https://user:s3cr3t-token@127.0.0.1:1/repo.git",
                "https::https://user:s3cr3t-token@127.0.0.1:1/repo.git",
                "http::https://user:s3cr3t-token@127.0.0.1:1/repo.git",
                "https:://user:s3cr3t-token@127.0.0.1:1/repo.git",
                "https::user:s3cr3t-token@127.0.0.1:1/repo.git",
                "https::user::s3cr3t-token@127.0.0.1:1/repo.git",
                "http::user::s3cr3t-token@127.0.0.1:1/repo.git",
                "https:::s3cr3t-token@127.0.0.1:1/repo.git",
                "https::https://user::s3cr3t-token@127.0.0.1:1/repo.git",
                "custom-helper::https://user:s3cr3t-token@127.0.0.1:1/repo.git",
                "custom-helper::https::https://user:s3cr3t-token@127.0.0.1:1/repo.git",
                "custom-helper::wrapper::HTTP:://user:s3cr3t-token@127.0.0.1:1/repo.git",
                "custom-helper::https::user::s3cr3t-token@127.0.0.1:1/repo.git",
                "https::wrapper::https://user::s3cr3t-token@127.0.0.1:1/repo.git",
            ):
                with self.subTest(cred_url=cred_url):
                    _git(wt, "remote", "set-url", "--push", "origin", cred_url)
                    with (
                        mock.patch.object(engine_helpers.subprocess, "run", wraps=subprocess.run) as run_spy,
                        self.assertRaises(git_ops.GitError) as ctx,
                    ):
                        engine_helpers._remote_branch_exists(wt, ws.branch)
                    err_msg = str(ctx.exception)
                    self.assertNotIn("s3cr3t-token", err_msg)
                    self.assertNotIn("127.0.0.1:1", err_msg)
                    self.assertIn("credential helper", err_msg.lower())
                    self.assertFalse(any("ls-remote" in call.args[0] for call in run_spy.call_args_list))

            self.assertFalse(
                engine_helpers._has_embedded_http_credentials("https::https://example.com/org/@team/repo.git")
            )
            self.assertFalse(
                engine_helpers._has_embedded_http_credentials("https::example.com/org/@team/repo.git")
            )
            self.assertFalse(
                engine_helpers._has_embedded_http_credentials("ssh://git@github.com/org/repo.git")
            )

            for safe_url in (
                "custom-helper::https::https://[::1]/org/@team/repo.git",
                "custom-helper::https::example.com/repo.git?owner=@team",
                "custom-helper::ssh://git@github.com/org/repo.git",
            ):
                with self.subTest(safe_url=safe_url):
                    self.assertFalse(engine_helpers._has_embedded_http_credentials(safe_url))

            # T-002 (F-009): secondary insteadOf rewrite mismatch must fail closed without leaking URLs or probing
            _git(wt, "config", "--unset-all", "remote.origin.pushurl")
            _git(wt, "remote", "set-url", "origin", "https://origin.example.com/org/repo.git")
            _git(wt, "config", "url.https://push.example.com/.pushInsteadOf", "https://origin.example.com/")
            _git(wt, "config", "url.https://mirror.example.com/.insteadOf", "https://push.example.com/")
            with (
                mock.patch.object(engine_helpers.subprocess, "run", wraps=subprocess.run) as run_spy,
                self.assertRaises(git_ops.GitError) as ctx,
            ):
                engine_helpers._remote_branch_exists(wt, ws.branch)
            rewrite_err = str(ctx.exception)
            self.assertNotIn("push.example.com", rewrite_err)
            self.assertNotIn("mirror.example.com", rewrite_err)
            self.assertNotIn("origin.example.com", rewrite_err)
            self.assertFalse(any("--heads" in call.args[0] for call in run_spy.call_args_list))
            _git(wt, "config", "--unset", "url.https://push.example.com/.pushInsteadOf")
            _git(wt, "config", "--unset", "url.https://mirror.example.com/.insteadOf")
            _git(wt, "remote", "set-url", "origin", str(origin_bare))

            # T-003 (F-011): ls-remote failure stderr containing credentials must be visibly redacted
            _git(wt, "remote", "set-url", "--push", "origin", "https://example.com/org/repo.git")
            real_run = subprocess.run

            def _fake_ls_remote_failure(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if "ls-remote" in cmd and "--heads" in cmd:
                    return subprocess.CompletedProcess(
                        cmd,
                        128,
                        stdout="",
                        stderr="fatal: Authentication failed for 'https://user:s3cr3t-token@example.com/org/repo.git/'\n",
                    )
                return real_run(cmd, *args, **kwargs)

            with (
                mock.patch.object(engine_helpers.subprocess, "run", side_effect=_fake_ls_remote_failure),
                self.assertRaises(git_ops.GitError) as ctx,
            ):
                engine_helpers._remote_branch_exists(wt, ws.branch)
            redacted_err = str(ctx.exception)
            self.assertNotIn("s3cr3t-token", redacted_err)
            self.assertIn("https://***@example.com/org/repo.git/", redacted_err)

    def test_e2e_heartbeat_sent_for_long_new_stages_and_skipped_for_short_or_disabled(self) -> None:
        # Scenario A: long IMPLEMENTING, VERIFYING(AUDIT_AND_WIKI), REVIEWING emit 1 heartbeat each;
        # short PLANNING emits 0 heartbeats; MERGED still sent at end; budgets/state.json/desktop untouched.
        with tempfile.TemporaryDirectory(prefix="factory-e2e-hb-long-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(
                target_repo, run_id="20261229-090000-hb-long", ui_touched=False
            )
            state.caller_agent_id = "agt-caller-hb"
            store.save_state(state)

            clock = _E2EHeartbeatClock(start=1000.0)
            hb_events: list[threading.Event] = []
            state_json_unchanged: list[bool] = []

            def _make_long_wait_hook(agent_id: str) -> Callable[[], AgentStatus]:
                def _hook() -> AgentStatus:
                    self.assertTrue(clock.wait_until_registered(timeout=2.0))
                    ev = threading.Event()
                    hb_events.append(ev)
                    before_json = (store.run_dir / "state.json").read_text(encoding="utf-8")
                    clock.advance(300.0)
                    self.assertTrue(ev.wait(timeout=2.0))
                    after_json = (store.run_dir / "state.json").read_text(encoding="utf-8")
                    state_json_unchanged.append(before_json == after_json)
                    return AgentStatus(agent_id=agent_id, status="idle", exit_code=0)

                return _hook

            runner: StubRunner | None = None

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                assert runner is not None
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    # Short stage (0s): do not advance clock -> 0 heartbeats
                    return {"status": "completed", "commit_message": "feat(demo): heartbeat long stages"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\nhb-long\n", encoding="utf-8")
                    runner.wait_hooks[agent_id] = _make_long_wait_hook(agent_id)
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    runner.wait_hooks[agent_id] = _make_long_wait_hook(agent_id)
                    return {"status": "passed", "commit_message": "feat(demo): heartbeat long stages"}
                if stage == "reviewing":
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / "csr-r1"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    runner.wait_hooks[agent_id] = _make_long_wait_hook(agent_id)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            runner = StubRunner(handle_agent)

            def _on_send(_aid: str, msg: str, _beh: str) -> None:
                if msg.startswith("[factory-notify] HEARTBEAT") and hb_events:
                    hb_events[-1].set()

            runner.send_hook = _on_send
            scm = StubSCM(origin_bare)
            engine = FactoryEngine(
                store,
                repo_cfg,
                runner,
                scm,
                sleep_fn=lambda _: None,
                clock_fn=clock.now,
                heartbeat_wait_fn=clock.wait_fn,
            )

            with mock.patch("factory.reporting.send_desktop_notification") as mock_desktop:
                final_state = engine.run_until_pause()

            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(state_json_unchanged, [True, True, True])
            self.assertEqual(final_state.budgets.dev_fix_rounds, 0)
            self.assertEqual(final_state.budgets.review_rounds, 0)
            self.assertEqual(final_state.budgets.local_fix_rounds, 0)
            self.assertEqual(final_state.budgets.ci_fix_rounds, 0)
            self.assertEqual(final_state.budgets.rebase_rounds, 0)
            # Only final MERGED triggers desktop notification (never heartbeats)
            mock_desktop.assert_called_once()

            self.assertEqual(len(runner.sent_messages), 4)
            hb_msgs = [m for _, m, _ in runner.sent_messages[:3]]
            merged_caller, merged_msg, merged_beh = runner.sent_messages[3]
            self.assertEqual(merged_caller, "agt-caller-hb")
            self.assertEqual(merged_beh, "queue")
            self.assertTrue(merged_msg.startswith("[factory-notify] MERGED"))

            for msg in hb_msgs:
                self.assertTrue(msg.startswith("[factory-notify] HEARTBEAT"))
                self.assertIn("repo=demo", msg)
                self.assertIn("run_id=20261229-090000-hb-long", msg)
                self.assertIn("Round: 1", msg)
                self.assertIn("本次等待耗时（单调时钟）", msg)
                self.assertIn("300s", msg)
            self.assertIn("Stage: IMPLEMENTING", hb_msgs[0])
            self.assertIn("Stage: VERIFYING/AUDIT_AND_WIKI", hb_msgs[1])
            self.assertIn("Stage: REVIEWING", hb_msgs[2])
            self.assertIsNotNone(final_state.pr_url)
            self.assertIn(final_state.pr_url, hb_msgs[2])

        # Scenario B: disabled via caller_agent_id=None, heartbeat_interval_sec=0, or legacy paseo_notify_events
        disabled_cases: list[tuple[str, str | None, int, list[str] | None, int]] = [
            ("no_caller", None, 300, None, 0),
            ("interval_zero", "agt-caller-off", 0, None, 1),
            (
                "legacy_events_without_heartbeat",
                "agt-caller-legacy",
                300,
                ["WAITING_HUMAN", "ESCALATED", "MERGED"],
                1,
            ),
        ]
        def _make_off_handler(
            case_label: str, case_clock: _E2EHeartbeatClock, runner_box: list[StubRunner]
        ) -> Callable[[AgentLaunchSpec, Path, str], dict[str, Any]]:
            def _handle_off(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": f"feat(demo): {case_label}"}
                if stage == "implementing":
                    (wt / "README.md").write_text(f"# Demo Repo\n{case_label}\n", encoding="utf-8")

                    def _long_off() -> AgentStatus:
                        case_clock.advance(600.0)
                        return AgentStatus(agent_id=agent_id, status="idle", exit_code=0)

                    runner_box[0].wait_hooks[agent_id] = _long_off
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": f"feat(demo): {case_label}"}
                if stage == "reviewing":
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / "csr-r1"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            return _handle_off

        for label, caller_id, interval_sec, notify_events, expected_total_msgs in disabled_cases:
            with (
                self.subTest(case=label),
                tempfile.TemporaryDirectory(prefix=f"factory-e2e-hb-off-{label}-") as td,
            ):
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                repo_cfg.heartbeat_interval_sec = interval_sec
                if notify_events is not None:
                    repo_cfg.paseo_notify_events = notify_events
                store, _, state = _seed_frozen_run(
                    target_repo, run_id=f"20261229-090100-off-{label}", ui_touched=False
                )
                state.caller_agent_id = caller_id
                store.save_state(state)

                clock = _E2EHeartbeatClock(start=0.0)
                runner_box: list[StubRunner] = []
                runner_off = StubRunner(_make_off_handler(label, clock, runner_box))
                runner_box.append(runner_off)
                engine_off = FactoryEngine(
                    store,
                    repo_cfg,
                    runner_off,
                    StubSCM(origin_bare),
                    sleep_fn=lambda _: None,
                    clock_fn=clock.now,
                    heartbeat_wait_fn=clock.wait_fn,
                )
                final_off = engine_off.run_until_pause()
                self.assertEqual(final_off.state, State.MERGED)
                hb_count = sum(1 for _, m, _ in runner_off.sent_messages if "[factory-notify] HEARTBEAT" in m)
                self.assertEqual(hb_count, 0)
                self.assertEqual(len(runner_off.sent_messages), expected_total_msgs)

    def test_e2e_heartbeat_crash_recovery_reattach_running_vs_settled_without_relaunch(self) -> None:
        # Subcase A: reattach still-running active_agent -> 0 relaunch, fresh wait timer (300s, no catch-up), MERGED
        with tempfile.TemporaryDirectory(prefix="factory-e2e-hb-reattach-run-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(
                target_repo, run_id="20261229-090200-reattach-run", ui_touched=False
            )
            _git(target_repo, "checkout", "-b", "factory/reattach-run")
            (target_repo / "README.md").write_text("# Demo Repo\nreattach running\n", encoding="utf-8")

            result_path = store.results_dir / "implementing-r1.json"
            result_path.write_text(
                json.dumps({"status": "completed", "modified_working_tree": True}), encoding="utf-8"
            )
            state.state = State.IMPLEMENTING
            state.worktree_path = str(target_repo)
            state.branch = "factory/reattach-run"
            state.created_worktree_by_factory = False
            state.commit_message = "fix(core): reattach running heartbeat"
            state.caller_agent_id = "agt-caller-reattach"
            state.active_agent = ActiveAgentRef(
                agent_id="preexisting-running-99",
                state=State.IMPLEMENTING,
                substep=None,
                round_num=1,
                provider="codex",
                result_path=str(result_path),
                launched_at="2020-01-01T00:00:00Z",
            )
            store.save_state(state)

            clock = _E2EHeartbeatClock(start=5000.0)
            hb_seen = threading.Event()

            def _handle_post_reattach(spec: AgentLaunchSpec, res_p: Path, agent_id: str) -> dict[str, Any]:
                del agent_id
                stage = spec.labels["factory_stage"]
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "fix(core): reattach running heartbeat"}
                if stage == "reviewing":
                    head = current_head_sha(Path(spec.cwd))
                    csr_dir = res_p.parent / "csr-r1"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected launch for stage {stage}")

            runner = StubRunner(_handle_post_reattach)
            runner.agents["preexisting-running-99"] = AgentStatus(
                agent_id="preexisting-running-99", status="running"
            )

            def _reattach_wait() -> AgentStatus:
                self.assertTrue(clock.wait_until_registered(timeout=2.0))
                clock.advance(300.0)
                self.assertTrue(hb_seen.wait(timeout=2.0))
                return AgentStatus(agent_id="preexisting-running-99", status="idle", exit_code=0)

            runner.wait_hooks["preexisting-running-99"] = _reattach_wait
            runner.send_hook = lambda _aid, msg, _beh: (
                hb_seen.set() if msg.startswith("[factory-notify] HEARTBEAT") else None
            )

            engine = FactoryEngine(
                store,
                repo_cfg,
                runner,
                StubSCM(origin_bare),
                sleep_fn=lambda _: None,
                clock_fn=clock.now,
                heartbeat_wait_fn=clock.wait_fn,
            )
            final_state = engine.run_until_pause()

            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(runner.launch_count_for_stage("implementing"), 0)
            hb_msgs = [m for _, m, _ in runner.sent_messages if m.startswith("[factory-notify] HEARTBEAT")]
            self.assertEqual(len(hb_msgs), 1)
            self.assertIn("Stage: IMPLEMENTING", hb_msgs[0])
            self.assertIn("5m00s (300s)", hb_msgs[0])

        # Subcase B: reattach already-settled active_agent -> runner.wait NOT called, 0 heartbeats, 0 relaunch
        with tempfile.TemporaryDirectory(prefix="factory-e2e-hb-reattach-idle-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(
                target_repo, run_id="20261229-090300-reattach-idle", ui_touched=False
            )
            _git(target_repo, "checkout", "-b", "factory/reattach-idle")
            (target_repo / "README.md").write_text("# Demo Repo\nreattach idle\n", encoding="utf-8")

            result_path = store.results_dir / "implementing-r1.json"
            result_path.write_text(
                json.dumps({"status": "completed", "modified_working_tree": True}), encoding="utf-8"
            )
            state.state = State.IMPLEMENTING
            state.worktree_path = str(target_repo)
            state.branch = "factory/reattach-idle"
            state.created_worktree_by_factory = False
            state.commit_message = "fix(core): reattach idle"
            state.caller_agent_id = "agt-caller-idle"
            state.active_agent = ActiveAgentRef(
                agent_id="preexisting-idle-77",
                state=State.IMPLEMENTING,
                substep=None,
                round_num=1,
                provider="codex",
                result_path=str(result_path),
                launched_at="2020-01-01T00:00:00Z",
            )
            store.save_state(state)

            clock_idle = _E2EHeartbeatClock(start=0.0)

            def _handle_idle(spec: AgentLaunchSpec, res_p: Path, agent_id: str) -> dict[str, Any]:
                del agent_id
                stage = spec.labels["factory_stage"]
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "fix(core): reattach idle"}
                if stage == "reviewing":
                    head = current_head_sha(Path(spec.cwd))
                    csr_dir = res_p.parent / "csr-r1"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected launch for stage {stage}")

            runner_idle = StubRunner(_handle_idle)
            runner_idle.agents["preexisting-idle-77"] = AgentStatus(
                agent_id="preexisting-idle-77", status="idle", exit_code=0
            )
            engine_idle = FactoryEngine(
                store,
                repo_cfg,
                runner_idle,
                StubSCM(origin_bare),
                sleep_fn=lambda _: None,
                clock_fn=clock_idle.now,
                heartbeat_wait_fn=clock_idle.wait_fn,
            )
            final_idle = engine_idle.run_until_pause()

            self.assertEqual(final_idle.state, State.MERGED)
            self.assertEqual(runner_idle.launch_count_for_stage("implementing"), 0)
            self.assertNotIn("preexisting-idle-77", [aid for aid, _ in runner_idle.wait_calls])
            hb_msgs_idle = [m for _, m, _ in runner_idle.sent_messages if m.startswith("[factory-notify] HEARTBEAT")]
            self.assertEqual(hb_msgs_idle, [])

    def test_e2e_heartbeat_timeout_runner_error_and_blocked_callback_preserve_semantics(self) -> None:
        # Subcase A: STAGE_TIMEOUT with blocked heartbeat callback -> immediate exit, stop(), ESCALATED, cancel future
        with tempfile.TemporaryDirectory(prefix="factory-e2e-hb-timeout-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            repo_cfg.runner.stage_timeout_sec = 777
            store, _, state = _seed_frozen_run(
                target_repo, run_id="20261229-090400-hb-timeout", ui_touched=False
            )
            state.caller_agent_id = "agt-caller-timeout"
            store.save_state(state)

            clock_a = _E2EHeartbeatClock(start=0.0)
            hb_entered = threading.Event()
            hb_release = threading.Event()
            impl_agent_ids: list[str] = []
            runner_a: StubRunner | None = None

            def _handle_timeout(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del result_path
                assert runner_a is not None
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): timeout case"}
                if stage == "implementing":
                    impl_agent_ids.append(agent_id)

                    def _wait_timeout() -> AgentStatus:
                        self.assertTrue(clock_a.wait_until_registered(timeout=2.0))
                        clock_a.advance(300.0)
                        self.assertTrue(hb_entered.wait(timeout=2.0))
                        return AgentStatus(agent_id=agent_id, status="timeout")

                    runner_a.wait_hooks[agent_id] = _wait_timeout
                    return {"status": "completed", "modified_working_tree": False}
                raise AssertionError(f"Unexpected stage: {stage}")

            runner_a = StubRunner(_handle_timeout)

            def _block_hb_only(_aid: str, msg: str, _beh: str) -> None:
                if msg.startswith("[factory-notify] HEARTBEAT"):
                    hb_entered.set()
                    hb_release.wait(timeout=5.0)

            runner_a.send_hook = _block_hb_only
            engine_a = FactoryEngine(
                store,
                repo_cfg,
                runner_a,
                StubSCM(origin_bare),
                sleep_fn=lambda _: None,
                clock_fn=clock_a.now,
                heartbeat_wait_fn=clock_a.wait_fn,
            )

            # Must complete while hb_release is STILL unset (does not block on inflight heartbeat)
            final_a = engine_a.run_until_pause()

            self.assertEqual(final_a.state, State.ESCALATED)
            self.assertIsNotNone(final_a.escalation)
            assert final_a.escalation is not None
            self.assertEqual(final_a.escalation.code, "STAGE_TIMEOUT")
            self.assertEqual(len(impl_agent_ids), 1)
            impl_aid = impl_agent_ids[0]
            self.assertIn((impl_aid, 777), runner_a.wait_calls)
            self.assertIn(impl_aid, runner_a.stopped)
            self.assertTrue((store.run_dir / "escalation-report.md").is_file())
            self.assertTrue(
                any(m.startswith("[factory-notify] ESCALATED") for _, m, _ in runner_a.sent_messages)
            )

            # Release blocked heartbeat and advance clock -> no additional heartbeats scheduled
            hb_count_before = sum(
                1 for _, m, _ in runner_a.sent_messages if m.startswith("[factory-notify] HEARTBEAT")
            )
            self.assertEqual(hb_count_before, 1)
            hb_release.set()
            clock_a.advance(900.0)
            threading.Event().wait(0.05)
            hb_count_after = sum(
                1 for _, m, _ in runner_a.sent_messages if m.startswith("[factory-notify] HEARTBEAT")
            )
            self.assertEqual(hb_count_after, 1)
            engine_a.abort("cleanup")

        # Subcase B: runner.wait raises RunnerError after a failed heartbeat -> stop(), ESCALATED, cancel future
        with tempfile.TemporaryDirectory(prefix="factory-e2e-hb-rerr-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, state = _seed_frozen_run(
                target_repo, run_id="20261229-090500-hb-rerr", ui_touched=False
            )
            state.caller_agent_id = "agt-caller-rerr"
            store.save_state(state)

            clock_b = _E2EHeartbeatClock(start=0.0)
            hb_failed = threading.Event()
            impl_agent_ids_b: list[str] = []
            runner_b: StubRunner | None = None

            def _handle_rerr(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del result_path
                assert runner_b is not None
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): runner error case"}
                if stage == "implementing":
                    impl_agent_ids_b.append(agent_id)

                    def _wait_raise() -> AgentStatus:
                        self.assertTrue(clock_b.wait_until_registered(timeout=2.0))
                        clock_b.advance(300.0)
                        self.assertTrue(hb_failed.wait(timeout=2.0))
                        raise RunnerError("daemon lost", code="RUNNER_UNAVAILABLE")

                    runner_b.wait_hooks[agent_id] = _wait_raise
                    return {"status": "completed", "modified_working_tree": False}
                raise AssertionError(f"Unexpected stage: {stage}")

            runner_b = StubRunner(_handle_rerr)

            def _fail_hb_send(_aid: str, msg: str, _beh: str) -> None:
                if msg.startswith("[factory-notify] HEARTBEAT"):
                    hb_failed.set()
                    raise RunnerError("paseo hb unavailable", code="RUNNER_UNAVAILABLE")

            runner_b.send_hook = _fail_hb_send
            engine_b = FactoryEngine(
                store,
                repo_cfg,
                runner_b,
                StubSCM(origin_bare),
                sleep_fn=lambda _: None,
                clock_fn=clock_b.now,
                heartbeat_wait_fn=clock_b.wait_fn,
            )

            final_b = engine_b.run_until_pause()

            self.assertEqual(final_b.state, State.ESCALATED)
            self.assertIsNotNone(final_b.escalation)
            assert final_b.escalation is not None
            self.assertEqual(final_b.escalation.code, "RUNNER_UNAVAILABLE")
            self.assertEqual(len(impl_agent_ids_b), 1)
            self.assertIn(impl_agent_ids_b[0], runner_b.stopped)
            self.assertEqual(final_b.budgets.dev_fix_rounds, 0)
            self.assertEqual(final_b.budgets.review_rounds, 0)
            notify_log = store.logs_dir / "notify.log"
            self.assertTrue(notify_log.is_file())
            log_text = notify_log.read_text(encoding="utf-8")
            self.assertIn("event=HEARTBEAT", log_text)
            self.assertIn("paseo hb unavailable", log_text)

            # Advance clock after failure -> no new heartbeats
            hb_before_b = sum(
                1 for _, m, _ in runner_b.sent_messages if m.startswith("[factory-notify] HEARTBEAT")
            )
            self.assertEqual(hb_before_b, 1)
            clock_b.advance(900.0)
            threading.Event().wait(0.05)
            hb_after_b = sum(
                1 for _, m, _ in runner_b.sent_messages if m.startswith("[factory-notify] HEARTBEAT")
            )
            self.assertEqual(hb_after_b, 1)
            engine_b.abort("cleanup")

    def test_e2e_remote_merge_conflict_compensates_and_merges_with_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-conflict-comp-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            repo_cfg.budgets.max_review_rounds = 1
            repo_cfg.budgets.max_conflict_review_compensations = 3
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-130000-conflict-comp", ui_touched=False
            )

            review_calls = 0
            resolve_calls = 0
            rereview_entry_snapshot: dict[str, Any] = {}
            sha1_holder: list[str] = []
            sha2_holder: list[str] = []

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                nonlocal review_calls, resolve_calls
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): add conflict compensation test"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\nv1\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): add conflict compensation test"}
                if stage == "reviewing":
                    review_calls += 1
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / f"csr-r{review_calls}"
                    if review_calls == 1:
                        _, final_p = _write_csr_artifacts(
                            csr_dir, head_sha=head, merge_allowed=False, blocking_fps=["fp-r1"]
                        )
                    elif review_calls == 2:
                        sha1_holder.append(head)
                        _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    elif review_calls == 3:
                        snap = store.load_state()
                        rereview_entry_snapshot["conflict_review_compensations"] = snap.conflict_review_compensations
                        rereview_entry_snapshot["last_review_merge_allowed"] = snap.last_review_merge_allowed
                        rereview_entry_snapshot["pending"] = snap.pending_conflict_review_compensation
                        rereview_entry_snapshot["head_sha"] = snap.head_sha
                        _, final_p = _write_csr_artifacts(
                            csr_dir, head_sha=head, merge_allowed=False, blocking_fps=["fp-post-conflict"]
                        )
                    else:
                        _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {
                        "status": "completed",
                        "csr_run_dir": str(csr_dir),
                        "final_json_path": str(final_p),
                        "summary": f"CSR review round {review_calls}",
                    }
                if stage == "resolving":
                    resolve_calls += 1
                    (wt / "README.md").write_text(f"# Demo Repo\nresolved-r{resolve_calls}\n", encoding="utf-8")
                    return {"status": "resolved", "modified_working_tree": True, "summary": f"Fixed round {resolve_calls}"}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            conflict_injected = False

            def _inject_merging_conflict(pr: PRSnapshot, _calls: int) -> PRSnapshot:
                nonlocal conflict_injected
                if scm.ci_success_seen and not conflict_injected:
                    conflict_injected = True
                    return replace(pr, mergeable="CONFLICTING", merge_state_status="DIRTY")
                return pr

            scm.pr_status_hook = _inject_merging_conflict
            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            paused = engine.run_until_pause()
            self.assertEqual(paused.state, State.ESCALATED)
            self.assertIsNotNone(paused.escalation)
            assert paused.escalation is not None
            self.assertEqual(paused.escalation.code, "MERGE_CONFLICT")
            self.assertEqual(paused.budgets.review_rounds, 1)
            self.assertTrue(paused.last_review_merge_allowed)
            self.assertEqual(len(sha1_holder), 1)
            sha1 = sha1_holder[0]
            self.assertEqual(paused.head_sha, sha1)
            self.assertEqual(paused.conflict_review_compensations, 0)
            self.assertIsNotNone(paused.pending_conflict_review_compensation)
            assert paused.pending_conflict_review_compensation is not None
            self.assertEqual(paused.pending_conflict_review_compensation.source, "merging_pr_conflict")
            self.assertEqual(paused.pending_conflict_review_compensation.invalidated_head_sha, sha1)

            esc_report = (store.run_dir / "escalation-report.md").read_text(encoding="utf-8")
            self.assertIn("pending_compensation", esc_report)
            self.assertIn("merging_pr_conflict", esc_report)
            self.assertIn(sha1, esc_report)
            self.assertIn("`conflict_compensated`: 0", esc_report)
            self.assertIn("`effective_limit`: 1", esc_report)

            # Resolve conflict in worktree to produce sha2 != sha1 and resume with --reverify
            wt = Path(paused.worktree_path or "")
            (wt / "README.md").write_text("# Demo Repo\nresolved-merge-conflict-sha2\n", encoding="utf-8")
            _git(wt, "add", "README.md")
            _git(wt, "commit", "-m", "fix(demo): resolve remote merge conflict")
            sha2 = current_head_sha(wt)
            self.assertNotEqual(sha2, sha1)
            sha2_holder.append(sha2)

            resumed = apply_resume(paused, repo_cfg, reverify=True)
            store.save_state(resumed)

            final_state = engine.run_until_pause()
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(rereview_entry_snapshot["conflict_review_compensations"], 1)
            self.assertFalse(rereview_entry_snapshot["last_review_merge_allowed"])
            self.assertIsNone(rereview_entry_snapshot["pending"])
            self.assertEqual(rereview_entry_snapshot["head_sha"], sha2)
            self.assertEqual(final_state.budgets.review_rounds, 2)
            self.assertEqual(final_state.conflict_review_compensations, 1)
            self.assertEqual(final_state.extra_budgets.review_rounds, 0)
            self.assertIsNone(final_state.pending_conflict_review_compensation)
            self.assertEqual(review_calls, 4)
            self.assertEqual(resolve_calls, 2)

            delivery_report = (store.run_dir / "delivery-report.md").read_text(encoding="utf-8")
            self.assertIn("## 检视额度明细", delivery_report)
            self.assertIn("`base_limit`: 1", delivery_report)
            self.assertIn("`used`: 2", delivery_report)
            self.assertIn("`manual_extra`: 0", delivery_report)
            self.assertIn("`conflict_compensated`: 1 / `compensation_cap`: 3", delivery_report)
            self.assertIn("`effective_limit`: 2 | `remaining`: 0", delivery_report)
            self.assertIn("merging_pr_conflict", delivery_report)
            self.assertIn(sha1, delivery_report)
            self.assertIn(sha2, delivery_report)

    def test_e2e_rebase_conflict_verify_push_retry_and_queue_park_grant_once(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-e2e-rebase-retry-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-130100-rebase-retry", ui_touched=False
            )

            review_calls = 0
            fail_review_once_after_comp = True
            seen_review_after_comp: dict[str, Any] = {}

            def push_conflicting_upstream() -> None:
                upstream = tmp / "upstream-conflict"
                subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
                _git(upstream, "config", "user.name", "Upstream")
                _git(upstream, "config", "user.email", "upstream@example.com")
                (upstream / "README.md").write_text("# Demo Repo\nupstream-conflicting-line\n", encoding="utf-8")
                _git(upstream, "add", "README.md")
                _git(upstream, "commit", "-m", "docs: conflicting main change")
                _git(upstream, "push", "origin", "main")

            def handle_agent(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                nonlocal review_calls, fail_review_once_after_comp
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): rebase retry test"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\nfeature-branch-line\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): rebase retry test"}
                if stage == "reviewing":
                    review_calls += 1
                    head = current_head_sha(wt)
                    if review_calls == 2 and fail_review_once_after_comp:
                        fail_review_once_after_comp = False
                        snap = store.load_state()
                        seen_review_after_comp["conflict_review_compensations"] = snap.conflict_review_compensations
                        seen_review_after_comp["pending"] = snap.pending_conflict_review_compensation
                        seen_review_after_comp["keys"] = list(snap.compensated_review_keys)
                        seen_review_after_comp["merge_allowed"] = snap.last_review_merge_allowed
                        raise RunnerError("simulated restart in REVIEWING", code="RUNNER_UNAVAILABLE")
                    csr_dir = result_path.parent / f"csr-r{review_calls}"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {
                        "status": "completed",
                        "csr_run_dir": str(csr_dir),
                        "final_json_path": str(final_p),
                    }
                raise AssertionError(f"Unexpected stage: {stage}")

            scm = StubSCM(origin_bare)
            scm.behind_wait_for_ci_success = True
            scm.behind_once_hook = push_conflicting_upstream
            runner = StubRunner(handle_agent)
            engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)

            # 1) Hit real local rebase conflict in MERGING on approved sha1
            paused = engine.run_until_pause()
            self.assertEqual(paused.state, State.ESCALATED)
            self.assertIsNotNone(paused.escalation)
            assert paused.escalation is not None
            self.assertEqual(paused.escalation.code, "MERGE_CONFLICT")
            sha1 = paused.head_sha
            pr_num = paused.pr_number
            self.assertIsNotNone(sha1)
            self.assertIsNotNone(pr_num)
            assert sha1 is not None and pr_num is not None
            self.assertEqual(paused.conflict_review_compensations, 0)
            self.assertIsNotNone(paused.pending_conflict_review_compensation)
            assert paused.pending_conflict_review_compensation is not None
            self.assertEqual(paused.pending_conflict_review_compensation.source, "merging_rebase_conflict")
            self.assertEqual(paused.pending_conflict_review_compensation.invalidated_head_sha, sha1)

            # 2) Resolve conflict locally onto origin/main -> sha2 != sha1
            wt = Path(paused.worktree_path or "")
            _git(wt, "fetch", "origin", "main")
            rebase_proc = subprocess.run(
                ["git", "-C", str(wt), "rebase", "origin/main"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(rebase_proc.returncode, 0)
            (wt / "README.md").write_text("# Demo Repo\nresolved-both-lines\n", encoding="utf-8")
            _git(wt, "add", "README.md")
            env = dict(os.environ, GIT_EDITOR="true")
            subprocess.run(["git", "-C", str(wt), "rebase", "--continue"], check=True, capture_output=True, env=env)
            sha2 = current_head_sha(wt)
            self.assertNotEqual(sha2, sha1)

            # 3) Resume with --reverify and park in QUEUED -> 0 granted, pending preserved
            resumed = apply_resume(paused, repo_cfg, reverify=True)
            parked = park_resumed_in_queue(
                paused, resumed, queued_at="2026-12-29T13:01:30Z", block_reason="REPO_BUSY"
            )
            store.save_state(parked)
            self.assertEqual(parked.state, State.QUEUED)
            self.assertEqual(parked.conflict_review_compensations, 0)
            self.assertEqual(parked.pending_conflict_review_compensation, paused.pending_conflict_review_compensation)

            # 4) Activate from QUEUED -> REVERIFYING, inject verify failure -> POST_REBASE_VERIFY_FAILED
            (wt / ".fail-verify").write_text("inject verify failure\n", encoding="utf-8")
            paused_verify = engine.run_until_pause()
            self.assertEqual(paused_verify.state, State.ESCALATED)
            assert paused_verify.escalation is not None
            self.assertEqual(paused_verify.escalation.code, "POST_REBASE_VERIFY_FAILED")
            self.assertEqual(paused_verify.conflict_review_compensations, 0)
            self.assertEqual(
                paused_verify.pending_conflict_review_compensation,
                paused.pending_conflict_review_compensation,
            )

            # 5) Clear verify failure, resume, inject git push failure -> GIT_PUSH_FAILED
            (wt / ".fail-verify").unlink()
            resumed_push = apply_resume(paused_verify, repo_cfg)
            store.save_state(resumed_push)
            with mock.patch(
                "factory.engine_stages.git_ops.push_branch",
                side_effect=git_ops.GitError("simulated push failure"),
            ):
                paused_push = engine.run_until_pause()
            self.assertEqual(paused_push.state, State.ESCALATED)
            assert paused_push.escalation is not None
            self.assertEqual(paused_push.escalation.code, "GIT_PUSH_FAILED")
            self.assertEqual(paused_push.conflict_review_compensations, 0)
            self.assertEqual(
                paused_push.pending_conflict_review_compensation,
                paused.pending_conflict_review_compensation,
            )

            # 6) Resume again, verify + push succeed -> REVERIFYING -> REVIEWING grants +1 once
            resumed_ok = apply_resume(paused_push, repo_cfg)
            store.save_state(resumed_ok)
            paused_in_review = engine.run_until_pause()
            self.assertEqual(paused_in_review.state, State.ESCALATED)
            assert paused_in_review.escalation is not None
            self.assertEqual(paused_in_review.escalation.code, "RUNNER_UNAVAILABLE")
            self.assertEqual(paused_in_review.escalation.paused_from_state, State.REVIEWING)
            expected_key = f"pr:{pr_num}:head:{sha1}"
            self.assertEqual(seen_review_after_comp["conflict_review_compensations"], 1)
            self.assertIsNone(seen_review_after_comp["pending"])
            self.assertEqual(seen_review_after_comp["keys"], [expected_key])
            self.assertFalse(seen_review_after_comp["merge_allowed"])

            # 7) Restart fresh FactoryEngine in REVIEWING and complete to MERGED -> count remains 1
            resumed_review = apply_resume(paused_in_review, repo_cfg)
            store.save_state(resumed_review)
            restarted_engine = FactoryEngine(store, repo_cfg, runner, scm, sleep_fn=lambda _: None)
            final_state = restarted_engine.run_until_pause()
            self.assertEqual(final_state.state, State.MERGED)
            self.assertEqual(final_state.conflict_review_compensations, 1)
            self.assertIsNone(final_state.pending_conflict_review_compensation)
            self.assertEqual(final_state.compensated_review_keys, [expected_key])

    def test_e2e_conflict_compensation_skips_unchanged_head_and_non_qualifying_paths(self) -> None:
        # Subcase A: Pre-verify rebase conflict (VERIFYING MERGE_CONFLICT) does not arm compensation
        with tempfile.TemporaryDirectory(prefix="factory-e2e-skip-preverify-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-130200-skip-preverify", ui_touched=False
            )

            def _handle_preverify(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del result_path, agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): preverify conflict"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\nlocal-change\n", encoding="utf-8")
                    # Advance origin/main with conflicting change before VERIFYING rebase
                    upstream = tmp / "upstream-preverify"
                    subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
                    _git(upstream, "config", "user.name", "Upstream")
                    _git(upstream, "config", "user.email", "upstream@example.com")
                    (upstream / "README.md").write_text("# Demo Repo\nmain-change\n", encoding="utf-8")
                    _git(upstream, "add", "README.md")
                    _git(upstream, "commit", "-m", "docs: conflicting upstream before verify")
                    _git(upstream, "push", "origin", "main")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): preverify conflict"}
                raise AssertionError(f"Unexpected stage: {stage}")

            engine_a = FactoryEngine(
                store, repo_cfg, StubRunner(_handle_preverify), StubSCM(origin_bare), sleep_fn=lambda _: None
            )
            paused_a = engine_a.run_until_pause()
            self.assertEqual(paused_a.state, State.ESCALATED)
            assert paused_a.escalation is not None
            self.assertEqual(paused_a.escalation.code, "MERGE_CONFLICT")
            self.assertEqual(paused_a.escalation.paused_from_state, State.VERIFYING)
            self.assertEqual(paused_a.conflict_review_compensations, 0)
            self.assertIsNone(paused_a.pending_conflict_review_compensation)
            engine_a.abort("cleanup")

        # Subcase B: Pre-review PR conflict guard (REVIEWING CONFLICTING) does not compensate
        with tempfile.TemporaryDirectory(prefix="factory-e2e-skip-prereview-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-130201-skip-prereview", ui_touched=False
            )

            def _handle_prereview(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): prereview conflict"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\nprereview-v1\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): prereview conflict"}
                if stage == "reviewing":
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / "csr-prereview"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm_b = StubSCM(origin_bare)
            prereview_conflict_once = True

            def _prereview_hook(pr: PRSnapshot, _calls: int) -> PRSnapshot:
                nonlocal prereview_conflict_once
                if prereview_conflict_once:
                    prereview_conflict_once = False
                    return replace(pr, mergeable="CONFLICTING", merge_state_status="DIRTY")
                return pr

            scm_b.pr_status_hook = _prereview_hook
            engine_b = FactoryEngine(store, repo_cfg, StubRunner(_handle_prereview), scm_b, sleep_fn=lambda _: None)
            paused_b = engine_b.run_until_pause()
            self.assertEqual(paused_b.state, State.ESCALATED)
            assert paused_b.escalation is not None
            self.assertEqual(paused_b.escalation.code, "MERGE_CONFLICT")
            self.assertEqual(paused_b.escalation.paused_from_state, State.REVIEWING)
            self.assertEqual(paused_b.conflict_review_compensations, 0)
            self.assertIsNone(paused_b.pending_conflict_review_compensation)

            wt_b = Path(paused_b.worktree_path or "")
            (wt_b / "README.md").write_text("# Demo Repo\nprereview-v2\n", encoding="utf-8")
            _git(wt_b, "add", "README.md")
            _git(wt_b, "commit", "-m", "fix(demo): resolve pre-review conflict")
            store.save_state(apply_resume(paused_b, repo_cfg, reverify=True))
            final_b = engine_b.run_until_pause()
            self.assertEqual(final_b.state, State.MERGED)
            self.assertEqual(final_b.conflict_review_compensations, 0)
            self.assertIsNone(final_b.pending_conflict_review_compensation)

        # Subcase C: Conflict-free MERGING BEHIND auto-rebase does not compensate
        with tempfile.TemporaryDirectory(prefix="factory-e2e-skip-behind-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-130202-skip-behind", ui_touched=False
            )

            def _push_clean_upstream() -> None:
                upstream = tmp / "upstream-clean"
                subprocess.run(["git", "clone", str(origin_bare), str(upstream)], check=True, capture_output=True)
                _git(upstream, "config", "user.name", "Upstream")
                _git(upstream, "config", "user.email", "upstream@example.com")
                (upstream / "CLEAN_UPSTREAM.md").write_text("clean advance\n", encoding="utf-8")
                _git(upstream, "add", "CLEAN_UPSTREAM.md")
                _git(upstream, "commit", "-m", "docs: clean advance")
                _git(upstream, "push", "origin", "main")

            def _handle_clean(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): clean behind rebase"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\nclean-feature\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): clean behind rebase"}
                if stage == "reviewing":
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / f"csr-{head[:8]}"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm_c = StubSCM(origin_bare)
            scm_c.behind_wait_for_ci_success = True
            scm_c.behind_once_hook = _push_clean_upstream
            engine_c = FactoryEngine(store, repo_cfg, StubRunner(_handle_clean), scm_c, sleep_fn=lambda _: None)
            final_c = engine_c.run_until_pause()
            self.assertEqual(final_c.state, State.MERGED)
            self.assertEqual(final_c.budgets.rebase_rounds, 1)
            self.assertEqual(final_c.conflict_review_compensations, 0)
            self.assertIsNone(final_c.pending_conflict_review_compensation)

        # Subcase D: max_conflict_review_compensations=0 (disabled) skips compensation
        with tempfile.TemporaryDirectory(prefix="factory-e2e-skip-disabled-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            repo_cfg.budgets.max_conflict_review_compensations = 0
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-130203-skip-disabled", ui_touched=False
            )

            def _handle_disabled(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): disabled compensation"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\ndisabled-v1\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): disabled compensation"}
                if stage == "reviewing":
                    head = current_head_sha(wt)
                    csr_dir = result_path.parent / f"csr-{head[:8]}"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm_d = StubSCM(origin_bare)
            conflict_d = False

            def _hook_d(pr: PRSnapshot, _calls: int) -> PRSnapshot:
                nonlocal conflict_d
                if scm_d.ci_success_seen and not conflict_d:
                    conflict_d = True
                    return replace(pr, mergeable="CONFLICTING", merge_state_status="DIRTY")
                return pr

            scm_d.pr_status_hook = _hook_d
            engine_d = FactoryEngine(store, repo_cfg, StubRunner(_handle_disabled), scm_d, sleep_fn=lambda _: None)
            paused_d = engine_d.run_until_pause()
            self.assertEqual(paused_d.state, State.ESCALATED)
            assert paused_d.escalation is not None
            self.assertEqual(paused_d.escalation.code, "MERGE_CONFLICT")
            wt_d = Path(paused_d.worktree_path or "")
            (wt_d / "README.md").write_text("# Demo Repo\ndisabled-v2\n", encoding="utf-8")
            _git(wt_d, "add", "README.md")
            _git(wt_d, "commit", "-m", "fix(demo): resolve conflict while disabled")
            store.save_state(apply_resume(paused_d, repo_cfg, reverify=True))
            final_d = engine_d.run_until_pause()
            self.assertEqual(final_d.state, State.MERGED)
            self.assertEqual(final_d.conflict_review_compensations, 0)
            self.assertIsNone(final_d.pending_conflict_review_compensation)
            self.assertTrue(
                any(
                    e.get("review_budget_compensation_skipped_reason") == "disabled"
                    for e in final_d.history
                )
            )

        # Subcase E: MERGING MERGE_CONFLICT resumed with --reverify on unchanged HEAD skips compensation
        with tempfile.TemporaryDirectory(prefix="factory-e2e-skip-unchanged-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            repo_cfg.budgets.max_conflict_review_compensations = 3
            store, _, _ = _seed_frozen_run(
                target_repo, run_id="20261229-130204-skip-unchanged", ui_touched=False
            )

            review_count_e = 0
            after_reverify_snap: dict[str, Any] = {}

            def _handle_unchanged(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                nonlocal review_count_e
                del agent_id
                wt = Path(spec.cwd)
                stage = spec.labels["factory_stage"]
                if stage == "planning":
                    return {"status": "completed", "commit_message": "feat(demo): unchanged head skip"}
                if stage == "implementing":
                    (wt / "README.md").write_text("# Demo Repo\nunchanged-v1\n", encoding="utf-8")
                    return {"status": "completed", "modified_working_tree": True}
                if stage == "verifying_audit":
                    return {"status": "passed", "commit_message": "feat(demo): unchanged head skip"}
                if stage == "reviewing":
                    review_count_e += 1
                    head = current_head_sha(wt)
                    if review_count_e == 2:
                        snap = store.load_state()
                        after_reverify_snap["comp"] = snap.conflict_review_compensations
                        after_reverify_snap["pending"] = snap.pending_conflict_review_compensation
                        after_reverify_snap["merge_allowed"] = snap.last_review_merge_allowed
                    csr_dir = result_path.parent / f"csr-r{review_count_e}"
                    _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                    return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                raise AssertionError(f"Unexpected stage: {stage}")

            scm_e = StubSCM(origin_bare)
            conflict_e = False

            def _hook_e(pr: PRSnapshot, _calls: int) -> PRSnapshot:
                nonlocal conflict_e
                if scm_e.ci_success_seen and not conflict_e:
                    conflict_e = True
                    return replace(pr, mergeable="CONFLICTING", merge_state_status="DIRTY")
                return pr

            scm_e.pr_status_hook = _hook_e
            engine_e = FactoryEngine(store, repo_cfg, StubRunner(_handle_unchanged), scm_e, sleep_fn=lambda _: None)
            paused_e = engine_e.run_until_pause()
            self.assertEqual(paused_e.state, State.ESCALATED)
            assert paused_e.escalation is not None
            self.assertEqual(paused_e.escalation.code, "MERGE_CONFLICT")
            self.assertIsNotNone(paused_e.pending_conflict_review_compensation)
            sha1_e = paused_e.head_sha

            # Resume with --reverify WITHOUT advancing HEAD (sha1 == sha1)
            store.save_state(apply_resume(paused_e, repo_cfg, reverify=True))
            final_e = engine_e.run_until_pause()
            self.assertEqual(final_e.state, State.MERGED)
            self.assertEqual(final_e.head_sha, sha1_e)
            self.assertEqual(after_reverify_snap["comp"], 0)
            self.assertIsNone(after_reverify_snap["pending"])
            self.assertFalse(after_reverify_snap["merge_allowed"])
            self.assertEqual(final_e.conflict_review_compensations, 0)
            self.assertIsNone(final_e.pending_conflict_review_compensation)
            self.assertTrue(
                any(
                    e.get("review_budget_compensation_skipped_reason") == "head_unchanged"
                    for e in final_e.history
                )
            )

    def test_e2e_dispatch_passes_origin_agent_id_independently_of_caller_and_preserves_active_reuse(self) -> None:
        # Subcase 1: origin_agent_id propagates across stages even when caller_agent_id differs or is None
        for label, origin_id, caller_id in (
            ("different-caller", "agt-origin-1", "agt-notify-other"),
            ("disabled-caller", "agt-origin-2", None),
            ("legacy-unbound", None, "agt-notify-only"),
        ):
            with tempfile.TemporaryDirectory(prefix=f"factory-e2e-origin-{label}-") as td:
                tmp = Path(td)
                origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
                repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                store, _, state = _seed_frozen_run(
                    target_repo, run_id=f"20261229-133000-{label}", ui_touched=False
                )
                state.origin_agent_id = origin_id
                state.caller_agent_id = caller_id
                store.save_state(state)

                def _handle(
                    spec: AgentLaunchSpec,
                    result_path: Path,
                    agent_id: str,
                    *,
                    case_label: str = label,
                ) -> dict[str, Any]:
                    del agent_id
                    wt = Path(spec.cwd)
                    stage = spec.labels["factory_stage"]
                    if stage == "planning":
                        return {"status": "completed", "commit_message": f"feat(demo): {case_label}"}
                    if stage == "implementing":
                        (wt / "README.md").write_text(f"# Demo Repo\n{case_label}\n", encoding="utf-8")
                        return {"status": "completed", "modified_working_tree": True}
                    if stage == "verifying_audit":
                        return {"status": "passed", "commit_message": f"feat(demo): {case_label}"}
                    if stage == "reviewing":
                        head = current_head_sha(wt)
                        csr_dir = result_path.parent / "csr-r1"
                        _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                        return {"status": "completed", "csr_run_dir": str(csr_dir), "final_json_path": str(final_p)}
                    raise AssertionError(f"Unexpected stage: {stage}")

                runner = StubRunner(_handle)
                engine = FactoryEngine(store, repo_cfg, runner, StubSCM(origin_bare), sleep_fn=lambda _: None)
                final_state = engine.run_until_pause()

                self.assertEqual(final_state.state, State.MERGED)
                stages_seen = [spec.labels["factory_stage"] for _, spec in runner.launches]
                self.assertEqual(stages_seen, ["planning", "implementing", "verifying_audit", "reviewing"])
                for _, spec in runner.launches:
                    self.assertEqual(spec.origin_agent_id, origin_id, f"stage={spec.labels['factory_stage']} ({label})")

        # Subcase 2: continuing an existing active_agent does not call runner.launch even when origin_agent_id is set
        with tempfile.TemporaryDirectory(prefix="factory-e2e-origin-reuse-") as td:
            tmp = Path(td)
            origin_bare, target_repo, csr_home = _create_temp_git_env(tmp)
            repo_cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            store, intake, state = _seed_frozen_run(
                target_repo, run_id="20261229-133100-origin-reuse", ui_touched=False
            )
            state.state = State.IMPLEMENTING
            state.worktree_path = str(target_repo)
            state.origin_agent_id = "agt-origin-reuse"
            state.caller_agent_id = "agt-caller-other"
            res_path = store.results_dir / "implementing-r1.json"
            res_path.write_text(json.dumps({"status": "completed", "modified_working_tree": False}), encoding="utf-8")
            state.active_agent = ActiveAgentRef(
                agent_id="preexisting-origin-agent",
                state=State.IMPLEMENTING,
                round_num=1,
                result_path=str(res_path),
            )
            store.save_state(state)

            def _fail_on_launch(spec: AgentLaunchSpec, result_path: Path, agent_id: str) -> dict[str, Any]:
                raise AssertionError(f"launch should not be called when reusing active_agent: {spec.labels}")

            runner_reuse = StubRunner(_fail_on_launch)
            runner_reuse.agents["preexisting-origin-agent"] = AgentStatus(
                agent_id="preexisting-origin-agent", status="idle", exit_code=0
            )
            engine_reuse = FactoryEngine(store, repo_cfg, runner_reuse, StubSCM(origin_bare), sleep_fn=lambda _: None)
            out = engine_reuse._dispatch_stage_agent(intake, state, State.IMPLEMENTING, None, 1)
            self.assertIsInstance(out, tuple)
            self.assertEqual(runner_reuse.launches, [])


class _E2EHeartbeatClock:
    """Deterministic manual monotonic clock + condition-backed wait_fn for E2E heartbeat tests."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)
        self._cond = threading.Condition()
        self._active_waiters: list[tuple[threading.Event, float]] = []

    def now(self) -> float:
        with self._cond:
            return self._now

    def advance(self, delta: float) -> float:
        with self._cond:
            self._now += float(delta)
            self._cond.notify_all()
            return self._now

    def wait_until_registered(self, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while not any(not ev.is_set() for ev, _ in self._active_waiters):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=min(0.01, remaining))
            return True

    def wait_fn(self, stop_event: threading.Event, delay: float) -> bool:
        with self._cond:
            target = self._now + float(delay)
            entry = (stop_event, target)
            self._active_waiters.append(entry)
            self._cond.notify_all()
            try:
                while not stop_event.is_set() and self._now < target:
                    self._cond.wait(timeout=0.005)
                return stop_event.is_set()
            finally:
                self._active_waiters.remove(entry)


if __name__ == "__main__":
    unittest.main()
