---
title: 架构分层与机器守卫
category: 架构与治理
summary: L0–L4 五层单向 DAG、外部工具收口边界、零第三方依赖与 ARCH-001–009 机器守卫
---

# 架构分层与机器守卫

## 1. 核心架构选型

`software-factory` 采用 **前台对话冻结设计 + 零外部依赖 Python 3.10+ 后台确定性状态机（`factory/`）+ 可插拔顶层 `AgentRunner` / `SCMAdapter`** 架构：

- **上下文彻底隔离**：每个需要 LLM 的后台阶段由编排器按需拉起全新顶层会话（默认经本机 `Paseo`），阶段结束即销毁上下文，绕开 depth-1 子代理嵌套限制，原生支持 Superpowers 与 `code-swarm-review`（CSR）并行子代理。
- **确定性内核守住所有工程不变量**：状态转移、五路正交预算、`NO_PROGRESS` 熔断、确定性追加提交、`verify-pass-tree` 印章、Gist 二进制截图上传与 6 项 fail-closed 合入终检均由零依赖 Python 标准库确定性执行。
- **不新增重型基础设施**：无独立 Web Server、无数据库、无第三方 Python 依赖；持久化基于原子 JSON 文件与 `fcntl.flock` 文件锁。

## 2. L0–L4 五层单向 DAG

`factory/` 划分为 5 个严格单向依赖层（零循环依赖、无未登记孤儿模块）：

| 层级 | 模块清单 | 允许依赖 | 职责与物理边界 |
| :--- | :--- | :--- | :--- |
| **L0 绝对叶子与契约** | `factory` (`__init__`), `model_base`, `archive_models`, `runner_config`, `concurrency_models`, `models`, `states`, `queue_models`, `runner.base`, `scm.base` | 仅 L0 | 通用序列化基类、阶段等待与并发指标模型、纯数据模型、16+4 状态与转移表、跨仓队列模型、`AgentRunner` / `SCMAdapter` Protocol；禁 `subprocess`/网络/磁盘 IO/`os.environ` 修改 |
| **L1 底层边界与基础设施** | `store`, `ui_store`, `queue_store`, `repo_registry`, `overview_store`, `registry_queue`, `delivery_inputs`, `repo_identity`, `phase_locks`, `operation_locks`, `paseo_locks`, `git_ops`, `cmd_runner`, `command_guard`, `notify` | L0 + L1 | UI 证据隔离与快照、原子读写与排他锁、`scheduler.lock` 与跨仓运行发现、安全 `git pull --ff-only`、`.git/info/exclude` 托管、三层配置合并、规范 Git `--git-common-dir` 仓库标识与基线祖先探测、跨进程 `fcntl.flock` 验证槽、跨操作组锁、Paseo 登记锁与同仓合入锁、Git/worktree/追加提交/红线/印章、受控子命令日志、重命令进程组清理、桌面通知 |
| **L2 纯核心引擎** | `machine`, `review_budget`, `progress`, `execution`, `navigation`, `queue_policy`, `queue_scheduler`, `csr_bridge`, `context_pack`, `ui_contract`, `ui_review`, `delivery_contract`, `delivery_plan`, `delivery_review`, `delivery_scope` | L0 + L2 | 100% 离线确定性状态机推进、纯函数 `review_rounds` 冲突补偿与检视额度统计、历史进度视图与事件筛选、纯函数 `CapacityTracker` 准入与冲突策略、跨仓 DAG 校验与并发配额调度、CSR 产物与指纹校验、UI 计划与逐图覆盖核验、阶段 `brief.md` 生成；禁 L1/L3/L4、禁 IO/子进程/网络/`os.environ` 修改 |
| **L3 外部平台适配层** | `runner`, `runner.paseo`, `runner.paseo_helpers`, `runner.paseo_payloads`, `scm`, `scm.github` | L0 + L1 + L3 | `paseo` CLI 严格收口于 `factory/runner/paseo.py`（`runner.paseo_helpers` 仅含纯 JSON/校验辅助，零 `paseo` CLI 与 `subprocess` 调用，`ARCH-005`），`gh` CLI 严格收口于 `factory/scm/github.py`；禁反向依赖 L2/L4 |
| **L4 编排入口与 CLI** | `engine`, `engine_merge`, `execution_probe`, `paseo_observation`, `overview`, `stage_archive`, `cli_parser`, `engine_concurrency`, `engine_stages`, `engine_helpers`, `engine_ui`, `engine_ui_flow`, `ui_delivery`, `engine_workspace`, `engine_dispatch`, `engine_cleanup`, `reporting`, `progress_dispatch`, `doctor`, `watchdog`, `queue_relay`, `queue_relay_helpers`, `cli`, `cli_stubs`, `delivery_cli` | L0–L4 | 定向采集、初复验与批准清单交付、后台确定性编排循环、按主仓和 daemon 串行登记 Paseo 项目及核验工作区归属、阶段感知并发协调与去重指标落盘、交付/熔断报告与异步回调编排、保存后进度派发、`doctor` 环境诊断、崩溃监督与 `watchdog` 死进程巡检、零守护进程跨仓队列接力与配置冲突校验、`--detach` 脱离运行与紧凑 JSON CLI 子命令 |

