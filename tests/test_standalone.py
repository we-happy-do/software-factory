import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import repo_registry
from factory.doctor import run_doctor
from factory.engine_helpers import run_cmd, run_csr_resolve_comments
from factory.git_ops import prepare_worktree
from factory.store import RunStore
from tests.test_cli_e2e import (
    _HealthRunnerStub,
    _HealthySCMStub,
    _init_git_repo,
    _run_git,
)
from tests.test_origin_agent_binding_e2e import _E2EHarness, _init_git_repo_with_remote


class StandaloneTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = self.root / "repos.json"
        self.cfg.write_text(json.dumps({"repos": {}, "defaults": {"csr": {"home": str(self.root / "missing")}}}))
        env = patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}",
                         FACTORY_QUEUE_DIR=str(self.root / "queue"), FACTORY_TEST_STUB_MODE="1")
        env.start()
        self.addCleanup(env.stop)
        cli = self.root / "code-swarm-review"
        cli.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > arguments\n')
        cli.chmod(0o755)

    def test_empty_registry_hides_examples(self):
        with patch.object(repo_registry, "DEFAULT_USER_CONFIG_PATH", self.cfg):
            self.assertEqual(repo_registry.list_registered_repo_names(), [])
            with self.assertRaises(repo_registry.ConfigError):
                repo_registry.load_repo_config("traceboard")

    def test_doctor_checks_defaults_and_path_cli(self):
        rc, result = run_doctor(str(self.cfg), scm_factory=lambda _: _HealthySCMStub(),
                                runner_factory=lambda _: _HealthRunnerStub())
        self.assertEqual(rc, 0, result)
        self.assertIn("code-swarm-review", result["checks"][-1]["detail"])
        self.assertIn("0 repo", result["checks"][2]["detail"])

    def test_empty_csr_home_does_not_use_current_directory(self):
        self.cfg.write_text('{"repos": {}, "defaults": {"csr": {"home": ""}}}')
        self.assert_path_cli()

    def test_resolve_comments_with_path_cli(self):
        self.assert_path_cli()

    def assert_path_cli(self):
        ctx = SimpleNamespace(store=RunStore(self.root), repo_cfg=repo_registry.load_repo_config(self.root, self.cfg))
        ok, err, _ = run_csr_resolve_comments(ctx, self.root, dict(comments="c", decisions="d", resolutions="r"), "test")
        self.assertTrue(ok, err)
        self.assertEqual((self.root / "arguments").read_text().splitlines(),
                         ["resolve-comments", "--comments", "c", "--decisions", "d", "--resolutions", "r",
                          "--repo-root", str(self.root)])

    def test_check_only_unregistered_repo_runs_verify_on_each_attempt(self):
        repo = _init_git_repo(self.root / "demo")
        (repo / ".factory/repo.json").write_text('{"commands":{"check":["touch","checked"]}}')
        for require in (True, False):
            cfg = repo_registry.load_repo_config(repo, self.cfg, require_commands=require)
            ctx = SimpleNamespace(store=RunStore(self.root), repo_cfg=cfg)
            ok, err, _ = run_cmd(ctx, repo, "verify", "verify.log")
            self.assertTrue(ok, err)
            self.assertTrue((repo / "checked").exists())
            (repo / "checked").unlink()

    def test_local_skills_visible_in_clean_worktree(self):
        repo = _init_git_repo(self.root / "demo", configure=False)
        skill = Path(".agents/skills/local/SKILL.md")
        (repo / skill).parent.mkdir(parents=True)
        (repo / skill).write_text("local")
        tracked = Path(".agents/skills/tracked")
        (repo / tracked).mkdir()
        (repo / tracked / "SKILL.md").write_text("tracked")
        _run_git(repo, "add", "-f", str(tracked))
        (repo / ".git/info/exclude").write_text(".factory/\n")
        wt = prepare_worktree(repo, "run", "demo", "main").worktree_path
        self.assertFalse((wt / tracked).exists())
        self.assertTrue((wt / skill).is_file())
        self.assertEqual((wt / skill).read_text(), "local")
        self.assertEqual(_run_git(wt, "status", "--porcelain"), "")

    def test_skill_links_respect_explicit_git_includes_and_existing_files(self):
        repo = _init_git_repo(self.root / "demo", configure=False)
        wt = prepare_worktree(repo, "run", "demo", "main").worktree_path
        for base in (repo, wt):
            skills = base / ".agents/skills"
            (skills / "existing").mkdir(parents=True)
            (skills / "existing/SKILL.md").write_text(base.name)
        (repo / ".agents/skills/visible").mkdir()
        (wt / ".gitignore").write_text("!/.agents/skills/visible\n")
        before = _run_git(wt, "status", "--porcelain", "-uall")
        prepare_worktree(repo, "run", "demo", "main", sync_skills_script=self.root / "missing")
        self.assertEqual((wt / ".agents/skills/existing/SKILL.md").read_text(), wt.name)
        self.assertEqual(_run_git(wt, "status", "--porcelain", "-uall"), before)

    def test_unregistered_init_and_run_require_commands(self):
        harness = _E2EHarness(self.root)
        self.addCleanup(harness.cleanup_processes)
        repo, _ = _init_git_repo_with_remote(self.root, "demo")
        cfg = harness.write_config({})
        rc, result = harness.invoke_cli(["init", "--repo", str(repo), "--title", "demo", "--config", str(cfg)])
        self.assertNotEqual(rc, 0, result)
        self.assertIn(".factory/repo.json", result["message"])
        local = repo / ".factory/repo.json"
        local.parent.mkdir(exist_ok=True)
        commands = json.dumps({"commands": {key: ["touch", str(self.root / f"{key} marker")] for key in ("check", "verify")}})
        local.write_text(commands)
        _, run_dir, _ = harness.init_and_freeze(str(repo), "standalone", cfg)
        run = ["run", "--run", str(run_dir), "--config", str(cfg)]
        local.unlink()
        for extra in ([], ["--detach"]):
            rc, result = harness.invoke_cli([*run, *extra])
            self.assertNotEqual(rc, 0, result)
            self.assertIn(".factory/repo.json", result["message"])
        local.write_text(commands)
        rc, result = harness.invoke_cli(run)
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["state"], "MERGED", result)
        brief = next((run_dir / "prompts").glob("implementing-*-brief.md")).read_text()
        self.assertIn(shlex.join(["touch", str(self.root / "check marker")]), brief)
        self.assertTrue((self.root / "verify marker").exists())
