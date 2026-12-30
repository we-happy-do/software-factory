---
title: Runner、SCM 适配与 Superpowers / CSR 嵌入
category: 集成与适配
summary: PaseoRunner 双步防重派、GitHubAdapter 与 gist_git 证据上传、Superpowers/CSR 无头契约与多仓配置合并
---

# Runner、SCM 适配与 Superpowers / CSR 嵌入

## 1. 顶层会话隔离与 `PaseoRunner` 双步防重派

`factory/runner/base.py`（L0）定义 `AgentRunner` Protocol（`launch` / `wait` / `inspect` / `logs` / `stop` / `archive`），通过 `factory/runner/__init__.py`（L3）注册工厂解耦宿主实现；全库仅 `factory/runner/paseo.py` 允许调用 `paseo` CLI（`ARCH-005`），其纯 JSON 解析、启动错误抽取与重试判定、锁文件名归一化及配置校验辅助拆分为 L3 `factory/runner/paseo_helpers.py`（零 `paseo` CLI、`subprocess` 与 `fcntl` 调用）。

此外，`PaseoRunner` 提供异步消息发送能力 `send_message(agent_id, message, *, behavior="queue")`（底层调用 `paseo send <agent_id> --behavior <behavior> --no-wait --prompt <message>`，超时 15 秒；为保持既有 `@runtime_checkable` fake 兼容，不扩展 L0 `AgentRunner` Protocol，由调用点通过 `callable(getattr(runner, "send_message", None))` 防护），用于后台引擎向前台发起会话推送 `[factory-notify]` 进度回调。

后台引擎（`factory/engine.py`）对每个需要 LLM 的阶段执行**双步防重派协议**：

1. **崩溃续接检查**：若 `state.active_agent` 已登记同一 `(stage, substep, round_num)` 的 `agent_id`，先调 `paseo inspect <agent_id> --json`——仍在运行则衔接 `paseo wait`，已结束则直接校验 `result_path`，绝不重复派单，也不会重新调用 `PaseoRunner.launch()`。
2. **先持久化再等待**：新阶段由 `FactoryEngine._dispatch_stage_agent` 将 `RunState.origin_agent_id` 通过 `AgentLaunchSpec.origin_agent_id` 传入 `PaseoRunner.launch()`，调用 `paseo run --no-wait --provider <p> [--model <m>] [--mode <mode>] --cwd <worktree> --title "[factory:<repo>] <stage> r<N>" --label factory_run=<run_id> --label factory_stage=<stage> --label factory_round=<N> --json -- <prompt>`，立刻将返回的 `agent_id` 与 `result_path` 原子落盘至 `state.json`，再执行 `paseo wait <agent_id> --timeout <effective_timeout_sec> --json`（其中 `<effective_timeout_sec>` 优先取阶段级 `stage_overrides.<stage>.timeout_sec`，未设置或显式置 `null` 时回退全局 `stage_timeout_sec`）。
3. **超时、缺产出与故障兜底**：
   - 超时自动 `paseo stop <agent_id>` 并抓取 `paseo logs --tail 40` 落盘，熔断至 `ESCALATED (STAGE_TIMEOUT)`；
   - 会话结束但未写出合法 `result.json`（或未通过阶段 Schema 校验）时抓尾段日志并转 `ESCALATED (INVALID_STAGE_OUTPUT)`；
   - Paseo Daemon 不可达或返回畸形 JSON 时抛出 `RunnerError` 转 `ESCALATED (RUNNER_UNAVAILABLE)`。

**阶段会话归档**。默认开启 `defaults.runner.archive_agent_on_done`，适用于所有 Paseo Provider。引擎在阶段结果校验通过且下一状态落盘后，尝试归档本阶段的 Agent。超时、输出无效、验收失败退回返工、进入 `WAITING_HUMAN` 或 `ESCALATED` 时保留当前会话。归档失败不阻断后续阶段。该选项不追溯处理历史会话。要保留全部阶段会话，可在用户配置中将 `defaults.runner.archive_agent_on_done` 设为 `false`，也可在单仓的 `runner` 中覆盖。旧配置中显式设置的 `false` 仍然生效。

**Provider 冷启动叶子锁与有限瞬态重试（`PaseoRunner.launch()`）**：

