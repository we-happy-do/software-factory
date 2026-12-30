import unittest
from contextlib import contextmanager
from copy import deepcopy

from factory.delivery_contract import DeliveryError, freeze_request
from factory.delivery_plan import build_plan
from factory.delivery_scope import check_scope
from tests.delivery_fixtures import materials, one, three, three_materials

PIN = "b" * 40
HEAD = "c" * 40
BASE = "d" * 40
SOURCE = "factory/recovery.py"


class DeliveryScopeTest(unittest.TestCase):
    def setUp(self):
        self.plan = build_plan(freeze_request(*materials()), one())
        self.clean = dict(
            plan_sha256=self.plan["plan_sha256"],
            unit_id="A",
            canonical_id="git-factory",
            pinned_base_sha=PIN,
            head_sha=HEAD,
            merge_bases=[BASE],
            diff_base=BASE,
            committed=[],
            index=[],
            worktree=[],
            untracked=[],
        )

    def scope(self, snapshot):
        return check_scope(self.plan, "A", PIN, HEAD, snapshot)

    def test_rename_and_copy_check_both_ends(self):
        for status in ("R", "C"):
            for old, new in (("outside.py", SOURCE), (SOURCE, "outside.py")):
                with self.subTest(status=status, old=old):
                    delta = dict(status=status, old=old, new=new)
                    result = self.scope(dict(self.clean, committed=[delta]))
                    self.assertEqual(result["outside"], ["outside.py"])
                    self.assertTrue(result["blocked"])
                    self.assertIn("停止外发", result["guidance"])

    def test_index_cannot_be_hidden_by_worktree_revert(self):
        delta = dict(status="M", old="other.py", new="other.py")
        result = self.scope(dict(self.clean, index=[delta], worktree=[delta]))
        self.assertEqual(result["outside"], ["other.py"])
        self.assertTrue(result["blocked"])

    def test_union_keeps_original_names_and_each_layer(self):
        snapshot = dict(
            self.clean,
            committed=[dict(status="D", old="removed", new=None)],
            index=[dict(status="A", old=None, new="indexed")],
            worktree=[dict(status="T", old=SOURCE, new=SOURCE)],
            untracked=["./factory/recovery.py", SOURCE + " ", "indexed"],
        )
        original = deepcopy((self.plan, snapshot))
        result = self.scope(snapshot)
        self.assertEqual(
            result["changed"], ["./factory/recovery.py", SOURCE, SOURCE + " ", "indexed", "removed"]
        )
        self.assertEqual(
            result["outside"], ["./factory/recovery.py", SOURCE + " ", "indexed", "removed"]
        )
        self.assertEqual(original, (self.plan, snapshot))

    def test_upstream_only_cannot_deliver(self):
        result = self.scope(dict(self.clean, merge_bases=[HEAD], diff_base=HEAD))
        self.assertEqual(result["changed"], [])
        self.assertTrue(result["blocked"])

    def test_advanced_pin_and_approved_test_and_docs(self):
        req, design, facts = materials()
        proposal = one()
        req["targets"][0]["paths"].append("docs/recovery.md")
        proposal["single"]["paths"].append("docs/recovery.md")
        plan = build_plan(freeze_request(req, design, facts), proposal)
        snapshot = dict(
            self.clean,
            plan_sha256=plan["plan_sha256"],
            untracked=["tests/test_recovery.py", "docs/recovery.md"],
        )
        result = check_scope(plan, "A", PIN, HEAD, snapshot)
        self.assertFalse(result["blocked"])
        self.assertTrue(result["needs_semantic_review"])

    def test_shared_file_requires_review_and_other_units_do_not_grant_paths(self):
        proposal = three()
        a, b, _ = proposal["units"]
        b["paths"].append(SOURCE)
        b["shared_intents"][SOURCE] = "读取"
        a["shared_intents"][SOURCE] = "写入"
        plan = build_plan(freeze_request(*three_materials()), proposal)
        snapshot = dict(self.clean, plan_sha256=plan["plan_sha256"], untracked=[SOURCE])
        result = check_scope(plan, "A", PIN, HEAD, snapshot)
        self.assertFalse(result["blocked"])
        self.assertTrue(result["needs_semantic_review"])
        snapshot["untracked"].append("factory/csr_bridge.py")
        self.assertEqual(
            check_scope(plan, "A", PIN, HEAD, snapshot)["outside"], ["factory/csr_bridge.py"]
        )

    @contextmanager
    def reject(self, code, location=None):
        with self.assertRaises(DeliveryError) as caught:
            yield
        self.assertEqual(caught.exception.code, code)
        if location:
            self.assertIn(location, str(caught.exception))

    def test_require_one_matching_merge_base(self):
        for bases in ([], [BASE, PIN], [BASE, BASE], [PIN], ["invalid"]):
            with self.subTest(bases=bases), self.reject("INVALID_MERGE_BASE", "merge-base"):
                self.scope(dict(self.clean, merge_bases=bases))

    def test_reject_missing_layers_and_stale_bindings(self):
        for key in self.clean:
            snapshot = self.clean.copy()
            del snapshot[key]
            with self.subTest(key=key), self.reject("INVALID_FIELDS"):
                self.scope(snapshot)
        for key, value in dict(
            plan_sha256="0" * 64,
            unit_id="B",
            canonical_id="other",
            pinned_base_sha="a" * 40,
            head_sha=PIN,
        ).items():
            with self.subTest(key=key), self.reject("STALE_SCOPE", key):
                self.scope({**self.clean, key: value})
        with self.reject("UNKNOWN_UNIT"):
            check_scope(self.plan, "X", PIN, HEAD, dict(self.clean, unit_id="X"))

    def test_reject_invalid_sha_even_when_matching(self):
        for bad in ("0" * 40, "x" * 40, "", None):
            with self.subTest(bad=bad), self.reject("INVALID_COMMIT"):
                self.scope(dict(self.clean, merge_bases=[bad], diff_base=bad))
            with self.reject("INVALID_COMMIT"):
                check_scope(self.plan, "A", bad, HEAD, dict(self.clean, pinned_base_sha=bad))
            with self.reject("INVALID_COMMIT"):
                check_scope(self.plan, "A", PIN, bad, dict(self.clean, head_sha=bad))

    def test_reject_unknown_or_incomplete_git_facts(self):
        for status, old, new, code in (
            ("U", SOURCE, SOURCE, "INVALID_DELTA"),
            ("A", SOURCE, SOURCE, "INVALID_DELTA"),
            ("D", SOURCE, SOURCE, "INVALID_DELTA"),
            ("M", SOURCE, "other", "INVALID_DELTA"),
            ("T", None, SOURCE, "INVALID_DELTA"),
            ("R", None, SOURCE, "INVALID_GIT_PATH"),
            ("C", SOURCE, None, "INVALID_GIT_PATH"),
            ("R", SOURCE, SOURCE, "INVALID_DELTA"),
            ([], SOURCE, SOURCE, "INVALID_DELTA"),
        ):
            with self.subTest(status=status), self.reject(code):
                self.scope(dict(self.clean, index=[dict(status=status, old=old, new=new)]))
        for bad, code in (
            (dict(extra=[]), "INVALID_FIELDS"),
            (dict(untracked=[""]), "INVALID_GIT_PATH"),
            (dict(untracked=[3]), "INVALID_GIT_PATH"),
            (dict(untracked=["bad\x00name"]), "INVALID_GIT_PATH"),
            (dict(index=None), "INVALID_LIST"),
            (dict(worktree=[{"status": "M"}]), "INVALID_FIELDS"),
        ):
            with self.subTest(bad=bad), self.reject(code):
                self.scope({**self.clean, **bad})
