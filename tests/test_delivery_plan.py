import unittest
from copy import deepcopy

from factory.delivery_contract import DeliveryError, digest, freeze_request
from factory.delivery_plan import build_plan, pending_checks, unit_key, validate_plan
from tests.delivery_fixtures import materials, mutate, one, three, three_materials


class DeliveryPlanTest(unittest.TestCase):
    def setUp(self):
        self.frozen = freeze_request(*three_materials())
        self.three = three()

    def reject(self, code, fn, *args):
        with self.assertRaises(DeliveryError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.code, code)

    def test_single(self):
        frozen = freeze_request(*materials())
        proposal = one()
        plan = build_plan(frozen, proposal)
        validate_plan(frozen, plan)
        unit = plan["units"][0]
        self.assertEqual(unit["covers"], ["AC1"])
        self.assertTrue(unit["ui_touched"])
        self.assertEqual(unit["risk_tier"], "tier_b")
        self.assertEqual(unit["operations"], [])
        self.assertEqual(plan["pins"]["factory"]["pinned_base_sha"], "a" * 40)
        unit["paths"].pop()
        self.assertEqual(proposal, one())
        self.reject("INVALID_SINGLE", build_plan, self.frozen, one())

    def test_receipt_graph(self):
        p = build_plan(self.frozen, self.three)
        self.assertEqual(p["roots"], ["A", "C"])
        self.assertEqual(p["owners"], {"AC1": "A", "AC2": "B", "AC3": "C"})
        self.assertEqual(p["scenarios"][0]["participants"], ["A", "B"])
        check = "recovery-receipt-v1"
        good = dict(unit="A", check=check, plan_sha256=p["plan_sha256"], status="passed")
        failed = dict(good, status="failed")
        self.assertEqual(pending_checks(p, "B", [good]), [])
        for results in (
            [],
            [dict(good, unit="C")],
            [dict(good, check="other")],
            [dict(good, plan_sha256="old")],
            [failed],
            [good, failed],
            [good, good],
        ):
            self.assertEqual(pending_checks(p, "B", results), [check])

    def test_disconnected_cycle(self):
        req, design, facts = three_materials()
        req["checks"]["publish"] = dict(
            repo="factory", criterion="AC2", kind="test", target="test_publish"
        )
        self.three["units"][1]["provides"] = ["publish"]
        self.three["units"][0]["after"] = [dict(unit="B", uses="发布结果", check="publish")]
        self.reject("CYCLIC_DEPENDENCY", build_plan, freeze_request(req, design, facts), self.three)

    def test_missing_owner_even_with_reference(self):
        self.three["units"].pop()
        self.three["units"][1]["references"] = ["AC3"]
        self.reject("UNCOVERED_AC", build_plan, self.frozen, self.three)

    def test_invalid_units(self):
        edge = self.three["units"][1]["after"][0]
        for field, value, code in [
            ("units", [], "INVALID_LIST"),
            ("units.2.id", "A", "DUPLICATE"),
            ("units.2.covers", ["AC1"], "DUPLICATE_OWNER"),
            ("units.2.references", ["AC3"], "INVALID_REFERENCE"),
            ("units.2.references", ["unknown"], "INVALID_REFERENCE"),
            ("units.1.after", [edge, edge], "INVALID_DEPENDENCY"),
            ("units.1.after.0.unit", "B", "INVALID_DEPENDENCY"),
            ("units.1.after.0.unit", "Z", "INVALID_DEPENDENCY"),
            ("units.1.after.0.uses", "", "INVALID_TEXT"),
            ("units.0.provides", [], "INVALID_DEPENDENCY"),
            ("units.1.provides", ["recovery-receipt-v1"], "INVALID_DEPENDENCY"),
            ("units.1.verify", {"command_key": "echo x"}, "INVALID_VERIFY"),
            ("units.1.verify", {"command_key": ""}, "INVALID_TEXT"),
            ("units.1.verify", {"command_key": "verify", "shell": "true"}, "INVALID_FIELDS"),
            ("units.2.verify", {"scenario_id": "resume"}, "INVALID_VERIFY"),
            ("units.1.risk_tier", "tier_a", "INVALID_RISK"),
            ("units.2.ui_touched", False, "INVALID_RISK"),
            ("units.0.operations", ["push"], "INVALID_OPERATION"),
            ("units.2.paths", ["outside"], "OUT_OF_SCOPE"),
            ("units.2.paths", ["factory/recovery.py"], "SHARED_INTENT"),
            ("units.0.rollback", " ", "INVALID_TEXT"),
            ("units.0.pr", 1, "INVALID_FIELDS"),
            ("fast_path", True, "INVALID_FIELDS"),
        ]:
            with self.subTest(field=field, value=value):
                self.reject(code, build_plan, self.frozen, mutate(self.three, field, value))

    def test_invented_check(self):
        self.three["units"][0]["provides"] = ["fake"]
        self.three["units"][1]["after"][0]["check"] = "fake"
        self.reject("INVALID_DEPENDENCY", build_plan, self.frozen, self.three)

    def test_file_must_belong_to_producer(self):
        req, design, facts = three_materials()
        req["checks"]["recovery-receipt-v1"].update(kind="file", target="factory/csr_bridge.py")
        self.reject(
            "INVALID_DEPENDENCY", build_plan, freeze_request(req, design, facts), self.three
        )

    def test_cross_repo_and_wrong_repo(self):
        req, design, facts = three_materials()
        facts["client"] = dict(facts["factory"], canonical_id="git-client")
        req["targets"].append(dict(req["targets"][0], repo="client"))
        self.three["units"][1].update(repo="client", verify={"scenario_id": "resume"})
        frozen = freeze_request(req, design, facts)
        self.assertEqual(build_plan(frozen, self.three)["roots"], ["A", "C"])
        self.three["units"][0]["repo"] = "client"
        self.reject("INVALID_DEPENDENCY", build_plan, frozen, self.three)

    def test_both_shared_intents(self):
        path = "factory/recovery.py"
        a, b, _ = self.three["units"]
        b["paths"].append(path)
        b["shared_intents"][path] = "读取"
        self.reject("SHARED_INTENT", build_plan, self.frozen, self.three)
        a["shared_intents"][path] = "写入"
        build_plan(self.frozen, self.three)

    def test_human_operations_and_external_dependencies(self):
        req, design, facts = three_materials()
        req.update(operations=["push", "merge"], external_dependencies=["other"])
        frozen = freeze_request(req, design, facts)
        a = self.three["units"][0]
        a["operations"] = ["push"]
        self.assertEqual(build_plan(frozen, self.three)["external_dependencies"], ["other"])
        a["operations"].append("merge")
        self.reject("INVALID_OPERATION", build_plan, frozen, self.three)

    def test_rebuild_rejects_derived_field_tampering_even_with_new_digest(self):
        p = build_plan(self.frozen, self.three)
        for field, value in [
            ("roots", ["B"]),
            ("scenarios", []),
            ("owners.AC1", "B"),
            ("schema_version", True),
        ]:
            altered = mutate(p, field, value)
            del altered["plan_sha256"]
            altered["plan_sha256"] = digest(altered)
            self.reject("PLAN_MISMATCH", validate_plan, self.frozen, altered)
        self.reject("PLAN_MISMATCH", validate_plan, self.frozen, mutate(p, "reason", "changed"))

    def test_logical_identity(self):
        before = deepcopy(self.three)
        p = build_plan(self.frozen, self.three)
        self.assertEqual(before, self.three)
        revised = build_plan(self.frozen, self.three, revision=2)
        self.three["units"].reverse()
        reordered = build_plan(self.frozen, self.three)
        for plan in (p, revised, reordered):
            self.assertEqual(
                {unit_key(plan["delivery_id"], u["id"]) for u in plan["units"]},
                {("D1", "A"), ("D1", "B"), ("D1", "C")},
            )
        self.assertNotEqual(p["plan_sha256"], revised["plan_sha256"])
        self.assertNotEqual(p["plan_sha256"], reordered["plan_sha256"])
