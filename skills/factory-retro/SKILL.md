---
name: factory-retro
description: Use when 需要基于 software-factory 近期真实返工、人工介入与豁免账本做周期性复盘，并按倒置信任金字塔提炼 Top 3 护栏升级提案时使用。
---

# `factory-retro` — 只读周期复盘与复利护栏升级

## 定位与红线

- **默认简体中文沟通**（命令、路径、JSON 字段与代码标识符保持原格式）。
- **严格只读**：本 Skill 仅聚合证据并输出护栏升级提案；**严禁**在复盘阶段擅自改码、修改 `.csr/rules.md`、`AGENTS.md` 或任何仓库文件；**严禁**直接执行 `factory.cli resume`、`abort` 或写入任何缓存文件。
- **人工拍板后经 `factory-deliver` 落地**：所有护栏升级提案必须等待用户明确拍板，获批项再通过 `factory-deliver` 投递独立小 run 落地。

## 标准复盘流程

### 1. 拉取近期硬数据

执行只读聚合命令获取时间窗内的基线、返工热点与人工介入账本（默认近 7 天、覆盖全部已登记仓）：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli retro --all --days 7
# 或聚焦单仓：
PYTHONPATH=~/code/software-factory python3 -m factory.cli retro --repo <repo> --days 7
```

若返回 `partial: true`，如实向用户提示 `warnings`（损坏或缺失时间戳的 run 已宽容跳过，不臆测数据）。

### 2. 按需只读抽查 Top 返工证据

仅针对 `rework.top_runs` 或 `interventions` 中反复出现的高信号 run，按需只读查看 `<run_dir>` 下的既有报告，确认根因（禁止泛读全部日志）：

- `escalation-report.md`（熔断或人工介入根因）
- `triage-report*.md`（CSR 检视分诊与误报/真实缺陷分布）

### 3. 按倒置信任金字塔输出最多 Top 3 护栏升级提案

严格按**倒置信任金字塔**优先级排序（高确定性优先于自然语言规则），**最多输出 Top 3 条**高杠杆提案；可依据 `timing.stages.items` 的累计耗时和次数提出提速或降耗建议，计入同一上限。若近期基线健康（一次过率高、无重复返工热点或明显耗时瓶颈），直接结论「本期无高杠杆护栏升级项」，禁止凑数：

1. **确定性门禁 / 测试 / Lint（最高优先）**：能用单测、AST 守卫、静态检查或配置校验封死的重复缺陷，优先沉降为机器门禁；
2. **精简 1 行正向规则 + 清理过时规则（次优先）**：确需文档/Skill 约束时，最多提炼 1 行可执行正向规则，并同步点名可删除的过时/冗余规则（防规则膨胀）；
3. **设计防呆（第三优先）**：针对反复引发人工介入或需求返工的盲区，在冻结清单或模板中补 1 条前置核查项。

## 极简输出模板

```markdown
### 本期复盘基线（近 N 天）
- 总任务 / 已合入 / 一次过率：...
- 终态平均耗时 / 累计耗时最高的阶段与耗时（分别注明 sampled_runs，无样本写「暂无数据」）：...
- 平均返工轮次（review / ci / local / dev）：...
- 高频返工热点（file, category）：...
- 人工介入与豁免账本（WAITING_HUMAN / ESCALATED / accept-review）：...

### 护栏升级提案（最多 Top 3）
1. **[确定性门禁 / 规则精简 / 设计防呆] 提案标题**
   - **证据**：引用具体 `run_id`、`(file, category)` 或原因码计数
   - **最小改造**：一句话说明要加什么护栏（或删哪条过时规则）
   - **预期复利**：下次同类问题将在哪个阶段被自动拦截

### 下一步决策
请拍板本次需要落地的提案序号（如「执行 #1」或「本期仅记录不改造」）。
获批的提案我将按 `factory-deliver` 流程冻结为一个极小独立 run 投递后台落地。
```
