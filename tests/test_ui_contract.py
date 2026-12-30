import hashlib
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

from factory.context_pack import render_stage_brief
from factory.engine_stages import handle_verifying
from factory.models import (
    DesignRef,
    IntakeSource,
    IntakeSpec,
    RepoConfig,
    RunState,
    StageResult,
    TargetRepoRef,
    UIEvidenceConfig,
)
from factory.states import State, VerifySubstep
from factory.ui_contract import digest, require_scope, validate_plan, validate_scope


class TestScope(unittest.TestCase):
    def setUp(self):
        self.criteria = ["弹窗开启与关闭", "写入日志"]
        self.scope = {
            "items": [
                dict(id="opened", source="ac:1", expected="已展开", exclusive_group="dialog"),
                dict(id="closed", source="ac:1", expected="已收起", exclusive_group="dialog"),
                dict(id="title", source="diff:src/a", expected="标题", exclusive_group=None),
            ],
            "non_visual": [dict(source="ac:2", reason="仅后台日志可见")],
        }
        self.plan = {"scenes": [
            dict(id=key, title="弹窗", region="首页", state=key, expected=label,
                 item_ids=items, order=i, viewports=[dict(id="wide", width=800, height=600)])
            for i, (key, label, items) in enumerate([
                ("a", "展开", ["opened", "title"]), ("b", "关闭", ["closed"])
            ])
        ]}
        self.plan["scenes"][0]["viewports"].append(dict(id="small", width=360, height=640))

    def test_compatible_items_and_all_slots(self):
        validate_scope(self.scope, self.criteria)
        self.assertEqual(validate_plan(self.scope, self.plan), {("a", "wide"), ("a", "small"), ("b", "wide")})

    def test_reject_missing_or_contradictory_coverage(self):
        for change in [dict(item_ids=["opened", "closed", "title"]), dict(item_ids=["opened"]),
                       dict(item_ids=["opened", "title", "extra"]), dict(viewports=[]),
                       dict(order=1), dict(title=" ")]:
            plan = deepcopy(self.plan)
            plan["scenes"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_plan(self.scope, plan)
        self.plan["scenes"].pop()
        with self.assertRaisesRegex(ValueError, "closed"):
            validate_plan(self.scope, self.plan)

    def test_boolean_order_without_duplicate_order(self):
        first, second = self.plan["scenes"]
        first["order"], second["order"] = True, 2
        with self.assertRaises(ValueError):
            validate_plan(self.scope, self.plan)

    def test_duplicate_scene_without_duplicate_slot(self):
        first, second = self.plan["scenes"]
        second["viewports"][0]["id"] = "tablet"
        first["id"] = second["id"]
        with self.assertRaises(ValueError):
            validate_plan(self.scope, self.plan)

    def test_invalid_viewports(self):
        for change in [dict(id="small"), dict(width=True), dict(height=0), dict(width=1.5)]:
            plan = deepcopy(self.plan)
            plan["scenes"][0]["viewports"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_plan(self.scope, plan)

    def test_reject_invalid_sources_and_nonvisual_exceptions(self):
        for source in ("ac:0", "ac:3", "design:", "diff:../file", "diff:/file", "other"):
            scope = deepcopy(self.scope)
            scope["items"][0]["source"] = source
            with self.subTest(source=source), self.assertRaises(ValueError):
                validate_scope(scope, self.criteria)
        for non_visual in ([], [dict(source="ac:2", reason=" ")],
                           [*self.scope["non_visual"], dict(source="ac:1", reason="没有 UI")]):
            with self.subTest(non_visual=non_visual), self.assertRaises(ValueError):
                validate_scope(dict(self.scope, non_visual=non_visual), self.criteria)
        self.scope["items"][1]["id"] = "opened"
        with self.assertRaises(ValueError):
            validate_scope(self.scope, self.criteria)

    def test_design_only_and_missing_candidate(self):
        scope = dict(items=[dict(id="x", source="design:首页", expected="标题", exclusive_group="")],
                     non_visual=[])
        validate_scope(scope, [])
        for missing in (None, {}, dict(scope, items=[])):
            with self.assertRaisesRegex(ValueError, "重做验收"):
                require_scope(missing, [])

    def test_digest(self):
        self.assertEqual(digest({"b": 2, "a": "图"}), hashlib.sha256('{"a":"图","b":2}'.encode()).hexdigest())
        with self.assertRaises(ValueError):
            digest({"x": float("nan")})

    def test_audit_candidate_roundtrip_and_replacement(self):
        cfg = RepoConfig("repo", ".")
        intake = IntakeSpec("run", "", IntakeSource(), TargetRepoRef("repo", "."), "t", "s", DesignRef("design"))
        state = RunState("run", "repo", State.VERIFYING, worktree_path=".")
        def brief():
            return render_stage_brief(stage=state.state, substep=VerifySubstep.AUDIT_AND_WIKI,
                                      intake=intake, state=state, repo_cfg=cfg, result_path="result")
        self.assertNotIn("ui_scope", brief())
        cfg.ui_evidence = UIEvidenceConfig(path_globs=["src/*"])
        self.assertIn("ui_scope", brief())
        cfg.ui_evidence = None
        intake.ui_touched = True
        self.assertIn("ui_scope", brief())
        result = StageResult.from_dict({"status": "passed", "ui_scope": self.scope})
        ctx = SimpleNamespace(repo_cfg=cfg, intake=intake, dispatch_agent=lambda *a, **kw: (result, "audit"))
        with patch("factory.engine_stages.git_ops.working_tree_fingerprint", return_value="fp"):
            saved = RunState.from_dict(handle_verifying(ctx, state).to_dict())
            self.assertEqual(saved.ui_scope, self.scope)
            state.ui_scope = saved.ui_scope
            result.ui_scope = None
            self.assertIsNone(handle_verifying(ctx, state).ui_scope)

    def _reaudit(self, state, candidate):
        cfg = RepoConfig("repo", ".", ui_evidence=UIEvidenceConfig(path_globs=["src/*"]))
        intake = IntakeSpec("run", "", IntakeSource(), TargetRepoRef("repo", "."), "t", "s",
                            DesignRef("design"), acceptance_criteria=self.criteria)
        result = StageResult(status="passed", ui_scope=candidate)
        ctx = SimpleNamespace(repo_cfg=cfg, intake=intake, dispatch_agent=lambda *a, **kw: (result, "audit"))
        state.verify_substep = VerifySubstep.AUDIT_AND_WIKI
        with patch("factory.engine_stages.git_ops.working_tree_fingerprint", return_value="fp"):
            saved = RunState.from_dict(handle_verifying(ctx, state).to_dict())
        self.assertEqual(saved.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)
        return saved

    def test_reaudit_preserves_items_across_missing_or_changed_candidates(self):
        state = RunState("run", "repo", State.VERIFYING, worktree_path=".", ui_scope=self.scope)
        skipped = self._reaudit(state, None)
        self.assertIsNone(skipped.ui_scope)
        for change in [None, dict(id="hidden"), dict(expected="已展开"), dict(exclusive_group=None)]:
            candidate = deepcopy(self.scope)
            if change:
                candidate["items"][1].update(change)
            else:
                candidate["items"].pop(1)
            validate_scope(candidate, self.criteria)
            saved = self._reaudit(skipped, candidate)
            repeated = self._reaudit(saved, candidate)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "closed"):
                require_scope(repeated.ui_scope, self.criteria, repeated.ui_scope_baseline)

    def test_reaudit_allows_invalid_scope_repair_and_append_only(self):
        state = RunState("run", "repo", State.VERIFYING, worktree_path=".", ui_scope={"items": []})
        repaired = self._reaudit(state, self.scope)
        require_scope(repaired.ui_scope, self.criteria, repaired.ui_scope_baseline)
        expanded = deepcopy(self.scope)
        expanded["items"].append(dict(id="added", expected="新增", source="design:追加", exclusive_group=None))
        saved = self._reaudit(repaired, expanded)
        self.assertEqual(require_scope(saved.ui_scope, self.criteria, saved.ui_scope_baseline), expanded)
        dropped = self._reaudit(saved, self.scope)
        with self.assertRaisesRegex(ValueError, "added"):
            require_scope(dropped.ui_scope, self.criteria, dropped.ui_scope_baseline)
