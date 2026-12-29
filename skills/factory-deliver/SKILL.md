---
name: factory-deliver
description: Use when 需要通过 software-factory 后台自主软件工厂交付跨仓需求、冻结设计并脱离前台执行、巡检后台状态，或处理 WAITING_HUMAN / ESCALATED 暂停恢复与中止时使用。
---

# `factory-deliver` — 前台需求冻结与后台软件工厂投递

## 沟通语言与职责边界

- **默认简体中文沟通**（状态汇报、方案讨论与异常说明），CLI 子命令、标志、路径、JSON 键名与状态枚举保持 ASCII 原格式。
- **超薄前台三步编排**：本 Skill 仅负责前台的「需求对齐 → 人工冻结与后台投递 → 巡检/恢复/中止」。
- **硬性禁区**：
  1. 严禁在前台会话中直接执行后台开发、测试验收、提 PR 或代码审查循环；所有执行阶段均由后台 `software-factory` 引擎拉起全新顶层会话完成。
  2. 严禁复写或硬编码 `code-swarm-review`（CSR）的 `P0`/`P1`/`P2` 分诊规则或修复启发式策略；审查与评论处理纪律统一由后台阶段按配置调用 CSR Skill 执行。
  3. 严禁把临时设计稿写入目标仓的 `docs/superpowers/` 或 `docs/research/`（会触发目标仓零残留门禁）；设计稿必须落盘在运行目录 `<run_dir>/design.md`（位于 `<target_repo>/.factory/runs/<run_id>/design.md`，由 `.git/info/exclude` 托管不污染 Git）。
  4. 严禁在前台直接运行 `gh` 或 `paseo` 命令替代内核；所有控制操作统一经 `factory.cli`（输出紧凑 JSON）。

## 唯一 CLI 入口

所有命令统一通过以下前缀调用（可选 `--config <repos.json>` 指定用户配置路径）：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli --help
```

---

## 步骤一：需求对齐与设计落盘（`DESIGNING`）

1. 与用户确认目标仓（`--repo`）、需求标题（`--title`）、摘要（`--summary`）、风险档位（`--risk-tier`：`tier_a` 或 `tier_b`）、是否涉及 UI 改动（`--ui-touched`）及可验证的验收标准（`--acceptance`，可重复指定）。
2. 必要时先执行环境自检，确认本机依赖、凭据与 Paseo 守护进程就绪：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli doctor
```

3. **硬性前置门禁（`brainstorming` 必经流程）**：在落盘 `<run_dir>/design.md` 与执行 `freeze` 之前，**必须**完成以下步骤，禁止跳过方案比选直接冻结：
   - **代码库侦察**：通读目标仓 `AGENTS.md`、`docs/wiki/` 与涉及的源码/测试，摸清现有约束与边界；
   - **多方案权衡**：向用户呈现 **2 个及以上** 候选方案（`Approaches`）及其取舍权衡，明确推荐项，等待用户选定方案；
   - **标准 5 段结构落盘**：将对齐后的方案写入运行目录 `<run_dir>/design.md`（切勿写入目标仓 `docs/superpowers/`）。`factory.cli freeze` 与预冻结 `init --intake` 会**强校验以下全部 5 个二级标题且每节正文非空**（代码块内的假标题与纯空白/HTML 注释正文均会被拒绝）：

```markdown
# <需求标题>

## Intent
说明本次变更要解决的核心问题、动机与背景。

## Goals / Non-Goals
- **Goals**: 明确本次交付必须达成的目标。
- **Non-Goals**: 明确本次不做的范围，防止需求蔓延。

## Constraints
列出架构分层、零外部依赖、安全红线、兼容性与验证门禁等硬约束。

## Approaches
列出至少 2 个候选方案的对比权衡，并标明最终选定方案及理由。

## What's Left to the Builder
明确留给后台实现阶段自主决定的工程细节（如内部辅助函数拆分、测试夹具组织等）。
```

4. 可先执行 `init` 创建运行目录再写入 `<run_dir>/design.md`，或将已写好的临时设计稿经 `--design-file` 拷入：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli init \
  --repo <repo_name_or_path> \
  --title "<concise title>" \
  --summary "<concise summary>" \
  --risk-tier tier_a \
  --acceptance "<acceptance criterion 1>" \
  --acceptance "<acceptance criterion 2>" \
  --design-file <path/to/design.md>
