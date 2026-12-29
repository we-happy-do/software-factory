"""Unit and integration tests for L1 store, locking, repo_registry, cmd_runner, and notify."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from factory.cmd_runner import CommandResult, load_safe_env_template, run_logged_command
from factory.models import (
    DesignRef,
    IntakeSource,
    IntakeSpec,
    RunState,
    TargetRepoRef,
)
from factory.notify import send_desktop_notification
from factory.repo_registry import (
    ConfigError,
    list_registered_repo_names,
    load_repo_config,
    validate_template_env_paths,
)
from factory.states import State
from factory.store import (
    EXCLUDE_BEGIN_MARKER,
    EXCLUDE_END_MARKER,
    RunLockError,
    RunStore,
    StoreCorruptionError,
    ensure_factory_excluded,
    parse_pid_text,
    probe_lock,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "repos.example.json"


def _sample_intake(repo_root: Path) -> IntakeSpec:
    return IntakeSpec(
        run_id="20261228-100000-test-run",
        created_at="2026-12-28T10:00:00+08:00",
        source=IntakeSource(type="conversation", ref="session:1", author="owner"),
        target_repo=TargetRepoRef(name="demo", root=str(repo_root), base_branch="main"),
        title="Add atomic store",
        summary="Verify L1 store round-trip and fail-closed corruption handling.",
        design=DesignRef(
            spec_path=".factory/runs/20261228-100000-test-run/design.md",
            frozen=True,
            frozen_by="human",
            frozen_at="2026-12-28T10:05:00+08:00",
        ),
        risk_tier="tier_b",
        ui_touched=False,
        acceptance_criteria=["Atomic writes leave no temp artifacts"],
    )


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Factory Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Factory Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=env, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, env=env, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: initial commit"],
        cwd=repo_dir,
        env=env,
        check=True,
        capture_output=True,
    )


class TestStoreAndLocking(unittest.TestCase):
    def test_atomic_state_save_and_corrupt_json_raises_store_corruption_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-001"
            store = RunStore(run_dir)
            store.ensure_layout()

            self.assertTrue((run_dir / "logs").is_dir())
            self.assertTrue((run_dir / "prompts").is_dir())
            self.assertTrue((run_dir / "results").is_dir())

            intake = _sample_intake(Path(tmp))
            store.save_intake(intake)
            self.assertEqual(store.load_intake(), intake)

            state = RunState(
                run_id=intake.run_id,
                repo_name="demo",
                state=State.PLANNING,
                created_at="2026-12-28T10:00:00+08:00",
                updated_at="2026-12-28T10:05:00+08:00",
                branch="factory/demo",
            )
            store.save_state(state)
            self.assertEqual(store.load_state(), state)

            # No leftover temp files in run_dir after atomic write
            leftover_tmps = list(run_dir.glob("*.tmp"))
            self.assertEqual(leftover_tmps, [])

            # Log write succeeds inside logs/ and blocks traversal
            log_path = store.write_log("verify.log", "hello\nworld\n")
            self.assertEqual(log_path, run_dir / "logs" / "verify.log")
            self.assertEqual(log_path.read_text(encoding="utf-8"), "hello\nworld\n")
            with self.assertRaises(ValueError):
                store.write_log("../escape.log", "bad")

            # Review Focus #1: truncated state.json raises StoreCorruptionError without overwriting
            raw_valid = store.state_path.read_text(encoding="utf-8")
            truncated = raw_valid[:25]
            store.state_path.write_text(truncated, encoding="utf-8")

            with self.assertRaises(StoreCorruptionError):
                store.load_state()

            # File must remain untouched (not overwritten or auto-reset)
            self.assertEqual(store.state_path.read_text(encoding="utf-8"), truncated)

            # Non-object JSON also raises StoreCorruptionError without overwriting
            store.state_path.write_text("[1, 2, 3]\n", encoding="utf-8")
            with self.assertRaises(StoreCorruptionError):
                store.load_state()
            self.assertEqual(store.state_path.read_text(encoding="utf-8"), "[1, 2, 3]\n")

            # Schema-invalid object JSON also raises StoreCorruptionError without overwriting
            bad_schema = json.dumps({"run_id": 123, "repo_name": "demo"})
            store.state_path.write_text(bad_schema, encoding="utf-8")
            with self.assertRaises(StoreCorruptionError):
                store.load_state()
            self.assertEqual(store.state_path.read_text(encoding="utf-8"), bad_schema)

    def test_lock_prevents_double_run_and_recovers_after_child_sigkill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-lock"
            store = RunStore(run_dir)
            store.ensure_layout()

            child_code = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from factory.store import RunStore\n"
                f"store = RunStore(Path({str(run_dir)!r}))\n"
                "with store.acquire_lock():\n"
                "    print('LOCKED', flush=True)\n"
                "    time.sleep(60)\n"
            )
            env = os.environ.copy()
            existing_py = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{REPO_ROOT}{os.pathsep}{existing_py}" if existing_py else str(REPO_ROOT)
            )

            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                assert proc.stdout is not None
                ready_line = proc.stdout.readline().strip()
                self.assertEqual(ready_line, "LOCKED")

                # While child holds lock, parent must fail immediately with RunLockError
                with self.assertRaises(RunLockError), store.acquire_lock():
                    pass

                # Abruptly SIGKILL child (cannot run finally / cleanup)
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, -signal.SIGKILL)
                self.assertTrue(store.lock_path.is_file())

                # Kernel released flock; parent immediately acquires lock cleanly
                acquired = False
                with store.acquire_lock():
                    acquired = True
                    # Nested lock attempt while parent holds lock must fail
                    with self.assertRaises(RunLockError), store.acquire_lock():
                        pass
                self.assertTrue(acquired)

                # After normal exit, lock can be acquired again
                with store.acquire_lock():
                    pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

    def test_probe_lock_detects_missing_unlocked_and_externally_held_lock(self) -> None:
        self.assertEqual(parse_pid_text("pid=42\n"), 42)
        self.assertEqual(parse_pid_text(" 42 "), 42)
        self.assertIsNone(parse_pid_text(f"pid={os.getpid()}\n", exclude_self=True))
        self.assertEqual(parse_pid_text(f"pid={os.getpid()}\n", exclude_self=False), os.getpid())
        self.assertIsNone(parse_pid_text("pid=0\n"))
        self.assertIsNone(parse_pid_text("pid=-5\n"))
        self.assertIsNone(parse_pid_text("not-a-pid\n"))
        self.assertIsNone(parse_pid_text(""))

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-probe"
            store = RunStore(run_dir)
            store.ensure_layout()

            # 1. Non-existent worker.lock -> (False, None)
            self.assertFalse(store.lock_path.exists())
            self.assertEqual(probe_lock(store.lock_path), (False, None))
            self.assertEqual(store.probe_lock(), (False, None))

            # 2. Unlocked existing worker.lock -> (False, None)
            store.lock_path.write_text("pid=999999\n", encoding="utf-8")
            self.assertEqual(probe_lock(store.lock_path), (False, None))
            self.assertEqual(store.probe_lock(), (False, None))

            # 3. Subprocess holding LOCK_EX with pid=<child_pid>
            child_code = (
                "import fcntl, os, time\n"
                "from pathlib import Path\n"
                f"lock_path = Path({str(store.lock_path)!r})\n"
                "fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)\n"
                "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "os.ftruncate(fd, 0)\n"
                "os.lseek(fd, 0, os.SEEK_SET)\n"
                "os.write(fd, f'pid={os.getpid()}\\n'.encode('ascii'))\n"
                "os.fsync(fd)\n"
                "print('LOCKED', flush=True)\n"
                "time.sleep(60)\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                self.assertEqual(proc.stdout.readline().strip(), "LOCKED")
                self.assertEqual(probe_lock(store.lock_path), (True, proc.pid))
                self.assertEqual(store.probe_lock(), (True, proc.pid))

                # 4. After SIGKILL, kernel releases flock -> (False, None)
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
                self.assertEqual(probe_lock(store.lock_path), (False, None))
                self.assertEqual(store.probe_lock(), (False, None))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

            # 5. In-process acquire_lock -> (True, None) because self-PID is excluded
            with store.acquire_lock():
                self.assertEqual(probe_lock(store.lock_path), (True, None))
                self.assertEqual(store.probe_lock(), (True, None))

            self.assertEqual(probe_lock(store.lock_path), (False, None))

    def test_ensure_factory_excluded_idempotent_across_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            main_repo = tmp_path / "main-repo"
            worktree_dir = tmp_path / "wt-feature"
            _init_git_repo(main_repo)

            subprocess.run(
                ["git", "worktree", "add", "-b", "feat/wt", str(worktree_dir)],
                cwd=main_repo,
                check=True,
                capture_output=True,
            )

            # First call writes the managed block to shared <git-common-dir>/info/exclude
            changed_first = ensure_factory_excluded(main_repo)
            self.assertTrue(changed_first)

            common_dir = main_repo / ".git"
            exclude_file = common_dir / "info" / "exclude"
            content_first = exclude_file.read_text(encoding="utf-8")
            self.assertEqual(content_first.count(EXCLUDE_BEGIN_MARKER), 1)
            self.assertEqual(content_first.count(EXCLUDE_END_MARKER), 1)
            self.assertIn(".factory/", content_first)

            # Subsequent calls from worktree and main repo are idempotent no-ops
            self.assertFalse(ensure_factory_excluded(worktree_dir))
            self.assertFalse(ensure_factory_excluded(main_repo))

            # Concurrent calls across main repo and worktree never duplicate or corrupt block
            targets = [main_repo, worktree_dir] * 6
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(ensure_factory_excluded, targets))
            self.assertFalse(any(results))

            content_after = exclude_file.read_text(encoding="utf-8")
            self.assertEqual(content_after.count(EXCLUDE_BEGIN_MARKER), 1)
            self.assertEqual(content_after.count(EXCLUDE_END_MARKER), 1)

            # Verify .factory/ files do not dirty git status in either main repo or worktree
            for repo_path in (main_repo, worktree_dir):
                probe = repo_path / ".factory" / "runs" / "r1" / "state.json"
                probe.parent.mkdir(parents=True, exist_ok=True)
                probe.write_text("{}", encoding="utf-8")
                status = subprocess.run(
                    ["git", "status", "--porcelain"],
                    cwd=repo_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(status.stdout.strip(), "")

            # Second repo where .gitignore already ignores .factory/ must skip info/exclude
            ignored_repo = tmp_path / "ignored-repo"
            _init_git_repo(ignored_repo)
            (ignored_repo / ".gitignore").write_text(".factory/\n", encoding="utf-8")
            self.assertFalse(ensure_factory_excluded(ignored_repo))

            ignored_exclude = ignored_repo / ".git" / "info" / "exclude"
            exclude_text = (
                ignored_exclude.read_text(encoding="utf-8") if ignored_exclude.is_file() else ""
            )
            self.assertNotIn(EXCLUDE_BEGIN_MARKER, exclude_text)


class TestRepoRegistryAndEnvTemplates(unittest.TestCase):
    def test_three_layer_config_merge_and_rejects_secret_env_templates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "traceboard-local"
            target_repo.mkdir()

            # Layer 2: user config overriding defaults + traceboard root/runner
            user_cfg_path = tmp_path / "user-repos.json"
            user_cfg = {
                "version": 1,
                "defaults": {
                    "csr": {"max_review_rounds": 4},
                    "budgets": {"max_local_fix_rounds": 5},
                    "runner": {"default_provider": "codex"},
                },
                "repos": {
                    "traceboard": {
                        "root": str(target_repo),
                        "commands": {
                            "check": ["npm", "run", "check:fast"],
                        },
                    }
                },
            }
            user_cfg_path.write_text(json.dumps(user_cfg), encoding="utf-8")

            # Layer 3: target repo .factory/repo.json overriding layer 2 & layer 1
            repo_override_dir = target_repo / ".factory"
            repo_override_dir.mkdir()
            repo_override = {
                "merge_method": "rebase",
                "budgets": {"max_ci_fix_rounds": 6},
                "command_env_template_files": [".env.example"],
                "commands": {
                    "verify": ["npm", "run", "verify:custom"],
                },
            }
            (repo_override_dir / "repo.json").write_text(
                json.dumps(repo_override), encoding="utf-8"
            )

            cfg_by_name = load_repo_config(
                "traceboard",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            cfg_by_path = load_repo_config(
                target_repo,
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(cfg_by_name, cfg_by_path)

            # Layer 1 preserved
            self.assertEqual(cfg_by_name.budgets.max_dev_fix_rounds, 2)
            self.assertIn("better-paseo-antigravity", cfg_by_name.runner.provider_modes)
            self.assertIsNotNone(cfg_by_name.ui_evidence)
            assert cfg_by_name.ui_evidence is not None
            self.assertEqual(cfg_by_name.ui_evidence.upload_strategy, "gist_git")

            # Layer 2 overrides Layer 1
            self.assertEqual(cfg_by_name.runner.default_provider, "codex")
            self.assertEqual(cfg_by_name.budgets.max_review_rounds, 4)
            self.assertEqual(cfg_by_name.budgets.max_local_fix_rounds, 5)
            self.assertEqual(cfg_by_name.commands["check"], ["npm", "run", "check:fast"])

            # Layer 3 overrides Layer 2 & Layer 1
            self.assertEqual(cfg_by_name.merge_method, "rebase")
            self.assertEqual(cfg_by_name.budgets.max_ci_fix_rounds, 6)
            self.assertEqual(cfg_by_name.commands["verify"], ["npm", "run", "verify:custom"])
            self.assertEqual(cfg_by_name.command_env_template_files, [".env.example"])

            # Review Focus #2: secret env templates & path traversal must raise ConfigError
            forbidden_globs = [".env", ".env.*", "**/.env*", "**/.config.json"]
            validate_template_env_paths([".env.example", "config/.env.sample"], forbidden_globs)

            bad_templates = [
                ".env",
                "../.env",
                ".env.local",
                ".env.production",
                ".env.example.local",
                ".config.json",
                "nested/.config.json",
                "../.env.example",
                "a/../../.env.example",
                "/etc/.env.example",
                "~/.env.example",
                "",
            ]
            for bad in bad_templates:
                with self.subTest(bad_template=bad):
                    with self.assertRaises(ConfigError):
                        validate_template_env_paths([bad], forbidden_globs)

                    # Also rejected end-to-end via load_repo_config
                    (repo_override_dir / "repo.json").write_text(
                        json.dumps({"command_env_template_files": [bad]}), encoding="utf-8"
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "traceboard",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )

    def test_load_safe_env_template_parses_values_and_blocks_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / ".env.example").write_text(
                "# Database example\n"
                "DATABASE_URL=postgres://user:pass@localhost:5432/demo\n"
                "export APP_ENV='test'\n"
                'QUOTED_VAL="hello world"\n'
                "INLINE_COMMENT=abc # trailing comment\n"
                "EMPTY_VAL=\n",
                encoding="utf-8",
            )
            forbidden = [".env", ".env.*", "**/.env*", "**/.config.json"]
            parsed = load_safe_env_template(repo, [".env.example"], forbidden)
            self.assertEqual(
                parsed,
                {
                    "DATABASE_URL": "postgres://user:pass@localhost:5432/demo",
                    "APP_ENV": "test",
                    "QUOTED_VAL": "hello world",
                    "INLINE_COMMENT": "abc",
                    "EMPTY_VAL": "",
                },
            )

            # Symlink pointing to a secret file inside repo must be rejected
            secret_file = repo / ".env.local"
            secret_file.write_text("SECRET=1\n", encoding="utf-8")
            sneaky_link = repo / "sneaky.env.example"
            sneaky_link.symlink_to(secret_file)
            with self.assertRaises(ConfigError):
                load_safe_env_template(repo, ["sneaky.env.example"], forbidden)

            # Symlink escaping repo root must be rejected
            outside = Path(tmp) / "outside.example"
            outside.write_text("LEAK=1\n", encoding="utf-8")
            escape_link = repo / "escape.env.example"
            escape_link.symlink_to(outside)
            with self.assertRaises(ConfigError):
                load_safe_env_template(repo, ["escape.env.example"], forbidden)

    def test_load_repo_config_wraps_invalid_runner_config_as_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "demo-repo"
            target_repo.mkdir()

            bad_stage_thinking_path = tmp_path / "bad-stage-thinking.json"
            bad_stage_thinking_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {
                            "demo": {
                                "root": str(target_repo),
                                "runner": {
                                    "stage_overrides": {
                                        "planning": {"thinking": True},
                                    }
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_repo_config(
                    "demo",
                    user_config_path=bad_stage_thinking_path,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )

            bad_default_thinking_path = tmp_path / "bad-default-thinking.json"
            bad_default_thinking_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {
                            "demo": {
                                "root": str(target_repo),
                                "runner": {
                                    "default_thinking": "   ",
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_repo_config(
                    "demo",
                    user_config_path=bad_default_thinking_path,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )

    def test_example_config_sets_planning_thinking_high(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_nonexistent = Path(tmp) / "nonexistent-repos.json"
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                cfg = load_repo_config(
                    "software-factory",
                    user_config_path=tmp_nonexistent,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
            self.assertEqual(cfg.runner.default_thinking, "medium")
            self.assertEqual(cfg.runner.stage_overrides["planning"], {"thinking": "high"})

    def test_csr_auto_resolve_three_layer_merge_and_rejects_non_bool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            nonexistent = tmp_path / "nonexistent-repos.json"
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                default_cfg = load_repo_config(
                    "software-factory",
                    user_config_path=nonexistent,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
            self.assertIs(default_cfg.csr_auto_resolve, True)

            target_repo = tmp_path / "demo-repo"
            target_repo.mkdir()
            user_cfg_path = tmp_path / "user-repos.json"
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"csr": {"auto_resolve": False}},
                        "repos": {"demo": {"root": str(target_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            layer2_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertIs(layer2_cfg.csr_auto_resolve, False)

            repo_override_dir = target_repo / ".factory"
            repo_override_dir.mkdir()
            repo_override_path = repo_override_dir / "repo.json"
            repo_override_path.write_text(
                json.dumps({"csr": {"auto_resolve": True}}),
                encoding="utf-8",
            )
            layer3_true_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertIs(layer3_true_cfg.csr_auto_resolve, True)

            # Layer 3 false overrides Layer 1 true (without Layer 2 override)
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {"demo": {"root": str(target_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            repo_override_path.write_text(
                json.dumps({"csr": {"auto_resolve": False}}),
                encoding="utf-8",
            )
            layer3_false_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertIs(layer3_false_cfg.csr_auto_resolve, False)

            # Reject non-bool values in Layer 3 and Layer 2
            for bad in ("false", 0, 1, None):
                with self.subTest(layer=3, bad=bad):
                    repo_override_path.write_text(
                        json.dumps({"csr": {"auto_resolve": bad}}),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "demo",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )

            repo_override_path.unlink()
            for bad in ("false", 0, 1, None):
                with self.subTest(layer=2, bad=bad):
                    user_cfg_path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "defaults": {"csr": {"auto_resolve": bad}},
                                "repos": {"demo": {"root": str(target_repo)}},
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "demo",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )

    def test_paseo_notify_events_config_merge_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            nonexistent = tmp_path / "nonexistent-repos.json"
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                default_cfg = load_repo_config(
                    "software-factory",
                    user_config_path=nonexistent,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
            self.assertEqual(
                default_cfg.paseo_notify_events,
                ["WAITING_HUMAN", "ESCALATED", "MERGED"],
            )

            target_repo = tmp_path / "demo-repo"
            target_repo.mkdir()
            user_cfg_path = tmp_path / "user-repos.json"
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "notifications": {
                                "paseo_events": ["WAITING_HUMAN", "ESCALATED", "MERGED", "PR_OPENED"]
                            }
                        },
                        "repos": {"demo": {"root": str(target_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            user_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(
                user_cfg.paseo_notify_events,
                ["WAITING_HUMAN", "ESCALATED", "MERGED", "PR_OPENED"],
            )

            repo_override_dir = target_repo / ".factory"
            repo_override_dir.mkdir()
            repo_override_path = repo_override_dir / "repo.json"
            repo_override_path.write_text(
                json.dumps({"notifications": {"paseo_events": []}}),
                encoding="utf-8",
            )
            empty_override_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(empty_override_cfg.paseo_notify_events, [])

            invalid_values: list[object] = [None, "MERGED", ["PLANNING"], ["merged"], [123], [""]]
            for bad in invalid_values:
                with self.subTest(bad_paseo_events=bad):
                    repo_override_path.write_text(
                        json.dumps({"notifications": {"paseo_events": bad}}),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "demo",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )

    def test_list_registered_repo_names_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            example_cfg_path = tmp_path / "repos.example.json"
            example_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {
                            "zeta": {"root": str(tmp_path / "zeta")},
                            "gamma": {"root": str(tmp_path / "gamma")},
                        },
                    }
                ),
                encoding="utf-8",
            )

            # 1. Explicit user_config_path with repos returns only sorted user repos
            user_cfg_path = tmp_path / "user-repos.json"
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {
                            "beta": {"root": str(tmp_path / "beta")},
                            "alpha": {"root": str(tmp_path / "alpha")},
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                list_registered_repo_names(
                    user_config_path=user_cfg_path,
                    example_config_path=example_cfg_path,
                ),
                ["alpha", "beta"],
            )

            # 2. Explicit user_config_path with empty repos dict returns []
            user_cfg_path.write_text(
                json.dumps({"version": 1, "repos": {}}),
                encoding="utf-8",
            )
            self.assertEqual(
                list_registered_repo_names(
                    user_config_path=user_cfg_path,
                    example_config_path=example_cfg_path,
                ),
                [],
            )

            # 3. Missing user_config_path falls back to example_config_path
            missing_user_cfg = tmp_path / "does-not-exist.json"
            self.assertEqual(
                list_registered_repo_names(
                    user_config_path=missing_user_cfg,
                    example_config_path=example_cfg_path,
                ),
                ["gamma", "zeta"],
            )

            # 4. User config omitting "repos" falls back to example_config_path
            user_cfg_path.write_text(
                json.dumps({"version": 1, "defaults": {}}),
                encoding="utf-8",
            )
            self.assertEqual(
                list_registered_repo_names(
                    user_config_path=user_cfg_path,
                    example_config_path=example_cfg_path,
                ),
                ["gamma", "zeta"],
            )

            # 5. Invalid non-dict "repos" raises ConfigError
            for bad_repos in (["alpha"], "alpha", 123):
                with self.subTest(bad_repos=bad_repos):
                    user_cfg_path.write_text(
                        json.dumps({"version": 1, "repos": bad_repos}),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        list_registered_repo_names(
                            user_config_path=user_cfg_path,
                            example_config_path=example_cfg_path,
                        )


class TestCmdRunnerAndNotify(unittest.TestCase):
    def test_run_logged_command_redirects_full_output_and_returns_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_path = tmp_path / "logs" / "cmd.log"

            script = (
                "import os, sys\n"
                "for i in range(1, 101):\n"
                "    print(f'line-{i:03d}:{os.environ.get(\"FACTORY_TEST_ENV\", \"\")}')\n"
                "sys.exit(7)\n"
            )
            res = run_logged_command(
                [sys.executable, "-c", script],
                cwd=tmp_path,
                log_path=log_path,
                env_overrides={"FACTORY_TEST_ENV": "ok"},
                tail_lines=40,
            )
            self.assertIsInstance(res, CommandResult)
            self.assertEqual(res.returncode, 7)
            self.assertGreaterEqual(res.duration_sec, 0.0)
            self.assertEqual(res.log_path, log_path)
            self.assertNotIn("FACTORY_TEST_ENV", os.environ)

            full_lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(full_lines), 100)
            self.assertEqual(full_lines[0], "line-001:ok")
            self.assertEqual(full_lines[-1], "line-100:ok")

            tail_lines = res.tail.splitlines()
            self.assertEqual(len(tail_lines), 40)
            self.assertEqual(tail_lines[0], "line-061:ok")
            self.assertEqual(tail_lines[-1], "line-100:ok")

            # Timeout returns exit code 124 and logs timeout marker
            timeout_log = tmp_path / "logs" / "timeout.log"
            timeout_res = run_logged_command(
                [sys.executable, "-c", "import time; print('start', flush=True); time.sleep(5)"],
                cwd=tmp_path,
                log_path=timeout_log,
                timeout_sec=1,
            )
            self.assertEqual(timeout_res.returncode, 124)
            self.assertIn("timed out", timeout_res.tail.lower())

    def test_send_desktop_notification_best_effort(self) -> None:
        self.assertFalse(send_desktop_notification("Title", "Body", enabled=False))

        with mock.patch("factory.notify.shutil.which", return_value=None):
            self.assertFalse(send_desktop_notification("Title", "Body", enabled=True))

        fake_proc = subprocess.CompletedProcess(args=["notify-send"], returncode=0)
        with (
            mock.patch("factory.notify.shutil.which", return_value="/usr/bin/notify-send"),
            mock.patch("factory.notify.subprocess.run", return_value=fake_proc) as run_mock,
        ):
            self.assertTrue(send_desktop_notification("Done", "PR merged"))
            run_mock.assert_called_once()

        with (
            mock.patch("factory.notify.shutil.which", return_value="/usr/bin/notify-send"),
            mock.patch("factory.notify.subprocess.run", side_effect=OSError("no dbus")),
        ):
            self.assertFalse(send_desktop_notification("Done", "PR merged"))


if __name__ == "__main__":
    unittest.main()
