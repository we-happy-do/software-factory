import unittest

from factory.delivery_contract import DeliveryError, digest, freeze_request
from factory.delivery_plan import build_plan, validate_plan
from factory.delivery_review import assess_boundary, check_revision, preview
from tests.delivery_fixtures import materials, mutate, one, review_for, three, three_materials


class DeliveryReviewTests(unittest.TestCase):
    def setUp(self):
        self.simple = freeze_request(*materials())
        self.frozen = freeze_request(*three_materials())
        self.plan = build_plan(self.frozen, three())
        self.review = review_for(self.plan)

    def reject(self, code, fn, *args, **kwargs):
        with self.assertRaises(DeliveryError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_revision_budget_applies_before_and_after_rehash(self):
        for revision in (4, 0, True, 1.0):
            with self.subTest(revision=revision, stage="build"):
                self.reject("INVALID_REVISION", build_plan, self.frozen, three(), revision=revision)
            plan = dict(self.plan, revision=revision)
            del plan["plan_sha256"]
            plan["plan_sha256"] = digest(plan)
            with self.subTest(revision=revision, stage="validate"):
                self.reject("INVALID_REVISION", validate_plan, self.frozen, plan)
            with self.subTest(revision=revision, stage="export"):
                self.reject(
                    "INVALID_REVISION",
                    assess_boundary,
                    self.frozen,
                    plan,
                    review_for(plan),
                    before_export=True,
                )

    def test_one_is_deferred_only(self):
        out = preview(self.simple, [one()], [])
        self.assertEqual(out["boundary"], "deferred_to_audit")
        self.assertFalse(out["dispatchable"])
        self.reject(
            "REVIEW_REQUIRED", assess_boundary, self.simple, out["plan"], None, before_export=True
        )

    def test_same_file_two_outcomes(self):
        proposal = mutate(one(), "single.paths", ["factory/recovery.py"])
        review = review_for(build_plan(self.simple, proposal))
        review["units"][0]["outcomes"] = ["保留回执", "调整超时"]
        out = preview(self.simple, [proposal], [review])
        self.assertEqual((out["error_code"], out["status"]), ("BUNDLED_OUTCOMES", "replan"))
        self.assertFalse(out["dispatchable"])

    def test_review_replay(self):
        revised = build_plan(self.frozen, mutate(three(), "units.0.paths", ["factory/recovery.py"]))
        self.reject("REVIEW_MISMATCH", assess_boundary, self.frozen, revised, self.review)
        self.reject(
            "PLAN_MISMATCH",
            assess_boundary,
            self.frozen,
            mutate(self.plan, "reason", "变更"),
            self.review,
        )

    def test_external_dependency_requires_review(self):
        request, design, facts = materials()
        request["external_dependencies"] = ["upstream"]
        out = preview(freeze_request(request, design, facts), [one()], [])
        self.assertEqual(out["status"], "review_required")
        self.assertIn("upstream", out["pending"]["external_dependencies"])

    def test_compatibility_pair_needs_review_but_can_remain_one_unit(self):
        request, design, facts = materials()
        request["criteria"].append({"id": "AC2", "text": "兼容旧版回执"})
        frozen = freeze_request(request, design, facts)
        unit = build_plan(self.simple, one())["units"][0]
        unit["covers"].append("AC2")
        proposal = {"reason": "兼容读写", "units": [unit]}
        out = preview(frozen, [proposal], [])
        self.assertEqual(out["status"], "review_required")
        review = review_for(out["plan"])
        review["units"][0]["reason"] = "拆开读写会导致旧回执不可读"
        self.assertEqual(preview(frozen, [proposal], [review])["boundary"], "reviewed")

    def test_three_waits_then_passes_without_dispatch(self):
        out = preview(self.frozen, [three()], [])
        self.assertEqual(out["status"], "review_required")
        self.assertEqual(out["plan"]["plan_sha256"], self.review["plan_sha256"])
        out = preview(self.frozen, [three()], [self.review])
        self.assertEqual(out["boundary"], "reviewed")
        self.assertFalse(out["dispatchable"])

    def test_incomplete_self_and_forged_reviews(self):
        for review in (
            {"passed": True, "revision": 1},
            dict(self.review, reviewer_id="planner"),
            dict(self.review, edges=[]),
            dict(self.review, units=self.review["units"][:2]),
            dict(self.review, revision=True),
            mutate(self.review, "units.0.reason", " "),
            mutate(self.review, "edges.0.needed", 1),
            mutate(self.review, "edges.0.check", "other"),
            mutate(self.review, "units.1.id", "A"),
        ):
            with self.subTest(review=review), self.assertRaises(DeliveryError):
                preview(self.frozen, [three()], [review])

    def test_negative_and_uncertain_decisions(self):
        for path, value, status in (
            ("units.0.main_works", False, "replan"),
            ("edges.0.needed", False, "replan"),
            ("units.0.outcomes", [], "needs_human"),
            ("edges.0.needed", None, "needs_human"),
        ):
            with self.subTest(path=path, value=value):
                out = preview(self.frozen, [three()], [mutate(self.review, path, value)])
                self.assertEqual(out["status"], status)
                self.assertFalse(out["dispatchable"])

    def test_history_requires_unique_reviews_and_previous_rejection(self):
        for proposals, reviews in (
            ([three()], [self.review, self.review]),
            ([three()], [dict(self.review, revision=2)]),
            ([three(), three()], []),
            ([three(), three()], [self.review]),
            ([three()] * 4, []),
            ([{}], [self.review]),
        ):
            with self.subTest(proposals=len(proposals)), self.assertRaises(DeliveryError):
                preview(self.frozen, proposals, reviews)

    def test_invalid_history_cannot_smuggle_revision_or_review(self):
        for draft in (dict(three(), revision=99), dict(three(), review=self.review)):
            with self.subTest(keys=list(draft)), self.assertRaises(DeliveryError):
                preview(self.frozen, [draft, three()], [])

    def test_two_corrections_only(self):
        reviews = [review_for(build_plan(self.frozen, three(), revision=i)) for i in (1, 2, 3)]
        for review in reviews:
            review["edges"][0]["needed"] = False
        out = preview(self.frozen, [three()] * 3, reviews)
        self.assertEqual(out["status"], "needs_human")
        self.assertFalse(out["dispatchable"])
        reviews[-1]["edges"][0]["needed"] = True
        self.assertEqual(preview(self.frozen, [three()] * 3, reviews)["boundary"], "reviewed")
        bad = mutate(three(), "units.1.after.0.unit", "missing")
        self.assertEqual(preview(self.frozen, [bad] * 3, [])["status"], "needs_human")
        self.assertEqual(preview(self.frozen, [bad, three()], [])["plan"]["revision"], 2)

    def test_activation_freeze_and_sequence(self):
        check_revision(self.plan, self.plan, activated=True, bindings=[])
        next_plan = build_plan(self.frozen, three(), revision=2)
        check_revision(self.plan, next_plan, activated=False, bindings=[])
        for plan, active in (
            (self.plan, False),
            (next_plan, True),
            (mutate(self.plan, "reason", "篡改"), True),
            (build_plan(self.simple, one(), revision=2), False),
            (build_plan(self.frozen, three(), revision=3), False),
        ):
            with self.subTest(active=active), self.assertRaises(DeliveryError):
                check_revision(self.plan, plan, activated=active, bindings=[])

    def test_bindings_conflicts_and_replacement(self):
        a = dict(
            delivery_id="D1",
            unit_id="A",
            canonical_id="git-factory",
            run_id="r1",
            worktree="/w/a",
            branch="a",
            pr=dict(platform="github", repo="org/repo", number=1),
        )
        b = dict(a, unit_id="B", run_id="r2", worktree="/w/b", branch="b", pr=None)
        check_revision(self.plan, self.plan, activated=True, bindings=[a, b])
        for row in (
            dict(b, run_id="r1"),
            dict(b, branch="a"),
            dict(b, worktree="/w/sub/../a"),
            dict(b, pr=a["pr"]),
            dict(b, unit_id="A"),
            dict(b, canonical_id="other"),
            dict(b, unit_id="Z"),
            dict(a, pr=dict(a["pr"], number=2)),
        ):
            with self.subTest(row=row), self.assertRaises(DeliveryError):
                check_revision(self.plan, self.plan, activated=True, bindings=[a, row])
        revised = build_plan(self.frozen, mutate(three(), "units.0.change", "换项"), revision=2)
        self.reject(
            "BINDING_CONFLICT", check_revision, self.plan, revised, activated=False, bindings=[a]
        )
