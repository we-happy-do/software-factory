import hashlib
import unittest

from factory.delivery_contract import (
    DeliveryError,
    admit_path,
    digest,
    freeze_request,
    validate_frozen,
)
from tests.delivery_fixtures import materials, mutate


class DeliveryContractTests(unittest.TestCase):
    def setUp(self):
        self.request, self.design, self.facts = materials()

    def reject(self, code, fn, *args):
        with self.assertRaises(DeliveryError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.code, code)

    def test_file_ancestor_conflict_is_per_repo(self):
        target = self.request["targets"][0]
        target["paths"] = ["newfeature/src/code.py", "newfeature.py", "newfeature"]
        self.reject("INVALID_PATH", freeze_request, self.request, self.design, self.facts)
        target["paths"].pop()
        self.request["targets"].append(dict(target, repo="other", paths=["newfeature"]))
        self.facts["other"] = dict(self.facts["factory"], canonical_id="git-other")
        frozen = freeze_request(self.request, self.design, self.facts)
        self.assertEqual(frozen["targets"][1]["paths"], ["newfeature"])

    def test_freeze_round_trip(self):
        self.request["criteria"].insert(0, {"id": "AC8", "text": "记录错误分类"})
        self.request["external_dependencies"] = ["receipt"]
        f = freeze_request(self.request, self.design, self.facts)
        self.assertEqual(f["criteria"][1]["id"], "AC1")
        self.assertEqual(f["criteria"][1]["text"], "进程中断后仍能读回失败步骤")
        self.assertEqual(f["external_dependencies"], ["receipt"])
        self.assertEqual(f["operations"], [])
        self.assertEqual(f["design_sha256"], hashlib.sha256(self.design).hexdigest())
        self.assertEqual(validate_frozen(f, self.design, self.facts), f)
        self.reject("FREEZE_MISMATCH", validate_frozen, f, self.design + b" ", self.facts)
        self.request["operations"].append("push")
        self.facts["factory"]["command_keys"].clear()
        self.assertEqual(f["operations"], [])
        self.assertEqual(f["facts"]["factory"]["command_keys"], ["verify"])

    def test_import_rebuilds_from_trusted_facts(self):
        f = freeze_request(self.request, self.design, self.facts)
        for name, value in [
            ("operations", ["push"]),
            ("facts.factory.pinned_base_sha", "b" * 40),
            ("human_required", []),
            ("extra", True),
            ("schema_version", True),
        ]:
            with self.subTest(name=name), self.assertRaises(DeliveryError):
                validate_frozen(mutate(f, name, value), self.design, self.facts)
        forged = mutate(f, "facts.factory.forbidden_path_globs", [])
        del forged["freeze_sha256"]
        forged["freeze_sha256"] = digest(forged)
        self.reject("FREEZE_MISMATCH", validate_frozen, forged, self.design, self.facts)

    def test_alias_is_not_a_second_grant(self):
        alias = dict(self.request["targets"][0], repo="alias", paths=["extra.py"])
        self.request["targets"].append(alias)
        self.facts["alias"] = dict(self.facts["factory"], forbidden_path_globs=[])
        self.reject("REPO_ALIAS", freeze_request, self.request, self.design, self.facts)

    def test_require_valid_design(self):
        for bad in (b"\xff", b"~~~\n" + self.design + b"~~~", b"<!--" + self.design + b"-->"):
            with self.subTest(bad=bad):
                self.reject("INVALID_DESIGN", freeze_request, self.request, bad, self.facts)

    def test_strict_frozen_fields(self):
        for field, value in [
            ("schema_version", True),
            ("criteria", []),
            ("criteria.0.text", " "),
            ("criteria", self.request["criteria"] * 2),
            ("criteria.0.extra", 1),
            ("targets.0.repo", "missing"),
            ("targets.0.base_branch", "next"),
            ("targets.0.paths", []),
            ("targets.0.paths", ["../x"]),
            ("ui_touched", 1),
            ("risk_tier", "tier_c"),
            ("operations", ["deploy"]),
            ("human_required", ["deploy"]),
            ("planner_id", ""),
            ("extra", 1),
            (
                "checks",
                {"x": {"repo": "factory", "criterion": "AC1", "kind": "file", "target": "outside"}},
            ),
            ("scenarios", [{"id": "s", "criteria": ["AC2"], "expected": "x"}]),
        ]:
            with self.subTest(field=field, value=value), self.assertRaises(DeliveryError):
                freeze_request(mutate(self.request, field, value), self.design, self.facts)
        for facts in (
            {},
            mutate(self.facts, "factory.pinned_base_sha", "g" * 40),
            mutate(self.facts, "factory.command_keys", "verify"),
        ):
            with self.subTest(facts=facts), self.assertRaises(DeliveryError):
                freeze_request(self.request, self.design, facts)

    def test_paths_are_explicit_and_admissible(self):
        policy = self.facts["factory"]
        for path in (
            "../x",
            "/x",
            "C:x",
            "D:/x",
            "a\\b",
            "a//b",
            "x/",
            "./x",
            "a\tb",
            "a\x7fb",
            "**",
            "a?",
            "a[0]",
            ".git/x",
            "a/.factory/x",
            ".worktrees/x",
            "CLAUDE.md",
            "p/.env.local",
            ".config.json",
            "a.PEM",
            "b.key",
            "private/a",
            "tests/arch/ratchet-baseline.json",
            ".env.example/x",
        ):
            with self.subTest(path=path), self.assertRaises(DeliveryError):
                admit_path(path, policy)
        for path in ("a/.env.example", ".env.test.sample", "文 档.md"):
            admit_path(path, policy)

    def test_forbidden_globs_keep_original_and_lowercase_matches(self):
        for pattern, path in (
            ("[!A-Z]*", "abc.py"),
            ("src/[!A-Z]*", "src/abc.py"),
            ("**/[!A-Z]*", "abc.py"),
            ("**/[!A-Z]*", "SRC/abc.py"),
            ("[!A-Z]*", "SRC/abc/DEF"),
            ("private/**", "PRIVATE/file"),
            ("**/token", "SRC/TOKEN"),
            ("hidden", "SRC/HIDDEN/file"),
        ):
            with self.subTest(pattern=pattern, path=path):
                policy = dict(self.facts["factory"], forbidden_path_globs=[pattern])
                self.reject("FORBIDDEN_PATH", admit_path, path, policy)
        admit_path("ABC.py", dict(self.facts["factory"], forbidden_path_globs=["[!A-Z]*"]))

    def test_secret_segments_use_unicode_case_insensitive_matching(self):
        for path in (".conf\u0131g.json", "p/.conf\u0130g.json", ".conf\u0131g.json/file"):
            with self.subTest(path=path):
                self.reject("FORBIDDEN_PATH", admit_path, path, self.facts["factory"])