- **按目标三元组隔离的严格叶子锁**：`PaseoRunner.launch()` 在校验 `AgentLaunchSpec` 通过后（非法 spec 直接短路上报 `INVALID_LAUNCH_SPEC`，不建锁目录与锁文件），通过 `_provider_launch_lock` 对每次 `paseo run --no-wait` 按 `(host/PASEO_HOST, home/PASEO_HOME, provider)` 串行加排他 `fcntl.flock(LOCK_EX)`（由 `provider_launch_lock_filename` 生成经大小写/空白/尾部斜杠归一化的 SHA-256 锁文件名；锁目录优先级为 `launch_lock_dir` > 环境变量 `FACTORY_PASEO_LOCK_DIR` > `~/.config/software-factory/locks`，可通过 `launch_lock_enabled=False` 关闭）。该锁遵循严格偏序 `worker.lock` -> `provider-launch.lock`，**仅在单次 `subprocess.run(cmd, timeout=60)` 期间持有**，并在 `finally` 中立即解锁并关闭文件描述符——绝不在退避 `sleep_fn`、JSON 解析或 `wait()` 期间持锁，也不在锁内再获取其他锁；建目录或加锁遇 `OSError` 时以 `RunnerError(code="RUNNER_UNAVAILABLE")` 零重试快速失败。
- **独立子进程启动环境与发起会话归属隔离（`build_paseo_launch_env`）**：`PaseoRunner.launch()` 在进入重试循环前调用 `factory/runner/paseo_helpers.py` 的 `build_paseo_launch_env(base_env, origin_agent_id)`（传入 `os.environ` 与 `spec.origin_agent_id`），在不修改全局 `os.environ` 的前提下构造每次启动独立的子进程 `env` 副本：始终剥离 `PASEO_WORKSPACE_ID`（防止回退绑定到派发进程工作区）；当 `origin_agent_id` 去除首尾空白后非空时设置 `PASEO_AGENT_ID` 为该规范化值，当其为未绑定（`None` 或纯空白）时显式移除 `PASEO_AGENT_ID`，确保绝不继承派发进程自身的环境变量；同时保留 `PASEO_HOST`、`PASEO_HOME` 等连接配置。有限重试直接复用同一份隔离 `launch_env`；若 Paseo Daemon 无法解析 `origin_agent_id` 而返回非零失败，最终按 `RunnerError(code="RUNNER_UNAVAILABLE")` 干净失败，绝不回退至派发进程环境；既有 `active_agent` 续接仅走 `inspect`/`wait`，不会重新启动。
- **有限短退避重试**：默认 `launch_max_retries=2`（`DEFAULT_LAUNCH_MAX_RETRIES`）、`launch_retry_delays=(2.0, 5.0)`（`DEFAULT_LAUNCH_RETRY_DELAYS`，由 `factory/runner/paseo_helpers.py` 的 `normalize_launch_retry_params` 校验）。仅当非零退出码返回可确定的 `AGENT_CREATE_FAILED` 错误码（由 `extract_paseo_error_info` 从 `stderr`/`stdout` 抽取并经 `is_retryable_launch_failure` 判定）且不含永久性配置、认证、路径或连接错误标记时，才在释放锁后按短退避重试。
- **严禁重试的不变量（Fail-Fast）**：以下场景一律不重试并立即抛 `RunnerError(code="RUNNER_UNAVAILABLE")`：`subprocess.TimeoutExpired`（服务端是否已创建会话状态未知，重试会制造孤儿 Agent）、`OSError`、Daemon 不可达（如 `ECONNREFUSED` / `ENOENT` / `not running` / `cannot connect`）、含永久性标记的 `AGENT_CREATE_FAILED`（未知或非法 provider/model/mode/thinking、鉴权失败、`cwd` 不存在等），以及 `rc == 0` 但 stdout 为空、JSON 畸形或缺少 `agent_id`。

## 2. Superpowers 与 CSR 无头阶段契约

`factory/context_pack.py`（L2 纯函数）为每个阶段渲染紧凑且受 `brief_max_bytes`（默认 12000 字节）硬上限约束的 `<run_dir>/prompts/<stage>-r<N>-brief.md`：

