"""Check that the foreground skill exposes usable, scoped commands."""
import argparse
import re
import unittest
from pathlib import Path

from factory.cli_parser import register_commands


class ManagementDocsTests(unittest.TestCase):
    def test_step_one_keeps_alignment_in_the_foreground(self):
        text = (Path(__file__).resolve().parents[1] / "skills/factory-deliver/SKILL.md").read_text()
        step = text.split("## 步骤一", 1)[1].split("## 步骤二", 1)[0]
        self.assertNotIn("using-superpowers", step)
        self.assertRegex(step, r"提问前.*只读.*代码")
        for anchor in ("[factory-notify]", "当前对话", "已定型", "模糊需求", "清晰需求", "决策树", "收敛"):
            self.assertIn(anchor, step)

    def test_docs_cover_scope_and_fallback(self):
        text = (Path(__file__).resolve().parents[1] / "skills/factory-deliver/SKILL.md").read_text()
        parser = argparse.ArgumentParser()
        register_commands(parser)
        commands = re.findall(r"`(overview(?: [^\n`]*)?)`", text)
        for suffix in ("", " --repo <repo>", " --all", " --pending", " --budgets", " --history"):
            with self.subTest(suffix=suffix):
                self.assertIn("overview" + suffix, commands)
                args = parser.parse_args(("overview" + suffix).split())
                self.assertEqual(args.all, suffix == " --all")
                self.assertEqual(args.repo, "<repo>" if suffix.startswith(" --repo") else None)
        self.assertIn("文本定位", text)