### 从准入到命令释放

可选的[交付清单预览](./delivery-preview.md)通过 `delivery-freeze` 和 `delivery-preview` 只读核对范围。按固定基线阅读目标仓规范，先解决阻塞未知项，再按可独立验收和回退的结果拆分。保留人工确认，禁止将预览自动转入 `run`。

L0 的 `group_scope` 让 L2 派发和 L4 命令使用同一份全局表。默认总权重 6，每项权重 1，空载可接纳单个超重任务。同规范仓默认并发 2，合入串行（1），初验前最多等同仓合入 60 秒。只有 `run` 组在派发时预留全程名额。其他命名组默认采用此策略。

`heavy-web` 默认按 `operation` 互斥。L1 在工厂每条 `workspace_setup`、`commands.verify` 和 `commands.ui_evidence` 之间共享组锁，不拦截 Agent 自发命令。验证还需申请全局验证槽（默认 2），任一资源不可用就释放另一资源再等待。Linux 下，按操作加锁的命令由独立保护进程持锁。worker 被强杀或包装脚本提前退出时，保护进程终止并回收留在原命令进程组的后代，再释放锁。主动创建新会话或脱离原组的进程不受此保护，非 Linux 平台不保证回收全部同组后代。

排查时先在 `queue status` 查看 `QUEUED` 候选的 `blocking_reason`，对已派发任务用 `status --run` 核对 `phase_wait` 的 `kind` 和 `holders`。升级或回退前先排空旧 worker，同一队列目录的所有入口统一切换版本和全局策略。显式上限 2 或 4 继续生效，删除旧上限或显式设为 6 才会放宽。回退 B+ 可合并 `{"defaults":{"queue":{"max_concurrent_runs":4,"group_policies":{"heavy-web":"run"}}}}`。

## 3. 机器架构守卫（ARCH-001–ARCH-009）

架构红线全部沉降在 `tests/arch/test_architecture_guards.py` 与零豁免起步的 `tests/arch/ratchet-baseline.json` 中：

- **`ARCH-001` 五层单向 DAG 与零环**：校验 `factory/**/*.py` 模块登记、下游依赖矩阵与无环性。
- **`ARCH-002` 零第三方运行时依赖**：`factory/` 所有非相对导入仅允许 `sys.stdlib_module_names` 与 `factory`。
- **`ARCH-003` L0/L2 物理纯化**：拦截 L0/L2 中的 `subprocess`、`socket`、`http`、`urllib` 网络子模块、`shutil`、`tempfile`、`os`、`os.environ` 修改、`open()` 与路径读写方法。
- **`ARCH-004` `gh` CLI 隔离与高危 API 拦截**：`gh` 子进程调用与探测仅限 `factory/scm/github.py`；全域禁 `eval`/`exec`/`os.system`/`os.popen`/`shell=True`。
- **`ARCH-005` `paseo` CLI 隔离**：`paseo` 子进程调用与探测仅限 `factory/runner/paseo.py`（配置字面量比较与枚举不受影响）。
- **`ARCH-006` 源文件行数与逃生舱棘轮**：所有 `factory/**/*.py` 默认不超过 500 行，逃生舱注释（`# noqa` / `# type: ignore`）上限为 0；放宽基线必须先征得人工同意。
- **`ARCH-007` 密钥文件读取红线**：拦截硬编码读取 `.env` / `.env.*`（放行 `.env.example` / `.env.sample`）或 `.config.json`。
- **`ARCH-008` 配置模板有效性**：校验 [repos.example.json](../../config/repos.example.json) 的 `version`/`defaults`（含 `defaults.budgets.max_conflict_review_compensations=3` 及 `defaults.queue` 完整字段与默认值：`max_concurrent_runs=6`、`max_concurrent_runs_per_repo=2`、`max_concurrent_verifications=2`、`pre_verify_merge_wait_sec=60`、`weight=1`、`concurrency_group`、`group_policies={"heavy-web":"operation"}`、`auto_pull_on_merge`）/ `repos` 结构与四仓默认配置（含 `traceboard`/`winwin` 的 `heavy-web` 并发组）。
- **`ARCH-009` Skill Frontmatter 契约**：校验 `skills/*/SKILL.md`（存在时）具备合法 YAML frontmatter 及必填非空 `name` 与 `description`。
