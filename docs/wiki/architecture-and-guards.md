---
title: 架构分层与机器守卫
category: 架构与治理
summary: L0–L4 五层单向 DAG、外部工具收口边界、零第三方依赖与 ARCH-001–009 机器守卫
---

# 架构分层与机器守卫

## 1. 核心架构选型

`software-factory` 采用 **前台对话冻结设计 + 零外部依赖 Python 3.10+ 后台确定性状态机（`factory/`）+ 可插拔顶层 `AgentRunner` / `SCMAdapter`** 架构：

- **上下文彻底隔离**：每个需要 LLM 的后台阶段由编排器按需拉起全新顶层会话（默认经本机 `Paseo`），阶段结束即销毁上下文，绕开 depth-1 子代理嵌套限制，原生支持 Superpowers 与 `code-swarm-review`（CSR）并行子代理。
- **确定性内核守住所有工程不变量**：状态转移、四路正交预算、`NO_PROGRESS` 熔断、确定性追加提交、`verify-pass-tree` 印章、`gh --attach` 原生私密 PR 附图与 6 项 fail-closed 合入终检均由零依赖 Python 标准库确定性执行。
- **不新增重型基础设施**：无独立 Web Server、无数据库、无第三方 Python 依赖；持久化基于原子 JSON 文件与 `fcntl.flock` 文件锁。

## 2. L0–L4 五层单向 DAG

`factory/` 划分为 5 个严格单向依赖层（零循环依赖、无未登记孤儿模块）：

| 层级 | 模块清单 | 允许依赖 | 职责与物理边界 |
| :--- | :--- | :--- | :--- |
| **L0 绝对叶子与契约** | `factory` (`__init__`), `model_base`, `runner_config`, `config_models`, `models`, `states`, `queue_models`, `runner.base`, `scm.base` | 仅 L0 | 通用序列化基类、纯数据模型、15+4 状态与转移表、跨仓队列模型、`AgentRunner` / `SCMAdapter` Protocol；禁 `subprocess`/网络/磁盘 IO/`os.environ` 修改 |
| **L1 底层边界与基础设施** | `store`, `queue_store`, `repo_registry`, `overview_store`, `registry_queue`, `repo_identity`, `phase_locks`, `paseo_locks`, `git_ops`, `git_redlines`, `cmd_runner`, `notify` | L0 + L1 | 原子读写与排他锁、`scheduler.lock` 与跨仓运行发现、安全 `git pull --ff-only`、`.git/info/exclude` 托管、三层配置合并、规范 Git `--git-common-dir` 仓库标识与基线祖先探测、跨进程 `fcntl.flock` 同仓 `MERGING` 串行锁与 Paseo 登记锁、Git/worktree/追加提交/红线/印章、受控子命令日志与进程组清理、桌面通知 |
| **L2 纯核心引擎** | `machine`, `machine_core`, `machine_post_pr`, `review_budget`, `progress`, `execution`, `queue_policy`, `queue_scheduler`, `csr_bridge`, `context_pack` | L0 + L2 | 100% 离线确定性状态机推进、纯函数检视额度统计与震荡/豁免校验、历史进度视图与文本定位、纯函数 `CapacityTracker` 准入与冲突策略、跨仓 DAG 校验与并发配额调度、CSR 产物与指纹校验、阶段 `brief.md` 生成；禁 L1/L3/L4、禁 IO/子进程/网络/`os.environ` 修改 |
| **L3 外部平台适配层** | `runner`, `runner.paseo`, `runner.paseo_helpers`, `runner.paseo_payloads`, `scm`, `scm.github`, `scm.github_helpers` | L0 + L1 + L3 | `paseo` CLI 严格收口于 `factory/runner/paseo.py`（`runner.paseo_helpers` 仅含纯 JSON/校验辅助，零 `paseo` CLI 与 `subprocess` 调用，`ARCH-005`），`gh` CLI 严格收口于 `factory/scm/github.py`（`scm.github_helpers` 仅含纯解析/校验辅助，零 `gh` CLI 与 `subprocess` 调用，`ARCH-004`）；禁反向依赖 L2/L4 |
| **L4 编排入口与 CLI** | `engine`, `engine_merge`, `overview`, `retro`, `cli_parser`, `engine_stages`, `engine_helpers`, `engine_ui`, `ui_delivery`, `engine_workspace`, `engine_dispatch`, `engine_cleanup`, `post_merge`, `reporting`, `progress_dispatch`, `doctor`, `watchdog`, `queue_relay`, `queue_relay_helpers`, `cli`, `cli_intake`, `cli_stubs` | L0–L4 | 轻量按需 UI 采集/视觉巡检与 `gh --attach` 原生设计图/UI 嵌图交付、后台确定性编排循环、按主仓和 daemon 串行登记 Paseo 项目及核验工作区归属、同仓串行合入锁保护、通用合入后收尾流水线（清理/拉主干/自定义命令）、只读周期复盘聚合、交付/熔断报告与异步回调编排、保存后进度派发、`doctor` 环境诊断、崩溃监督与 `watchdog` 死进程巡检、零守护进程跨仓队列接力与配置冲突校验、`--detach` 脱离运行与紧凑 JSON CLI 子命令 |

### 只读复盘耗时