| 阶段键 | 默认绑定技能（可在 `stage_skills` 覆盖） | 核心职责与无头覆盖约束 |
| :--- | :--- | :--- |
| `planning` | `writing-plans` | 读冻结 `design.md`、`AGENTS.md` 与 `docs/wiki/`，产出 `plan.md` / `plan.json` 与常规 `commit_message`；禁止询问执行方式 |
| `implementing` | `subagent-driven-development`, `test-driven-development` | 顶层会话按计划自由派发子代理 TDD 实施并跑 `check`；禁 `git commit`/`git push`/`finishing-a-development-branch` |
| `verifying_audit` | `verification-before-completion` | 按 `risk_tier` 深度完成验收、沉淀 `docs/wiki/` 与 `wiki:index`，输出 `commit_message`；禁擅改棘轮与提交 |
| `verifying_visual` | `verification-before-completion` | 只读巡检 `1280x800` / `1920x1080` PNG 截图布局与交互态；禁改代码，缺陷写 `status: "failed"` |
| `reviewing` | `csr-swarm-review` | 顶层会话运行 CSR 图增强两阶段审查，输出 `csr_run_dir`、`final_json_path`、`publish_json_path` |
| `resolving` | `csr-pr-comment-resolver`, `receiving-code-review`, `test-driven-development` | 受 `csr.auto_resolve`（默认 `true`）控制：为 `true` 时授权无头全自主分诊（`autonomous_triage=true`），跳过 Step 2 人工确认停顿并保留审计分诊报告落盘与 `P0`/需求歧义 `needs_human` 安全阀；为 `false` 时回退半自动人工确认（需确认写 `status: "needs_human"`）；仅在工作区改码并可填 `csr_post_push_resolve` |
| `local_fixing` / `ci_fixing` | `systematic-debugging`, `verification-before-completion` | 消费本地验证或 CI 失败日志尾部定位根因、补回归测试并本地复现；禁提交推送 |

**CSR 策略完全解耦**：`factory/csr_bridge.py`（L2）只对 `preflight.json` 与 `final.json` 执行严格 fail-closed 校验（核对 `head_sha`、`score_result.merge_allowed` 与 `open_blocking_fps`）并解析 `RESOLVING` 结果状态（`resolved` / `dismissed_only` / `needs_human` / `no_actionable_changes`）；`IntakeSpec.overrides` 支持按次覆盖 `provider`、`csr_review_skill`、`csr_resolve_skill`、`csr_auto_resolve` 与 `merge_method`。

## 3. `GitHubAdapter` 与 `gist_git` 二进制证据上传

`factory/scm/base.py`（L0）定义 `SCMAdapter` Protocol；全库仅 `factory/scm/github.py`（L3）允许调用 `gh` CLI（`ARCH-004`）：

- **幂等 PR 打开与更新**：`create_or_update_pr` 先经 `find_open_pr(head_branch)` 查询已有打开 PR，存在则 `gh pr edit` 更新标题与正文，否则 `gh pr create`，彻底消除崩溃重试时的重复创建错误。
- **CI 聚合与失败日志抓取**：`get_ci_status` 先校验远端 `headRefOid` 与目标 `head_sha` 匹配，汇总 `statusCheckRollup`，对失败的 GitHub Actions 运行自动执行 `gh run view <run_id> --log-failed` 并截断尾段回传。
- **`gist_git` 二进制 PNG 上传**：首次上传先用 `gh gist create` 创建 secret 占位 Gist 并立即将 `ui_evidence_gist_id` 落盘，随后委托 L1 `git_ops.push_files_to_gist_repo` 在临时目录 clone、拷贝 PNG、commit 并 push（`finally` 必清理临时目录；失败时经 `EvidenceUploadError.gist_id` 保留已建 Gist 供重试），生成固定 commit SHA 的 `raw` URL 嵌入 PR 正文；`REVERIFYING` 重拍截图时复用同一 Gist 刷新。私有仓默认 `ui_evidence: null`。

## 4. 外循环输入契约、三层配置合并与工作区引导

