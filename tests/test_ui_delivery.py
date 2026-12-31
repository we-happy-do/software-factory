"""Lightweight PR UI evidence section & gist_git upload tests."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from factory.engine_helpers import StageContext
from factory.engine_stages import _publish_ui
from factory.engine_ui import begin_cycle
from factory.models import (
    DesignRef,
    IntakeSource,
    IntakeSpec,
    PRSnapshot,
    RunState,
    TargetRepoRef,
    UIEvidenceConfig,
    UploadedAsset,
)
from factory.scm.base import SCMError
from factory.states import State
from factory.store import RunStore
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

            upload_calls = 0
            original_upload = scm.upload_evidence

            def counted_upload(paths, **kwargs):
                nonlocal upload_calls
                upload_calls += 1
                return original_upload(paths, **kwargs)

            scm.upload_evidence = counted_upload
            section1 = prepare_ui_section(ctx, state)
            self.assertIsInstance(section1, str)
            self.assertIn("<!-- factory-ui:start -->", section1)
            self.assertIn("view.png", section1)
            self.assertTrue(needs_ui_update(state, section1))
            self.assertEqual(upload_calls, 1)

            # Second call reloads persisted state from disk and reuses cached delivery receipt without re-uploading.
            def fail_upload(*_a, **_k):
                raise AssertionError("should reuse cached upload receipt")

            scm.upload_evidence = fail_upload
            reloaded = store.load_state()
            section2 = prepare_ui_section(ctx, reloaded)
            self.assertEqual(section2, section1)

    def test_prepare_ui_section_supports_unicode_spaces_and_duplicate_basenames(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-unicode-") as tmp:
            origin_bare, target_repo, csr_home = _create_temp_git_env(Path(tmp))
            store, intake, state = _seed_frozen_run(target_repo, run_id="20261231-uni", ui_touched=True)
            cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            cfg.ui_evidence = UIEvidenceConfig(embed_in_pr_body=True, upload_strategy="gist_git")

            state.state = State.VERIFYING
            state.worktree_path = str(target_repo)
            scm = StubSCM(origin_bare)
            uploaded_names: list[str] = []

            def quote_upload(paths, **kwargs):
                gid = kwargs.get("gist_id") or "giduni1"
                sha = "b" * 40
                seen: set[str] = set()
                assets = []
                for p in paths:
                    self.assertNotIn(p.name, seen)
                    seen.add(p.name)
                    uploaded_names.append(p.name)
                    assets.append(
                        UploadedAsset(
                            filename=p.name,
                            commit_sha=sha,
                            gist_id=gid,
                            raw_url=f"https://gist.githubusercontent.com/u/{gid}/raw/{sha}/{quote(p.name)}",
                        )
                    )
                return gid, assets

            scm.upload_evidence = quote_upload
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=intake, runner=StubRunner(lambda *_: {}),
                scm=scm, sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
                sync_skills_script=None, dispatch_agent=lambda *a, **k: state, save_state=store.save_state,
            )
            begin_cycle(ctx, state, "feat(demo): ui", required=True)
            cp = state.ui_checkpoint
            ui_dir = store.run_dir / cp["ui_dir"]
            (ui_dir / "desktop").mkdir(parents=True, exist_ok=True)
            (ui_dir / "mobile").mkdir(parents=True, exist_ok=True)
            (ui_dir / "desktop" / "首页 1.png").write_bytes(ui_fixtures.png(1))
            (ui_dir / "mobile" / "首页 1.png").write_bytes(ui_fixtures.png(2))
            cp["images"] = [f"{cp['ui_dir']}/desktop/首页 1.png", f"{cp['ui_dir']}/mobile/首页 1.png"]
            cp["phase"] = "approved"
            state.state = State.PR_OPENING

            section = prepare_ui_section(ctx, state)
            self.assertIsInstance(section, str)
            self.assertEqual(len(uploaded_names), 2)
            self.assertTrue(all(name.isascii() and " " not in name for name in uploaded_names))
            self.assertIn("desktop/首页 1.png", section)
            self.assertIn("mobile/首页 1.png", section)

            # Cached reload works without re-uploading.
            scm.upload_evidence = lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should reuse cache"))
            self.assertEqual(prepare_ui_section(ctx, store.load_state()), section)

    def test_prepare_ui_section_validates_cycle_identity_even_when_ui_not_required(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-nonui-") as tmp:
            origin_bare, target_repo, csr_home = _create_temp_git_env(Path(tmp))
            store, intake, state = _seed_frozen_run(target_repo, run_id="20261231-nonui", ui_touched=False)
            cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            state.state = State.VERIFYING
            state.worktree_path = str(target_repo)
            ctx = StageContext(
                store=store, repo_cfg=cfg, intake=intake, runner=StubRunner(lambda *_: {}),
                scm=StubSCM(origin_bare), sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
                sync_skills_script=None, dispatch_agent=lambda *a, **k: state, save_state=store.save_state,
            )
            begin_cycle(ctx, state, "feat(demo): non-ui", required=False)
            state.ui_checkpoint["head_sha"] = "0" * 40
            state.state = State.PR_OPENING

            result = prepare_ui_section(ctx, state)
            self.assertIsInstance(result, type(state))
            self.assertEqual(result.state, State.ESCALATED)
            self.assertEqual(result.escalation.code, "INVALID_STAGE_OUTPUT")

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


class _SequencePRSCM:
    def __init__(self, responses: list[PRSnapshot | None]) -> None:
        self._responses = list(responses)
        self.find_calls = 0
        self.update_calls: list[dict[str, object]] = []

    def find_open_pr(self, _wt: Path, _branch: str) -> PRSnapshot | None:
        idx = min(self.find_calls, len(self._responses) - 1)
        self.find_calls += 1
        return self._responses[idx]

    def create_or_update_pr(
        self,
        _wt: Path,
        base: str,
        branch: str,
        title: str,
        body: str,
        *,
        expected_pr: PRSnapshot | None = None,
        create_only: bool = False,
    ) -> PRSnapshot:
        self.update_calls.append({"expected_pr": expected_pr, "body": body, "create_only": create_only})
        assert expected_pr is not None
        return replace(expected_pr, title=title, body=body, base_branch=base, head_branch=branch)


class TestPublishUiHeadSync(unittest.TestCase):
    _OLD_SHA = "111111111111" + "a" * 28
    _NEW_SHA = "222222222222" + "b" * 28
    _BRANCH = "factory/run-ui-sync"
    _SECTION = "<!-- factory-ui:start -->\n![view](https://example.invalid/view.png)\n<!-- factory-ui:end -->"

    def _pr(
        self,
        *,
        number: int = 42,
        head_sha: str | None = None,
        state: str = "OPEN",
        head_branch: str | None = None,
        base_branch: str = "main",
        body: str = "## Summary\nhello\n",
    ) -> PRSnapshot:
        return PRSnapshot(
            number=number,
            url=f"https://github.com/o/r/pull/{number}",
            state=state,
            head_sha=self._NEW_SHA if head_sha is None else head_sha,
            head_branch=self._BRANCH if head_branch is None else head_branch,
            base_branch=base_branch,
            is_draft=False,
            mergeable="MERGEABLE",
            merge_state_status="CLEAN",
            title="feat(demo): ui",
            body=body,
        )

    def _make_ctx_and_state(
        self,
        tmp: Path,
        scm: _SequencePRSCM,
        sleeps: list[float],
        *,
        stage: State = State.REVERIFYING,
        pr_number: int | None = 42,
    ) -> tuple[StageContext, RunState]:
        store = RunStore(tmp / "run")
        cfg = _make_repo_cfg(tmp, tmp / "csr", ui=False)
        intake = IntakeSpec(
            run_id="run-ui-sync",
            created_at="2026-12-31T00:00:00Z",
            source=IntakeSource(type="conversation", ref="c1"),
            target_repo=TargetRepoRef(name="demo", root=str(tmp), base_branch="main"),
            title="feat(demo): ui",
            summary="summary",
            design=DesignRef(spec_path=str(tmp / "design.md"), frozen=True),
            ui_touched=True,
        )
        state = RunState(
            run_id="run-ui-sync",
            repo_name="demo",
            state=stage,
            worktree_path=str(tmp),
            branch=self._BRANCH,
            pr_number=pr_number,
            ui_checkpoint={"head_sha": self._NEW_SHA, "required": True, "published": False},
        )
        ctx = StageContext(
            store=store,
            repo_cfg=cfg,
            intake=intake,
            runner=StubRunner(lambda *_: {}),
            scm=scm,  # type: ignore[arg-type]
            sleep_fn=sleeps.append,
            clock_fn=lambda: 0.0,
            sync_skills_script=None,
            dispatch_agent=lambda *a, **k: state,
            save_state=lambda _: None,
        )
        return ctx, state

    def test_publish_ui_waits_for_head_sha_sync_and_updates_pr(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-sync-") as td:
            stale = self._pr(head_sha=self._OLD_SHA)
            synced = self._pr(head_sha=self._NEW_SHA)
            scm = _SequencePRSCM([stale, stale, synced])
            sleeps: list[float] = []
            ctx, state = self._make_ctx_and_state(Path(td), scm, sleeps)

            with patch("factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA):
                updated = _publish_ui(ctx, state, "main", self._BRANCH, "feat(demo): ui", self._SECTION)

            self.assertEqual(updated.head_sha, self._NEW_SHA)
            self.assertIn("<!-- factory-ui:start -->", updated.body)
            self.assertEqual(sleeps, [0.5, 1.0])
            self.assertEqual(scm.find_calls, 3)
            self.assertEqual(len(scm.update_calls), 1)
            self.assertEqual(scm.update_calls[0]["expected_pr"], synced)

    def test_publish_ui_raises_pr_update_failed_when_head_sha_sync_times_out(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-sync-timeout-") as td:
            scm = _SequencePRSCM([self._pr(head_sha=self._OLD_SHA)])
            sleeps: list[float] = []
            ctx, state = self._make_ctx_and_state(Path(td), scm, sleeps)

            with (
                patch("factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA),
                self.assertRaises(SCMError) as err_ctx,
            ):
                _publish_ui(ctx, state, "main", self._BRANCH, "feat(demo): ui", self._SECTION)

            self.assertEqual(err_ctx.exception.code, "PR_UPDATE_FAILED")
            self.assertTrue(str(err_ctx.exception).startswith("PR 或工作区版本与验收版本不符"))
            self.assertIn(self._OLD_SHA[:12], str(err_ctx.exception))
            self.assertIn(self._NEW_SHA[:12], str(err_ctx.exception))
            self.assertEqual(sleeps, [0.5, 1.0, 1.5, 2.0, 3.0, 4.0])
            self.assertEqual(scm.find_calls, 7)
            self.assertEqual(scm.update_calls, [])

    def test_publish_ui_fails_immediately_on_non_head_anomalies(self) -> None:
        cases = (
            ("closed_pr", [self._pr(head_sha=self._OLD_SHA, state="CLOSED")], self._NEW_SHA, State.REVERIFYING, 42, "PR_UPDATE_FAILED", []),
            ("branch_mismatch", [self._pr(head_sha=self._OLD_SHA, head_branch="other")], self._NEW_SHA, State.REVERIFYING, 42, "PR_UPDATE_FAILED", []),
            ("base_mismatch", [self._pr(head_sha=self._OLD_SHA, base_branch="develop")], self._NEW_SHA, State.REVERIFYING, 42, "PR_BASE_MISMATCH", []),
            ("pr_number_mismatch", [self._pr(number=99, head_sha=self._OLD_SHA)], self._NEW_SHA, State.REVERIFYING, 42, "PR_QUERY_FAILED", []),
            ("local_head_drift", [self._pr(head_sha=self._OLD_SHA)], "3" * 40, State.REVERIFYING, 42, "PR_UPDATE_FAILED", []),
            ("disappeared_mid_poll", [self._pr(head_sha=self._OLD_SHA), None], self._NEW_SHA, State.REVERIFYING, 42, "PR_QUERY_FAILED", [0.5]),
            (
                "number_changed_mid_poll_expected",
                [self._pr(number=42, head_sha=self._OLD_SHA), self._pr(number=43, head_sha=self._OLD_SHA)],
                self._NEW_SHA,
                State.REVERIFYING,
                42,
                "PR_QUERY_FAILED",
                [0.5],
            ),
            (
                "number_changed_mid_poll_unpinned",
                [self._pr(number=42, head_sha=self._OLD_SHA), self._pr(number=43, head_sha=self._OLD_SHA)],
                self._NEW_SHA,
                State.PR_OPENING,
                None,
                "PR_UPDATE_FAILED",
                [0.5],
            ),
        )
        for name, responses, local_head, stage, pr_num, expected_code, expected_sleeps in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory(prefix=f"sf-ui-{name}-") as td:
                scm = _SequencePRSCM(responses)
                sleeps: list[float] = []
                ctx, state = self._make_ctx_and_state(Path(td), scm, sleeps, stage=stage, pr_number=pr_num)

                with (
                    patch("factory.engine_stages.git_ops.current_head_sha", return_value=local_head),
                    self.assertRaises(SCMError) as err_ctx,
                ):
                    _publish_ui(ctx, state, "main", self._BRANCH, "feat(demo): ui", self._SECTION)

                self.assertEqual(err_ctx.exception.code, expected_code)
                self.assertEqual(sleeps, expected_sleeps)
                self.assertEqual(scm.find_calls, len(expected_sleeps) + 1)
                self.assertEqual(scm.update_calls, [])