`RunStore.save_state` 只为新增且缺少 `at` 的历史条目记录时间，优先使用 `updated_at`，为空时取当前 UTC 时间。恢复旧任务时保留原有历史。

`python3 -m factory.cli retro --all --days 7` 的 `timing.duration_sec` 统计已合入和已中止任务从创建到最后更新的平均秒数，并列出最慢的 5 个任务。`timing.stages.items` 按累计秒数降序排列，包含进行中任务已结束的区间。相邻记录的时间差计入前一条的 `to` 阶段，返工重复计次，均值按次数计算。缺失、无效或倒序的时间对跳过，两组 `sampled_runs` 分别统计提供有效样本的任务数。

### 独立运行

用户配置存在时，只有显式登记的仓库参与按名称查找和自检。同名登记项保留模板的基础配置。清单为空时，`software-factory doctor` 使用合并后的 `defaults` 校验 Paseo 和 CSR。缺少用户配置文件时仍兼容模板仓库。

未登记的 Git 仓库可直接用 `--repo <目录>`。工厂在 `init` 和 `run` 时检查合并配置，至少要有一项非空的 `commands.check` 或 `commands.verify`。可在目标仓 `.factory/repo.json` 中按参数数组配置命令。

按路径执行 `init` 时，工厂将任务写入队列注册表，前台和后台 `run` 也会登记。`overview --all`、`retro --all` 和 `watchdog --all` 合并清单与同一队列注册表中的仓库，按根目录去重。即使没有队列记录，`overview` 和 `retro` 也可以通过 `--repo <目录>` 直接读取该目录下的 `.factory/runs`。

`factory-deliver` 内置前台只读需求对齐协议，先查代码与约束，再按需求清晰度澄清关键分叉。纯运维请求跳过对齐，当前对话中用户已定型的方案直接承接，仍须在 `init` 前确认是否做减法审查并在投递前由用户冻结。最终设计只写入 `<run_dir>/design.md`。

CSR 优先使用配置的源码目录，目录不存在时调用 PATH 中的 `code-swarm-review`。没有同步脚本时，工厂为自建 worktree 链接主仓中缺少的本地技能，并通过 Git 共享排除文件忽略链接。已有技能保留原样。

### 极简并发防线

工厂仅保留两道轻量并发防线：L2 `CapacityTracker` 的跨仓配额调度（默认总权重 `max_concurrent_runs=6`、单项 `weight=1`、同规范仓 `max_concurrent_runs_per_repo=2`、`concurrency_group` 全程互斥与工作区冲突检查），以及 L1 `phase_locks.py` 的同规范仓 `MERGING` 串行 `fcntl.flock` 文件锁。排查排队时通过 `queue status` 查看 `queued[].blocking_reason` 与 `repo_usage`；历史 `repos.json` / `state.json` 中的旧并发字段自动宽容忽略。

## 3. 机器架构守卫（ARCH-001–ARCH-009）

架构红线全部沉降在 `tests/arch/test_architecture_guards.py` 与零豁免起步的 `tests/arch/ratchet-baseline.json` 中：

- **`ARCH-001` 五层单向 DAG 与零环**：校验 `factory/**/*.py` 模块登记、下游依赖矩阵与无环性。
- **`ARCH-002` 零第三方运行时依赖**：`factory/` 所有非相对导入仅允许 `sys.stdlib_module_names` 与 `factory`。
- **`ARCH-003` L0/L2 物理纯化**：拦截 L0/L2 中的 `subprocess`、`socket`、`http`、`urllib` 网络子模块、`shutil`、`tempfile`、`os`、`os.environ` 修改、`open()` 与路径读写方法。
- **`ARCH-004` `gh` CLI 隔离与高危 API 拦截**：`gh` 子进程调用与探测仅限 `factory/scm/github.py`；全域禁 `eval`/`exec`/`os.system`/`os.popen`/`shell=True`。
- **`ARCH-005` `paseo` CLI 隔离**：`paseo` 子进程调用与探测仅限 `factory/runner/paseo.py`（配置字面量比较与枚举不受影响）。
- **`ARCH-006` 源文件行数与逃生舱棘轮**：所有 `factory/**/*.py` 默认不超过 500 行，逃生舱注释（`# noqa` / `# type: ignore`）上限为 0；放宽基线必须先征得人工同意。
- **`ARCH-007` 密钥文件读取红线**：拦截硬编码读取 `.env` / `.env.*`（放行 `.env.example` / `.env.sample`）或 `.config.json`。
- **`ARCH-008` 配置模板有效性**：校验 [repos.example.json](../../config/repos.example.json) 的 `version`/`defaults`（含 `defaults.whiteboard.theme="dark"`、不含已移除的 `defaults.budgets.max_conflict_review_compensations` 及 `defaults.queue` 字段与默认值：`max_concurrent_runs=6`、`max_concurrent_runs_per_repo=2`、`weight=1`、`concurrency_group`、`auto_pull_on_merge`）/ `repos` 结构与三仓默认配置（含 `traceboard` 的 `heavy-web` 并发组）。
- **`ARCH-009` Skill Frontmatter 契约**：校验 `skills/*/SKILL.md`（存在时）具备合法 YAML frontmatter 及必填非空 `name` 与 `description`。
