# AGENTS.md

## 沟通语言与项目定位

- **沟通语言**：本仓库及运行本系统 Skill 的所有 AI 代理，在一切问答、对话交互、状态更新、设计讨论、代码审查总结/缺陷描述与最终回复中，**必须默认使用简体中文**，除非用户明确要求其他语言（CLI 标志、代码标识符、JSON 键名与协议枚举值保持原格式）。
- **项目定位**：`software-factory` 是跨仓自主化后台软件工厂的确定性编排内核。基于**零外部运行时依赖的 Python 3.10+ 标准库核心（`factory/`）**，前台对话冻结设计后脱离至后台按阶段拉起全新顶层 `Paseo` Agent 会话，原生嵌入 Superpowers 与 `code-swarm-review`（CSR）技能体系，严格执行确定性追加提交（主干由 GitHub Squash + CI PR 标题校验保障单提交）、`verify-pass-tree` 印章、`gh --attach` 原生私密 PR 附图（设计白板图与 UI 证据）与 6 项 fail-closed 终检合入。

## L0–L4 五层架构分层地图

`factory/` 遵循 **5 层单向 DAG（零循环依赖、无未登记孤儿模块）**，由 `tests/arch/test_architecture_guards.py`（`ARCH-001`–`ARCH-009`）强制守卫：

- **`L0` 绝对叶子与契约**：`__init__.py`、`model_base.py`、`runner_config.py`、`config_models.py`、`models.py`、`states.py`、`queue_models.py`、`runner/base.py`、`scm/base.py`（仅允许 L0 内部单向依赖；物理纯化，严禁 `subprocess`/`socket`/`http`/`urllib` 网络调用/磁盘 IO/`os.environ` 修改）。
- **`L1` 底层边界与基础设施**：`store.py`、`queue_store.py`、`repo_registry.py`、`overview_store.py`、`registry_queue.py`、`repo_identity.py`、`phase_locks.py`、`paseo_locks.py`、`git_ops.py`、`git_redlines.py`、`cmd_runner.py`、`notify.py`（仅允许依赖 L0 + L1；负责原子 JSON/文件锁/exclude 管理、跨仓队列注册表与安全 `git pull --ff-only`、三层配置合并、规范 Git `--git-common-dir` 仓库标识与基线祖先探测、跨进程 `fcntl.flock` 同仓 `MERGING` 串行锁与 Paseo 登记锁、Git 隔离/追加提交/红线/印章、日志化子命令与进程组清理及可选桌面通知）。
- **`L2` 纯核心引擎**：`machine.py`、`machine_core.py`、`machine_post_pr.py`、`review_budget.py`、`progress.py`、`execution.py`、`queue_policy.py`、`queue_scheduler.py`、`csr_bridge.py`、`context_pack.py`（仅允许依赖 L0 + L2；100% 离线确定性，严禁依赖 L1/L3/L4、`subprocess`/网络/磁盘写/`os.environ` 修改）。
- **`L3` 外部平台适配层**：`runner/__init__.py`、`runner/paseo.py`、`runner/paseo_helpers.py`、`runner/paseo_payloads.py`、`scm/__init__.py`、`scm/github.py`、`scm/github_helpers.py`（仅允许依赖 L0 + L1 + L3；`gh` CLI 调用严格隔离于 `factory/scm/github.py`，`paseo` CLI 调用严格隔离于 `factory/runner/paseo.py`，`runner/paseo_helpers.py` 与 `scm/github_helpers.py` 仅含纯 JSON/解析校验辅助且不含任何 CLI 或 `subprocess` 调用）。
- **`L4` 编排入口与 CLI**：`engine.py`、`engine_merge.py`、`overview.py`、`retro.py`、`cli_parser.py`、`engine_stages.py`、`engine_helpers.py`、`engine_ui.py`、`ui_delivery.py`、`engine_workspace.py`、`engine_dispatch.py`、`engine_cleanup.py`、`post_merge.py`、`caller_title.py`、`reporting.py`、`progress_dispatch.py`、`doctor.py`、`watchdog.py`、`queue_relay.py`、`queue_relay_helpers.py`、`cli.py`、`cli_intake.py`、`cli_stubs.py`（允许依赖 L0–L4；协调后台状态机循环、同仓串行合入与阶段执行、通用合入后收尾流水线、轻量按需 UI 视觉巡检与 `gh --attach` 原生设计图/UI 嵌图、发起会话标题状态前缀同步、只读复盘聚合、报告与异步回调通知、环境诊断、崩溃监督与死进程巡检、零守护进程跨仓队列接力与配置冲突校验、崩溃恢复与紧凑 JSON CLI 输出）。

## 核心工程原则与风险分级验证

