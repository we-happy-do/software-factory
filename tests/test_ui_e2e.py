"""Offline acceptance across Git verification, visual review, upload and PR edits."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.engine import FactoryEngine
from factory.git_ops import current_head_sha
from factory.models import CIStatus
from factory.scm.base import SCMError
from factory.states import State
from tests import ui_fixtures
from tests.test_engine_e2e import (
    StubRunner,
    StubSCM,
    _create_temp_git_env,
    _make_repo_cfg,
    _seed_frozen_run,
    _write_csr_artifacts,
)


class RecordingSCM(StubSCM):
    def __init__(self, origin):
        super().__init__(origin)
        self.batches = []
        self.bodies = []
        self.fail_edit = False

    def upload_evidence(self, png_paths, **kwargs):
        gid, assets = super().upload_evidence(png_paths, **kwargs)
        self.batches.append([(hashlib.sha256(p.read_bytes()).hexdigest(), a.raw_url)
                             for p, a in zip(png_paths, assets, strict=True)])
        return gid, assets[::-1]

    def create_or_update_pr(self, *args, **kwargs):
        if self.fail_edit and kwargs.get("expected_pr"):
            raise SCMError("edit failed", code="PR_UPDATE_FAILED")
        pr = super().create_or_update_pr(*args, **kwargs)
        self.bodies.append(pr.body)
        return pr


class TestUIEvidence(unittest.TestCase):
    def exercise(self, mode, *, cart=False, reverify=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        origin, repo, csr = _create_temp_git_env(root)
        self.scm = RecordingSCM(origin)
        self.scm.fail_edit = mode == "edit"
        if reverify:
            self.scm.ci_queue = [lambda sha: CIStatus(
                head_sha=sha, state="FAILURE", total_checks=1,
                failed_checks=[{"name": "unit", "status": "FAILURE", "log_tail": "fix"}])]
        cfg = _make_repo_cfg(repo, csr, ui=mode != "none")
        if cfg.ui_evidence:
            cfg.ui_evidence.supports_retake = True
            cfg.ui_evidence.embed_in_pr_body = mode != "private"
            cfg.commands["ui_evidence"][-1] = mode
            if mode == "legacy":
                cfg.ui_evidence.protocol_version = None
        store, intake, _ = _seed_frozen_run(repo, ui_touched=mode != "skip")
        self.root = store.run_dir
        titles = {"empty": "购物车为空"} if cart else {
            "fold": "折叠与计数", "expand": "展开停用列表", "delete": "删除确认"}
        intake.acceptance_criteria = ["、".join(titles.values()) + ("" if cart else "显示名称 ADA 和不可恢复提示")]
        store.save_intake(intake)

        def handle(spec, path, agent):
            wt = Path(spec.cwd)
            stage = spec.labels["factory_stage"]
            if stage == "planning":
                return dict(status="completed", commit_message="feat(ui): update view")
            if stage in ("implementing", "ci_fixing"):
                (wt / "README.md").write_text(stage)
                return dict(status="completed", modified_working_tree=True)
            if stage == "verifying_audit":
                items = [dict(id=k, source="ac:1", expected=v, exclusive_group="mode") for k, v in titles.items()]
                return dict(status="passed", commit_message="feat(ui): update view",
                            ui_scope=dict(items=items, non_visual=[]))
            if stage == "verifying_visual":
                answer = ui_fixtures.visual_result(spec.prompt)
                if mode == "omit" and self.scm.batches:
                    answer["images"].pop()
                return answer
            self.assertEqual(stage, "reviewing")
            directory = path.parent / agent
            _, final = _write_csr_artifacts(directory, head_sha=current_head_sha(wt), merge_allowed=True)
            return dict(status="completed", csr_run_dir=str(directory), final_json_path=str(final))

        runner = StubRunner(handle)
        with patch.dict(os.environ, {"FACTORY_QUEUE_DIR": str(root / "queue")}):
            state = FactoryEngine(store, cfg, runner, self.scm, sleep_fn=lambda _: None).run_until_pause()
        self.calls = sorted(self.root.glob("ui/*/*/a*/out/called"))
        self.reviews = runner.launch_count_for_stage("verifying_visual")
        self.approved = sorted((json.loads(p.read_bytes()) for p in self.root.glob("ui/*/*/approved.json")),
                               key=lambda doc: doc["cycle"])
        return state

    def check_delivery(self, scenes, views):
        self.assertEqual(len(self.approved), len(self.scm.batches))
        for n, (approved, batch) in enumerate(zip(self.approved, self.scm.batches, strict=True)):
            self.assertEqual([s["title"] for s in approved["batch"]["plan"]["scenes"]], scenes)
            self.assertEqual([(f["scene_id"], f["viewport_id"]) for f in approved["files"]],
                             [(key, view) for key in (["empty"] if len(scenes) == 1 else ["fold", "expand", "delete"])
                              for view in views])
            self.assertEqual([sha for sha, _ in batch], [f["sha256"] for f in approved["files"]])
            others = {hashlib.sha256(p.read_bytes()).hexdigest() for p in
                      self.root.glob(f"ui/{approved['head_sha']}/*/a0/out/other-*.png")}
            self.assertEqual(len(others), 40)
            self.assertTrue(others.isdisjoint(sha for sha, _ in batch))
            if n < len(self.scm.bodies):
                body = self.scm.bodies[n]
                self.assertEqual(body.count("<img "), len(batch))
                indices = [body.index(url) for _, url in batch]
                self.assertEqual(indices, sorted(indices))

    def test_three_states_two_views(self):
        state = self.exercise("dialog", reverify=True)
        self.assertEqual(state.state, State.MERGED, state.escalation)
        self.assertEqual((len(self.calls), self.reviews, len(self.scm.bodies)), (4, 4, 2))
        self.assertEqual(len({a["head_sha"] for a in self.approved}), 2)
        self.check_delivery(["折叠与计数", "展开停用列表", "删除确认"], ["desk", "wide"])
        for doc in self.approved:
            self.assertEqual([f["attempt"] for f in doc["files"]], [0, 0, 0, 0, 1, 1])
            self.assertIn("ADA", doc["review"]["images"][-1]["facts"])
            self.assertIn("CANNOT UNDO", doc["review"]["images"][-1]["facts"])

    def test_other_repository(self):
        self.assertEqual(self.exercise("cart", cart=True).state, State.MERGED)
        self.assertEqual((len(self.approved), len(self.scm.batches), len(self.scm.bodies)), (1, 1, 1))
        self.check_delivery(["购物车为空"], ["phone"])

    def test_wrong_bytes_remain_after_retake(self):
        state = self.exercise("impostor")
        self.assertEqual(state.escalation.code, "UI_EVIDENCE_INCOMPLETE", state.escalation)
        self.assertEqual((len(self.calls), self.reviews, self.scm.batches), (2, 2, []))
        self.assertIn("expand", state.escalation.reason)

    def test_reverify_must_review_current_head(self):
        for mode in ("omit", "stale", "edit"):
            with self.subTest(mode=mode):
                state = self.exercise(mode, reverify=True)
                self.assertEqual(state.state, State.ESCALATED)
                self.assertEqual((len(self.calls), len(self.scm.bodies)), (2, 1))
                self.assertEqual(len(self.scm.batches), 2 if mode == "edit" else 1)
                self.assertEqual(self.scm.merged_calls, [])
                self.check_delivery(["折叠与计数", "展开停用列表", "删除确认"], ["desk", "wide"])

    def test_trigger_and_publication(self):
        for mode in ("private", "none", "legacy", "skip"):
            with self.subTest(mode=mode):
                state = self.exercise(mode)
                if mode in ("none", "legacy"):
                    self.assertEqual(state.escalation.code, "UI_CAPABILITY_MISSING")
                else:
                    self.assertEqual(state.state, State.MERGED)
                expected = int(mode == "private")
                self.assertEqual((len(self.calls), self.reviews, len(self.approved)), (expected,)*3)
                self.assertFalse(self.scm.batches)
