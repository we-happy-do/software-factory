# software-factory

跨仓自主化后台软件工厂编排内核（零外部运行时依赖，Python 3.10+ 标准库）。

## 定位与核心架构

`software-factory` 将“前台对话冻结设计”与“后台确定性多阶段交付”彻底解耦：

- **前台冻结**：与人类对齐需求并冻结 `design.md` 与 `intake.json`，一键脱手交给后台。
- **后台顶层编排**：按 16 个活跃态（含 `QUEUED`）+ 4 个挂起/终态的确定性状态机运行，每个 LLM 阶段通过可插拔 `AgentRunner`（默认本机 `Paseo`）拉起全新顶层 Agent 会话，上下文物理清零且支持嵌套派发 Superpowers 与 `code-swarm-review`（CSR）子代理。
- **跨仓 DAG 队列、阶段感知并发与零守护进程接力**：支持 `--after <run_id>` 声明前置依赖、全局并发权重配额（`max_concurrent_runs=6`）、同规范仓库双并发（`max_concurrent_runs_per_repo=2`）、全局重验证槽上限（`max_concurrent_verifications=2`）、验证前同仓合入等待（`pre_verify_merge_wait_sec=60`）、同仓 `MERGING` 严格单并发串行、`heavy-web` 按操作互斥、前置 `MERGED` 后自动 `git pull --ff-only` 与退出自动接力拉起。
- **工程防线闭环**：内置工作区依赖引导、确定性追加提交（主干由 GitHub Squash + CI PR 标题校验兜底）、`verify-pass-tree` 印章、UI 截图 `gist_git` 证据上传、CSR 两阶段收敛与 6 项 fail-closed 合入终检。

核心包 `factory/` 采用 L0–L4 五层单向 DAG，详见 [AGENTS.md](./AGENTS.md) 与 [docs/wiki/index.md](./docs/wiki/index.md)。

## 快速开始

可选的[交付清单预览](docs/wiki/delivery-preview.md)通过 `delivery-freeze` 和 `delivery-preview` 只读核对范围。按固定基线阅读目标仓规范，先解决阻塞未知项，再按可独立验收和回退的结果拆分。保留人工确认，禁止将预览自动转入 `run`。

### 环境要求

- Python 3.10+（零第三方运行时依赖）
- `git`、`gh` CLI（GitHub 适配与 Gist 证据推送）、`paseo` CLI（顶层 Agent 运行器）
- 可选：`ruff`（本地与 CI 静态 lint）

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

#### 阶段感知并发配置、升级与仓库标识边界

- **默认配额**　`defaults.queue.max_concurrent_runs` 限制运行中任务的权重总和，默认 6。每项 `weight` 默认为 1。空载时允许单个超重任务启动。同规范仓库默认最多 2 个任务，全局默认 2 个验证槽，同仓合入一次 1 个。初验前最多等当前同仓合入 60 秒。
- **组策略**　CodeLens 与 TraceBoard 若都只设置 `queue.concurrency_group="heavy-web"`，容量允许时可并行开发、审查和等待 CI。默认 `operation` 策略让同组工厂配置的每条 `workspace_setup`、`commands.verify`（含复验和重试）和 `commands.ui_evidence` 共用一个名额。Agent 自行执行的命令不受此锁限制。其他命名组默认 `run`，全程互斥。未分组不占组名额。策略覆盖仅允许写入 `defaults.queue.group_policies`。
- **迁移**　升级或回退前先排空旧 worker，同一队列目录的所有入口统一切换版本和全局策略。显式上限 2 或 4 继续生效，删除旧上限或显式设为 6 才会放宽。回退 B+ 可合并 `{"defaults":{"queue":{"max_concurrent_runs":4,"group_policies":{"heavy-web":"run"}}}}`。
- **排查等待**　用 `queue status` 查 `queued[].blocking_reason`，如 `CONCURRENCY_GROUP_BUSY` 表示全程组忙。已有 worker 时用 `status --run <run_dir>` 查看 `phase_wait`，结合 `phase_resources.group_active` 和 `group_waiting` 确认操作及持有者。等待期间仍占任务权重。
- **退出保护**　Linux 下，按操作加锁的命令由独立保护进程持锁。worker 被强杀或包装脚本提前退出时，保护进程终止并回收留在原命令进程组的后代，再释放锁。主动创建新会话或脱离原组的进程不受此保护，非 Linux 平台不保证回收全部同组后代。
- **规范仓库标识边界**：同仓配额与同仓 `MERGING` 串行锁基于规范化 Git `--git-common-dir` 识别，天然覆盖同一本地 clone 下的所有 worktree、符号链接与配置别名（别名间配置冲突直接报 `REPO_CONFIG_CONFLICT`）；不同本地 clone 或不同宿主机之间**不共享**同仓配额与合入锁。