- **刚刚好原则（Less is More）**：只解决当下真实需求，不引入外部守护进程、数据库或第三方 Python 依赖；不为假想的未来或单个业务仓特例提前建设跨仓通用框架；能靠确定性状态机和 AST 守卫锁死的规则绝不只靠自然语言约束。
- **防粗心 ≠ 防内鬼（本机信任边界）**：本仓库面向个人本机受控环境，门禁用于防忘跑测试、防破坏架构与防误触生产/凭据，**绝不**把自家工作树里的候选代码当敌对攻击者去堆砌仓外审批、逐包哈希锁、双层隔离或防自批重型协议。
- **软件工厂只做润滑剂**：不做层层设卡的官僚审批机，优先用减法解决问题，拒绝“加限制 → 给限制打兜底 → 再加限制”的死循环。所有任务（含 UI 任务）统一走极简单主线（`WORKSPACE_READY → IMPLEMENTING → VERIFYING → PR → REVIEWING → CI → MERGING`）：不再由内核强制单开独立 `PLANNING` 或 `AUDIT_AND_WIKI` 会话；是否先规划、如何拆解、是否同步更新 `docs/wiki/` 完全交由开发会话中的 Agent 与 Skills 按需承接。
- **反催肥、反过度熔断与轻量化小步快跑**：验收与审查必须双向发力，允许直接打回过度抽象、重复造轮子与数倍于核心需求的配套代码；常规可修复故障优先走既有返工预算或温和暂停，不轻易一刀切熔断；大需求在前台拆成正交小 PR 小步快跑合入，不靠后台内核维护重型多 PR 编排器。
- **信任倒金字塔**：按确定性由高到低投入精力（确定性代码与架构守卫 > 静态检查与单元测试 > 自动化验证 > 自然语言规范）。

| 风险档位 | 适用范围 | 必过验证 |
| :--- | :--- | :--- |
| **Tier A（常规小改动）** | 文案、纯文档、单点修复、局部单测补充 | `python3 scripts/check.py` + 受影响定点单测 |
| **Tier B（高风险改动）** | `factory/**`、`scripts/**`、`config/**`、`tests/arch/**`、`tests/test_scripts_gates.py`、`.github/workflows/**`、`skills/*/SKILL.md` | 红灯测试 → 最小实现 → `python3 scripts/check.py` → 对抗/属性验证 → 全量 `python3 scripts/verify.py`（写入 `verify-pass-tree` 印章） |

## 唯一标准命令入口

- **秒级内循环**：`python3 scripts/check.py`（支持 `--guards-only` / `--tests-only` / `--skip-ruff`；执行 `py_compile`、可选 `ruff`、架构与脚本门禁守卫、`--wiki-only` 与全量 `unittest`）
- **全量验收与印章**：`python3 scripts/verify.py`（支持 `--skip-ruff` / `--json-out <path>`；核查工作区干净与 `HEAD^{tree}` 不变、在 `LC_ALL=C LANG=C python3 -W error` 下运行全量测试与文档零残留检查，并写入 `verify-pass-tree` 印章）
- **单文件测试速查**：`python3 -W error -m unittest tests.<module> -v`
- **Paseo 隔离实机验收**：`python3 scripts/run_paseo_live.py`（单层 `bwrap` 隔离，不挂宿主 `$HOME`，支持 `--provider` / `--dry-run`）
- **本地 Hooks 与 Wiki**：
  - 安装双钩子：`python3 scripts/install_hooks.py`（配置 `core.hooksPath=scripts/git-hooks`）
  - 更新/校验 Wiki 索引：`python3 scripts/wiki_index.py --write` / `python3 scripts/wiki_index.py --check`
  - 文档零残留门禁：`python3 scripts/check_pr_docs.py`（纯方案分支显式传 `--allow-draft-rfc`）

## 不可编码红线

- **零外部运行时依赖**：`factory/` 与 `scripts/` 严禁引入 Python 3.10+ 标准库以外的任何第三方包（`ARCH-002`）。
- **外部 CLI 严格隔离**：全库仅 `factory/scm/github.py` 允许调用 `gh`（`ARCH-004`），仅 `factory/runner/paseo.py` 允许调用 `paseo`（`ARCH-005`）。
- **密钥与工作区红线**：严禁读取、打印或提交 `.env*`（仅放行显式非敏感模板如 `.env.example`）、`.config.json`、`CLAUDE.md`、`*.pem`/`*.key`、`.factory/`、`.worktrees/`（`ARCH-007`）。
- **提交与印章红线**：后台阶段 Agent 严禁自行 `git commit` 或 `git push`；统一由 `factory/git_ops.py` 执行确定性追加提交（`commit_changes`）、`verify-pass-tree` 印章核验与推送（仅 `MERGING_REBASE` 路径使用 `--force-with-lease`）。
- **棘轮基线红线**：`tests/arch/ratchet-baseline.json` 零豁免起步（单文件上限 500 行、逃生舱上限 0），放宽任何守卫阈值前**必须先征得人工同意**。
- **紧凑 CLI 输出**：所有 `factory.cli` 子命令 stdout 仅输出紧凑 JSON（`<= 30` 行），详细命令日志统一落盘至 `<run_dir>/logs/`。
- **约定式提交**：type/scope 英文、摘要简洁清晰，PR 标题遵循约定式提交格式以适配 GitHub Squash 合入。

## 关键文档索引

- `docs/wiki/ui-evidence.md`：业务仓定向 UI 验收、补拍与批准清单发布
- `docs/wiki/index.md`：项目唯一常青知识库目录（架构分层守卫、验证与 CI 门禁）
- `config/repos.example.json`：跨仓默认配置模板（可复制到 `~/.config/software-factory/repos.json`）
- `README.md`：项目安装、配置与常用命令速览
