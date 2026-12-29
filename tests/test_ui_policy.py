"""UI trigger, collection and publication policy."""

import tempfile
import unittest
from pathlib import Path

from factory import engine_helpers as policy
from factory.models import (
    DesignRef,
    IntakeSource,
    IntakeSpec,
    RepoConfig,
    TargetRepoRef,
    UIEvidenceConfig,
)
from tests.test_git_ops import _git, _init_repo_with_origin


class TestUIPolicy(unittest.TestCase):
    def setUp(self):
        self.cfg = RepoConfig("demo", ".")
        self.intake = IntakeSpec(
            "run", "2026-12-29", IntakeSource(), TargetRepoRef("demo", "."),
            "title", "summary", DesignRef("design.md"),
        )

    def test_explicit_and_no_rules_skip_git_even_without_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            for ui in (None, UIEvidenceConfig()):
                self.cfg.ui_evidence = ui
                for explicit in (True, False):
                    self.intake.ui_touched = explicit
                    self.assertEqual(policy.ui_required(Path(tmp), "main", self.intake, self.cfg), explicit)

    def test_git_trigger_includes_deletions_and_both_rename_paths(self):
        for action, glob, expected in (
            ("add", "ui/**", True), ("delete", "README.*", True),
            ("move", "README.*", True), ("move", "ui/**", True), ("move", "lib/**", False),
        ):
            with self.subTest(action=action, glob=glob), tempfile.TemporaryDirectory() as tmp:
                _, wt = _init_repo_with_origin(Path(tmp))
                (wt / "ui").mkdir()
                if action == "add":
                    (wt / "ui/new").write_text("new", encoding="utf-8")
                elif action == "delete":
                    (wt / "README.md").unlink()
                else:
                    _git(wt, "mv", "README.md", "ui/new")
                    self.cfg.commands["ui_evidence"] = ["legacy"]
                self.cfg.ui_evidence = UIEvidenceConfig(path_globs=[glob])
                self.assertEqual(policy.ui_required(wt, "main", self.intake, self.cfg), expected)

    def test_collection_and_publication_are_independent(self):
        self.cfg.commands["ui_evidence"] = ["capture"]
        for ui in (None, UIEvidenceConfig(), UIEvidenceConfig(protocol_version=2)):
            self.cfg.ui_evidence = ui
            self.assertIsNotNone(policy.ui_capability_error(self.cfg))
            self.assertFalse(policy.ui_publishable(self.cfg))

        ui = self.cfg.ui_evidence = UIEvidenceConfig(protocol_version=1)
        self.assertIsNone(policy.ui_capability_error(self.cfg))
        self.assertFalse(policy.ui_publishable(self.cfg))
        ui.upload_strategy = "unknown"
        self.assertIsNone(policy.ui_capability_error(self.cfg))
        ui.embed_in_pr_body = True
        self.assertIsNotNone(policy.ui_capability_error(self.cfg))
        self.assertFalse(policy.ui_publishable(self.cfg))
        ui.upload_strategy = "gist_git"
        self.assertTrue(policy.ui_publishable(self.cfg))
        for argv in (None, [], [" "], ["capture", ""], ["capture", "a\x00b"], "capture", [1]):
            with self.subTest(argv=argv):
                self.cfg.commands["ui_evidence"] = argv
                self.assertIsNotNone(policy.ui_capability_error(self.cfg))
                self.assertFalse(policy.ui_publishable(self.cfg))
