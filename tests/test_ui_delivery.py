"""Lightweight PR UI evidence section & gist_git upload tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from factory.engine_helpers import StageContext
from factory.engine_ui import begin_cycle
from factory.models import UIEvidenceConfig, UploadedAsset
from factory.scm.base import SCMError
from factory.states import State
from factory.ui_delivery import (
    needs_ui_update,
    prepare_ui_section,
    replace_ui_section,
    upload_ui_assets,
)
from tests import ui_fixtures
from tests.test_engine_e2e import (
    StubRunner,
    StubSCM,
    _create_temp_git_env,
    _make_repo_cfg,
    _seed_frozen_run,
)


class TestLightweightUIDelivery(unittest.TestCase):
    def test_replace_ui_section_preserves_surrounding_notes_and_rejects_unpaired_markers(self) -> None:
        body = "## Summary\nhello\n\n<!-- factory-ui:start -->\nold\n<!-- factory-ui:end -->\n\nManual note\n"
        new_sec = "<!-- factory-ui:start -->\nnew\n<!-- factory-ui:end -->"
        updated = replace_ui_section(body, new_sec)
        self.assertIn("new", updated)
        self.assertIn("Manual note", updated)
        self.assertNotIn("\nold\n", updated)

        with self.assertRaises(SCMError):
            replace_ui_section("<!-- factory-ui:start -->\nbroken", new_sec)

    def test_prepare_ui_section_uploads_once_and_caches_receipt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-deliv-") as tmp:
            origin_bare, target_repo, csr_home = _create_temp_git_env(Path(tmp))
            store, intake, state = _seed_frozen_run(target_repo, run_id="20261231-deliv", ui_touched=True)
            cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            cfg.ui_evidence = UIEvidenceConfig(embed_in_pr_body=True, upload_strategy="gist_git")

            state.state = State.VERIFYING
            state.worktree_path = str(target_repo)
            scm = StubSCM(origin_bare)
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=intake, runner=StubRunner(lambda *_: {}),
                scm=scm, sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
                sync_skills_script=None, dispatch_agent=lambda *a, **k: state, save_state=store.save_state,
            )
            begin_cycle(ctx, state, "feat(demo): ui", required=True)
            cp = state.ui_checkpoint
            ui_dir = store.run_dir / cp["ui_dir"]
            ui_dir.mkdir(parents=True, exist_ok=True)
            shot = ui_dir / "view.png"
            shot.write_bytes(ui_fixtures.png(3))
            cp["images"] = [f"{cp['ui_dir']}/view.png"]
            cp["phase"] = "approved"
            state.state = State.PR_OPENING

            section1 = prepare_ui_section(ctx, state)
            self.assertIsInstance(section1, str)
            self.assertIn("<!-- factory-ui:start -->", section1)
            self.assertIn("view.png", section1)
            self.assertTrue(needs_ui_update(state, section1))

            # Second call reuses cached delivery receipt without re-uploading.
            def fail_upload(*_a, **_k):
                raise AssertionError("should reuse cached upload receipt")

            scm.upload_evidence = fail_upload
            section2 = prepare_ui_section(ctx, state)
            self.assertEqual(section2, section1)

    def test_upload_ui_assets_rejects_mismatched_receipt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-bad-") as tmp:
            origin_bare, target_repo, csr_home = _create_temp_git_env(Path(tmp))
            store, intake, state = _seed_frozen_run(target_repo, run_id="20261231-bad", ui_touched=True)
            cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            scm = StubSCM(origin_bare)
            scm.upload_evidence = lambda paths, **_k: (
                "gid123",
                [UploadedAsset("wrong.png", "https://gist.githubusercontent.com/u/gid123/raw/" + "a" * 40 + "/wrong.png", "a" * 40, "gid123")],
            )
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=intake, runner=StubRunner(lambda *_: {}),
                scm=scm, sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
                sync_skills_script=None, dispatch_agent=lambda *a, **k: state, save_state=store.save_state,
            )
            shot = store.run_dir / "a.png"
            shot.write_bytes(ui_fixtures.png(1))
            with self.assertRaises(ValueError):
                upload_ui_assets(ctx, state, {"head_sha": "h1"}, [shot])
