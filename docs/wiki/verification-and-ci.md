---
title: 本地验证、双钩子与 CI 门禁
category: 工程与门禁
summary: check.py / verify.py 验证体系、verify-pass-tree 印章、Git 双钩子、3 分钟 CI 预算、Paseo 隔离验收与 ACP 夹具、回调送达与分端导航核验、工作树创建凭证与恢复检查
---

# 本地验证、双钩子与 CI 门禁

## 1. 统一本地验证入口（纯 Python 3.10+ 标准库）

所有工程脚本集中在 `scripts/`，遵循风险分级验证（详见 [AGENTS.md](../../AGENTS.md)）：

- **秒级内循环 `python3 scripts/check.py`**（支持 `--guards-only` / `--tests-only` / `--skip-ruff`）：
  1. `py_compile` 扫描 `factory/`、`scripts/`、`tests/`；
  2. 若本机安装了 `ruff` 则执行 `ruff check factory scripts tests`（未安装时本地提示跳过，`verify.py` 默认强制校验，除非显式传 `--skip-ruff`）；
  3. 在 `python3 -W error` 下运行架构守卫（`tests/arch/test_architecture_guards.py`）与门禁脚本自检（`tests/test_scripts_gates.py`）；
  4. 运行工作区 Wiki 健康检查（`scripts/check_pr_docs.py --wiki-only`）；
  5. 运行全量 `unittest` 套件。
- **全量验收与印章 `python3 scripts/verify.py`**（支持 `--skip-ruff` / `--skip-docs-gate` / `--json-out <path>`）：
  1. 记录起始工作区干净状态与 `HEAD^{tree}`；
  2. 执行 `scripts/check.py --guards-only`（未传 `--skip-ruff` 时启用 `--require-ruff`）；
  3. 在 `LC_ALL=C LANG=C python3 -W error` 严格环境下运行全量测试；
  4. 执行 `scripts/check_pr_docs.py --head HEAD` 零残留门禁；
  5. 全部通过且工作区干净无漂移时，将当前树 SHA 写入 `git rev-parse --git-path verify-pass-tree`。

## 2. 本地双钩子纪律

执行 `python3 scripts/install_hooks.py` 将 `core.hooksPath` 指向 `scripts/git-hooks`：

- **`pre-commit`（秒级拦截）**：
  - 阻断暂存 `.env*`（放行 `*.example` / `*.sample`）、`.config.json`、`CLAUDE.md`、`*.pem`/`*.key`、`__pycache__/`、`*.pyc`、`.factory/`、`.worktrees/`。
  - 按暂存改动范围增量触发：`factory/`、`skills/`、`config/`、`tests/arch/` → `py_compile` + 可选 `ruff` + `test_architecture_guards`；`scripts/`、`.github/workflows/`、`tests/test_scripts_gates.py` → 可选 `ruff` + `test_scripts_gates`；`docs/` → `check_pr_docs.py --wiki-only`。
- **`pre-push`（PR 准入防线）**：
  - 校验文档零残留（特性分支允许 `--allow-draft-rfc`，推送 `main` 严禁放行）；
  - 命中高风险路径（`factory/*`、`scripts/*`、`config/*`、`tests/arch/*`、`tests/test_scripts_gates.py`、`.github/workflows/*`、`skills/*/SKILL.md`、`pyproject.toml`）时强校验 `verify-pass-tree == local_sha^{tree}`（紧急逃生 `SKIP_VERIFY_GUARD=1`）。

## 3. CI 3 分钟预算与 LLM Wiki 范式

Python 3.12 和 3.10 各自并行运行五个分片。两者都由 `scripts/ci_shard.py` 发现完整测试集，按模块分配到 origin、cleanup、engine、queue，其余模块自动进入 other。发现错误或空分片均失败。3.12 按分片上传 `verify-summary-<shard>`，检查时须核对全部分片。单个分片不签发全量印章，本地仍执行 `python3 scripts/verify.py`。

分支保护依赖两个固定名称 `Full Verify & Evidence Artifact (Python 3.12)` 和 `Python 3.10 Compatibility`。各自的汇总作业通过 `needs` 等待对应矩阵结束，使用 `always()` 在上游失败时也执行，只有矩阵结果为 `success` 才放行。调整分片时保留这两个名称和依赖关系。

- **CI 约束（`.github/workflows/ci.yml` + `.github/workflows/pr-title.yml`）**：`ci.yml` 的 6 个 Job 定义（`architecture-and-skill-guards`、`docs-and-wiki`、`core-tests`、`python-310-compat`、`core-tests-required`、`python-310-compat-required`）与独立的 `pr-title.yml`（监听 `pull_request` 含 `edited`，避免编辑 PR 标题/正文取消在途 CI）全部锁定 `runs-on: ubuntu-24.04` 与 `timeout-minutes: 3`。
- **扁平 LLM Wiki 纪律**：`docs/wiki/` 保持扁平单层、无 `log.md`、无集中式 `## 变更日志` / `## Changelog` 小节、仅允许 `title`/`category`/`summary` 三键 frontmatter；`docs/wiki/index.md` 唯一由 `python3 scripts/wiki_index.py --write` 生成并通过 `--check` 校验。