- **`IntakeSpec v1` 外循环解耦契约**：落盘于 `<target_repo>/.factory/runs/<run-id>/intake.json`（`schema_version: 1`），通过 `source.type`（`conversation` / `github_issue` / `scheduled_audit` / `custom`，首期唯一生产源为 `conversation`）将需求提出方与执行内核彻底解耦；`overrides` 支持按次覆盖 `provider`、`csr_review_skill`、`csr_resolve_skill`、`csr_auto_resolve` 与 `merge_method`。
- **三层深度合并与严格配置校验（`factory/repo_registry.py`）**：`config/repos.example.json`（参见 [repos.example.json](../../config/repos.example.json)）→ 用户配置 `~/.config/software-factory/repos.json`（或 `--config`）→ 目标仓可选 `.factory/repo.json`。模板默认配置中：`default_thinking` 为 `"medium"`、`provider_modes.codex` 为 `"auto-review"`、`stage_timeout_sec` 为 `1800`、`stage_overrides.planning` 默认覆盖为 `{"thinking": "high"}`、`stage_overrides.implementing` 默认覆盖为 `{"timeout_sec": 5400}`（其余阶段覆盖为空对象 `{}`），且 `defaults.csr.max_review_rounds` 为 `3`、`defaults.csr.auto_resolve` 默认为 `true`（经三层合并扁平化为 `RepoConfig.csr_auto_resolve` 布尔值）。超时优先级遵循**阶段级覆盖优先于全局默认值**：仅修改全局 `stage_timeout_sec` 不会覆盖单阶段 `stage_overrides.<stage>.timeout_sec`（例如仅调高全局值时 `implementing` 仍保持模板 `5400`）；更高层（用户配置或仓级 `.factory/repo.json`）显式声明的阶段级值继续优先覆盖模板；若要在更高层清除某阶段的专属超时并回退至合并后的全局 `stage_timeout_sec`，需显式设置 `stage_overrides.<stage>.timeout_sec: null`。加载阶段通过 L0 `RunnerConfig.validate()` 严格校验 `default_thinking`、`default_model`、`provider_modes`（要求不含空白的 mode ID，拒绝如 `"Full Access"` 的展示名）、`stage_overrides`（含非空白阶段键、字符串类型的 `provider`/`model`/`thinking`、不含空白的 mode ID `mode` 与正整数或 `null` 的 `timeout_sec`，拒绝 `0`、负数、`bool`、浮点、非整数及空白串）及 `stage_timeout_sec`（正整数，拒绝 `0`、负数、`bool` 及非整数），任意层出现非法配置均立即以 `ConfigError` 拦截。
- **跨仓队列**　`defaults.queue.max_concurrent_runs` 默认总权重 6，`weight` 默认 1，空载允许单个超重任务启动。默认 `max_concurrent_runs_per_repo=2` 可按仓覆盖，同规范仓合入上限 1。`auto_pull_on_merge` 默认开启，仅对干净默认分支主仓执行 `git pull --ff-only`。队列目录优先级为 `FACTORY_QUEUE_DIR` > `defaults.queue.state_dir` > 非默认 `--config` 同级 `.factory-queue` > `~/.config/software-factory/queue`。
  - `max_concurrent_verifications`（全局验证槽默认 2）、`pre_verify_merge_wait_sec`（初验前等同仓合入默认 60 秒，0 关闭）和 `group_policies` 仅允许在 `defaults.queue` 设置。仓条目和仓级 `.factory/repo.json` 即使声明相同值也触发 `ConfigError`。缩容时仍统计旧 worker 占用的高位验证槽。
  - 注册仓或未注册路径仓只需设置 `queue.concurrency_group`。未分组默认为 `null`。`heavy-web` 默认 `operation`，其他命名组默认 `run`。前者仅在工厂执行每条 `workspace_setup`、`commands.verify`（含复验与重试）、`commands.ui_evidence` 时共享一个名额，后者全程独占。Agent 自行运行的命令不受操作锁限制。
  - Linux 下，按操作加锁的命令由独立保护进程持锁。worker 被强杀或包装脚本提前退出时，保护进程终止并回收留在原命令进程组的后代，再释放锁。主动创建新会话或脱离原组的进程不受此保护，非 Linux 平台不保证回收全部同组后代。
  - `queue status` 的 `queued[].blocking_reason` 解释待派发的 `QUEUED`，已派发任务的 `phase_wait` 显示等待的组或验证槽、操作及持有者。
  - 升级或回退前先排空旧 worker，同一队列目录的所有入口统一切换版本和全局策略。显式上限 2 或 4 继续生效，删除旧上限或显式设为 6 才会放宽。回退 B+ 可合并 `{"defaults":{"queue":{"max_concurrent_runs":4,"group_policies":{"heavy-web":"run"}}}}`。
  - **规范仓库标识边界（Canonical Repo Identity）**：同仓并发配额与同仓串行 `MERGING` 锁按规范化 Git `--git-common-dir` 聚合识别，覆盖同一本地 clone 下的全部 worktree、符号链接与配置别名（别名间若有效 `max_concurrent_runs_per_repo`、`weight` 或 `concurrency_group` 冲突，调度器以 `REPO_CONFIG_CONFLICT` 拒绝；无法解析仓库标识时强制降级单并发且合入锁 fail-closed）。**同一远端仓库的不同独立本地 clone 或不同宿主机之间不共享同仓配额与合入锁**。
