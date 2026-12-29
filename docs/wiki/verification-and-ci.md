---
title: 本地验证、双钩子与 CI 门禁
category: 工程与门禁
summary: check.py / verify.py 验证体系、verify-pass-tree 印章、Git 双钩子与 3 分钟 CI 预算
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

- **CI 约束（`.github/workflows/ci.yml` + `.github/workflows/pr-title.yml`）**：`ci.yml` 的 4 个并行 Job（`architecture-and-skill-guards`、`docs-and-wiki`、`core-tests`、`python-310-compat`）与独立的 `pr-title.yml`（监听 `pull_request` 含 `edited`，避免编辑 PR 标题/正文取消在途 CI）全部锁定 `runs-on: ubuntu-24.04` 与 `timeout-minutes: 3`。
- **扁平 LLM Wiki 纪律**：`docs/wiki/` 保持扁平单层、无 `log.md`、无集中式 `## 变更日志` / `## Changelog` 小节、仅允许 `title`/`category`/`summary` 三键 frontmatter；`docs/wiki/index.md` 唯一由 `python3 scripts/wiki_index.py --write` 生成并通过 `--check` 校验。

## 4. 宿主机定期死进程巡检（可选 `watchdog` 集成）

如需在宿主机重启或极端异常后自动发现并熔断失联任务，可将零 LLM 的 `factory.cli watchdog --all` 接入宿主机定时器（幂等安全，可随时通过 `--dry-run` 预演）：

```text
# cron 示例（每 5 分钟巡检全部已注册仓库）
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

启用 systemd --user 定时器后可通过 `systemctl --user enable --now software-factory-watchdog.timer` 生效。
