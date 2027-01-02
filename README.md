# software-factory

跨仓自主化后台软件工厂编排内核（零外部运行时依赖，Python 3.10+ 标准库）。

## 定位与核心架构

`software-factory` 将“前台对话冻结设计”与“后台确定性多阶段交付”彻底解耦：

- **前台冻结**：与人类对齐需求并冻结 `design.md` 与 `intake.json`，一键脱手交给后台。
- **后台顶层编排**：按 15 个活跃态（含 `QUEUED`）+ 4 个挂起/终态的确定性状态机运行，每个 LLM 阶段通过可插拔 `AgentRunner`（默认本机 `Paseo`）拉起全新顶层 Agent 会话，上下文物理清零且支持嵌套派发 Superpowers 与 `code-swarm-review`（CSR）子代理。
- **跨仓 DAG 队列、同仓串行合入与零守护进程接力**：支持 `--after <run_id>` 声明前置依赖、全局并发权重配额（`max_concurrent_runs=6`）、同规范仓库双并发（`max_concurrent_runs_per_repo=2`）、并发组全程互斥（`concurrency_group`）、同仓 `MERGING` 严格单并发串行、前置 `MERGED` 后自动 `git pull --ff-only` 与退出自动接力拉起。
- **工程防线闭环**：内置工作区依赖引导、确定性追加提交（主干由 GitHub Squash + CI PR 标题校验兜底）、`verify-pass-tree` 印章、`gh --attach` 原生私密 PR 附图（设计白板图 + UI 验收截图）、CSR 两阶段收敛与 6 项 fail-closed 合入终检。

核心包 `factory/` 采用 L0–L4 五层单向 DAG，详见 [AGENTS.md](./AGENTS.md) 与 [docs/wiki/index.md](./docs/wiki/index.md)。

## 快速开始

### 环境要求

- Python 3.10+（零第三方运行时依赖）
- `git`、`gh` CLI（v2.99.0+，GitHub PR 与 `--attach` 原生附件上传）、`paseo` CLI（顶层 Agent 运行器）
- 可选：`ruff`（本地与 CI 静态 lint）

### 使用全局命令交付单仓任务