- **异步回调事件配置与 `origin_agent_id` / `caller_agent_id` 捕获及保留**：
  - `notifications.paseo_events` 经三层合并映射为 `RepoConfig.paseo_notify_events`，默认 `["WAITING_HUMAN", "ESCALATED", "MERGED", "HEARTBEAT"]`，可选追加 `"PR_OPENED"`，设为 `[]` 可显式关闭全部回调；校验层强制要求列表元素属于合法大写事件集合（`VALID_PASEO_NOTIFY_EVENTS`），`null`、非列表、非字符串、小写或未知事件名均抛 `ConfigError`。由于三层合并对列表按整表覆盖，**已有显式 `paseo_events` 列表的用户配置或仓级 `.factory/repo.json` 会原样覆盖默认列表**（若列表中缺少 `"HEARTBEAT"` 则不会发送心跳）；旧配置如需启用心跳，需手工将 `"HEARTBEAT"` 追加至 `paseo_events`：

```json
{
  "defaults": {
    "notifications": {
      "paseo_events": ["WAITING_HUMAN", "ESCALATED", "MERGED", "HEARTBEAT"],
      "heartbeat_interval_sec": 300
    }
  }
}
```

  - `notifications.heartbeat_interval_sec` 经三层合并映射为 `RepoConfig.heartbeat_interval_sec`，默认 `300` 秒，设为 `0` 可关闭长阶段心跳；校验层强制要求非负整数，拒绝负数、布尔值与非整数（含 `null`、浮点、字符串），违反时以 `ConfigError` 拦截。**该心跳仅表示后台内核仍在等待当前阶段完成，不推断 Agent 正在取得进展，仅供知悉、不可据此自动操作，且不承诺移动端保活。**
  - `factory.cli init` 独立捕获去除首尾空白的环境变量 `PASEO_AGENT_ID` 写入 `RunState.origin_agent_id`（纯空白视作 `None`），并默认将 `RunState.caller_agent_id` 初始化为 `origin_agent_id`；`--notify-agent <id>`（空白串 fail-closed 报 `INVALID_ARGUMENTS`）与 `--no-notify-agent` 仅覆盖或禁用 `caller_agent_id`，绝不修改 `origin_agent_id`。`factory.cli resume` 默认**保留**既有 `caller_agent_id`（包含 `None` 禁用态），不再从当前恢复者的 `PASEO_AGENT_ID` 自动刷新；`--notify-agent` / `--no-notify-agent` 同样仅修改或清除 `caller_agent_id`，`origin_agent_id` 全程不可变。旧版缺失 `origin_agent_id` 或 `caller_agent_id` 的 `state.json` 兼容加载为 `None`（绝不从 `caller_agent_id` 推断填充 `origin_agent_id`）。
- **安全引导、外部工作区边界与零污染**：
  - `WORKSPACE_READY` 默认在 `<target_repo>/.worktrees/factory-<run-id>` 建隔离 worktree，若本机存在 `sync-repo-skills.sh` 自动同步技能，并按序执行目标仓声明的 `workspace_setup`（如 `npm ci --prefer-offline`）；若 `init` 显式传 `--use-existing-worktree <path>`（干净非默认分支）则复用并在合入或中止后保留该外部目录，仅自动清理工厂自建临时 worktree。
  - `command_env_template_files` 仅允许加载非敏感模板（如 `.env.example`），内核严格拦截命中 `forbidden_path_globs` 或路径穿越的凭据文件。
  - **子进程 `PYTHONPATH` 隔离**：L1 `cmd_runner.clean_subprocess_env`（复用于 `git_ops` 与目标仓命令执行）在调用目标仓外部命令前自动剥离 `PYTHONPATH` 中指向 `software-factory` 仓库的条目（若剥离后为空则移除该键），防止工厂模块污染目标仓脚本与测试环境；后台守护进程自举 `_spawn_detached_worker` 则显式保留 `PYTHONPATH`。
  - `factory/store.py` 自动将 `.factory/` 写入目标仓 `<git-common-dir>/info/exclude` 的受管区块，保证 `git status` 干净。
- **环境诊断与前台入口**：`python3 -m factory.cli doctor` 统一检查 `python`、`git`、`config`、`gh_auth`（启用 `ui_evidence` 时按当前活跃账号校验 `gist` scope 并探测 `gist.github.com` 的 `git credential fill` 就绪度）、`paseo_daemon`、`paseo_config`（由 L3 `PaseoRunner.check_runner_configs` 对照 `paseo provider ls --json` 与 `paseo provider models <provider> --json` 交叉校验配置中的 provider、model、mode ID 与 thinking 选项；优先读取结构化 `modeIds`/`modes[].id`，对展示名清单归一化为合法 slug/alias mode ID 并执行大小写精确匹配，且对无 mode 支持的 provider 拦截显式 mode 配置）与 `csr_home`；前台对话操作规程见 [factory-deliver Skill](../../skills/factory-deliver/SKILL.md) 与 [状态机、预算熔断与合入终检](./state-machine-and-gates.md)。
