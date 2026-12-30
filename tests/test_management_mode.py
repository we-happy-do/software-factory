"""Management choices are immutable across configuration and caller changes."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import models
from factory.store import RunStore
from tests.test_cli_e2e import _VALID_DESIGN_MD, _init_git_repo, _invoke_cli


class ManagementModeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = _init_git_repo(base / "app")
        self.config = base / "registry.json"
        self.intake = base / "intake.json"
        self.intake.write_text("{}")
        self.layer = {
            "notifications": {"management_mode": "project"},
            "runner": {"archive_agent_on_done": True},
        }
        self.repo = {
            "root": str(self.root),
            "notifications": {"management_mode": "conversation"},
            "runner": {"archive_agent_on_done": True, "type": "local"},
        }
        self.args = [
            "init",
            "--title",
            "test",
            "--repo",
            "app",
            "--config",
            str(self.config),
            "--intake",
            str(self.intake),
        ]
        self.write_registry()

    def write_registry(self):
        self.config.write_text(json.dumps({"defaults": self.layer, "repos": {"app": self.repo}}))

    def test_direct_intake_rejects_string_archive_flag(self):
        intake = models.IntakeSpec(
            run_id="run",
            created_at="now",
            source=models.IntakeSource(),
            target_repo=models.TargetRepoRef("app", str(self.root)),
            title="test",
            summary="",
            design=models.DesignRef("design.md"),
            overrides=models.IntakeOverrides(archive_agent_on_done="false"),
        )
        with self.assertRaisesRegex(ValueError, "archive_agent_on_done"):
            intake.validate()

    def test_new_default_and_legacy(self):
        cfg = models.RepoConfig("app", str(self.root))
        self.assertEqual(
            models.freeze_management(cfg, models.IntakeOverrides()), ("conversation", False)
        )
        legacy = models.RunState.from_dict({"run_id": "old", "repo_name": "app"})
        self.assertIsNone(legacy.management_mode)
        self.assertIsNone(legacy.archive_agent_on_done)

    def test_frozen_override_survives_relay(self):
        self.intake.write_text(
            json.dumps(
                {"overrides": {"management_mode": "conversation", "archive_agent_on_done": True}}
            )
        )
        before = self.config.read_bytes()
        with patch.dict(os.environ, PASEO_AGENT_ID="home"):
            rc, out, _ = _invoke_cli(
                [
                    *self.args,
                    "--management-mode",
                    "project",
                    "--no-archive-agent-on-done",
                    "--no-notify-agent",
                ]
            )
        self.assertEqual(rc, 0, out)
        self.assertEqual((out["management_mode"], out["archive_agent_on_done"]), ("project", False))
        self.assertEqual(before, self.config.read_bytes())
        store = RunStore(Path(out["run_dir"]))
        Path(out["design_path"]).write_text(_VALID_DESIGN_MD)
        self.layer.clear()
        self.write_registry()
        with patch.dict(os.environ, PASEO_AGENT_ID="relay"):
            rc, result, _ = _invoke_cli(
                ["freeze", "--run", out["run_dir"], "--config", str(self.config)]
            )
            self.assertEqual(rc, 0, result)
            saved = store.load_state()
        self.assertEqual((saved.management_mode, saved.archive_agent_on_done), ("project", False))
        self.assertEqual((saved.origin_agent_id, saved.caller_agent_id), ("home", None))

    def test_repository_local_and_intake_precedence(self):
        def check(mode, archive, *args):
            rc, out, _ = _invoke_cli(self.args + list(args))
            self.assertEqual(rc, 0, out)
            self.assertEqual(
                (out["management_mode"], out["archive_agent_on_done"]), (mode, archive)
            )

        check("conversation", True)
        (self.root / ".factory" / "repo.json").write_text(
            json.dumps(
                {
                    "notifications": {"management_mode": "project"},
                    "runner": {"archive_agent_on_done": False},
                }
            )
        )
        check("project", False)
        check("project", True, "--archive-agent-on-done")
        self.intake.write_text(
            json.dumps(
                {"overrides": {"management_mode": "conversation", "archive_agent_on_done": True}}
            )
        )
        check("conversation", True)

    def test_invalid_shadowed_inputs_create_no_run(self):
        for bad in (
            {"notifications": []},
            {"runner": None},
            {"notifications": {"management_mode": "all"}},
            {"runner": {"archive_agent_on_done": 1}},
        ):
            with self.subTest(bad=bad):
                self.layer = bad
                self.write_registry()
                self.assertNotEqual(_invoke_cli(self.args)[0], 0)
        self.layer = {}
        self.write_registry()
        for bad in ([], None, {"management_mode": "all"}, {"archive_agent_on_done": "false"}):
            with self.subTest(overrides=bad):
                self.intake.write_text(json.dumps({"overrides": bad}))
                self.assertNotEqual(_invoke_cli([*self.args, "--management-mode", "project"])[0], 0)
        self.assertFalse((self.root / ".factory" / "runs").exists())