已安装全局 CLI 时，可直接运行 `software-factory doctor`。用户配置可只写 `{"version":1,"repos":{}}`。在目标仓的 `.factory/repo.json` 中填写实际校验命令，例如 `{"commands":{"check":["make","check"],"verify":["make","verify"]}}`，再运行 `software-factory init --repo . --title "任务标题"`。详见[独立运行](docs/wiki/architecture-and-guards.md#独立运行)。

### 初始化配置与本地 Hooks

```bash
# 1. 复制默认多仓配置模板到用户配置目录（按需调整本机路径与 provider）
mkdir -p ~/.config/software-factory
cp config/repos.example.json ~/.config/software-factory/repos.json

# 2. 安装仓库受管 Git 双钩子（pre-commit + pre-push）
python3 scripts/install_hooks.py
```

#### 业务仓 UI 验收

显式要求 UI 或变更命中路径规则时，业务仓按本次需求选择场景和视口，工厂逐图验收，仅按批准清单交付。旧截图命令须先接入定向协议 v1，缺少能力时会停止交付。默认关闭 PR 嵌入，仍执行本地验收。配置、补拍与恢复示例见[业务仓定向 UI 视觉验收与交付](./docs/wiki/ui-evidence.md)。

#### 跨仓并发配置、同仓串行合入与仓库标识边界

- **默认配额**　`defaults.queue.max_concurrent_runs` 限制运行中任务的权重总和，默认 6。每项 `weight` 默认为 1，空载时允许单个超重任务启动。同规范仓库默认最多 2 个任务（`max_concurrent_runs_per_repo=2`），同仓 `MERGING` 阶段由 `fcntl.flock` 严格串行（1 个）。
- **并发组与排查**　相同 `queue.concurrency_group` 的任务在调度层全程互斥（`CONCURRENCY_GROUP_BUSY`），未分组不占组名额；用 `queue status` 查 `queued[].blocking_reason` 与 `repo_usage`。历史 `repos.json` / `state.json` 中的旧并发字段自动宽容忽略。
- **规范仓库标识边界**：同仓配额与同仓 `MERGING` 串行锁基于规范化 Git `--git-common-dir` 识别，天然覆盖同一本地 clone 下的所有 worktree、符号链接与配置别名（别名间配置冲突直接报 `REPO_CONFIG_CONFLICT`）；不同本地 clone 或不同宿主机之间**不共享**同仓配额与合入锁。

### 标准调用入口

所有 CLI 子命令均输出紧凑 JSON（`<= 30` 行），详细命令日志统一落盘在 `<run_dir>/logs/`；前台交互规程详见 [skills/factory-deliver/SKILL.md](./skills/factory-deliver/SKILL.md)，冻结或开发前的轻量反过度设计减法审查可按需使用 [skills/factory-simplify/SKILL.md](./skills/factory-simplify/SKILL.md)，周期性只读复盘与护栏升级可按需使用 [skills/factory-retro/SKILL.md](./skills/factory-retro/SKILL.md)。

冻结前的方案对比图、复盘 Top 3 因果图和日常架构流程图共用 [手绘白板图技能](./skills/factory-whiteboard/SKILL.md)。
在 `~/.config/software-factory/repos.json` 中设置 `defaults.whiteboard.theme`，默认 `dark`（深炭灰），可改为 `light`（暖白）。当前对话中明确指定的主题优先。

```bash
# 查看命令帮助与环境健康诊断
PYTHONPATH=~/code/software-factory python3 -m factory.cli --help
PYTHONPATH=~/code/software-factory python3 -m factory.cli doctor

# 初始化、冻结设计并脱离前台后台运行（支持 --after 声明跨仓前置依赖与多 --run 批量入队）
PYTHONPATH=~/code/software-factory python3 -m factory.cli init --repo <repo> --title "<title>" --design-file <design.md>
PYTHONPATH=~/code/software-factory python3 -m factory.cli freeze --run <run_dir> --frozen-by human
PYTHONPATH=~/code/software-factory python3 -m factory.cli run --run <run_dir> --detach
PYTHONPATH=~/code/software-factory python3 -m factory.cli run --run <run_dir_1> --run <run_dir_2> --after <upstream_run_id> --detach

# 跨仓 DAG 队列巡检、批量入队与手动接力调度
PYTHONPATH=~/code/software-factory python3 -m factory.cli queue status
PYTHONPATH=~/code/software-factory python3 -m factory.cli queue enqueue --run <run_dir_1> --run <run_dir_2>
PYTHONPATH=~/code/software-factory python3 -m factory.cli queue dispatch

# 巡检进度、暂停恢复、中止与死进程巡检
PYTHONPATH=~/code/software-factory python3 -m factory.cli status --run <run_dir>
PYTHONPATH=~/code/software-factory python3 -m factory.cli status --repo <repo>
PYTHONPATH=~/code/software-factory python3 -m factory.cli resume --run <run_dir> --note "<instruction>" --detach
PYTHONPATH=~/code/software-factory python3 -m factory.cli abort --run <run_dir> --reason "<reason>"
PYTHONPATH=~/code/software-factory python3 -m factory.cli retry-cleanup --run <run_dir>
software-factory watchdog --all
software-factory watchdog --all --dry-run

# 周期性只读复盘聚合（返工基线、高频缺陷与人工介入/豁免账本）
PYTHONPATH=~/code/software-factory python3 -m factory.cli retro --all --days 7
PYTHONPATH=~/code/software-factory python3 -m factory.cli retro --repo <repo> --days 7
```

- 可选宿主机定时巡检（用户级 systemd 定时器）：参见 [scripts/systemd/software-factory-watchdog.service](./scripts/systemd/software-factory-watchdog.service)、[scripts/systemd/software-factory-watchdog.timer](./scripts/systemd/software-factory-watchdog.timer) 与安装排障手册 [scripts/systemd/README.md](./scripts/systemd/README.md)。

## 在 Paseo 中找任务

从 home_repo 或其他发起会话运行 `PYTHONPATH=~/code/software-factory python3 -m factory.cli overview`。默认按 `PASEO_AGENT_ID` 匹配最初发起者，跨配置清单和队列注册表中的项目展示在途、暂停或熔断的任务。缺身份返回 `SCOPE_REQUIRED`，由用户明确选择 `--repo <repo>` 或 `--all`，两者都可看到其他会话的任务。加 `--pending` 筛查暂停、熔断、排队受阻和终态待清理，`--budgets` 查四项已用、上限与余额，`--history` 纳入历史。结果标记 `partial` 时检查 `warnings`，勿据此断言没有任务。

依照[配置模板](./config/repos.example.json)设置 `notifications.management_mode`，新任务默认 `conversation`，回调先列主体再列定位。选 `project` 则先列定位，可继续用 `status --repo`。视图不改变任务归属、执行目录或查询权限。默认关闭 `runner.archive_agent_on_done`，启用后阶段正常完成时按 best-effort 归档阶段代理（自动跳过发起与回调会话，失败仅记录日志、不阻断流程）。`init` 可传 `--management-mode project`、`--archive-agent-on-done` 或 `--no-archive-agent-on-done` 覆盖配置，选择随任务保存。

总览和 `status --run` 的 `execution` 展示当前执行主体（`actor`）、动作（`action`）与活动代理 ID（`agent_id`），并按 `navigation.location` 提供文本定位。升级、回退与实机验收见[运行器说明](./docs/wiki/runner-and-superpowers.md)和[隔离验收规程](./docs/wiki/verification-and-ci.md)。

新 run 首次派发时按目标 Git 主仓的规范路径归组，沿用项目自定义名称。每个 run 独占一个可见的「🏭 需求短标题」工作区，同名时追加短标识。各阶段在该 run 的 worktree 中启动独立 Agent。可用标签 `factory_run=<run_id>` 查找，或看 `status --run` 的这些字段（示例节选）：

```json
{"state":"IMPLEMENTING","origin_agent_id":"agent-a","caller_agent_id":"agent-b","paseo_workspace":{"project_id":"p1","workspace_id":"w1","title":"🏭 优化队列","root":"/src/app","path":"/src/app/.worktrees/factory-demo","phase":"bound","archive_status":"pending","pending_dispatch":null}}
```

`origin_agent_id` 固定记录发起会话，`caller_agent_id` 指向可改或禁用的回调目标。两者都不选择项目。排队、暂停和熔断保留已有绑定。遇到绑定或派发错误先看 `error` 和 `recovery`，在原 daemon 核对完整 ID、目录与会话，证据恢复后再 `resume`。不手改状态或新建同名对象替代。

`MERGED` 或 `ABORTED` 后先尽力归档本次专属工作区，再对位于 `.worktrees/factory-<run_id>` 的自建 worktree 执行 `git worktree remove --force`（合入且开启 `delete_branch_on_merge` 时同步安全删除本地分支）。清理失败不改变终态，仅记录日志并支持用 `retry-cleanup` 重试；外部 `--use-existing-worktree` 始终保留。旧 run 续接原 Agent，不迁移或认领历史工作区。以 Paseo 0.23.0 为参考，升级前按[隔离验收规程](./docs/wiki/verification-and-ci.md)核验，缺少必要能力时停止派发。

## Paseo 关键步骤进度

关键步骤以保存成功的状态转换为准，覆盖开发、初验、建 PR 与首轮审查、整改、复审、本地修复、远端 CI 等待与修复、全量复验、变基后复验和合入。内部验证子步及准备动作会合并。长阶段等待、CI 轮询、资源等待刷新、同状态重复保存和重连同一 Agent 保持静默。已订阅的 `PR_OPENED` 与首轮审查合为一条，`WAITING_HUMAN`、`ESCALATED` 和 `MERGED` 保留各自的事件及可用报告、证据，同一转换最多发一条。

用简体中文只读汇报，原样展示两张表。通过 `status --run` 读取 JSON 中的 `progress.summary` 和 `progress.tables`，按同一口径展示。受整条消息 1500 字符限制，长历史在回调中可能比手动巡检折叠更多旧记录。可从 `progress.limits_source` 确认上限来自仓库配置（`config`）或默认值（`defaults`）。 四项额度都列出，包括零消耗项。有效上限按基础上限加对应的人工追加计算；回调消息仅在审查返工存在人工追加（`> 0`）时展示 `审查返工：人工追加 +N`，为 `0` 时整行隐藏。审查序号按实际审查计，审查通过不扣返工轮次，本地修复按当前整改轮计。

**开 PR 前**（节选，已确认开发代理）

[factory-notify] PROGRESS · 🏭 demo · 优化队列 · 开发 · 🔄 进行中

| 环节 | 当前进展 |
| --- | --- |
| 准备工作区 | ✅ 已准备 |
| 开发 | 🔄 进行中 |
| 初验 | ⏳ 待完成 |
| 建 PR | ⏳ 待完成 |
| 审查 | ⏳ 待完成 |
| 远端 CI | ⏳ 待完成 |
| 最终合入 | ⏳ 待完成 |

| 轮次额度 | 已用 / 有效上限 |
| --- | --- |
| 开发返工 | 0 / 2 |
| 审查返工 | 0 / 2 |
| 本地修复 | 0 / 2 |
| CI 修复 | 0 / 2 |

主体：阶段代理 · 动作：正在开发 · 阶段定位 · 开发 r1 · `agent-demo01`

定位：🏭 优化队列 · IMPLEMENTING · `workspace-demo01`

**开 PR 后**（节选）

[factory-notify] PROGRESS · 🏭 demo · 优化队列 · [PR #101](https://github.com/example/demo/pull/101) · CI 修复 · ✅ 已完成，全量复验 · 🔄 进行中

| 环节 | 当前进展 |
| --- | --- |
| 准备工作区 | ✅ 已准备 |
| 开发 | ✅ 已完成 |
| 初验 | ✅ 通过 |
| 建 PR | ✅ 已创建 |
| 第一轮审查 | ❌ 未通过，1 个阻塞项，进入整改 |
| 审查整改 | ✅ 已修改 |
| 全量复验 | ❌ 复验失败 |
| 本地修复 | ✅ 已完成 |
| 全量复验 | ✅ 通过 |
| 第二轮审查 | ✅ 通过，评分 96（代码已修改，已失效） |
| 远端 CI | ❌ 未通过 |
| CI 修复 | ✅ 已完成 |
| 全量复验 | 🔄 进行中 |
| 重新审查 | ⏳ 待完成 |
| 远端 CI | ⏳ 待完成 |
| 最终合入 | ⏳ 待完成 |

| 轮次额度 | 已用 / 有效上限 |
| --- | --- |
| 开发返工 | 0 / 2 |
| 审查返工 | 1 / 2 |
| 本地修复 | 1 / 2 |
| CI 修复 | 1 / 2 |

`notifications.paseo_events` 默认订阅 `WAITING_HUMAN`、`ESCALATED`、`MERGED` 和 `PROGRESS`，可选订阅 `PR_OPENED`。显式白名单整表覆盖，`[]` 关闭全部回调，列表无 `PROGRESS` 或 `HEARTBEAT` 时维持进度静默。旧白名单的 `HEARTBEAT` 在 `notifications.heartbeat_interval_sec` 大于零时兼容映射为关键步骤进度。旧间隔设为 `0` 时，只有沿用旧 `HEARTBEAT` 订阅（未显式订阅 `PROGRESS`）或未配置显式白名单的旧配置继续按此设置保持进度静默。需要启用进度时，在显式白名单加入 `PROGRESS`，或把原有 `HEARTBEAT` 改为 `PROGRESS`，并保留想接收的其他事件。`PROGRESS` 独立于旧间隔。升级保留用户配置原文，旧间隔只为迁移读取，Paseo 定时推送已取消。

`WAITING_HUMAN` 和 `ESCALATED` 先只读核查报告及证据，再等待用户明确决策。`PROGRESS`、`PR_OPENED` 和 `MERGED` 汇报后无需拍板。未经用户确认，禁止执行 `factory.cli resume`、`factory.cli abort` 或改码。 进度仅发给 `caller_agent_id`，无绑定时不发。`origin_agent_id` 记录任务归属。进度渲染、发送和通知日志故障不改变交付结果，普通进度发送与阶段等待独立执行。可查 `<run_dir>/logs/notify.log`；日志追加失败时静默容错。已启用的宿主机 watchdog 每 5 分钟巡检继续运行。

## 开发与验证命令

```bash
# 秒级内循环（语法 + 可选 ruff + 架构守卫 ARCH-001..009 + 脚本门禁 + Wiki 健康 + 全量单测）
python3 scripts/check.py

# 全量验收并写入 verify-pass-tree 推送印章（须在干净工作区执行）
python3 scripts/verify.py

# 同步 / 校验扁平 LLM Wiki 目录索引
python3 scripts/wiki_index.py --write
python3 scripts/wiki_index.py --check

# 文档零残留门禁
python3 scripts/check_pr_docs.py
```