```

可选参数（按需附加，勿盲目启用）：
- `--after`：声明跨仓前置依赖（可重复传入 `<run_id>` 或 `<run_dir>`，前置全部 `MERGED` 后才自动解锁启动；拒绝自依赖、环依赖与未知依赖）。
- `--ui-touched`：显式标记本次需求涉及 UI 变更，强制触发截图采集与视觉巡检。
- `--use-existing-worktree`：复用外部已存在的干净特性分支 worktree（合入或中止时不会删除该目录）。
- `--intake`：直接导入外部生成的 `IntakeSpec v1` JSON 文件。
- `--notify-agent`：显式绑定或覆盖后台异步回调的目标 Paseo Agent ID（默认自动捕获环境变量 `PASEO_AGENT_ID` 写入 `state.json` 的 `caller_agent_id`）。
- `--no-notify-agent`：本次运行禁用后台异步回调绑定（忽略当前 `PASEO_AGENT_ID`）。
- `--config`：覆盖默认 `~/.config/software-factory/repos.json`。

---

## 步骤二：人工拍板冻结与后台脱离投递（`DESIGN_FROZEN` → `--detach`）

1. 向用户清晰呈现 `<run_dir>/design.md` 核心方案、影响范围与验收标准，**必须等待用户明确批准**后才能冻结设计；未经批准严禁启动后台执行。
2. 获批后依次执行 `freeze` 与 `run --detach`：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli freeze \
  --run <run_dir> \
  --design-file <run_dir>/design.md \
  --frozen-by human

PYTHONPATH=~/code/software-factory python3 -m factory.cli run \
  --run <run_dir> \
  --detach
```

3. 解析 `run --detach` 返回的紧凑 JSON，向用户汇报以下信息后**立即结束本轮、释放前台会话**（绝不轮询或阻塞等待后台执行）：
   - `run_id` 与 `<run_dir>`
   - 若直接启动（`queued: false`）：后台进程 `pid`、日志路径 `log_path`（`<run_dir>/logs/worker.log`）与 Paseo UI 实时观察标签 **`factory_run=<run_id>`**
   - 若进入队列等待（`queued: true`）：`state: "QUEUED"`、`blocking_reason` 与 `blocking_runs`（前置完成或空槽释放后自动零守护进程接力启动）

4. 如需一次批量投递多个已冻结任务或补充 `--after` 依赖，可重复传 `--run` 或使用 `queue enqueue`：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli run \
  --run <run_dir_1> \
  --run <run_dir_2> \
  --after <upstream_run_id> \
  --detach
```

5. **内置轻量监督与崩溃自愈**：`run --detach`（及队列接力拉起）会先启动零轮询轻量监督进程（记录于 `<run_dir>/supervisor.pid`），阻塞等待子 worker（`<run_dir>/worker.pid`）退出：
   - 若引擎循环内发生未捕获异常，引擎自身落盘 `<run_dir>/logs/runtime-error.log` 并自动熔断为 `ESCALATED`（`RUNTIME_ERROR`）；
   - 若后台 worker 因 OOM、`SIGKILL` 或其他异常猝死且任务仍处于活跃态，监督进程立即将其确定性熔断为 `ESCALATED`（`WORKER_CRASHED`）并触发队列接力释放并发槽；
   - 上述两种场景均会自动落盘 `<run_dir>/escalation-report.md` 并触发桌面通知与 `[factory-notify]` 回调。

---

## 步骤三：状态巡检、恢复与中止

### 1. 查询进度与运行列表（`status`）

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli status --run <run_dir>
PYTHONPATH=~/code/software-factory python3 -m factory.cli status --repo <repo_name_or_path>
```

- 汇报 `state`、`pr_url`、`head_sha`、`budgets`、`active_agent` 与 `escalation`。
- 若状态为 `MERGED`，可读取 `<run_dir>/delivery-report.md` 向用户总结交付结果。
- 若状态为 `WAITING_HUMAN` 或 `ESCALATED`，先读取 `<run_dir>/escalation-report.md` 及 `escalation.evidence_paths` 指向的报告/日志，向用户清晰说明暂停原因并征求决策。

### 2. 恢复暂停或熔断的运行（`resume`）

获得用户明确决策后，按实际暂停场景组合标志并加 `--detach` 唤醒后台：

