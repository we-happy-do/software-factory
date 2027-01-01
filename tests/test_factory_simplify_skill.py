"""Contract tests for the lightweight `factory-simplify` design review skill."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from tests.arch.test_architecture_guards import validate_skill_frontmatter_text

REPO_ROOT = Path(__file__).resolve().parents[1]
SIMPLIFY_SKILL = REPO_ROOT / "skills" / "factory-simplify" / "SKILL.md"
DELIVER_SKILL = REPO_ROOT / "skills" / "factory-deliver" / "SKILL.md"
README_MD = REPO_ROOT / "README.md"


class FactorySimplifySkillTests(unittest.TestCase):
    def test_skill_exists_has_valid_frontmatter_and_stays_concise(self) -> None:
        self.assertTrue(SIMPLIFY_SKILL.is_file(), "skills/factory-simplify/SKILL.md must exist")
        text = SIMPLIFY_SKILL.read_text(encoding="utf-8")
        violations = validate_skill_frontmatter_text("skills/factory-simplify/SKILL.md", text)
        self.assertEqual(violations, [], "\n".join(violations))
        self.assertRegex(text, r"(?m)^name:\s*factory-simplify\s*$")
        line_count = len(text.splitlines())
        self.assertLessEqual(
            line_count,
            120,
            f"skills/factory-simplify/SKILL.md should stay concise (<= 120 lines), got {line_count}",
        )

    def test_skill_defines_five_point_subtraction_checklist(self) -> None:
        text = SIMPLIFY_SKILL.read_text(encoding="utf-8")
        required_checks = (
            ("挑战前提", "Attack the Premise"),
            ("单一实现抽象",),
            ("臆测扩展点", "YAGNI"),
            ("过度分层", "模式病"),
            ("纸面空转", "一次性原型"),
        )
        for group in required_checks:
            with self.subTest(check=group):
                self.assertTrue(
                    all(term in text for term in group),
                    f"Missing required checklist concepts {group} in skills/factory-simplify/SKILL.md",
                )

    def test_skill_defines_concise_output_and_readonly_decision_exit(self) -> None:
        text = SIMPLIFY_SKILL.read_text(encoding="utf-8")
        for token in (
            "LGTM",
            "只读",
            "factory.cli",
            "design.md",
            "打回简化",
            "factory-deliver",
        ):
            with self.subTest(token=token):
                self.assertIn(token, text)
        self.assertRegex(text, r"(?:≤|<=)\s*2")
        self.assertRegex(text, r"不设.*(?:数量)?阈值")

    def test_readme_and_factory_deliver_reference_factory_simplify(self) -> None:
        readme_text = README_MD.read_text(encoding="utf-8")
        self.assertIn("factory-simplify", readme_text)
        self.assertIn("skills/factory-simplify/SKILL.md", readme_text)

        deliver_text = DELIVER_SKILL.read_text(encoding="utf-8")
        step1_match = re.search(
            r"## 步骤一：.*?(?=\n## 步骤二：|\Z)",
            deliver_text,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(step1_match, "Expected 步骤一 section in skills/factory-deliver/SKILL.md")
        step1_text = step1_match.group(0)
        init_pos = step1_text.find("software-factory init")
        simplify_pos = step1_text.find("factory-simplify")
        self.assertNotEqual(init_pos, -1, "步骤一 must contain software-factory init command")
        self.assertNotEqual(simplify_pos, -1, "步骤一 must mention optional factory-simplify check")
        self.assertLess(
            simplify_pos,
            init_pos,
            "factory-simplify confirmation should appear before software-factory init in 步骤一",
        )
        self.assertIn("intake.json", step1_text)
        self.assertIn("可选", step1_text)
        self.assertIn("只读", step1_text)
        confirmation = step1_text[simplify_pos:init_pos]
        self.assertIn("纯文本选项", confirmation)
        self.assertRegex(confirmation, r"(?m)^\s*A\. 先做 .*factory-simplify.*只读减法审查")
        self.assertRegex(confirmation, r"(?m)^\s*B\. 跳过减法审查.*继续")
        self.assertRegex(step1_text, r"1A.*1B.*2A.*2B.*不混用")
        self.assertRegex(step1_text, r"回复编号.*语音.*自由.*调整")

        step2_match = re.search(
            r"## 步骤二：.*?(?=\n## 步骤三：|\Z)",
            deliver_text,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(step2_match, "Expected 步骤二 section in skills/factory-deliver/SKILL.md")
        step2_text = step2_match.group(0)
        before_approval, marker, approval = step2_text.partition("请求冻结时")
        self.assertTrue(marker)
        self.assertRegex(before_approval, r"必须.*提醒.*确认.*是否.*factory-simplify")
        self.assertRegex(before_approval, r"需要.*先.*只读减法审查")
        self.assertRegex(before_approval, r"明确跳过.*直接进入冻结确认")
        self.assertIn("不重复询问", before_approval)
        self.assertRegex(before_approval, r"步骤一.*选项格式.*补问.*等待答复")
        self.assertIn("已有明确批准且方案未变时，直接沿用", approval)
        self.assertIn("LGTM 不代表用户批准", approval)


if __name__ == "__main__":
    unittest.main()
