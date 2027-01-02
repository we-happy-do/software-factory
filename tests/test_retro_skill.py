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
        self.assertRegex(text, r"默认隐藏.*run_id.*英文状态码.*代码变量.*文件名.*路径.*内部字段名")

    def test_retro_uses_a_teammate_voice_and_stays_read_only_until_selection(self) -> None:
        text = RETRO_SKILL.read_text(encoding="utf-8")
        rules, _, card = text.partition("## 极简人话决策卡")
        self.assertIn("工程搭档", rules)
        self.assertRegex(card, r"口语.*体感.*卡点.*取舍")
        self.assertRegex(rules, r"拉取.*抽查.*决策卡.*严格只读")
        self.assertRegex(rules, r"严禁.*改码.*rules\.md.*AGENTS\.md.*resume.*abort")
        self.assertRegex(rules, r"仅在用户.*按序号.*拍板后.*GitHub Issue.*factory-deliver")

    def test_next_steps_offer_issue_local_delivery_or_record_only(self) -> None:
        text = RETRO_SKILL.read_text(encoding="utf-8")
        decision = text.partition("### 下一步决策")[2].partition("#### ")[0]
        self.assertRegex(decision, r"(?m)^A\. \*\*提交 GitHub Issue\*\*.*已安装.*已登录.*`gh`")
        self.assertRegex(decision, r"(?m)^B\. \*\*本地修复\*\*.*factory-deliver.*独立小 run")
        self.assertRegex(decision, r"(?m)^C\. \*\*本期仅记录\*\*")
        self.assertNotRegex(decision, r"(?m)^[123]\.\s")
        self.assertRegex(decision, r"#1 A.*#1 #2 B.*C")
        self.assertRegex(decision, r"仅回复.*字母.*只补问.*不重复.*推进方式")

    def test_issue_requires_successful_deduplication_in_factory_repo(self) -> None:
        text = RETRO_SKILL.read_text(encoding="utf-8")
        issue = text.partition("### 下一步决策")[2]
        repo = "we-happy-do/software-factory"
        self.assertRegex(issue, r"未安装.*未登录.*权限.*网络.*停止.*不创建")
        self.assertRegex(issue, rf"(?s)gh auth status.*先查重.*gh issue list --repo {repo} --state open.*语义")
        self.assertRegex(issue, r"已有类似问题.*不重复创建.*编号.*标题.*链接")
        self.assertRegex(issue, rf"无类似问题.*gh issue create --repo {repo}`.*编号.*链接")
        self.assertLess(issue.index("gh issue list"), issue.index("gh issue create"))

    def test_readme_references_retro_command_and_skill(self) -> None:
        readme = README_MD.read_text(encoding="utf-8")
        self.assertIn("factory.cli retro", readme)
        self.assertIn("skills/factory-retro/SKILL.md", readme)


if __name__ == "__main__":
    unittest.main()