- **`WAITING_HUMAN`**（如确认 CSR 分诊表或澄清需求歧义）：使用 `--decision-file` 或 `--note` 原位恢复（不扣减 `review_rounds`）。
- **`ESCALATED`（预算耗尽）**：使用 `--extra-rounds` 追加对应阶段的额外轮次。
- **`ESCALATED`（棘轮基线拦截）**：**仅在用户明确批准本次棘轮变更后**，使用 `--allow-ratchet-once` 授予当前变更指纹的单次豁免。
- **线下已人工修复 worktree**：使用 `--reverify` 直接跳入 `REVERIFYING` 重新执行追加提交、全量 `verify` 印章、门禁与推送。
- **回调会话刷新**：`resume` 在当前环境存在非空白 `PASEO_AGENT_ID` 时会自动刷新 `caller_agent_id` 为当前会话；也可按需传入 `--notify-agent` 显式覆盖目标会话，或传入 `--no-notify-agent` 清除回调绑定。

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli resume \
  --run <run_dir> \
  --decision-file <path/to/decision.md> \
  --note "<concise human decision>" \
  --extra-rounds 1 \
  --allow-ratchet-once \
  --reverify \
  --detach
```

（以上可选标志仅按具体场景挑选传入，切勿默认全部附加。）

### 3. 中止运行与现场清理（`abort`）

需要取消正在运行或暂停的任务时，执行 `abort`（优先向监督进程发终止信号并协同停止后台 worker，避免误报 `WORKER_CRASHED`，同时停止活跃 Agent、清理 `supervisor.pid`/`worker.pid` 与工厂自建 worktree，并接力拉起其他无依赖的就绪任务）：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli abort \
  --run <run_dir> \
  --reason "<abort reason>"
```

### 4. 死进程巡检与宿主机定时守护（`watchdog`）

当宿主机重启或监督进程本身异常失活时，可运行零 LLM、确定性的 `watchdog` 巡检已注册仓库（探测 `worker.lock` 与存活监督进程，加锁二次核验防 TOCTOU 竞态），将失联活跃任务幂等熔断为 `ESCALATED`（`WORKER_DEAD`）并落盘报告、推送告警；重复执行不会重复告警，未启动的 `DESIGN_FROZEN`/`QUEUED`、挂起态与终态任务均自动跳过：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli watchdog --all
PYTHONPATH=~/code/software-factory python3 -m factory.cli watchdog --repo <repo_name_or_path> --dry-run
```

如需在宿主机定期自动兜底，可选配置 `cron` 或 systemd --user timer（每 5 分钟执行一次）：

```text
# cron 示例（crontab -e）
*/5 * * * * PYTHONPATH=~/code/software-factory python3 -m factory.cli watchdog --all >/dev/null 2>&1
```

```ini
# ~/.config/systemd/user/software-factory-watchdog.service
[Unit]
Description=Software Factory Dead-Worker Watchdog

[Service]
Type=oneshot
Environment=PYTHONPATH=%h/code/software-factory
ExecStart=/usr/bin/python3 -m factory.cli watchdog --all

# ~/.config/systemd/user/software-factory-watchdog.timer
[Unit]
Description=Run Software Factory Watchdog every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
```

### 5. 跨仓 DAG 队列巡检与接力管理（`queue`）

查看全局或单仓并发占用、排队任务、直接/根因阻塞源（`paused_or_failed_blockers`），或批量入队与手动触发接力调度：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli queue status
PYTHONPATH=~/code/software-factory python3 -m factory.cli queue status --repo <repo_name>
PYTHONPATH=~/code/software-factory python3 -m factory.cli queue enqueue --run <run_dir_1> --run <run_dir_2>
PYTHONPATH=~/code/software-factory python3 -m factory.cli queue dispatch
```

### 6. 收到 `[factory-notify]` 异步回调时的前台纪律

当后台引擎在 `WAITING_HUMAN`、`ESCALATED`、`MERGED`（或按配置启用的 `PR_OPENED`）节点向本会话推送 `[factory-notify]` 异步消息时，前台代理必须严格遵守以下只读汇报纪律：

1. **只读查阅报告**：按回调消息中的 `Report` 路径（如 `<run_dir>/delivery-report.md` 或 `<run_dir>/escalation-report.md`）及 `Evidence` 路径以只读方式核查现场。
2. **简洁汇报并等待拍板**：用简体中文向用户简明总结当前状态、核心结论与可行选项，随后停下等待用户明确决策。
3. **严禁擅自操作**：未经用户明确确认，**严禁**自动执行 `factory.cli resume`、`factory.cli abort` 或修改目标仓代码。
