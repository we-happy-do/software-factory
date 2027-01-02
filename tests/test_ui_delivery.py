"""Lightweight PR design diagram & UI evidence section tests (`gh --attach`)."""

from __future__ import annotations

import tempfile
import unittest
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from factory.engine_helpers import StageContext, render_pr_body
from factory.engine_stages import _publish_ui, handle_pr_opening
from factory.engine_ui import begin_cycle
from factory.models import (
    DesignRef,
    IntakeSource,
    IntakeSpec,
    PRSnapshot,
    RunState,
    TargetRepoRef,
    UIEvidenceConfig,
)
from factory.scm.base import SCMError
from factory.states import State
from factory.store import RunStore
from factory.ui_delivery import (
    DESIGN_END,
    DESIGN_START,
    UI_END,
    UI_START,
    needs_ui_update,
    prepare_design_diagrams_section,
    prepare_ui_section,
    replace_ui_section,
    stage_design_diagrams,
    validate_design_diagrams,
    verify_pr_body_after_publish,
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
    def test_replace_ui_section_preserves_design_diagrams_and_manual_notes(self) -> None:
        body = (
            "## Summary\nhello\n\n"
            f"{DESIGN_START}\n## 设计图\n\n![arch](https://github.com/user-attachments/assets/d1)\n{DESIGN_END}\n\n"
            f"{UI_START}\nold\n{UI_END}\n\n"
            "Manual note\n"
        )
        new_sec = f"{UI_START}\nnew\n{UI_END}"
        updated = replace_ui_section(body, new_sec)
        self.assertIn("new", updated)
        self.assertIn("Manual note", updated)
        self.assertIn(DESIGN_START, updated)
        self.assertIn("https://github.com/user-attachments/assets/d1", updated)
        self.assertNotIn("\nold\n", updated)

        with self.assertRaises(SCMError):
            replace_ui_section(f"{UI_START}\nbroken", new_sec)

    def test_prepare_design_diagrams_section_and_missing_file_degradation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-design-sec-") as tmp:
            store = RunStore(Path(tmp) / "run")
            store.ensure_layout()
            src = Path(tmp) / "board.png"
            src.write_bytes(ui_fixtures.png(1))
            staged = stage_design_diagrams(store.run_dir, validate_design_diagrams([str(src)]))
            intake = IntakeSpec(
                run_id="r1",
                created_at="2026-12-31T00:00:00Z",
                source=IntakeSource(),
                target_repo=TargetRepoRef("demo", tmp),
                title="feat(demo): board",
                summary="sum",
                design=DesignRef(
                    str(store.run_dir / "design.md"),
                    True,
                    diagram_paths=[*staged, "design-diagrams/missing.png"],
                ),
            )
            section, paths = prepare_design_diagrams_section(store, intake)
            self.assertIn(DESIGN_START, section)
            self.assertIn(DESIGN_END, section)
            self.assertIn("## 设计图", section)
            self.assertEqual(len(paths), 1)
            self.assertIn(f"![{paths[0].name}]({paths[0]})", section)
            log_file = store.logs_dir / "pr-attachments.log"
            self.assertTrue(log_file.is_file())
            self.assertIn("missing.png", log_file.read_text(encoding="utf-8"))

            body = render_pr_body(intake, RunState("r1", "demo"), "", design_section=section)
            self.assertIn(DESIGN_START, body)
            rewritten = body.replace(
                str(paths[0]), "https://github.com/user-attachments/assets/abc"
            )
            self.assertTrue(verify_pr_body_after_publish(rewritten, body, paths))
            self.assertFalse(verify_pr_body_after_publish(body, body, paths))

    def test_prepare_ui_section_returns_markdown_and_local_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-deliv-") as tmp:
            origin_bare, target_repo, csr_home = _create_temp_git_env(Path(tmp))
            store, intake, state = _seed_frozen_run(
                target_repo, run_id="20261231-deliv", ui_touched=True
            )
            cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            cfg.ui_evidence = UIEvidenceConfig(embed_in_pr_body=True)

            state.state = State.VERIFYING
            state.worktree_path = str(target_repo)
            scm = StubSCM(origin_bare)
            ctx = StageContext(
                store=store,
                repo_cfg=cfg,
                intake=intake,
                runner=StubRunner(lambda *_: {}),
                scm=scm,
                sleep_fn=lambda _: None,
                clock_fn=lambda: 0.0,
                sync_skills_script=None,
                dispatch_agent=lambda *a, **k: state,
                save_state=store.save_state,
            )
            begin_cycle(ctx, state, "feat(demo): ui", required=True)
            cp = state.ui_checkpoint
            ui_dir = store.run_dir / cp["ui_dir"]
            (ui_dir / "desktop").mkdir(parents=True, exist_ok=True)
            (ui_dir / "mobile").mkdir(parents=True, exist_ok=True)
            p1 = ui_dir / "desktop" / "首页 1.png"
            p2 = ui_dir / "mobile" / "首页 1.png"
            p1.write_bytes(ui_fixtures.png(1))
            p2.write_bytes(ui_fixtures.png(2))
            cp["images"] = [
                f"{cp['ui_dir']}/desktop/首页 1.png",
                f"{cp['ui_dir']}/mobile/首页 1.png",
            ]
            cp["phase"] = "approved"
            state.state = State.PR_OPENING

            res = prepare_ui_section(ctx, state)
            self.assertIsInstance(res, tuple)
            assert isinstance(res, tuple)
            section, paths = res
            self.assertIn(UI_START, section)
            self.assertIn(UI_END, section)
            self.assertIn("desktop/首页 1.png", section)
            self.assertIn("mobile/首页 1.png", section)
            self.assertIn(f"![desktop/首页 1.png]({p1.resolve()})", section)
            self.assertIn(f"![mobile/首页 1.png]({p2.resolve()})", section)
            self.assertEqual(paths, [p1.resolve(), p2.resolve()])
            self.assertTrue(needs_ui_update(state, section))

    def test_prepare_ui_section_validates_cycle_identity_even_when_ui_not_required(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-nonui-") as tmp:
            origin_bare, target_repo, csr_home = _create_temp_git_env(Path(tmp))
            store, intake, state = _seed_frozen_run(
                target_repo, run_id="20261231-nonui", ui_touched=False
            )
            cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
            state.state = State.VERIFYING
            state.worktree_path = str(target_repo)
            ctx = StageContext(
                store=store,
                repo_cfg=cfg,
                intake=intake,
                runner=StubRunner(lambda *_: {}),
                scm=StubSCM(origin_bare),
                sleep_fn=lambda _: None,
                clock_fn=lambda: 0.0,
                sync_skills_script=None,
                dispatch_agent=lambda *a, **k: state,
                save_state=store.save_state,
            )
            begin_cycle(ctx, state, "feat(demo): non-ui", required=False)
            state.ui_checkpoint["head_sha"] = "0" * 40
            state.state = State.PR_OPENING

            result = prepare_ui_section(ctx, state)
            self.assertIsInstance(result, type(state))
            assert isinstance(result, RunState)
            self.assertEqual(result.state, State.ESCALATED)
            self.assertEqual(result.escalation.code, "INVALID_STAGE_OUTPUT")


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
        attachments: Sequence[Path] = (),
    ) -> PRSnapshot:
        self.update_calls.append(
            {
                "expected_pr": expected_pr,
                "body": body,
                "create_only": create_only,
                "attachments": list(attachments),
            }
        )
        rewritten = body
        for idx, p in enumerate(attachments, 1):
            rewritten = rewritten.replace(
                str(p.resolve()), f"https://github.com/user-attachments/assets/seq-{idx}"
            )
        assert expected_pr is not None
        return replace(
            expected_pr, title=title, body=rewritten, base_branch=base, head_branch=branch
        )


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

            with patch(
                "factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA
            ):
                updated = _publish_ui(
                    ctx, state, "main", self._BRANCH, "feat(demo): ui", self._SECTION
                )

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
            (
                "closed_pr",
                [self._pr(head_sha=self._OLD_SHA, state="CLOSED")],
                self._NEW_SHA,
                State.REVERIFYING,
                42,
                "PR_UPDATE_FAILED",
                [],
            ),
            (
                "branch_mismatch",
                [self._pr(head_sha=self._OLD_SHA, head_branch="other")],
                self._NEW_SHA,
                State.REVERIFYING,
                42,
                "PR_UPDATE_FAILED",
                [],
            ),
            (
                "base_mismatch",
                [self._pr(head_sha=self._OLD_SHA, base_branch="develop")],
                self._NEW_SHA,
                State.REVERIFYING,
                42,
                "PR_BASE_MISMATCH",
                [],
            ),
            (
                "pr_number_mismatch",
                [self._pr(number=99, head_sha=self._OLD_SHA)],
                self._NEW_SHA,
                State.REVERIFYING,
                42,
                "PR_QUERY_FAILED",
                [],
            ),
            (
                "local_head_drift",
                [self._pr(head_sha=self._OLD_SHA)],
                "3" * 40,
                State.REVERIFYING,
                42,
                "PR_UPDATE_FAILED",
                [],
            ),
            (
                "disappeared_mid_poll",
                [self._pr(head_sha=self._OLD_SHA), None],
                self._NEW_SHA,
                State.REVERIFYING,
                42,
                "PR_QUERY_FAILED",
                [0.5],
            ),
            (
                "number_changed_mid_poll_expected",
                [
                    self._pr(number=42, head_sha=self._OLD_SHA),
                    self._pr(number=43, head_sha=self._OLD_SHA),
                ],
                self._NEW_SHA,
                State.REVERIFYING,
                42,
                "PR_QUERY_FAILED",
                [0.5],
            ),
            (
                "number_changed_mid_poll_unpinned",
                [
                    self._pr(number=42, head_sha=self._OLD_SHA),
                    self._pr(number=43, head_sha=self._OLD_SHA),
                ],
                self._NEW_SHA,
                State.PR_OPENING,
                None,
                "PR_UPDATE_FAILED",
                [0.5],
            ),
        )
        for name, responses, local_head, stage, pr_num, expected_code, expected_sleeps in cases:
            with (
                self.subTest(case=name),
                tempfile.TemporaryDirectory(prefix=f"sf-ui-{name}-") as td,
            ):
                scm = _SequencePRSCM(responses)
                sleeps: list[float] = []
                ctx, state = self._make_ctx_and_state(
                    Path(td), scm, sleeps, stage=stage, pr_number=pr_num
                )

                with (
                    patch(
                        "factory.engine_stages.git_ops.current_head_sha", return_value=local_head
                    ),
                    self.assertRaises(SCMError) as err_ctx,
                ):
                    _publish_ui(ctx, state, "main", self._BRANCH, "feat(demo): ui", self._SECTION)

                self.assertEqual(err_ctx.exception.code, expected_code)
                self.assertEqual(sleeps, expected_sleeps)
                self.assertEqual(scm.find_calls, len(expected_sleeps) + 1)
                self.assertEqual(scm.update_calls, [])

    def test_verify_pr_body_after_publish_rejects_stale_urls_on_edit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-verify-stale-") as td:
            shot = Path(td) / "shot-0.png"
            shot.write_bytes(ui_fixtures.png(1))
            design_block = (
                f"{DESIGN_START}\n## 设计图\n\n"
                "![arch](https://github.com/user-attachments/assets/design-1)\n"
                f"{DESIGN_END}\n\n"
            )
            old_body = (
                f"## Summary\nhello\n\n{design_block}"
                f"{UI_START}\n## UI 视觉验证证据\n\n"
                "### `shot-0.png`\n![shot-0.png](https://github.com/user-attachments/assets/old-ui)\n\n"
                f"{UI_END}\n"
            )
            expected_body = (
                f"## Summary\nhello\n\n{design_block}"
                f"{UI_START}\n## UI 视觉验证证据\n\n"
                f"### `shot-0.png`\n![shot-0.png]({shot.resolve()})\n\n"
                f"{UI_END}\n"
            )
            new_body = expected_body.replace(
                str(shot.resolve()), "https://github.com/user-attachments/assets/new-ui"
            )
            self.assertFalse(
                verify_pr_body_after_publish(
                    old_body, expected_body, [shot], previous_body=old_body
                )
            )
            self.assertTrue(
                verify_pr_body_after_publish(
                    new_body, expected_body, [shot], previous_body=old_body
                )
            )

    def test_publish_ui_mixed_attachments_degrades_design_only_and_keeps_ui(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-mixed-degrade-") as td:
            tmp = Path(td)
            diag = tmp / "01-arch.png"
            shot = tmp / "shot-0.png"
            diag.write_bytes(ui_fixtures.png(1))
            shot.write_bytes(ui_fixtures.png(2))
            design_sec = f"{DESIGN_START}\n## 设计图\n\n### `01-arch.png`\n![01-arch.png]({diag.resolve()})\n\n{DESIGN_END}"
            ui_sec = f"{UI_START}\n## UI 视觉验证证据\n\n### `shot-0.png`\n![shot-0.png]({shot.resolve()})\n\n{UI_END}"

            class _MixedFailSCM:
                def __init__(self, sha: str, branch: str) -> None:
                    self._sha = sha
                    self._branch = branch
                    self.calls: list[dict[str, object]] = []

                def find_open_pr(self, _wt: Path, _branch: str) -> PRSnapshot | None:
                    return None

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
                    attachments: Sequence[Path] = (),
                ) -> PRSnapshot:
                    self.calls.append(
                        {
                            "create_only": create_only,
                            "expected_pr": expected_pr,
                            "attachments": list(attachments),
                            "body": body,
                        }
                    )
                    if len(self.calls) == 1:
                        raise SCMError("design diagram too large", code="PR_CREATE_FAILED")
                    rewritten = body
                    for idx, p in enumerate(attachments, 1):
                        rewritten = rewritten.replace(
                            str(p.resolve()),
                            f"https://github.com/user-attachments/assets/ui-{idx}",
                        )
                    return PRSnapshot(
                        number=55,
                        url="https://github.com/o/r/pull/55",
                        state="OPEN",
                        head_sha=self._sha,
                        head_branch=branch,
                        base_branch=base,
                        title=title,
                        body=rewritten,
                    )

            scm = _MixedFailSCM(self._NEW_SHA, self._BRANCH)
            ctx, state = self._make_ctx_and_state(
                tmp,
                scm,
                [],
                stage=State.PR_OPENING,
                pr_number=None,  # type: ignore[arg-type]
            )
            with patch(
                "factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA
            ):
                pr = _publish_ui(
                    ctx,
                    state,
                    "main",
                    self._BRANCH,
                    "feat(demo): ui",
                    ui_sec,
                    ui_attachments=[shot],
                    design_section=design_sec,
                    design_attachments=[diag],
                )
            self.assertEqual(pr.number, 55)
            self.assertEqual(len(scm.calls), 2)
            self.assertEqual(scm.calls[0]["attachments"], [diag, shot])
            self.assertEqual(scm.calls[1]["attachments"], [shot])
            self.assertTrue(scm.calls[1]["create_only"])
            self.assertNotIn(DESIGN_START, pr.body)
            self.assertIn(UI_START, pr.body)
            self.assertIn("https://github.com/user-attachments/assets/ui-1", pr.body)
            self.assertTrue((ctx.store.logs_dir / "pr-attachments.log").is_file())

    def test_publish_ui_design_degrade_does_not_overwrite_concurrent_pr(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-concurrent-") as td:
            tmp = Path(td)
            diag = tmp / "01-arch.png"
            diag.write_bytes(ui_fixtures.png(1))
            design_sec = f"{DESIGN_START}\n## 设计图\n\n### `01-arch.png`\n![01-arch.png]({diag.resolve()})\n\n{DESIGN_END}"
            concurrent_pr = self._pr(number=88, body="Human-authored PR body")

            class _ConcurrentPRSCM:
                def __init__(self) -> None:
                    self.find_calls = 0
                    self.create_calls = 0

                def find_open_pr(self, _wt: Path, _branch: str) -> PRSnapshot | None:
                    self.find_calls += 1
                    return None if self.find_calls == 1 else concurrent_pr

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
                    attachments: Sequence[Path] = (),
                ) -> PRSnapshot:
                    del base, branch, title, body, expected_pr, create_only, attachments
                    self.create_calls += 1
                    raise SCMError("分支已出现新 PR，请重试", code="PR_UPDATE_FAILED")

            scm = _ConcurrentPRSCM()
            ctx, state = self._make_ctx_and_state(
                tmp,
                scm,
                [],
                stage=State.PR_OPENING,
                pr_number=None,  # type: ignore[arg-type]
            )
            with (
                patch("factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA),
                self.assertRaises(SCMError) as err_ctx,
            ):
                _publish_ui(
                    ctx,
                    state,
                    "main",
                    self._BRANCH,
                    "feat(demo): ui",
                    "",
                    design_section=design_sec,
                    design_attachments=[diag],
                )
            self.assertEqual(err_ctx.exception.code, "PR_UPDATE_FAILED")
            self.assertEqual(scm.create_calls, 1)

    def test_stage_design_diagrams_rollback_on_write_or_save_failure(self) -> None:
        from factory.ui_delivery import staged_design_diagrams

        with tempfile.TemporaryDirectory(prefix="sf-stage-rollback-") as td:
            tmp = Path(td)
            run_dir = tmp / "run"
            run_dir.mkdir()
            old_src = tmp / "old.png"
            new_src = tmp / "new.png"
            old_bytes = ui_fixtures.png(1)
            new_bytes = ui_fixtures.png(2)
            old_src.write_bytes(old_bytes)
            new_src.write_bytes(new_bytes)
            stage_design_diagrams(run_dir, [old_src])
            self.assertEqual((run_dir / "design-diagrams" / "01-old.png").read_bytes(), old_bytes)

            # 1. Rollback if write fails mid-staging
            real_write_bytes = Path.write_bytes

            def _fail_write(self_path: Path, data: bytes) -> int:
                if self_path.name == "01-new.png":
                    raise OSError("No space left on device")
                return real_write_bytes(self_path, data)

            with (
                patch.object(Path, "write_bytes", _fail_write),
                self.assertRaises(OSError),
            ):
                stage_design_diagrams(run_dir, [new_src])
            self.assertEqual((run_dir / "design-diagrams" / "01-old.png").read_bytes(), old_bytes)
            self.assertFalse((run_dir / "design-diagrams" / "01-new.png").exists())

            # 2. Rollback if caller fails after staging (e.g. save_intake fails)
            with (
                self.assertRaises(RuntimeError),
                staged_design_diagrams(run_dir, [new_src]) as rels,
            ):
                self.assertEqual(rels, ["design-diagrams/01-new.png"])
                self.assertTrue((run_dir / "design-diagrams" / "01-new.png").is_file())
                raise RuntimeError("save_intake failed")
            self.assertEqual((run_dir / "design-diagrams" / "01-old.png").read_bytes(), old_bytes)
            self.assertFalse((run_dir / "design-diagrams" / "01-new.png").exists())
            leftovers = [p.name for p in run_dir.iterdir() if p.name.startswith(".design-diagrams")]
            self.assertEqual(leftovers, [])

    def test_publish_ui_existing_pr_appends_design_section_on_pr_opening_and_degrades(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-ui-existing-design-") as td:
            tmp = Path(td)
            diag = tmp / "01-arch.png"
            shot = tmp / "01-home.png"
            diag.write_bytes(ui_fixtures.png(1))
            shot.write_bytes(ui_fixtures.png(2))
            design_sec = f"{DESIGN_START}\n## 设计图\n\n### `01-arch.png`\n![01-arch.png]({diag.resolve()})\n\n{DESIGN_END}"
            ui_sec = f"{UI_START}\n## UI 视觉验证证据\n\n### `01-home.png`\n![01-home.png]({shot.resolve()})\n\n{UI_END}"
            existing = self._pr(number=66, body="Manual PR description")

            class _ExistingDesignSCM:
                def __init__(self, *, fail_first: bool = False) -> None:
                    self.fail_first = fail_first
                    self.calls: list[dict[str, object]] = []

                def find_open_pr(self, _wt: Path, _branch: str) -> PRSnapshot | None:
                    return existing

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
                    attachments: Sequence[Path] = (),
                ) -> PRSnapshot:
                    self.calls.append(
                        {
                            "expected_pr": expected_pr,
                            "create_only": create_only,
                            "attachments": list(attachments),
                            "body": body,
                        }
                    )
                    if self.fail_first and len(self.calls) == 1:
                        raise SCMError("design attach failed", code="PR_UPDATE_FAILED")
                    rewritten = body
                    for idx, p in enumerate(attachments, 1):
                        rewritten = rewritten.replace(
                            str(p.resolve()),
                            f"https://github.com/user-attachments/assets/a-{idx}",
                        )
                    return replace(existing, body=rewritten)

            # (a) First PR_OPENING takeover appends missing design section + UI section, preserving manual body
            scm_ok = _ExistingDesignSCM(fail_first=False)
            ctx, state = self._make_ctx_and_state(
                tmp / "a",
                scm_ok,
                [],
                stage=State.PR_OPENING,
                pr_number=None,  # type: ignore[arg-type]
            )
            with patch(
                "factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA
            ):
                pr = _publish_ui(
                    ctx,
                    state,
                    "main",
                    self._BRANCH,
                    "feat(demo): ui",
                    ui_sec,
                    ui_attachments=[shot],
                    design_section=design_sec,
                    design_attachments=[diag],
                )
            self.assertEqual(len(scm_ok.calls), 1)
            self.assertIs(scm_ok.calls[0]["expected_pr"], existing)
            self.assertEqual(scm_ok.calls[0]["attachments"], [diag, shot])
            self.assertIn("Manual PR description", pr.body)
            self.assertIn(DESIGN_START, pr.body)
            self.assertIn(UI_START, pr.body)

            # (b) Design attachment failure on existing PR degrades to required UI-only update
            scm_deg = _ExistingDesignSCM(fail_first=True)
            ctx2, state2 = self._make_ctx_and_state(
                tmp / "b",
                scm_deg,
                [],
                stage=State.PR_OPENING,
                pr_number=None,  # type: ignore[arg-type]
            )
            with patch(
                "factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA
            ):
                pr2 = _publish_ui(
                    ctx2,
                    state2,
                    "main",
                    self._BRANCH,
                    "feat(demo): ui",
                    ui_sec,
                    ui_attachments=[shot],
                    design_section=design_sec,
                    design_attachments=[diag],
                )
            self.assertEqual(len(scm_deg.calls), 2)
            self.assertIs(scm_deg.calls[1]["expected_pr"], existing)
            self.assertEqual(scm_deg.calls[1]["attachments"], [shot])
            self.assertIn("Manual PR description", pr2.body)
            self.assertNotIn(DESIGN_START, pr2.body)
            self.assertIn(UI_START, pr2.body)
            self.assertTrue((ctx2.store.logs_dir / "pr-attachments.log").is_file())

            # (c) REVERIFYING keeps original behavior: does not append or re-upload design diagrams
            scm_rev = _ExistingDesignSCM(fail_first=False)
            ctx3, state3 = self._make_ctx_and_state(
                tmp / "c", scm_rev, [], stage=State.REVERIFYING, pr_number=66
            )
            with patch(
                "factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA
            ):
                pr3 = _publish_ui(
                    ctx3,
                    state3,
                    "main",
                    self._BRANCH,
                    "feat(demo): ui",
                    ui_sec,
                    ui_attachments=[shot],
                    design_section=design_sec,
                    design_attachments=[diag],
                )
            self.assertEqual(len(scm_rev.calls), 1)
            self.assertEqual(scm_rev.calls[0]["attachments"], [shot])
            self.assertNotIn(DESIGN_START, pr3.body)
            self.assertIn(UI_START, pr3.body)

    def test_handle_pr_opening_design_only_degrade_uses_create_only_and_never_overwrites_concurrent_pr(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-diag-only-concurrent-") as td:
            tmp = Path(td)
            concurrent_pr = self._pr(number=99, body="Human-written body")
            expected_sha = self._NEW_SHA

            class _DesignOnlySCM:
                def __init__(self, *, appear_concurrent: bool) -> None:
                    self.appear_concurrent = appear_concurrent
                    self.find_calls = 0
                    self.calls: list[dict[str, object]] = []

                def find_open_pr(self, _wt: Path, _branch: str) -> PRSnapshot | None:
                    self.find_calls += 1
                    if self.appear_concurrent and self.find_calls >= 2:
                        return concurrent_pr
                    return None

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
                    attachments: Sequence[Path] = (),
                ) -> PRSnapshot:
                    self.calls.append(
                        {
                            "create_only": create_only,
                            "expected_pr": expected_pr,
                            "attachments": list(attachments),
                            "body": body,
                        }
                    )
                    if len(self.calls) == 1:
                        raise SCMError("create failed", code="PR_CREATE_FAILED")
                    return PRSnapshot(
                        number=101,
                        url="https://github.com/o/r/pull/101",
                        state="OPEN",
                        head_sha=expected_sha,
                        head_branch=branch,
                        base_branch=base,
                        title=title,
                        body=body,
                    )

            # (a) Concurrent PR appears after first create failure -> escalate, never retry/overwrite
            scm_race = _DesignOnlySCM(appear_concurrent=True)
            ctx_race, state_race = self._make_ctx_and_state(
                tmp / "race",
                scm_race,
                [],
                stage=State.PR_OPENING,
                pr_number=None,  # type: ignore[arg-type]
            )
            ctx_race.intake.ui_touched = False
            state_race.ui_checkpoint = None
            state_race.last_verified_head_sha = self._NEW_SHA
            diag_dir = ctx_race.store.run_dir / "design-diagrams"
            diag_dir.mkdir(parents=True, exist_ok=True)
            (diag_dir / "01-flow.png").write_bytes(ui_fixtures.png(1))
            ctx_race.intake.design.diagram_paths = ["design-diagrams/01-flow.png"]

            with (
                patch("factory.engine_stages.git_ops.push_branch"),
                patch("factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA),
            ):
                next_state = handle_pr_opening(ctx_race, state_race)
            self.assertEqual(next_state.state, State.ESCALATED)
            self.assertEqual(len(scm_race.calls), 1)
            self.assertTrue(scm_race.calls[0]["create_only"])

            # (b) No concurrent PR -> degrade retry uses create_only=True without attachments
            scm_deg = _DesignOnlySCM(appear_concurrent=False)
            ctx_deg, state_deg = self._make_ctx_and_state(
                tmp / "deg",
                scm_deg,
                [],
                stage=State.PR_OPENING,
                pr_number=None,  # type: ignore[arg-type]
            )
            ctx_deg.intake.ui_touched = False
            state_deg.ui_checkpoint = None
            state_deg.last_verified_head_sha = self._NEW_SHA
            diag_dir2 = ctx_deg.store.run_dir / "design-diagrams"
            diag_dir2.mkdir(parents=True, exist_ok=True)
            (diag_dir2 / "01-flow.png").write_bytes(ui_fixtures.png(1))
            ctx_deg.intake.design.diagram_paths = ["design-diagrams/01-flow.png"]

            with (
                patch("factory.engine_stages.git_ops.push_branch"),
                patch("factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA),
            ):
                next_state2 = handle_pr_opening(ctx_deg, state_deg)
            self.assertEqual(next_state2.state, State.REVIEWING)
            self.assertEqual(len(scm_deg.calls), 2)
            self.assertTrue(scm_deg.calls[0]["create_only"])
            self.assertTrue(scm_deg.calls[1]["create_only"])
            self.assertEqual(scm_deg.calls[1]["attachments"], [])

    def test_handle_pr_opening_design_only_rejects_head_sha_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-diag-only-sha-") as td:
            tmp = Path(td)

            class _MismatchSHASCM:
                def __init__(self) -> None:
                    self.calls = 0

                def find_open_pr(self, _wt: Path, _branch: str) -> PRSnapshot | None:
                    return None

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
                    attachments: Sequence[Path] = (),
                ) -> PRSnapshot:
                    del expected_pr, create_only
                    self.calls += 1
                    rewritten = body
                    for idx, p in enumerate(attachments, 1):
                        rewritten = rewritten.replace(
                            str(p.resolve()),
                            f"https://github.com/user-attachments/assets/d-{idx}",
                        )
                    return PRSnapshot(
                        number=102,
                        url="https://github.com/o/r/pull/102",
                        state="OPEN",
                        head_sha="9" * 40,
                        head_branch=branch,
                        base_branch=base,
                        title=title,
                        body=rewritten,
                    )

            scm = _MismatchSHASCM()
            ctx, state = self._make_ctx_and_state(
                tmp,
                scm,
                [],
                stage=State.PR_OPENING,
                pr_number=None,  # type: ignore[arg-type]
            )
            ctx.intake.ui_touched = False
            state.ui_checkpoint = None
            state.last_verified_head_sha = self._NEW_SHA
            diag_dir = ctx.store.run_dir / "design-diagrams"
            diag_dir.mkdir(parents=True, exist_ok=True)
            (diag_dir / "01-flow.png").write_bytes(ui_fixtures.png(1))
            ctx.intake.design.diagram_paths = ["design-diagrams/01-flow.png"]

            with (
                patch("factory.engine_stages.git_ops.push_branch"),
                patch("factory.engine_stages.git_ops.current_head_sha", return_value=self._NEW_SHA),
            ):
                next_state = handle_pr_opening(ctx, state)
            self.assertEqual(next_state.state, State.ESCALATED)
            self.assertEqual(scm.calls, 1)