## 4. 宿主机定期死进程巡检（可选 `watchdog` 集成）

如需在宿主机重启或极端异常后自动发现并熔断失联任务，可将零 LLM 的 `factory.cli watchdog --all` 接入宿主机定时器（幂等安全，安装前建议先运行 `watchdog --all --dry-run` 预演）：

- **受版本管理的 systemd 用户级单元（推荐）**：仓内直接提供 [software-factory-watchdog.service](../../scripts/systemd/software-factory-watchdog.service) 与 [software-factory-watchdog.timer](../../scripts/systemd/software-factory-watchdog.timer)（默认 `OnStartupSec=2min` + `OnUnitActiveSec=5min`、`AccuracySec=1min`）。完整安装与拷贝步骤、自定义路径（drop-in）、`--all --dry-run` 安装前核查、退出码 `0` 时核对日志 JSON `errors` 字段、卸载方式及用户管理器未启动/无人登录不保证运行等限制，均详见 [scripts/systemd/README.md](../../scripts/systemd/README.md)。
- **非 systemd 环境可选 `cron` 方案**（切勿与 systemd timer 同时启用，避免并发重复触发）：

```text
# cron 示例（每 5 分钟巡检全部已注册仓库）
*/5 * * * * PYTHONPATH=~/code/software-factory python3 -m factory.cli watchdog --all >/dev/null 2>&1
```

## Paseo 工作区隔离验收

先运行 `python3 -W error -m unittest tests.test_paseo_dispatch tests.test_paseo_cleanup -v`。在 provider 锁等待期间撤销工作区时，应确认实际启动次数为零。若首次启动后原 token 在重试取锁前出现，启动总次数应为一次，只有证据唯一且一致时才续接。中止前在临时工作树放入被 Git 忽略的草稿，首次清理及重试都应保留草稿，分别核对工作区已归档和 Git 目录仍存在。仅检查终态或异常码无法发现重复派单与误删。

用临时 Git 工作树分别为已跟踪文件设置 `assume-unchanged` 和 `skip-worktree`，再写入草稿。分别测试直接中止和先锁定工作树中止、解锁后重试。核对草稿内容与索引标记未变，状态为 `ABORTED`、`archived`，且 `PASEO_GIT_FAILED` 附有索引检查提示。

另在临时仓库检查 Git 工作树归属。冻结后、首次运行前，手动在预期路径创建同分支工作树。再用独立用例在暂停期间移走工厂工作树，将原工作树切到分离 HEAD，在原路径以原分支创建另一棵干净工作树。记录替换前后的 `git rev-parse --absolute-git-dir`。路径、分支与 HEAD 一致仍不足以证明归属。验收时应确认未向未获授权的工作树派单，中止及清理重试均保留该目录。若目录消失，即使返回 `done` 也判为失败。

归属回归要分开检查每个操作的副作用。恢复时执行 `resume` 后继续执行 `run`，比较派发事件增量。清理时分别在首次中止前、归档失败后重试前以及进入 Git 管理锁时替换目录，独立核对归档记录、原树和替换树。归档前已发生替换时应阻止归档，不能只检查 Git 删除是否被拦截。另在 setup 失败后分别保留原树和换入同分支新树，检查只有创建证据仍匹配的原树能继续执行 setup。

核查创建凭证时，在临时仓库分别移走运行目录中的 `worktree-owner.json` 和 Git 管理目录中的对应随机标记。每次仅移走其中一项，保留原件，核实恢复和清理都不会自动补录证据。对照组保持两项完整，在原树重试 setup 并核对凭证未变化。对旧任务单独核验原 Agent 的续接，不能用新版任务删除凭证来模拟旧状态。

运行 `python3 -W error -m unittest tests.test_worktree_ownership -v` 检查 Git 工作树归属。该离线套件使用真实临时 Git 仓库与模拟 provider，覆盖管理目录名复用、重试查询 Agent 清单时换树、`resume --reverify` 入口和旧版非 Paseo 恢复。它不启动真实 Paseo daemon，实机验收另按下列步骤执行。

默认离线运行 `python3 -W error -m unittest tests.test_paseo_workspace_integration -v`，实机用例跳过。不得将跳过、模拟、帮助输出或离线门禁计为实机通过。需要单层 `bwrap` 隔离一键执行实机套件时，可直接运行 `python3 scripts/run_paseo_live.py`（将整棵当前工作树只读挂载至 `/workspace`——测试进程可读工作树内文件，请使用不含生产配置的独立干净检出——不挂宿主 `$HOME`、独立网络回环并自动清理临时目录）。升级前在一次性 Linux 系统中准备 Paseo CLI 与 daemon 0.23.0、Git 和专用测试 provider。仅使用可信测试 PATH，provider 须能在空 HOME 下无交互执行 shell 命令并写入临时 run 的结果目录。不得挂载生产目录或复制用户凭据。以下环境声明须与真实隔离条件一致：

