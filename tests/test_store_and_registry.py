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
from factory.concurrency_models import PhaseWaitState
from factory.engine import FactoryEngine
from factory.models import (
    DesignRef,
    EscalationInfo,
    IntakeSource,
    IntakeSpec,
    PendingConflictReviewCompensation,
    QueueConfig,
    RepoConfig,
    RunState,
    TargetRepoRef,
)
from factory.notify import send_desktop_notification
from factory.queue_models import QueueRegistryEntry
from factory.queue_store import (
    QueueStore,
    fast_forward_main_repo,
    is_pid_alive,
    parse_other_pid,
    probe_worker_lock,
    resolve_queue_dir,
)
from factory.repo_registry import (
    ConfigError,
    list_registered_repo_names,
    load_all_repo_configs,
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
    def test_ui_config_strict_types_and_local_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = Path(tmp) / "repos.json"

            def load(ui):
                repo = {"root": tmp, "ui_evidence": ui}
                user.write_text(json.dumps({"version": 1, "repos": {"demo": repo}}), encoding="utf-8")
                return load_repo_config("demo", user_config_path=user).ui_evidence

            for ui in (
                {"protocol_version": True}, {"protocol_version": "1"}, {"supports_retake": 1},
                {"embed_in_pr_body": "false"}, {"path_globs": ["x", " "]},
                {"path_globs": [1]}, {"path_globs": "x"},
            ):
                with self.subTest(ui=ui), self.assertRaises(ConfigError):
                    load(ui)
            cfg = load({"protocol_version": 1, "path_globs": [], "supports_retake": True})
            self.assertFalse(cfg.embed_in_pr_body)
            self.assertTrue(cfg.supports_retake)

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
            self.assertIsNone(cfg_by_name.ui_evidence.protocol_version)
            self.assertFalse(cfg_by_name.ui_evidence.supports_retake)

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

    def test_example_config_implementing_timeout_merge_and_resolution(self) -> None:
        non_overridden_stages = (
            "verifying_audit",
            "verifying_visual",
            "reviewing",
            "resolving",
            "local_fixing",
            "ci_fixing",
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "demo-repo"
            target_repo.mkdir()
            nonexistent = tmp_path / "nonexistent-repos.json"
            user_cfg_path = tmp_path / "user-repos.json"
            repo_override_dir = target_repo / ".factory"
            repo_override_dir.mkdir()
            repo_override_path = repo_override_dir / "repo.json"
            intake = _sample_intake(target_repo)
            store = RunStore(tmp_path / "run-resolve")

            def _resolve(cfg: RepoConfig, stage_key: str) -> tuple[str, str | None, str | None, str | None, int]:
                engine = FactoryEngine(store, cfg, mock.MagicMock(), mock.MagicMock())
                return engine._resolve_runner_params(intake, stage_key)

            with mock.patch.dict(os.environ, {"HOME": tmp}):
                # 1. Layer 1 only (real EXAMPLE_CONFIG_PATH + nonexistent user config)
                layer1_cfg = load_repo_config(
                    "software-factory",
                    user_config_path=nonexistent,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
                self.assertEqual(layer1_cfg.runner.stage_timeout_sec, 1800)
                self.assertEqual(layer1_cfg.budgets.max_review_rounds, 3)
                self.assertEqual(layer1_cfg.runner.default_thinking, "medium")
                self.assertEqual(layer1_cfg.runner.stage_overrides["planning"], {"thinking": "high"})
                self.assertEqual(layer1_cfg.runner.stage_overrides["implementing"], {"timeout_sec": 5400})

                _, _, impl_thinking, _, impl_timeout = _resolve(layer1_cfg, "implementing")
                self.assertEqual(impl_timeout, 5400)
                self.assertEqual(impl_thinking, "medium")

                _, _, plan_thinking, _, plan_timeout = _resolve(layer1_cfg, "planning")
                self.assertEqual(plan_timeout, 1800)
                self.assertEqual(plan_thinking, "high")

                for stage_key in non_overridden_stages:
                    with self.subTest(layer=1, stage=stage_key):
                        self.assertEqual(layer1_cfg.runner.stage_overrides[stage_key], {})
                        _, _, _, _, timeout_sec = _resolve(layer1_cfg, stage_key)
                        self.assertEqual(timeout_sec, 1800)

                # 2. Layer 2 global-only override (defaults.runner.stage_timeout_sec = 2400)
                user_cfg_path.write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "defaults": {"runner": {"stage_timeout_sec": 2400}},
                            "repos": {"demo": {"root": str(target_repo)}},
                        }
                    ),
                    encoding="utf-8",
                )
                layer2_global_cfg = load_repo_config(
                    "demo",
                    user_config_path=user_cfg_path,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
                self.assertEqual(_resolve(layer2_global_cfg, "implementing")[4], 5400)
                _, _, l2_plan_thinking, _, l2_plan_timeout = _resolve(layer2_global_cfg, "planning")
                self.assertEqual(l2_plan_timeout, 2400)
                self.assertEqual(l2_plan_thinking, "high")
                for stage_key in non_overridden_stages:
                    with self.subTest(layer="2-global", stage=stage_key):
                        self.assertEqual(_resolve(layer2_global_cfg, stage_key)[4], 2400)

                # 3. Layer 2 explicit stage override (implementing=3600, planning.timeout_sec=900 without thinking)
                user_cfg_path.write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "defaults": {
                                "runner": {
                                    "stage_timeout_sec": 2400,
                                    "stage_overrides": {
                                        "implementing": {"timeout_sec": 3600},
                                        "planning": {"timeout_sec": 900},
                                    },
                                }
                            },
                            "repos": {"demo": {"root": str(target_repo)}},
                        }
                    ),
                    encoding="utf-8",
                )
                layer2_stage_cfg = load_repo_config(
                    "demo",
                    user_config_path=user_cfg_path,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
                self.assertEqual(_resolve(layer2_stage_cfg, "implementing")[4], 3600)
                _, _, l2s_plan_thinking, _, l2s_plan_timeout = _resolve(layer2_stage_cfg, "planning")
                self.assertEqual(l2s_plan_timeout, 900)
                self.assertEqual(l2s_plan_thinking, "high")

                # 4. Layer 2 per-repo override (repos.demo.runner.stage_overrides.implementing.timeout_sec = 4200)
                user_cfg_path.write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "defaults": {
                                "runner": {
                                    "stage_timeout_sec": 2400,
                                    "stage_overrides": {
                                        "implementing": {"timeout_sec": 3600},
                                    },
                                }
                            },
                            "repos": {
                                "demo": {
                                    "root": str(target_repo),
                                    "runner": {
                                        "stage_overrides": {
                                            "implementing": {"timeout_sec": 4200},
                                        }
                                    },
                                }
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                layer2_repo_cfg = load_repo_config(
                    "demo",
                    user_config_path=user_cfg_path,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
                self.assertEqual(_resolve(layer2_repo_cfg, "implementing")[4], 4200)

                # 5. Layer 3 repo .factory/repo.json override (timeout_sec = 7200)
                repo_override_path.write_text(
                    json.dumps(
                        {
                            "runner": {
                                "stage_overrides": {
                                    "implementing": {"timeout_sec": 7200},
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                layer3_cfg = load_repo_config(
                    "demo",
                    user_config_path=user_cfg_path,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
                self.assertEqual(_resolve(layer3_cfg, "implementing")[4], 7200)

                # 6. Layer 3 explicit null reset (timeout_sec = None -> falls back to merged global 2400)
                repo_override_path.write_text(
                    json.dumps(
                        {
                            "runner": {
                                "stage_overrides": {
                                    "implementing": {"timeout_sec": None},
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                layer3_null_cfg = load_repo_config(
                    "demo",
                    user_config_path=user_cfg_path,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
                self.assertEqual(_resolve(layer3_null_cfg, "implementing")[4], 2400)

    def test_stage_timeout_validation_rejects_invalid_values_across_layers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "demo-repo"
            target_repo.mkdir()
            user_cfg_path = tmp_path / "user-repos.json"
            repo_override_dir = target_repo / ".factory"
            repo_override_dir.mkdir()
            repo_override_path = repo_override_dir / "repo.json"

            base_user_cfg = {
                "version": 1,
                "repos": {"demo": {"root": str(target_repo)}},
            }

            with mock.patch.dict(os.environ, {"HOME": tmp}):
                for bad_stage_timeout in (0, -1, True, False, "5400", 1.5):
                    with self.subTest(layer=2, field="stage_overrides.implementing.timeout_sec", bad=bad_stage_timeout):
                        if repo_override_path.exists():
                            repo_override_path.unlink()
                        user_cfg_path.write_text(
                            json.dumps(
                                {
                                    "version": 1,
                                    "defaults": {
                                        "runner": {
                                            "stage_overrides": {
                                                "implementing": {"timeout_sec": bad_stage_timeout},
                                            }
                                        }
                                    },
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

                    with self.subTest(layer=3, field="stage_overrides.implementing.timeout_sec", bad=bad_stage_timeout):
                        user_cfg_path.write_text(json.dumps(base_user_cfg), encoding="utf-8")
                        repo_override_path.write_text(
                            json.dumps(
                                {
                                    "runner": {
                                        "stage_overrides": {
                                            "implementing": {"timeout_sec": bad_stage_timeout},
                                        }
                                    }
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

                for bad_global_timeout in (0, -5, True, "1800"):
                    with self.subTest(layer=2, field="stage_timeout_sec", bad=bad_global_timeout):
                        if repo_override_path.exists():
                            repo_override_path.unlink()
                        user_cfg_path.write_text(
                            json.dumps(
                                {
                                    "version": 1,
                                    "defaults": {
                                        "runner": {
                                            "stage_timeout_sec": bad_global_timeout,
                                        }
                                    },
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

                    with self.subTest(layer=3, field="stage_timeout_sec", bad=bad_global_timeout):
                        user_cfg_path.write_text(json.dumps(base_user_cfg), encoding="utf-8")
                        repo_override_path.write_text(
                            json.dumps(
                                {
                                    "runner": {
                                        "stage_timeout_sec": bad_global_timeout,
                                    }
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

    def test_three_layer_merge_and_invalid_conflict_compensation_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "demo-repo"
            target_repo.mkdir()
            nonexistent = tmp_path / "nonexistent-repos.json"
            user_cfg_path = tmp_path / "user-repos.json"
            repo_override_dir = target_repo / ".factory"
            repo_override_dir.mkdir()
            repo_override_path = repo_override_dir / "repo.json"

            # 1. Old example/user config omitting max_conflict_review_compensations falls back to 3
            old_example_path = tmp_path / "old-example.json"
            old_example_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"budgets": {"max_review_rounds": 3}},
                        "repos": {"demo": {"root": str(target_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                old_default_cfg = load_repo_config(
                    "demo",
                    user_config_path=nonexistent,
                    example_config_path=old_example_path,
                )
                real_default_cfg = load_repo_config(
                    "software-factory",
                    user_config_path=nonexistent,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
            self.assertEqual(old_default_cfg.budgets.max_conflict_review_compensations, 3)
            self.assertEqual(real_default_cfg.budgets.max_conflict_review_compensations, 3)

            # 2. User config setting defaults.budgets.max_conflict_review_compensations = 0 disables it;
            #    repo .factory/repo.json overriding budgets.max_conflict_review_compensations = 5 wins.
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"budgets": {"max_conflict_review_compensations": 0}},
                        "repos": {"demo": {"root": str(target_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            disabled_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(disabled_cfg.budgets.max_conflict_review_compensations, 0)

            repo_override_path.write_text(
                json.dumps({"budgets": {"max_conflict_review_compensations": 5}}),
                encoding="utf-8",
            )
            repo_override_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(repo_override_cfg.budgets.max_conflict_review_compensations, 5)

            # 3. Invalid values across all 3 config scopes raise ConfigError
            invalid_values: tuple[object, ...] = (-1, True, "2", 1.5, None)
            for bad in invalid_values:
                with self.subTest(scope="defaults.budgets", bad=bad):
                    if repo_override_path.exists():
                        repo_override_path.unlink()
                    user_cfg_path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "defaults": {"budgets": {"max_conflict_review_compensations": bad}},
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

                with self.subTest(scope="repos.demo.budgets", bad=bad):
                    if repo_override_path.exists():
                        repo_override_path.unlink()
                    user_cfg_path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "repos": {
                                    "demo": {
                                        "root": str(target_repo),
                                        "budgets": {"max_conflict_review_compensations": bad},
                                    }
                                },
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

                with self.subTest(scope="repo.json", bad=bad):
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
                        json.dumps({"budgets": {"max_conflict_review_compensations": bad}}),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "demo",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )

            # 4. RunStore persists compensation state losslessly and loads legacy JSON safely
            run_dir = tmp_path / "run-comp"
            store = RunStore(run_dir)
            store.ensure_layout()
            state = RunState(
                run_id="run-comp-1",
                repo_name="demo",
                state=State.ESCALATED,
                conflict_review_compensations=2,
                pending_conflict_review_compensation=PendingConflictReviewCompensation(
                    pr_number=42,
                    invalidated_head_sha="sha-old-42",
                    source="merging_pr_conflict",
                ),
                compensated_review_keys=["pr:42:head:sha-a", "pr:42:head:sha-b"],
            )
            store.save_state(state)
            loaded = store.load_state()
            self.assertEqual(loaded, state)

            legacy_run_dir = tmp_path / "run-legacy"
            legacy_store = RunStore(legacy_run_dir)
            legacy_store.ensure_layout()
            legacy_store.state_path.write_text(
                json.dumps(
                    {
                        "run_id": "run-legacy-1",
                        "repo_name": "demo",
                        "state": "ESCALATED",
                        "history": [
                            {"from": "MERGING", "to": "ESCALATED", "event": "escalate", "code": "MERGE_CONFLICT"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            legacy_loaded = legacy_store.load_state()
            self.assertEqual(legacy_loaded.conflict_review_compensations, 0)
            self.assertIsNone(legacy_loaded.pending_conflict_review_compensation)
            self.assertEqual(legacy_loaded.compensated_review_keys, [])

    def test_legacy_event_layers(self) -> None:
        from factory import machine, progress

        state = machine.start_planning(RunState(
            run_id="test", repo_name="demo", state=State.WORKSPACE_READY,
        ))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_path = root / "repos.json"
            repo_root = root / "demo"
            override = repo_root / ".factory" / "repo.json"
            override.parent.mkdir(parents=True)

            for layer in ("user_defaults", "repo_entry", "repo_override"):
                for interval, events, expected in [
                    (300, ["HEARTBEAT"], "PROGRESS"),
                    (0, ["HEARTBEAT"], None),
                    (0, None, None),
                    (0, ["WAITING_HUMAN", "ESCALATED", "MERGED", "PROGRESS"], "PROGRESS"),
                    (0, ["PROGRESS"], "PROGRESS"),
                    (300, [], None),
                    (300, ["WAITING_HUMAN", "ESCALATED", "MERGED"], None),
                    (300, ["UNKNOWN"], ConfigError),
                ]:
                    with self.subTest(layer=layer, interval=interval, events=events):
                        notifications = {"heartbeat_interval_sec": interval}
                        if events is not None:
                            notifications["paseo_events"] = events
                        payload = {"notifications": notifications}
                        user = {"repos": {"demo": {"root": str(repo_root)}}}
                        if layer == "user_defaults":
                            user["defaults"] = payload
                        if layer == "repo_entry":
                            user["repos"]["demo"].update(payload)
                        user_bytes = json.dumps(user, indent=2).encode()
                        override_bytes = json.dumps(
                            payload if layer == "repo_override" else {}, indent=2,
                        ).encode()
                        user_path.write_bytes(user_bytes)
                        override.write_bytes(override_bytes)
                        if expected is ConfigError:
                            with self.assertRaises(ConfigError):
                                load_repo_config("demo", user_path, EXAMPLE_CONFIG_PATH)
                        else:
                            cfg = load_repo_config("demo", user_path, EXAMPLE_CONFIG_PATH)
                            self.assertEqual(
                                cfg.paseo_notify_events, events if events is not None
                                else ["WAITING_HUMAN", "ESCALATED", "MERGED"],
                            )
                            self.assertEqual(progress.select_event(state, cfg), expected)
                        self.assertEqual(user_path.read_bytes(), user_bytes)
                        self.assertEqual(override.read_bytes(), override_bytes)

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
                ["WAITING_HUMAN", "ESCALATED", "MERGED", "PROGRESS"],
            )
            self.assertNotIn("PR_OPENED", default_cfg.paseo_notify_events)

            target_repo = tmp_path / "demo-repo"
            target_repo.mkdir()
            user_cfg_path = tmp_path / "user-repos.json"
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "notifications": {
                                "paseo_events": ["WAITING_HUMAN", "ESCALATED", "MERGED"]
                            }
                        },
                        "repos": {"demo": {"root": str(target_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            legacy_user_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(
                legacy_user_cfg.paseo_notify_events,
                ["WAITING_HUMAN", "ESCALATED", "MERGED"],
            )
            self.assertNotIn("HEARTBEAT", legacy_user_cfg.paseo_notify_events)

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

            invalid_values: list[object] = [
                None,
                "MERGED",
                ["PLANNING"],
                ["merged"],
                ["heartbeat"],
                [123],
                [""],
            ]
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

    def test_heartbeat_interval_sec_config_merge_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            nonexistent = tmp_path / "nonexistent-repos.json"
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                default_cfg = load_repo_config(
                    "software-factory",
                    user_config_path=nonexistent,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
            self.assertEqual(default_cfg.heartbeat_interval_sec, 300)

            target_repo = tmp_path / "demo-repo"
            target_repo.mkdir()
            user_cfg_path = tmp_path / "user-repos.json"
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"notifications": {"heartbeat_interval_sec": 120}},
                        "repos": {"demo": {"root": str(target_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            defaults_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(defaults_cfg.heartbeat_interval_sec, 120)
            self.assertEqual(
                defaults_cfg.paseo_notify_events,
                ["WAITING_HUMAN", "ESCALATED", "MERGED", "PROGRESS"],
            )

            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"notifications": {"heartbeat_interval_sec": 120}},
                        "repos": {
                            "demo": {
                                "root": str(target_repo),
                                "notifications": {"heartbeat_interval_sec": 60},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            repo_user_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(repo_user_cfg.heartbeat_interval_sec, 60)

            repo_override_dir = target_repo / ".factory"
            repo_override_dir.mkdir()
            repo_override_path = repo_override_dir / "repo.json"
            repo_override_path.write_text(
                json.dumps({"notifications": {"heartbeat_interval_sec": 0}}),
                encoding="utf-8",
            )
            zero_override_cfg = load_repo_config(
                "demo",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(zero_override_cfg.heartbeat_interval_sec, 0)

            invalid_values: list[object] = [-1, -300, True, False, 1.5, "300", None, [], {}]
            for bad in invalid_values:
                with self.subTest(layer="repo_override", bad_heartbeat_interval=bad):
                    repo_override_path.write_text(
                        json.dumps({"notifications": {"heartbeat_interval_sec": bad}}),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "demo",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )

            repo_override_path.unlink()
            for bad in invalid_values:
                with self.subTest(layer="user_defaults", bad_heartbeat_interval=bad):
                    user_cfg_path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "defaults": {"notifications": {"heartbeat_interval_sec": bad}},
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

    def test_queue_config_three_layer_merge_and_load_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tb_repo = tmp_path / "traceboard"
            ww_repo = tmp_path / "winwin"
            csr_repo = tmp_path / "code-swarm-review"
            sf_repo = tmp_path / "software-factory"
            for repo_dir in (tb_repo, ww_repo, csr_repo, sf_repo):
                repo_dir.mkdir()

            # Baseline from example config (with missing user config file and isolated HOME)
            missing_user_cfg = tmp_path / "nonexistent-repos.json"
            with mock.patch.dict(os.environ, {"HOME": str(tmp_path)}):
                base_defaults_q, base_repos = load_all_repo_configs(
                    user_config_path=missing_user_cfg,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
            self.assertEqual(
                base_defaults_q,
                QueueConfig(
                    max_concurrent_runs=6,
                    max_concurrent_runs_per_repo=2,
                    max_concurrent_verifications=2,
                    pre_verify_merge_wait_sec=60,
                    weight=1,
                    concurrency_group=None,
                    auto_pull_on_merge=True,
                    state_dir=None,
                ),
            )
            self.assertEqual(base_repos["traceboard"].queue.concurrency_group, "heavy-web")
            self.assertEqual(base_repos["winwin"].queue.concurrency_group, "heavy-web")
            self.assertIsNone(base_repos["code-swarm-review"].queue.concurrency_group)
            self.assertEqual(base_repos["traceboard"].queue.max_concurrent_runs, 6)
            self.assertEqual(base_repos["traceboard"].queue.weight, 1)
            self.assertTrue(base_repos["traceboard"].queue.auto_pull_on_merge)

            # Layer 2: user config overrides defaults.queue.max_concurrent_runs=3 and state_dir with ~
            user_cfg_path = tmp_path / "user-repos.json"
            user_cfg = {
                "version": 1,
                "defaults": {
                    "queue": {
                        "max_concurrent_runs": 3,
                        "state_dir": "~/custom-factory-queue-state",
                    }
                },
                "repos": {
                    "traceboard": {"root": str(tb_repo)},
                    "winwin": {"root": str(ww_repo)},
                    "code-swarm-review": {"root": str(csr_repo)},
                    "software-factory": {"root": str(sf_repo)},
                },
            }
            user_cfg_path.write_text(json.dumps(user_cfg), encoding="utf-8")

            # Layer 3: repo-level .factory/repo.json overrides weight=2 and strips concurrency_group
            (tb_repo / ".factory").mkdir()
            (tb_repo / ".factory" / "repo.json").write_text(
                json.dumps({"queue": {"weight": 2}}),
                encoding="utf-8",
            )
            (ww_repo / ".factory").mkdir()
            (ww_repo / ".factory" / "repo.json").write_text(
                json.dumps({"queue": {"concurrency_group": "  heavy-web  "}}),
                encoding="utf-8",
            )

            defaults_q, repo_configs = load_all_repo_configs(
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            expected_state_dir = str(Path("~/custom-factory-queue-state").expanduser())
            self.assertEqual(defaults_q.max_concurrent_runs, 3)
            self.assertEqual(defaults_q.weight, 1)
            self.assertIsNone(defaults_q.concurrency_group)
            self.assertTrue(defaults_q.auto_pull_on_merge)
            self.assertEqual(defaults_q.state_dir, expected_state_dir)

            self.assertEqual(repo_configs["traceboard"].queue.max_concurrent_runs, 3)
            self.assertEqual(repo_configs["traceboard"].queue.weight, 2)
            self.assertEqual(repo_configs["traceboard"].queue.concurrency_group, "heavy-web")
            self.assertTrue(repo_configs["traceboard"].queue.auto_pull_on_merge)
            self.assertEqual(repo_configs["traceboard"].queue.state_dir, expected_state_dir)

            self.assertEqual(repo_configs["winwin"].queue.max_concurrent_runs, 3)
            self.assertEqual(repo_configs["winwin"].queue.weight, 1)
            self.assertEqual(repo_configs["winwin"].queue.concurrency_group, "heavy-web")

            single_tb = load_repo_config(
                "traceboard",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(single_tb, repo_configs["traceboard"])

    def test_queue_config_invalid_values_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "traceboard-local"
            target_repo.mkdir()
            (target_repo / ".factory").mkdir()

            user_cfg_path = tmp_path / "user-repos.json"
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {"traceboard": {"root": str(target_repo)}},
                    }
                ),
                encoding="utf-8",
            )

            invalid_queue_payloads: list[object] = [
                {"max_concurrent_runs": 0},
                {"max_concurrent_runs": -1},
                {"max_concurrent_runs": True},
                {"weight": 0},
                {"weight": -2},
                {"weight": False},
                {"concurrency_group": "   "},
                {"concurrency_group": ""},
                {"concurrency_group": 123},
                {"auto_pull_on_merge": "yes"},
                {"auto_pull_on_merge": 1},
                {"state_dir": "   "},
                {"state_dir": ""},
                {"state_dir": 456},
                "not-a-dict",
            ]
            for bad_queue in invalid_queue_payloads:
                with self.subTest(bad_queue=bad_queue):
                    (target_repo / ".factory" / "repo.json").write_text(
                        json.dumps({"queue": bad_queue}),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "traceboard",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )

            # Invalid defaults.queue in user config must also fail closed in load_all_repo_configs
            (target_repo / ".factory" / "repo.json").write_text(
                json.dumps({}), encoding="utf-8"
            )
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"queue": {"max_concurrent_runs": 0}},
                        "repos": {"traceboard": {"root": str(target_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_all_repo_configs(
                    user_config_path=user_cfg_path,
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )

    def test_policy_registry_layers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            registered_path = tmp_path / "registered"
            by_path_root = tmp_path / "unregistered"
            registered_path.mkdir()
            (by_path_root / ".factory").mkdir(parents=True)
            local_config = by_path_root / ".factory" / "repo.json"
            local_config.write_text(
                json.dumps({"queue": {"concurrency_group": "heavy-web"}}), encoding="utf-8"
            )
            example = tmp_path / "example.json"
            example.write_text(
                json.dumps(
                    {
                        "defaults": {"queue": {"group_policies": {"heavy-web": "operation"}}},
                        "repos": {
                            "registered": {
                                "root": str(registered_path),
                                "queue": {"concurrency_group": "heavy-web"},
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            user = tmp_path / "user.json"
            paths = {"user_config_path": user, "example_config_path": example}
            user.write_text(
                json.dumps({"defaults": {"queue": {"group_policies": {"db": "operation"}}}}),
                encoding="utf-8",
            )
            defaults, _ = load_all_repo_configs(**paths)
            self.assertIn("group_policies", defaults.to_dict())
            self.assertEqual(defaults.group_policies, {"heavy-web": "operation", "db": "operation"})

            policies = {"heavy-web": "run", "db": "operation"}
            user.write_text(
                json.dumps({"defaults": {"queue": {"group_policies": policies}}}),
                encoding="utf-8",
            )
            defaults, repos = load_all_repo_configs(**paths)
            registered = load_repo_config("registered", **paths)
            by_path = load_repo_config(by_path_root, **paths)
            self.assertEqual(defaults.group_policies, policies)
            self.assertEqual(
                (
                    defaults.max_concurrent_runs_per_repo,
                    defaults.max_concurrent_verifications,
                    defaults.pre_verify_merge_wait_sec,
                ),
                (2, 2, 60),
            )
            for repo in (repos["registered"], registered, by_path):
                with self.subTest(repo=repo.name):
                    self.assertEqual(repo.queue.group_policies, policies)
                    self.assertIsNot(repo.queue.group_policies, defaults.group_policies)
                    self.assertEqual(repo.queue.concurrency_group, "heavy-web")

    def test_policy_registry_rejects_invalid_group_policies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user = Path(tmp) / "user.json"
            for bad in (
                None,
                [],
                True,
                {"": "run"},
                {" x ": "run"},
                {"x": False},
                {"x": "RUN"},
                {"x": "other"},
            ):
                with self.subTest(bad=bad):
                    user.write_text(
                        json.dumps({"defaults": {"queue": {"group_policies": bad}}}),
                        encoding="utf-8",
                    )
                    with self.assertRaisesRegex(ConfigError, r"queue\.group_policies"):
                        load_all_repo_configs(user_config_path=user)

    def test_policy_registry_rejects_repo_policy_even_when_equal_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "demo"
            (repo / ".factory").mkdir(parents=True)
            user = tmp_path / "user.json"
            queue = {"group_policies": {"heavy-web": "operation"}}
            config = {"defaults": {"queue": queue}, "repos": {"demo": {"root": str(repo)}}}
            for source in ("registry", "local"):
                with self.subTest(source=source):
                    if source == "registry":
                        config["repos"]["demo"]["queue"] = queue
                    else:
                        del config["repos"]["demo"]["queue"]
                        (repo / ".factory" / "repo.json").write_text(
                            json.dumps({"queue": queue}), encoding="utf-8"
                        )
                    user.write_text(json.dumps(config), encoding="utf-8")
                    with self.assertRaisesRegex(ConfigError, r"defaults\.queue"):
                        load_repo_config("demo", user_config_path=user)
                    with self.assertRaisesRegex(ConfigError, r"defaults\.queue"):
                        load_all_repo_configs(user_config_path=user)

    def test_queue_config_phase_aware_defaults_overrides_and_misplaced_global_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tb_repo = tmp_path / "traceboard"
            ww_repo = tmp_path / "winwin"
            tb_repo.mkdir()
            ww_repo.mkdir()

            # 1. Default example config exposes 6 / 2 / 2 / 60 and assigns heavy-web to both repos
            with mock.patch.dict(os.environ, {"HOME": str(tmp_path)}):
                defaults_q, base_repos = load_all_repo_configs(
                    user_config_path=tmp_path / "missing.json",
                    example_config_path=EXAMPLE_CONFIG_PATH,
                )
            self.assertEqual(defaults_q.max_concurrent_runs, 6)
            self.assertEqual(defaults_q.max_concurrent_runs_per_repo, 2)
            self.assertEqual(defaults_q.max_concurrent_verifications, 2)
            self.assertEqual(defaults_q.pre_verify_merge_wait_sec, 60)
            self.assertEqual(base_repos["traceboard"].queue.concurrency_group, "heavy-web")
            self.assertEqual(base_repos["winwin"].queue.concurrency_group, "heavy-web")

            # 2. Legacy user config with explicit max_concurrent_runs=2 preserves 2 and fills new defaults
            user_cfg_path = tmp_path / "user-repos.json"
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"queue": {"max_concurrent_runs": 2}},
                        "repos": {
                            "traceboard": {"root": str(tb_repo)},
                            "winwin": {"root": str(ww_repo)},
                        },
                    }
                ),
                encoding="utf-8",
            )
            legacy_defaults_q, legacy_repos = load_all_repo_configs(
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(legacy_defaults_q.max_concurrent_runs, 2)
            self.assertEqual(legacy_defaults_q.max_concurrent_runs_per_repo, 2)
            self.assertEqual(legacy_defaults_q.max_concurrent_verifications, 2)
            self.assertEqual(legacy_defaults_q.pre_verify_merge_wait_sec, 60)
            self.assertEqual(legacy_repos["traceboard"].queue.max_concurrent_runs, 2)
            self.assertEqual(legacy_repos["traceboard"].queue.max_concurrent_runs_per_repo, 2)
            self.assertEqual(legacy_repos["traceboard"].queue.max_concurrent_verifications, 2)
            self.assertEqual(legacy_repos["traceboard"].queue.pre_verify_merge_wait_sec, 60)

            # 3. repos.<name>.queue.max_concurrent_runs_per_repo=1 overrides default 2 for that repo only,
            #    while global max_concurrent_runs on repo config always inherits defaults.queue
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "queue": {
                                "max_concurrent_runs": 3,
                                "max_concurrent_verifications": 1,
                                "pre_verify_merge_wait_sec": 30,
                            }
                        },
                        "repos": {
                            "traceboard": {
                                "root": str(tb_repo),
                                "queue": {
                                    "max_concurrent_runs_per_repo": 1,
                                    "max_concurrent_runs": 9,
                                },
                            },
                            "winwin": {"root": str(ww_repo)},
                        },
                    }
                ),
                encoding="utf-8",
            )
            ov_defaults_q, ov_repos = load_all_repo_configs(
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(ov_defaults_q.max_concurrent_runs, 3)
            self.assertEqual(ov_defaults_q.max_concurrent_runs_per_repo, 2)
            self.assertEqual(ov_defaults_q.max_concurrent_verifications, 1)
            self.assertEqual(ov_defaults_q.pre_verify_merge_wait_sec, 30)
            self.assertEqual(ov_repos["traceboard"].queue.max_concurrent_runs_per_repo, 1)
            self.assertEqual(ov_repos["winwin"].queue.max_concurrent_runs_per_repo, 2)
            self.assertEqual(ov_repos["traceboard"].queue.max_concurrent_runs, 3)
            self.assertEqual(ov_repos["traceboard"].queue.max_concurrent_verifications, 1)
            self.assertEqual(ov_repos["traceboard"].queue.pre_verify_merge_wait_sec, 30)

            single_tb = load_repo_config(
                "traceboard",
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(single_tb.queue.max_concurrent_runs, 3)
            self.assertEqual(single_tb.queue.max_concurrent_runs_per_repo, 1)

            # 4. defaults.queue.pre_verify_merge_wait_sec=0 is accepted (disables wait)
            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"queue": {"pre_verify_merge_wait_sec": 0}},
                        "repos": {"traceboard": {"root": str(tb_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            zero_wait_q, zero_wait_repos = load_all_repo_configs(
                user_config_path=user_cfg_path,
                example_config_path=EXAMPLE_CONFIG_PATH,
            )
            self.assertEqual(zero_wait_q.pre_verify_merge_wait_sec, 0)
            self.assertEqual(zero_wait_repos["traceboard"].queue.pre_verify_merge_wait_sec, 0)

            # 5. Misplaced max_concurrent_verifications or pre_verify_merge_wait_sec in
            #    repos.<name>.queue or <repo>/.factory/repo.json raises ConfigError mentioning defaults.queue
            for misplaced_key, misplaced_val in (
                ("max_concurrent_verifications", 1),
                ("pre_verify_merge_wait_sec", 0),
            ):
                with self.subTest(source="user_repo_queue", key=misplaced_key):
                    user_cfg_path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "repos": {
                                    "traceboard": {
                                        "root": str(tb_repo),
                                        "queue": {misplaced_key: misplaced_val},
                                    }
                                },
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError) as ctx_single:
                        load_repo_config(
                            "traceboard",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )
                    self.assertIn("defaults.queue", str(ctx_single.exception))
                    with self.assertRaises(ConfigError) as ctx_all:
                        load_all_repo_configs(
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )
                    self.assertIn("defaults.queue", str(ctx_all.exception))

            user_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {"traceboard": {"root": str(tb_repo)}},
                    }
                ),
                encoding="utf-8",
            )
            (tb_repo / ".factory").mkdir()
            repo_override_path = tb_repo / ".factory" / "repo.json"
            for misplaced_key, misplaced_val in (
                ("max_concurrent_verifications", 2),
                ("pre_verify_merge_wait_sec", 15),
            ):
                with self.subTest(source="repo_override_json", key=misplaced_key):
                    repo_override_path.write_text(
                        json.dumps({"queue": {misplaced_key: misplaced_val}}),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError) as ctx_override:
                        load_repo_config(
                            "traceboard",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )
                    self.assertIn("defaults.queue", str(ctx_override.exception))
            repo_override_path.unlink()

            # 6. Invalid types/ranges for new fields raise ConfigError
            for bad_pos in (True, False, 0, -1, "2", 1.5, None):
                with self.subTest(field="max_concurrent_runs_per_repo", bad=bad_pos):
                    user_cfg_path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "defaults": {"queue": {"max_concurrent_runs_per_repo": bad_pos}},
                                "repos": {"traceboard": {"root": str(tb_repo)}},
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "traceboard",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )
                    with self.assertRaises(ConfigError):
                        load_all_repo_configs(
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )

                with self.subTest(field="max_concurrent_verifications", bad=bad_pos):
                    user_cfg_path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "defaults": {"queue": {"max_concurrent_verifications": bad_pos}},
                                "repos": {"traceboard": {"root": str(tb_repo)}},
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "traceboard",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )
                    with self.assertRaises(ConfigError):
                        load_all_repo_configs(
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )

            for bad_nonneg in (True, False, -1, "60", 1.5, None):
                with self.subTest(field="pre_verify_merge_wait_sec", bad=bad_nonneg):
                    user_cfg_path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "defaults": {"queue": {"pre_verify_merge_wait_sec": bad_nonneg}},
                                "repos": {"traceboard": {"root": str(tb_repo)}},
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config(
                            "traceboard",
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
                        )
                    with self.assertRaises(ConfigError):
                        load_all_repo_configs(
                            user_config_path=user_cfg_path,
                            example_config_path=EXAMPLE_CONFIG_PATH,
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


class TestQueueStoreAndFastForward(unittest.TestCase):
    def test_resolve_queue_dir_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_dir = tmp_path / "from-env"
            state_dir = tmp_path / "from-defaults"
            cfg_path = tmp_path / "cfg-dir" / "repos.json"

            # 1. FACTORY_QUEUE_DIR wins over everything
            with mock.patch.dict(os.environ, {"FACTORY_QUEUE_DIR": str(env_dir)}, clear=False):
                resolved = resolve_queue_dir(
                    defaults_queue=QueueConfig(state_dir=str(state_dir)),
                    config_path=cfg_path,
                )
            self.assertEqual(resolved, env_dir.resolve())

            # 2. defaults_queue.state_dir wins over config_path and home default
            with mock.patch.dict(os.environ, {"FACTORY_QUEUE_DIR": ""}, clear=False):
                resolved = resolve_queue_dir(
                    defaults_queue=QueueConfig(state_dir=str(state_dir)),
                    config_path=cfg_path,
                )
            self.assertEqual(resolved, state_dir.resolve())

            # 3. config_path.parent / ".factory-queue" wins over home default
            with mock.patch.dict(os.environ, {"FACTORY_QUEUE_DIR": "   "}, clear=False):
                resolved = resolve_queue_dir(
                    defaults_queue=QueueConfig(state_dir=None),
                    config_path=cfg_path,
                )
            self.assertEqual(resolved, (cfg_path.parent / ".factory-queue").resolve())

            # 4. Fallback to ~/.config/software-factory/queue
            env_copy = os.environ.copy()
            env_copy.pop("FACTORY_QUEUE_DIR", None)
            with mock.patch.dict(os.environ, env_copy, clear=True):
                resolved = resolve_queue_dir(defaults_queue=None, config_path=None)
            self.assertEqual(
                resolved,
                (Path.home() / ".config" / "software-factory" / "queue").resolve(),
            )

    def test_queue_store_registry_discovery_stale_pid_and_corrupt_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            queue_dir = tmp_path / "queue-state"
            repo_a = tmp_path / "repo-a"
            repo_b = tmp_path / "repo-b"
            (repo_a / ".factory" / "runs").mkdir(parents=True)
            (repo_b / ".factory" / "runs").mkdir(parents=True)

            repo_configs = {
                "repo-a": RepoConfig(
                    name="repo-a",
                    root=str(repo_a),
                    queue=QueueConfig(weight=2, concurrency_group="heavy-web"),
                ),
                "repo-b": RepoConfig(
                    name="repo-b",
                    root=str(repo_b),
                    queue=QueueConfig(weight=1, concurrency_group=None),
                ),
            }

            qstore = QueueStore(queue_dir)

            # Spawn and reap a short-lived child to get a guaranteed dead PID
            dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
            dead_proc.wait(timeout=5)
            dead_pid = dead_proc.pid
            self.assertFalse(is_pid_alive(dead_pid))
            self.assertFalse(is_pid_alive(0))
            self.assertFalse(is_pid_alive(-42))
            self.assertTrue(is_pid_alive(os.getpid()))
            with (
                mock.patch("factory.queue_store.os.kill", return_value=None),
                mock.patch.object(Path, "is_dir", return_value=True),
                mock.patch.object(Path, "read_text", return_value="99999 (my (zombie)) Z 1 2 3\n"),
            ):
                self.assertFalse(is_pid_alive(99999))
            self.assertIsNone(parse_other_pid(f"pid={os.getpid()}\n"))
            self.assertEqual(parse_other_pid(f"pid={dead_pid}\n"), dead_pid)

            # Run 1: registered in repo-a with stale dispatched_pid
            run1_dir = repo_a / ".factory" / "runs" / "run-1"
            RunStore(run1_dir).save_state(
                RunState(
                    run_id="run-1",
                    repo_name="repo-a",
                    state=State.QUEUED,
                    depends_on=["run-2"],
                    created_at="2026-12-29T00:00:00Z",
                    updated_at="2026-12-29T00:01:00Z",
                    queued_at="2026-12-29T00:01:00Z",
                )
            )
            qstore.upsert_entry(
                QueueRegistryEntry(
                    run_id="run-1",
                    repo_name="repo-a",
                    run_dir=str(run1_dir),
                    registered_at="2026-12-29T00:01:00Z",
                )
            )
            qstore.mark_dispatched("run-1", dead_pid, "2026-12-29T00:02:00Z")

            # Run 2: unregistered on disk in repo-b (with escalation metadata)
            run2_dir = repo_b / ".factory" / "runs" / "run-2"
            RunStore(run2_dir).save_state(
                RunState(
                    run_id="run-2",
                    repo_name="repo-b",
                    state=State.WAITING_HUMAN,
                    created_at="2026-12-29T00:00:00Z",
                    updated_at="2026-12-29T00:03:00Z",
                    escalation=EscalationInfo(
                        code="NEED_APPROVAL",
                        reason="Waiting for human sign-off",
                        paused_from_state=State.REVIEWING,
                    ),
                )
            )

            # Non-directory entry inside runs/ should be ignored
            (repo_b / ".factory" / "runs" / "README.txt").write_text("ignore me", encoding="utf-8")

            # Run 3: corrupt state.json in repo-a must not crash discovery
            corrupt_dir = repo_a / ".factory" / "runs" / "run-corrupt"
            corrupt_dir.mkdir(parents=True)
            (corrupt_dir / "state.json").write_text("{truncated json", encoding="utf-8")

            # Duplicate run_id across repo-a and repo-b -> reported in ambiguous_ids
            dup_a = repo_a / ".factory" / "runs" / "dup-run"
            dup_b = repo_b / ".factory" / "runs" / "dup-run"
            RunStore(dup_a).save_state(RunState(run_id="dup-run", repo_name="repo-a", state=State.QUEUED))
            RunStore(dup_b).save_state(RunState(run_id="dup-run", repo_name="repo-b", state=State.QUEUED))

            with qstore.acquire_scheduler_lock():
                snapshots, ambiguous_ids = qstore.discover_runs(repo_configs)

            # Duplicate ID detected with both resolved directories
            self.assertEqual(
                ambiguous_ids,
                {"dup-run": sorted([str(dup_a.resolve()), str(dup_b.resolve())])},
            )

            by_dir = {snap.run_dir: snap for snap in snapshots}
            self.assertEqual(len(by_dir), 5)

            # Stale dispatched_pid was detected and cleared both in snapshot and registry.json
            snap1 = by_dir[str(run1_dir.resolve())]
            self.assertEqual(snap1.run_id, "run-1")
            self.assertEqual(snap1.state, State.QUEUED)
            self.assertEqual(snap1.weight, 2)
            self.assertEqual(snap1.concurrency_group, "heavy-web")
            self.assertEqual(snap1.depends_on, ["run-2"])
            self.assertIsNone(snap1.dispatched_pid)
            self.assertFalse(snap1.is_locked)
            self.assertIsNone(snap1.corrupt_error)

            reloaded_reg = qstore.load_registry()
            self.assertIsNone(reloaded_reg["run-1"].dispatched_pid)
            self.assertIsNone(reloaded_reg["run-1"].dispatched_at)

            # Unregistered run discovered with escalation info
            snap2 = by_dir[str(run2_dir.resolve())]
            self.assertEqual(snap2.run_id, "run-2")
            self.assertEqual(snap2.state, State.WAITING_HUMAN)
            self.assertEqual(snap2.weight, 1)
            self.assertIsNone(snap2.concurrency_group)
            self.assertEqual(snap2.escalation_code, "NEED_APPROVAL")
            self.assertEqual(snap2.escalation_reason, "Waiting for human sign-off")
            self.assertIsNone(snap2.corrupt_error)

            # Corrupt run isolated with corrupt_error while healthy runs remain intact
            snap_corrupt = by_dir[str(corrupt_dir.resolve())]
            self.assertEqual(snap_corrupt.run_id, "run-corrupt")
            self.assertEqual(snap_corrupt.state, State.ESCALATED)
            self.assertIsNotNone(snap_corrupt.corrupt_error)

            # clear_dispatched is idempotent
            qstore.mark_dispatched("run-1", os.getpid(), "2026-12-29T00:05:00Z")
            self.assertEqual(qstore.load_registry()["run-1"].dispatched_pid, os.getpid())
            qstore.clear_dispatched("run-1")
            self.assertIsNone(qstore.load_registry()["run-1"].dispatched_pid)
            qstore.clear_dispatched("non-existent-run")

            # probe_worker_lock on missing lock returns (False, None)
            self.assertEqual(probe_worker_lock(run1_dir / "worker.lock"), (False, None))

    def test_fast_forward_main_repo_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            git_env = os.environ.copy()
            git_env.update(
                {
                    "GIT_AUTHOR_NAME": "Factory Test",
                    "GIT_AUTHOR_EMAIL": "test@example.com",
                    "GIT_COMMITTER_NAME": "Factory Test",
                    "GIT_COMMITTER_EMAIL": "test@example.com",
                }
            )

            # Create bare remote, clone main_repo and peer_repo
            bare_remote = tmp_path / "origin.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare_remote)], check=True, capture_output=True)

            seed_repo = tmp_path / "seed"
            _init_git_repo(seed_repo)
            subprocess.run(["git", "remote", "add", "origin", str(bare_remote)], cwd=seed_repo, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed_repo, check=True, capture_output=True)

            main_repo = tmp_path / "main-clone"
            peer_repo = tmp_path / "peer-clone"
            subprocess.run(["git", "clone", str(bare_remote), str(main_repo)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare_remote), str(peer_repo)], check=True, capture_output=True)

            # Peer pushes a new commit to origin/main
            (peer_repo / "CHANGELOG.md").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "CHANGELOG.md"], cwd=peer_repo, env=git_env, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "feat: peer commit"],
                cwd=peer_repo,
                env=git_env,
                check=True,
                capture_output=True,
            )
            subprocess.run(["git", "push", "origin", "main"], cwd=peer_repo, check=True, capture_output=True)
            expected_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=peer_repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            # 1. Clean main branch -> fast-forward succeeds, HEAD advances, log written
            ff_log = tmp_path / "logs" / "ff-ok.log"
            ok, msg = fast_forward_main_repo(main_repo, "main", log_path=ff_log)
            self.assertTrue(ok, msg)
            actual_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=main_repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(actual_sha, expected_sha)
            self.assertTrue(ff_log.is_file())
            self.assertTrue(ff_log.read_text(encoding="utf-8").strip())

            # 2. Dirty working tree -> skipped and uncommitted file preserved
            dirty_file = main_repo / "uncommitted.txt"
            dirty_file.write_text("keep me\n", encoding="utf-8")
            ok_dirty, msg_dirty = fast_forward_main_repo(main_repo, "main")
            self.assertFalse(ok_dirty)
            self.assertEqual(msg_dirty, "skipped: dirty working tree")
            self.assertEqual(dirty_file.read_text(encoding="utf-8"), "keep me\n")
            dirty_file.unlink()

            # 3. Checked out on feature branch (not base_branch) -> skipped
            subprocess.run(["git", "checkout", "-b", "feat/other"], cwd=main_repo, check=True, capture_output=True)
            ok_branch, msg_branch = fast_forward_main_repo(main_repo, "main")
            self.assertFalse(ok_branch)
            self.assertTrue(msg_branch.startswith("skipped: current branch"), msg_branch)
            subprocess.run(["git", "checkout", "main"], cwd=main_repo, check=True, capture_output=True)

            # 4. Repo with no origin remote -> skipped
            no_origin = tmp_path / "no-origin"
            _init_git_repo(no_origin)
            ok_no_origin, msg_no_origin = fast_forward_main_repo(no_origin, "main")
            self.assertFalse(ok_no_origin)
            self.assertEqual(msg_no_origin, "skipped: no origin remote")

            # 5. Diverged local branch where --ff-only fails -> returns (False, ...) without raising and logs detail
            (main_repo / "local-only.txt").write_text("local\n", encoding="utf-8")
            subprocess.run(["git", "add", "local-only.txt"], cwd=main_repo, env=git_env, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "chore: local diverge"],
                cwd=main_repo,
                env=git_env,
                check=True,
                capture_output=True,
            )
            (peer_repo / "remote-only.txt").write_text("remote\n", encoding="utf-8")
            subprocess.run(["git", "add", "remote-only.txt"], cwd=peer_repo, env=git_env, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "chore: remote diverge"],
                cwd=peer_repo,
                env=git_env,
                check=True,
                capture_output=True,
            )
            subprocess.run(["git", "push", "origin", "main"], cwd=peer_repo, check=True, capture_output=True)

            fail_log = tmp_path / "logs" / "ff-fail.log"
            ok_div, msg_div = fast_forward_main_repo(main_repo, "main", log_path=fail_log)
            self.assertFalse(ok_div)
            self.assertTrue(msg_div)
            self.assertTrue(fail_log.is_file())
            fail_log_text = fail_log.read_text(encoding="utf-8")
            self.assertTrue(fail_log_text.strip())
            self.assertIn("fast-forward", fail_log_text.lower())

    def test_load_all_repo_configs_isolates_to_user_config_repos(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-reg-isolate-") as tmp:
            tmp_path = Path(tmp)
            only_repo = tmp_path / "only-repo"
            only_repo.mkdir()
            example_cfg = tmp_path / "example.json"
            example_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"queue": {"max_concurrent_runs": 2}},
                        "repos": {
                            "bad-example": {
                                "root": str(tmp_path / "bad-example"),
                                "merge_method": "invalid-method",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            user_cfg = tmp_path / "user.json"
            user_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"queue": {"max_concurrent_runs": 3}},
                        "repos": {"only-repo": {"root": str(only_repo), "base_branch": "main"}},
                    }
                ),
                encoding="utf-8",
            )
            defaults_q, repos = load_all_repo_configs(
                user_config_path=user_cfg,
                example_config_path=example_cfg,
            )
            self.assertEqual(defaults_q.max_concurrent_runs, 3)
            self.assertEqual(sorted(repos.keys()), ["only-repo"])

    def test_discover_runs_populates_repo_identity_worktree_branch_and_phase_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            queue_dir = tmp_path / "queue"
            qstore = QueueStore(queue_dir)

            repo_a = tmp_path / "repo-a"
            _init_git_repo(repo_a)
            repo_a_link = tmp_path / "repo-a-link"
            os.symlink(repo_a, repo_a_link)

            wt_a = repo_a / ".worktrees" / "factory-run-main"
            wt_a.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["git", "-C", str(repo_a), "worktree", "add", "-b", "factory/feat-a", str(wt_a), "main"],
                check=True,
                capture_output=True,
            )
            wt_a_link = tmp_path / "wt-a-link"
            os.symlink(wt_a, wt_a_link)

            non_git_repo = tmp_path / "non-git-repo"
            non_git_repo.mkdir()

            repo_configs = {
                "repo-a": RepoConfig(
                    name="repo-a",
                    root=str(repo_a),
                    queue=QueueConfig(max_concurrent_runs_per_repo=2),
                ),
                "repo-a-alias": RepoConfig(
                    name="repo-a-alias",
                    root=str(repo_a_link),
                    queue=QueueConfig(max_concurrent_runs_per_repo=2),
                ),
                "non-git": RepoConfig(
                    name="non-git",
                    root=str(non_git_repo),
                    queue=QueueConfig(max_concurrent_runs_per_repo=2),
                ),
            }

            wait_state = PhaseWaitState(
                kind="verify_slot",
                started_at="2026-12-29T00:00:00Z",
                holders=["run-other"],
                resource_key="verify-slot",
                reason="waiting for verify slot",
            )
            run_main_dir = repo_a / ".factory" / "runs" / "run-main"
            RunStore(run_main_dir).save_state(
                RunState(
                    run_id="run-main",
                    repo_name="repo-a",
                    state=State.VERIFYING,
                    worktree_path=str(wt_a_link),
                    branch=None,
                    phase_wait=wait_state,
                )
            )
            run_sym_dir = repo_a_link / ".factory" / "runs" / "run-sym"
            RunStore(run_sym_dir).save_state(
                RunState(
                    run_id="run-sym",
                    repo_name="repo-a-alias",
                    state=State.QUEUED,
                    branch="factory/explicit-b",
                )
            )
            run_nongit_dir = non_git_repo / ".factory" / "runs" / "run-nongit"
            RunStore(run_nongit_dir).save_state(
                RunState(
                    run_id="run-nongit",
                    repo_name="non-git",
                    state=State.QUEUED,
                )
            )

            snapshots, ambiguous = qstore.discover_runs(repo_configs, default_max_per_repo=2)
            self.assertEqual(ambiguous, {})
            by_id = {snap.run_id: snap for snap in snapshots}

            snap_main = by_id["run-main"]
            snap_sym = by_id["run-sym"]
            snap_nongit = by_id["run-nongit"]

            self.assertTrue(snap_main.repo_identity_resolved)
            self.assertTrue(snap_sym.repo_identity_resolved)
            self.assertTrue(snap_main.repo_identity)
            self.assertEqual(snap_main.repo_identity, snap_sym.repo_identity)
            self.assertEqual(snap_main.max_concurrent_runs_per_repo, 2)
            self.assertEqual(snap_main.worktree_path, str(wt_a.resolve()))
            self.assertEqual(snap_main.branch, "factory/feat-a")
            self.assertEqual(snap_main.phase_wait, wait_state)
            self.assertEqual(snap_sym.branch, "factory/explicit-b")

            self.assertFalse(snap_nongit.repo_identity_resolved)
            self.assertEqual(snap_nongit.max_concurrent_runs_per_repo, 1)


if __name__ == "__main__":
    unittest.main()
