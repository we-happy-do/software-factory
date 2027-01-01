"""Offline tests for `skills/factory-retro/SKILL.md` and README retro references."""

from __future__ import annotations

import unittest
from pathlib import Path

from tests.arch.test_architecture_guards import validate_skill_frontmatter_text

REPO_ROOT = Path(__file__).resolve().parents[1]
RETRO_SKILL = REPO_ROOT / "skills" / "factory-retro" / "SKILL.md"
README_MD = REPO_ROOT / "README.md"


class FactoryRetroSkillTests(unittest.TestCase):
    def test_skill_exists_valid_frontmatter_and_concise(self) -> None:
        self.assertTrue(RETRO_SKILL.is_file(), "skills/factory-retro/SKILL.md must exist")
        text = RETRO_SKILL.read_text(encoding="utf-8")
        violations = validate_skill_frontmatter_text("skills/factory-retro/SKILL.md", text)
        self.assertEqual(violations, [], "\n".join(violations))
        self.assertRegex(text, r"(?m)^name:\s*factory-retro\s*$")
        self.assertLessEqual(len(text.splitlines()), 120)

    def test_skill_enforces_inverted_trust_pyramid_top3_and_readonly_handoff(self) -> None:
        text = RETRO_SKILL.read_text(encoding="utf-8")
        for token in (
            "software-factory retro",
            "Top 3",
            "倒置信任金字塔",
            "只读",
            "factory-deliver",
            "escalation-report.md",
            "triage-report",
        ):
            with self.subTest(token=token):
                self.assertIn(token, text)

    def test_decision_card_leads_with_conclusion_and_compares_metrics_and_bottlenecks(self) -> None:
        text = RETRO_SKILL.read_text(encoding="utf-8")
        _, _, card = text.partition("## 极简人话决策卡")
        self.assertRegex(card, r"(?s)一句话结论.*核心指标.*文本柱状图.*Top 3.*下一步决策")
        self.assertRegex(card, r"(?m)^\|.*指标.*\|.*简评.*\|")
        for metric in ("交付量", "一次通过率", "审查返工", "异常中断", "人工介入"):
            self.assertRegex(card, rf"(?m)^\|[^|]*{metric}[^|]*\|")
        self.assertRegex(card, r"(?s)阶段耗时.*样本.*█+.*卡壳原因.*█+")
        self.assertIn("暂无数据", card)

    def test_retro_hides_internal_details_by_default(self) -> None:
        text = RETRO_SKILL.read_text(encoding="utf-8")
        self.assertRegex(text, r"默认隐藏.*run_id.*英文状态码.*代码变量.*文件名.*内部字段名")

    def test_readme_references_retro_command_and_skill(self) -> None:
        readme = README_MD.read_text(encoding="utf-8")
        self.assertIn("factory.cli retro", readme)
        self.assertIn("skills/factory-retro/SKILL.md", readme)


if __name__ == "__main__":
    unittest.main()
