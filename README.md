# software-factory

跨仓自主化后台软件工厂编排内核（零外部运行时依赖，Python 3.10+ 标准库）。

## 定位与核心架构

`software-factory` 将“前台对话冻结设计”与“后台确定性多阶段交付”彻底解耦：

- **前台冻结**：与人类对齐需求并冻结 `design.md` 与 `intake.json`，一键脱手交给后台。
- **后台顶层编排**：按 16 个活跃态（含 `QUEUED`）+ 4 个挂起/终态的确定性状态机运行，每个 LLM 阶段通过可插拔 `AgentRunner`（默认本机 `Paseo`）拉起全新顶层 Agent 会话，上下文物理清零且支持嵌套派发 Superpowers 与 `code-swarm-review`（CSR）子代理。
- **跨仓 DAG 队列、阶段感知并发（Plan B+）与零守护进程接力**：支持 `--after <run_id>` 声明前置依赖、全局并发权重配额（`max_concurrent_runs=4`）、同规范仓库双并发（`max_concurrent_runs_per_repo=2`）、全局重验证槽上限（`max_concurrent_verifications=2`）、验证前同仓合入等待（`pre_verify_merge_wait_sec=60`）、同仓 `MERGING` 严格单并发串行、并发组互斥（如 `heavy-web`）、前置 `MERGED` 后自动 `git pull --ff-only` 与退出自动接力拉起。
- **工程防线闭环**：内置工作区依赖引导、确定性追加提交（主干由 GitHub Squash + CI PR 标题校验兜底）、`verify-pass-tree` 印章、UI 截图 `gist_git` 证据上传、CSR 两阶段收敛与 6 项 fail-closed 合入终检。

核心包 `factory/` 采用 L0–L4 五层单向 DAG，详见 [AGENTS.md](./AGENTS.md) 与 [docs/wiki/index.md](./docs/wiki/index.md)。

## 快速开始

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

#### 阶段感知并发配置、升级与仓库标识边界

- **默认队列配置（`defaults.queue`）**：`max_concurrent_runs: 4`、`max_concurrent_runs_per_repo: 2`、`max_concurrent_verifications: 2`、`pre_verify_merge_wait_sec: 60`；`traceboard` 与 `winwin` 的 `heavy-web` 并发组互斥保持不变。
- **显式旧配置保留**：若用户配置 `~/.config/software-factory/repos.json` 已显式声明 `max_concurrent_runs: 2` 等旧值，三层合并会原样保留、不会静默覆写；如需回退旧版单仓串行语义，只需显式配置 `max_concurrent_runs: 2` 与 `max_concurrent_runs_per_repo: 1`。
- **升级检查清单**：启用新版阶段并发策略前，先排空（drain）正在运行的旧版 worker，再更新配置并投递新任务，避免新旧并发策略混跑。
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
PYTHONPATH=~/code/software-factory python3 -m factory.cli watchdog --all
PYTHONPATH=~/code/software-factory python3 -m factory.cli watchdog --all --dry-run
```

- 可选宿主机定时巡检（用户级 systemd 定时器）：参见 [scripts/systemd/software-factory-watchdog.service](./scripts/systemd/software-factory-watchdog.service)、[scripts/systemd/software-factory-watchdog.timer](./scripts/systemd/software-factory-watchdog.timer) 与安装排障手册 [scripts/systemd/README.md](./scripts/systemd/README.md)。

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