```bash
export FACTORY_PASEO_SANDBOX=disposable
export FACTORY_PASEO_TEST_PROVIDER='<隔离环境中可用的 provider ID>'
FACTORY_PASEO_INTEGRATION=1 python3 -W error -m unittest tests.test_paseo_workspace_integration -v
```

使用本地 ACP 夹具时，只在隔离环境内设置上述变量。握手成功只表明协议可用。带父代理的阶段提示可能附有 `paseo-message`，夹具应完整匹配命令及消息格式，核对来源与本次运行的发起身份、正文长度和初始目录。仍须独立读取 daemon 的 `ParentAgentId` 和收件端用户消息，并由实际进程执行 `pwd -P`。保存各次脱敏输出与退出码，区分专用 ACP、真实 Codex 和客户端的证据。

另测同一测试 daemon 的 home 规范路径和指向该目录的软链接。先通过两个入口核对同一测试项目 ID，预热两侧 CLI 能力探测，再并发绑定两个同名 run。既要核对两个工作区 ID，也要检查显示标题不同。空项目清单下还应独立统计主仓注册请求次数，最终项目数为一不能证明只请求了一次。

每组新建临时 HOME、PASEO_HOME、回环端点、队列和锁，清除继承的连接和会话变量。适配器启动专用实例，核对 home、PID、监听地址、版本、空清单与 provider 后才创建测试项目。指定 provider 初始处于 `loading` 时每秒再查询一次，最多共查 10 次。仅 `available` 放行，缺失或其他状态立即失败。只关闭本次确认启动的实例。条件不符即失败，实例身份不明时销毁一次性系统，不操作生产 daemon。

在空目标清单和已有自定义项目两组中，核对主仓项目增量分别为 1 和 0。保留对照工作区，两个同名 run 具有不同标题和 ID。逐阶段比对 Agent 的 `pwd -P`、本轮标识、inspect、清单及状态。记录暂停、熔断、排队、恢复时的可见集合，再确认 A 合入仅余 B，B 监督中止后增量为空。阶段提示、暂停事件、SCM 合入与监督子进程负载由夹具提供，真实适配器及监督中止回调参与验收。将脱敏结果存入运行目录的 `paseo-integration.md` 和 `logs/`，注明版本、基线、各阶段 ID、目录、回调对象及未验证项。新版本需重新核对参数、回执和清单字段再更新验收版本，无法确认兼容时停止派发。

### 跨仓管理、回调与客户端验收

先离线运行 `python3 -W error -m unittest tests.test_management_docs tests.test_overview tests.test_execution_probe tests.test_navigation tests.test_progress_dispatch tests.test_stage_archive tests.test_paseo_workspace_integration.IsolationTests -v`。在真实临时 Git 树和进程中复核锁等待、PID 复用、恢复与换树。单独记录模拟 provider 的覆盖范围。按上文的隔离步骤运行全组 LiveTests，缺少可销毁环境、专用 provider、原生父关系或收件端证据时标记 `needs_human` 并写明缺项。

1. 从隔离的 home_repo 会话初始化两个项目的同名任务，包含同仓并发。分别核对默认总览、显式项目和历史范围、项目注册请求次数、自定义项目名称、工作区及各阶段完整 ID、原生 `ParentAgentId` 和实际 `pwd -P`。对照默认通知、改绑、关闭三种选择。查看各收件端原始用户消息，比对发送次数、内容和未收到的任务，排除助手复述或伪造消息。
2. 通过引擎和真实发送线程验证进度，核对结果及后继状态先于阶段归档落盘，比较归档前后的成员清单、阶段回执、暂停现场与终态重试。再独立核验跨会话恢复、队列接力、返工、进程强杀与重启后的绑定、实际启动和发送次数。专用 provider 与真实 Codex 结果分列，不读取或修改 Codex 数据库。
3. 手机、桌面分别记录系统与客户端版本、同一隔离 daemon 身份。先用隔离测试消息，再用正式渲染复测代理及工作区入口、原生跨区导航和返回原会话。逐次核对目标完整 ID、对象失效、错误实例、长标题、双表、首屏与 1500 字符尾注。只有分端实测通过且运行时能核对适用条件才允许启用对应入口。缺端、无法返回、身份不明或失效时维持文本定位，不把另一端的结果外推。
4. 仅在本次运行目录保存 `acceptance.md`、`paseo-integration.md` 与脱敏日志。逐项标明时间、版本、树、命令、夹具、预期、观察、证据路径以及通过、失败、阻塞或未测。离线、真实 Git 和进程、隔离 daemon、真实 Codex、手机和桌面分列。能力修改后重跑受影响的测试和全量门禁。