### 标准调用入口

所有 CLI 子命令均输出紧凑 JSON（`<= 30` 行），详细命令日志统一落盘在 `<run_dir>/logs/`；前台交互规程详见 [skills/factory-deliver/SKILL.md](./skills/factory-deliver/SKILL.md)。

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
PYTHONPATH=~/code/software-factory python3 -m factory.cli watchdog --all
PYTHONPATH=~/code/software-factory python3 -m factory.cli watchdog --all --dry-run
```

- 可选宿主机定时巡检（用户级 systemd 定时器）：参见 [scripts/systemd/software-factory-watchdog.service](./scripts/systemd/software-factory-watchdog.service)、[scripts/systemd/software-factory-watchdog.timer](./scripts/systemd/software-factory-watchdog.timer) 与安装排障手册 [scripts/systemd/README.md](./scripts/systemd/README.md)。

## 在 Paseo 中找任务

从 home_repo 或其他发起会话运行 `PYTHONPATH=~/code/software-factory python3 -m factory.cli overview`。默认按 `PASEO_AGENT_ID` 匹配最初发起者，跨已登记项目展示在途、暂停或熔断的任务。缺身份返回 `SCOPE_REQUIRED`，由用户明确选择 `--repo <repo>` 或 `--all`，两者都可看到其他会话的任务。加 `--pending` 筛查暂停、熔断、排队受阻和终态待清理，`--budgets` 查五项已用、上限与余额，`--history` 纳入历史。结果标记 `partial` 时检查 `warnings`，勿据此断言没有任务。

依照[配置模板](./config/repos.example.json)设置 `notifications.management_mode`，新任务默认 `conversation`，回调先列主体再列定位。选 `project` 则先列定位，可继续用 `status --repo`。视图不改变任务归属、执行目录或查询权限。默认关闭 `runner.archive_agent_on_done`，启用后仅在结果、后继状态和归属可核实时归档完成的阶段代理。`init` 可传 `--management-mode project`、`--archive-agent-on-done` 或 `--no-archive-agent-on-done` 覆盖配置，选择随任务保存。

总览和 `status --run` 的 `execution` 表明执行主体、动作和证据可信度。只把 `confirmed` 当作当前确认，等待回执、上次观测和预期动作均不可当作仍在运行。手机、桌面快捷入口尚未实测放行，按 `navigation.location` 文本定位，再核对完整 ID。升级、回退与客户端验收见[运行器说明](./docs/wiki/runner-and-superpowers.md)和[隔离验收规程](./docs/wiki/verification-and-ci.md)。

新 run 首次派发时按目标 Git 主仓的规范路径归组，沿用项目自定义名称。每个 run 独占一个可见的「🏭 需求短标题」工作区，同名时追加短标识。各阶段在该 run 的 worktree 中启动独立 Agent。可用标签 `factory_run=<run_id>` 查找，或看 `status --run` 的这些字段（示例节选）：

```json
{"state":"IMPLEMENTING","origin_agent_id":"agent-a","caller_agent_id":"agent-b","paseo_workspace":{"project_id":"p1","workspace_id":"w1","title":"🏭 优化队列","root":"/src/app","path":"/src/app/.worktrees/factory-demo","phase":"bound","archive_status":"pending","pending_dispatch":null}}
```

`origin_agent_id` 固定记录发起会话，`caller_agent_id` 指向可改或禁用的回调目标。两者都不选择项目。排队、暂停和熔断保留已有绑定。遇到绑定或派发错误先看 `error` 和 `recovery`，在原 daemon 核对完整 ID、目录与会话，证据恢复后再 `resume`。不手改状态或新建同名对象替代。

自建工作树在 setup 前保存 `<run_dir>/worktree-owner.json`，并在该树的 Git 管理目录留下随机标记。setup 失败可在原树重试。若工作树被替换或凭证丢失，保留现场，核查原树和运行记录。即使路径、分支与 HEAD 一致，也不要手工补录凭证。

`MERGED` 或 `ABORTED` 后先归档本次专属工作区再清理自建 worktree。归档异常不改变终态，核对成员及归档回执后用 `retry-cleanup`，首次清理在核实自建工作树后、停止 Agent 或查询归档状态前保存 HEAD 和工作树指纹。若基线缺失、归属或路径无法确认，或 HEAD、索引或文件元数据发生变化，则保留目录并提示人工核查。首次清理和重试也会保留含未跟踪文件的工作树，包括基线中已有的 Git 忽略项。可在工作树运行 `git ls-files --others` 列出这些文件，备份后人工处理。重试不会补录基线。已绑定的自建工作树通过 `git worktree move` 整体移至原路径加 `.retained` 后缀的位置，保留本地分支和检查后写入的文件。用 `git worktree list` 定位，确认写入已停止并备份后再人工回收。目标已占用或移动失败时保留现场。新绑定首次清理与重试均保留尚存的远端分支，启用分支清理时请按 recovery 提示人工核查。外部 worktree 始终保留。旧 run 续接原 Agent，不迁移或认领历史工作区。以 Paseo 0.23.0 为参考，升级前按[隔离验收规程](./docs/wiki/verification-and-ci.md)核验，缺少必要能力时停止派发。

新绑定工作树如果含有 `assume-unchanged` 或 `skip-worktree` 标记，首次清理和重试都会保留目录和索引标记。请在工作树内用 `git ls-files -v` 核对小写或 `S` 开头的记录，先备份草稿再人工处理。

## Paseo 关键步骤进度

关键步骤以保存成功的状态转换为准，覆盖规划、开发、初验、建 PR 与首轮审查、整改、复审、本地修复、远端 CI 等待与修复、全量复验、变基后复验和合入。内部验证子步及准备动作会合并。长阶段等待、CI 轮询、资源等待刷新、同状态重复保存和重连同一 Agent 保持静默。已订阅的 `PR_OPENED` 与首轮审查合为一条，`WAITING_HUMAN`、`ESCALATED` 和 `MERGED` 保留各自的事件及可用报告、证据，同一转换最多发一条。

用简体中文只读汇报，原样展示两张表。通过 `status --run` 读取 JSON 中的 `progress.summary` 和 `progress.tables`，按同一口径展示。受整条消息 1500 字符限制，长历史在回调中可能比手动巡检折叠更多旧记录。可从 `progress.limits_source` 确认上限来自仓库配置（`config`）或默认值（`defaults`）。 五项额度都列出，包括零消耗项。有效上限包含对应的人工追加，审查返工还计入已结算的冲突补偿，待结算补偿仍保留在 `review_budget.pending_compensation`。审查序号按实际审查计，审查通过不扣返工轮次，本地修复按当前整改轮计。

**开 PR 前**（节选，已确认规划代理）

[factory-notify] PROGRESS · 🏭 demo · 优化队列 · 规划 · 🔄 进行中

| 环节 | 当前进展 |
| --- | --- |
| 准备工作区 | ✅ 已准备 |
| 规划 | 🔄 进行中 |
| 开发 | ⏳ 待完成 |
| 初验 | ⏳ 待完成 |
| 建 PR | ⏳ 待完成 |
| 审查 | ⏳ 待完成 |
| 远端 CI | ⏳ 待完成 |
| 最终合入 | ⏳ 待完成 |

| 轮次额度 | 已用 / 有效上限 |
| --- | --- |
| 开发返工 | 0 / 2 |
| 审查返工 | 0 / 3 |
| 本地修复 | 0 / 2 |
| CI 修复 | 0 / 2 |
| 变基 | 0 / 2 |

审查返工：人工追加 +0 · 冲突补偿 +0

主体：阶段代理 · 动作：正在规划 · 阶段定位 · 规划 r1 · `agent-demo01`

定位：🏭 优化队列 · PLANNING · `workspace-demo01`

**开 PR 后**（节选）

[factory-notify] PROGRESS · 🏭 demo · 优化队列 · [PR #101](https://github.com/example/demo/pull/101) · CI 修复 · ✅ 已完成，全量复验 · 🔄 进行中

| 环节 | 当前进展 |
| --- | --- |
| 准备工作区 | ✅ 已准备 |
| 规划 | ✅ 已完成 |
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
| 审查返工 | 1 / 3 |
| 本地修复 | 1 / 2 |
| CI 修复 | 1 / 2 |
| 变基 | 0 / 2 |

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
