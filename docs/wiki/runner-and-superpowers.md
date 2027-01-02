---
title: Runner、SCM 适配与 Superpowers / CSR 嵌入
category: 集成与适配
summary: 会话总览与项目视图、文本定位、Paseo 主仓归组、工作区绑定、派发核验与故障续接、GitHubAdapter 与 gh --attach 原生附件、Superpowers/CSR 无头契约与多仓配置合并
---

# Runner、SCM 适配与 Superpowers / CSR 嵌入

## 1. 顶层会话隔离与 `PaseoRunner` 双步防重派

`factory/runner/base.py`（L0）定义 `AgentRunner` Protocol（`launch` / `wait` / `inspect` / `logs` / `stop` / `archive`），通过 `factory/runner/__init__.py`（L3）注册工厂解耦宿主实现；全库仅 `factory/runner/paseo.py` 允许调用 `paseo` CLI（`ARCH-005`），其纯 JSON 解析、启动错误抽取与重试判定、锁文件名归一化及配置校验辅助拆分为 L3 `factory/runner/paseo_helpers.py`（零 `paseo` CLI、`subprocess` 与 `fcntl` 调用）。

此外，`PaseoRunner` 提供异步消息发送能力 `send_message(agent_id, message, *, behavior="queue")`（底层调用 `paseo send <agent_id> --behavior <behavior> --no-wait --prompt <message>`，超时 15 秒；为保持既有 `@runtime_checkable` fake 兼容，不扩展 L0 `AgentRunner` Protocol，由调用点通过 `callable(getattr(runner, "send_message", None))` 防护），用于后台引擎向绑定的回调会话推送 `[factory-notify]` 进度回调。

### 主仓项目与工作区

`engine_workspace.py` 核验主仓规范路径、Git 共同目录、worktree 与特性分支。新 Paseo run 首派在 worker 锁内按 daemon 和主仓跨进程加登记锁，不同 provider 和同一主仓的路径别名共用登记锁。登记锁与未决标记共用解析软链接后的 daemon home，取锁后再次核对，独立 home 和不同 host 分开。持久化绑定仍使用原选择器的键，恢复时须沿用原入口并复核项目、工作区与工作树状态。只按主仓路径匹配项目，保留自定义名，独立 clone 各自注册。项目创建前写未决标记，失败后先查清单。以明确项目 ID、local 隔离、worktree 路径与可见模式创建专属工作区。Paseo 0.23.0 接受 `--isolation local` 后可将 Git worktree 标为 `worktree`，主仓仍为 `local`。短标题折叠空白后取前 32 个字符，加「🏭 」前缀，冲突时追加从 6 位起的短标识。

自建工作树统一落在 `<repo>/.worktrees/factory-<run_id>`，setup 失败可在原树重试；外部 `--use-existing-worktree` 仅校验路径与非基线分支且绝不自动删除。阶段正常完成且开启 `archive_agent_on_done` 时，`engine_dispatch.py` 直接 best-effort 调用 `runner.archive(agent_id)`（跳过发起与回调会话），失败仅记录日志、绝不阻断状态推进。

先持久化创建意图，再保存回执，复查清单后才绑定。0.23.0 工作区清单只显示项目名称时，须有明确的创建项目 ID、工作区回执与主仓项目证据，且显示名唯一一致。名称不能单独证明归属。无回执、已有同路径对象或 daemon 变化时停止，不自动重建。阶段、队列接力和重启沿用绑定。每个 Runner 实例只复用同一 CLI 和 daemon 目标的成功能力探测，失败不缓存，项目、工作区与成员清单仍实时查询。旧状态无绑定时只续接原 Agent，不归档旧会话或推断工作区，下一次新派发仍须完成绑定。非 Paseo runner 沿用原协议。

### 派发与恢复

后台引擎（`factory/engine_dispatch.py`）对每个需要 LLM 的阶段执行**双步防重派协议**：

1. **崩溃续接检查**：已绑定的 run 先核对 Git 路径、分支、daemon、项目和工作区回执，再从全局清单按派发 token 唯一匹配会话。转存 `active_agent` 时保留原 token，续接时还须核对完整 Agent ID。若旧版已绑定记录缺少 token，先按完整 ID 找到原会话，确认当前标签全局唯一且其余证据一致后补存。核对阶段、轮次、标签、工作区、cwd 和 inspect 后，运行中则继续等待，已结束则再次按令牌与完整 ID 对账，核对清单、inspect、后台计数与待处理权限后读取原结果。明确的结构化配置拒绝仅在完整清单确认令牌缺席后清除派发意图。缺少唯一证据时保留现场。旧 run 无绑定但有活跃会话时只检查原 Agent，不补派。
2. **先持久化再等待**：新阶段由 `FactoryEngine._dispatch_stage_agent` 将 `RunState.origin_agent_id` 通过 `AgentLaunchSpec.origin_agent_id` 传入 `PaseoRunner.launch()`，调用 `paseo run --no-wait --provider <p> [--model <m>] [--mode <mode>] --workspace <workspace_id> --title "[factory:<repo>] <stage> r<N>" --label factory_run=<run_id> --label factory_stage=<stage> --label factory_round=<N> --label factory_dispatch=<token> --json -- <prompt>`，调用前先写入带唯一 token、阶段、轮次与结果路径的 `pending_dispatch`，收到启动回执后核对全局清单与 inspect，唯一匹配才转存 `active_agent` 至 `state.json`，再执行 `paseo wait <agent_id> --timeout <effective_timeout_sec> --json`（其中 `<effective_timeout_sec>` 优先取阶段级 `stage_overrides.<stage>.timeout_sec`，未设置或显式置 `null` 时回退全局 `stage_timeout_sec`）。
3. **超时、缺产出与故障兜底**：
   - 超时先核验归属，再尝试停止并确认状态。确认停止后记录日志并报 `STAGE_TIMEOUT`。无法确认停止时保留活跃引用并报 `PASEO_DISPATCH_UNCERTAIN`。
   - 会话结束但未写出合法 `result.json`（或未通过阶段 Schema 校验）时抓尾段日志并转 `ESCALATED (INVALID_STAGE_OUTPUT)`；
   - 启动结果不明时按 token、完整 Agent ID、工作区、标签与 cwd 续接，证据不足以 `PASEO_DISPATCH_UNCERTAIN` 熔断，保留现场。

**Provider 冷启动叶子锁与有限瞬态重试（`PaseoRunner.launch()`）**：

- **按目标三元组隔离的严格叶子锁**：`PaseoRunner.launch()` 在校验 `AgentLaunchSpec` 通过后（非法 spec 直接短路上报 `INVALID_LAUNCH_SPEC`，不建锁目录与锁文件），通过 `_provider_launch_lock` 对每次 `paseo run --no-wait` 按 `(host/PASEO_HOST, home/PASEO_HOME, provider)` 串行加排他 `fcntl.flock(LOCK_EX)`（由 `provider_launch_lock_filename` 生成经大小写/空白/尾部斜杠归一化的 SHA-256 锁文件名；锁目录优先级为 `launch_lock_dir` > 环境变量 `FACTORY_PASEO_LOCK_DIR` > `~/.config/software-factory/locks`，可通过 `launch_lock_enabled=False` 关闭）。该锁遵循严格偏序 `worker.lock` -> `provider-launch.lock`，每次取得 provider 锁后先只读复核绑定；重试时再查派发 token，唯一命中则退出启动路径并核验该 Agent，多条命中或清单不可读则暂停。允许启动时在同一把锁内执行单次 `paseo run`。释放锁后处理启动回执、退避与等待。锁内不获取登记锁或其他工厂锁；建目录或加锁遇 `OSError` 时以 `RunnerError(code="RUNNER_UNAVAILABLE")` 零重试快速失败。
- **独立子进程启动环境与发起会话归属隔离（`build_paseo_launch_env`）**：`PaseoRunner.launch()` 在进入重试循环前调用 `factory/runner/paseo_helpers.py` 的 `build_paseo_launch_env(base_env, origin_agent_id)`（传入 `os.environ` 与 `spec.origin_agent_id`），在不修改全局 `os.environ` 的前提下构造每次启动独立的子进程 `env` 副本：始终剥离 `PASEO_WORKSPACE_ID`（防止回退绑定到派发进程工作区）；当 `origin_agent_id` 去除首尾空白后非空时设置 `PASEO_AGENT_ID` 为该规范化值，当其为未绑定（`None` 或纯空白）时显式移除 `PASEO_AGENT_ID`，确保绝不继承派发进程自身的环境变量；同时保留 `PASEO_HOST`、`PASEO_HOME` 等连接配置。有限重试直接复用同一份隔离 `launch_env`；若 Paseo Daemon 无法解析 `origin_agent_id` 而返回非零失败，最终按 `RunnerError(code="RUNNER_UNAVAILABLE")` 干净失败，绝不回退至派发进程环境；既有 `active_agent` 续接仅走 `inspect`/`wait`，不会重新启动。
- **有限短退避重试**：默认 `launch_max_retries=2`（`DEFAULT_LAUNCH_MAX_RETRIES`）、`launch_retry_delays=(2.0, 5.0)`（`DEFAULT_LAUNCH_RETRY_DELAYS`，由 `factory/runner/paseo_helpers.py` 的 `normalize_launch_retry_params` 校验）。仅当非零退出码返回可确定的 `AGENT_CREATE_FAILED` 错误码（由 `extract_paseo_error_info` 从 `stderr`/`stdout` 抽取并经 `is_retryable_launch_failure` 判定）且不含永久性配置、认证、路径或连接错误标记时，才在释放锁后按短退避重试。
- **严禁重试的不变量（Fail-Fast）**：以下场景一律不重试并立即抛 `RunnerError(code="RUNNER_UNAVAILABLE")`：`subprocess.TimeoutExpired`（服务端是否已创建会话状态未知，重试会制造孤儿 Agent）、`OSError`、Daemon 不可达（如 `ECONNREFUSED` / `ENOENT` / `not running` / `cannot connect`）、含永久性标记的 `AGENT_CREATE_FAILED`（未知或非法 provider/model/mode/thinking、鉴权失败、`cwd` 不存在等），以及 `rc == 0` 但 stdout 为空、JSON 畸形或缺少 `agent_id`。

## 2. Superpowers 与 CSR 无头阶段契约

`factory/context_pack.py`（L2 纯函数）为每个阶段渲染紧凑且受 `brief_max_bytes`（默认 12000 字节）硬上限约束的 `<run_dir>/prompts/<stage>-r<N>-brief.md`：

| 阶段键 | 默认绑定技能（可在 `stage_skills` 覆盖） | 核心职责与无头覆盖约束 |
| :--- | :--- | :--- |
| `implementing` | `test-driven-development` | 顶层会话按冻结设计自主决定是否先用 `writing-plans` 拆步，遵循 TDD 与刚刚好原则完成代码、单测、按需同步 `docs/wiki/` 并跑 `check`；失败在 `dev_fix_rounds` 内自动返工；禁 `git commit`/`git push`/`finishing-a-development-branch` |
| `verifying_visual` | `verification-before-completion` | 初复验共用，遵循目标仓 `AGENTS.md` 与验证规范按影响面复用仓内工具按需取证、逐张查看并将本次相关 PNG 交付至运行目录，保持工作区干净，见[轻量化 UI 验收](./ui-evidence.md) |
| `reviewing` | `csr-swarm-review` | 顶层会话调用 `code-swarm-review preflight --intent-file <design.md>` 注入冻结设计稿并运行 CSR 图增强两阶段审查，输出 `csr_run_dir`、`final_json_path`、`publish_json_path`；确需人工决策时可返回 `status: "needs_human"` 转入 `WAITING_HUMAN` |
| `resolving` | `csr-pr-comment-resolver`, `receiving-code-review`, `test-driven-development` | 受 `csr.auto_resolve`（默认 `true`）控制：按上游技能用 `fetch-comments --pr <ref> --repo-root <root>` 拉取评论并依据本轮审查结果筛选阻塞项（保持原 `item_id` 与后续分诊文件一致），需要驳回阻塞 `P1`/`P2` 时按需调用 `dismiss-comments` 发送显式 `dismiss <ID>: <reason>`（零表情反应；`P0` 不可单方面驳回）；为 `true` 时授权无头全自主分诊（`autonomous_triage=true`），跳过 Step 2 人工确认停顿并保留审计分诊报告落盘与 `P0`/需求歧义 `needs_human` 安全阀；为 `false` 时回退半自动人工确认（需确认写 `status: "needs_human"`）；仅在工作区改码并可填 `csr_post_push_resolve` |
| `local_fixing` / `ci_fixing` | `systematic-debugging`, `verification-before-completion` | 消费本地验证或 CI 失败日志尾部定位根因、补回归测试并本地复现；禁提交推送 |

**CSR 策略完全解耦**：`factory/csr_bridge.py`（L2）只对 `preflight.json` 与 `final.json` 执行严格 fail-closed 校验（核对 `head_sha`、`score_result.merge_allowed` 与 `open_blocking_fps`）并解析 `RESOLVING` 结果状态（`resolved` / `dismissed_only` / `needs_human` / `no_actionable_changes`）；`IntakeSpec.overrides` 支持按次覆盖 `provider`、`csr_review_skill`、`csr_resolve_skill`、`csr_auto_resolve` 与 `merge_method`。

## 3. `GitHubAdapter` 与 `gh --attach` 原生附件上传

`factory/scm/base.py`（L0）定义 `SCMAdapter` Protocol；全库仅 `factory/scm/github.py`（L3）允许调用 `gh` CLI（`ARCH-004`）：

- **幂等 PR 打开与更新**：`create_or_update_pr` 先经 `find_open_pr(head_branch)` 查询已有打开 PR，存在则 `gh pr edit` 更新标题与正文，否则 `gh pr create`，彻底消除崩溃重试时的重复创建错误。
- **CI 聚合与失败日志抓取**：`get_ci_status` 先校验远端 `headRefOid` 与目标 `head_sha` 匹配，再汇总 `statusCheckRollup`。CheckRun 按工作流和检查名分组，StatusContext 按上下文分组，每组只统计最新结果。依次取完成、开始或创建时间比较，时间相同或均缺失时取列表中靠后的一条。最新结果为取消时仍判失败。即使已上报检查全部成功，`mergeStateStatus` 为 `BLOCKED` 或 `UNKNOWN` 时仍等待。遇到 `BLOCKED` 时按目标分支生效的规则集列出尚未上报的必需检查名称。规则不可读、审批未完成或同名检查的来源不匹配时，仍以 GitHub 的阻塞状态为准。对失败的 GitHub Actions 运行自动执行 `gh run view <run_id> --log-failed` 并截断尾段回传。
- **`gh --attach` 原生私密附件上传**：`create_or_update_pr(..., attachments=...)` 支持为 `gh pr create` / `gh pr edit` 追加重复 `--attach <path>`，由 GitHub 原生将正文中的本地图片 Markdown 引用原地替换为受仓库权限保护的附件 URL（`https://github.com/user-attachments/assets/...`）。带附件回读校验验证 PR 仍为 `OPEN`、分支与 `HEAD` 匹配、目标区块标记完整且无残留本地文件路径占位。自定义 SCM 适配器需支持首次发布时的 `create_only`、重试与复验时的 `expected_pr` 及可选的 `attachments` 关键字参数。

## 4. 外循环输入契约、三层配置合并与工作区引导

- **`IntakeSpec v1` 外循环解耦契约**：落盘于 `<target_repo>/.factory/runs/<run-id>/intake.json`（`schema_version: 1`），通过 `source.type`（`conversation` / `github_issue` / `scheduled_audit` / `custom`，首期唯一生产源为 `conversation`）将需求提出方与执行内核彻底解耦；`overrides` 支持按次覆盖 `provider`、`csr_review_skill`、`csr_resolve_skill`、`csr_auto_resolve` 与 `merge_method`。
- **三层深度合并与严格配置校验（`factory/repo_registry.py`）**：`config/repos.example.json`（参见 [repos.example.json](../../config/repos.example.json)）→ 用户配置 `~/.config/software-factory/repos.json`（或 `--config`）→ 目标仓可选 `.factory/repo.json`。模板默认配置中：`default_thinking` 为 `"medium"`、`provider_modes.codex` 为 `"auto-review"`、`models` 预留 `flash` / `pro` / `cross_validation` 三档空对象 `{}`、`stage_timeout_sec` 为 `1800`、`stage_overrides.implementing` 默认覆盖为 `{"timeout_sec": 5400}`（其余阶段覆盖为空对象 `{}`），且 `defaults.csr.max_review_rounds` 为 `2`、`defaults.csr.auto_resolve` 默认为 `true`（经三层合并扁平化为 `RepoConfig.csr_auto_resolve` 布尔值）。
  - **手绘白板主题**　`defaults.whiteboard.theme` 可选 `dark`（默认深炭灰）或 `light`（暖白）。三层配置合并为 `RepoConfig.whiteboard_theme`，加载配置和 `doctor` 时均校验主题。绘图时优先遵循当前对话的明确要求，其次读取用户配置中的默认主题。
  - **三档模型配置与迁移（`defaults.runner.models`）**：推荐按职责集中配置三档（每档按需声明 `provider`、`model`、`thinking`），分别映射到六阶段：`flash` → `local_fixing` / `ci_fixing`、`pro` → `implementing` / `resolving`、`cross_validation` → `verifying_visual` / `reviewing`。派发与 `doctor` 共用 L0 `RunnerConfig.resolve_stage()` 解析逻辑，按字段优先级依次取**显式阶段覆盖 `stage_overrides.<stage>` > 档位 `models.<role>` > 旧全局默认 `default_*`**；同时完整保留单次 `IntakeSpec.overrides.provider` 覆盖、`provider_modes`（按最终生效 `provider` 匹配）、阶段独立超时与末轮思考强度提升。未配置 `models` 的旧配置行为完全不变。常规迁移只需在 `~/.config/software-factory/repos.json` 中维护三档并按需保留阶段超时，例如：

```json
{
  "defaults": {
    "runner": {
      "default_provider": "better-paseo-antigravity",
      "default_model": null,
      "default_thinking": "medium",
      "provider_modes": {
        "better-paseo-antigravity": "auto",
        "codex": "auto-review"
      },
      "models": {
        "flash": { "provider": "better-paseo-antigravity", "model": "gemini-helium" },
        "pro": { "provider": "better-paseo-antigravity", "model": "gemini-4-neon" },
        "cross_validation": { "provider": "codex", "model": "gpt-6.3-astra" }
      },
      "stage_overrides": {
        "implementing": { "timeout_sec": 5400 },
        "reviewing": { "timeout_sec": 3600 }
      },
      "stage_timeout_sec": 1800
    }
  }
}
```

  - **超时优先级与严格校验**：超时优先级遵循**阶段级覆盖优先于全局默认值**：仅修改全局 `stage_timeout_sec` 不会覆盖单阶段 `stage_overrides.<stage>.timeout_sec`（例如仅调高全局值时 `implementing` 仍保持模板 `5400`）；更高层（用户配置或仓级 `.factory/repo.json`）显式声明的阶段级值继续优先覆盖模板；若要在更高层清除某阶段的专属超时并回退至合并后的全局 `stage_timeout_sec`，需显式设置 `stage_overrides.<stage>.timeout_sec: null`。加载阶段通过 L0 `RunnerConfig.validate()` 严格校验 `default_thinking`、`default_model`、`provider_modes`（要求不含空白的 mode ID，拒绝如 `"Full Access"` 的展示名）、`models`（仅允许 `flash`/`pro`/`cross_validation` 三档及 `provider`/`model`/`thinking` 非空字符串或 `null`）、`stage_overrides`（含非空白阶段键、字符串类型的 `provider`/`model`/`thinking`、不含空白的 mode ID `mode` 与正整数或 `null` 的 `timeout_sec`，拒绝 `0`、负数、`bool`、浮点、非整数及空白串）及 `stage_timeout_sec`（正整数，拒绝 `0`、负数、`bool` 及非整数），任意层出现非法配置均立即以 `ConfigError` 拦截。
- **跨仓队列与合入后收尾**　`defaults.queue.max_concurrent_runs` 默认总权重 6，`weight` 默认 1，空载允许单个超重任务启动。默认 `max_concurrent_runs_per_repo=2` 可按仓覆盖，同规范仓 `MERGING` 串行上限 1。`auto_pull_on_merge` 默认开启，在 `MERGED` 后写报告与发回调前仅对干净默认分支主仓执行 `git pull --ff-only`；对称于 `workspace_setup`，支持三层合并的可选 `post_merge_commands`（默认 `[]`，每项为非空字符串 argv 列表，单条默认超时 300s，在主仓根目录执行并落盘 `logs/post-merge-cmd-<idx>.log`；当 `auto_pull_on_merge=true` 且主干拉取未成功时自动顺延标记为 `skipped`，不回滚 `MERGED`）以及可选字符串 `post_merge_prompt`（默认 `""`，支持三层合并与字符串类型校验；非空时持久化至 `state.post_merge["prompt"]` 并在 `delivery-report.md` 渲染与 `MERGED` 回调提示，供前台 `factory-deliver` 结合本次改动对照核查，不影响 `overall == "ok"` 也不触发后台 AI 会话）。队列目录优先级为 `FACTORY_QUEUE_DIR` > `defaults.queue.state_dir` > 非默认 `--config` 同级 `.factory-queue` > `~/.config/software-factory/queue`。
  - 注册仓或未注册路径仓可设置 `queue.concurrency_group`（未分组默认为 `null`），同组任务在调度层全程互斥（`CONCURRENCY_GROUP_BUSY`）。历史 `repos.json` 中的旧并发字段（如 `max_concurrent_verifications`、`pre_verify_merge_wait_sec`、`group_policies`）自动宽容忽略。
  - `queue status` 的 `queued[].blocking_reason` 解释待派发的 `QUEUED` 阻塞原因。
  - **规范仓库标识边界（Canonical Repo Identity）**：同仓并发配额与同仓串行 `MERGING` 锁按规范化 Git `--git-common-dir` 聚合识别，覆盖同一本地 clone 下的全部 worktree 与符号链接（无法解析仓库标识时强制降级单并发且合入锁 fail-closed）。**同一远端仓库的不同独立本地 clone 或不同宿主机之间不共享同仓配额与合入锁**。
  - **Git 远端网络瞬态重试**：`repo_identity.fetch_and_check_base_included`、`git_ops` 的远端 `fetch`/非删除 `push`、验证前与清理时的 `ls-remote --heads` 探测及 `queue_store.fast_forward_main_repo` 统一经 `run_git_network_with_retry` 在瞬态 TLS/EOF/连接错误或超时时做最多 2 次短退避重试（默认 `1s`/`2s`），非网络错误（如鉴权失败、`non-fast-forward`）立即失败不重试。
### 会话总览与项目视图

`overview` 只读枚举已登记主仓。默认按发起会话精确过滤，缺少身份时提示指定 `--repo` 或 `--all`，不猜测项目。指定项目或全局查询需用户明确要求。`--pending` 查看待处理任务，`--history` 包括历史，`--budgets` 列出四项额度。发起会话保持不变，改绑和关闭只影响收件人。同名任务以项目和运行目录区分。

配置 `notifications.management_mode` 支持 `conversation` 和 `project`。前者是新任务默认值，消息先列主体，后者先列项目工作区定位。旧状态没有该字段时按项目展示。顶层 `management_mode` 在同一层配置中优先。阶段归档独立配置 `runner.archive_agent_on_done`，默认为 `false`。初始化可用 `--management-mode`、`--archive-agent-on-done` 或 `--no-archive-agent-on-done` 覆盖，旧任务未保存归档选项时使用恢复时生效的仓库配置。恢复前请核对归档开关，升级后启用归档也会影响旧任务的后续阶段。切换视图不迁移任务。

查看 `status --run` 的 `execution`（`actor`、`action`、`agent_id`）与 `navigation.location`。通过 `navigation.location` 文本定位核对项目、工作区、阶段与代理 ID；不拼接未实测客户端快捷链接，也不以展示文本代替人工授权。

总览与 `status --run` 展示的动作和文本定位均仅由持久化 `RunState`（与队列阻塞原因）纯函数推导，详情查询不会为了刷新定位而启动 daemon，展示内容也不能作为后台进程或代理仍实时存活的证明。

升级或回退前暂停新任务接入和自动接力，排空在途任务、队列与通知，逐项核对暂停任务及待清理现场。有未决派发、未确认的归档或仍需原版本恢复的任务时，保留原版本处理这些任务，禁止新旧 worker 共写。保存原配置，按[隔离验收规程](./verification-and-ci.md)验证目标版本。仅需恢复原展示时给新任务选择 `project` 并关闭阶段归档。回退程序时恢复兼容配置，保留新版记录，不删除字段或伪造旧状态。

### Paseo 关键步骤回调与配置迁移

普通进度与 `PR_OPENED` 由每次运行独立的发送线程依序投递。阶段推进不等网络，单次发送仍有 15 秒超时。退出主循环时最多等待 1 秒排空队列。排空超时后丢弃未开始的消息，并终止该线程的本地 Paseo 发送进程组，包括包装脚本和同组子进程。单次发送超时也会终止整组。启动中的进程必须先登记再执行发送，取消无需等待启动完成。普通发送复用命令守卫监视 worker 独占的管道，worker 被强杀时管道关闭，守卫会终止本地发送进程组。包装脚本提前退出时也会清理同组子进程。随后按订阅单独尝试 `WAITING_HUMAN`、`ESCALATED` 或 `MERGED` 回调。已被远端接收的请求无法撤回，外部服务的送达顺序和自定义 Runner 的在途调用不受本地取消控制。

`notifications.paseo_events` 默认订阅 `WAITING_HUMAN`、`ESCALATED`、`MERGED` 和 `PROGRESS`，可选订阅 `PR_OPENED`。显式白名单整表覆盖，`[]` 关闭全部回调，列表无 `PROGRESS` 或 `HEARTBEAT` 时维持进度静默。旧白名单的 `HEARTBEAT` 在 `notifications.heartbeat_interval_sec` 大于零时兼容映射为关键步骤进度。旧间隔设为 `0` 时，只有沿用旧 `HEARTBEAT` 订阅（未显式订阅 `PROGRESS`）或未配置显式白名单的旧配置继续按此设置保持进度静默。需要启用进度时，在显式白名单加入 `PROGRESS`，或把原有 `HEARTBEAT` 改为 `PROGRESS`，并保留想接收的其他事件。`PROGRESS` 独立于旧间隔。升级保留用户配置原文，旧间隔只为迁移读取，Paseo 定时推送已取消。

例如，以下用户配置在旧间隔为零时显式启用关键步骤进度，并保留默认的暂停、熔断与合入事件。

```json
{
  "defaults": {
    "notifications": {
      "paseo_events": ["WAITING_HUMAN", "ESCALATED", "MERGED", "PROGRESS"],
      "heartbeat_interval_sec": 0
    }
  }
}
```

默认模板见 [repos.example.json](../../config/repos.example.json)。事件名须属于 `VALID_PASEO_NOTIFY_EVENTS`；旧间隔须为非负整数，布尔值和其他类型均触发 `ConfigError`。`notifications.sync_caller_title`（默认 `true`；非布尔值触发 `ConfigError`）控制 Paseo 工作区标题单图标状态前缀的尽力而为同步：通过 `list_agents` 解析 `caller_agent_id` 所属工作区并按最早 `createdAt`（优先未归档，同值按 ID 稳定决胜）确认首个页签，仅由首签驱动且跳过 `background=True` 或缺失工作区；跨已注册仓聚合该 `caller_agent_id` 的已执行受管 run，维护四类受管前缀（`🚨 ` `ESCALATED`、`⏸️ ` `WAITING_HUMAN`、`🔄 ` 运行/排队态、`✅ ` `MERGED`）——存在运行/排队态时忽略早于最早活跃任务创建时间的历史告警、仅对同批次告警按 `🚨 ` > `⏸️ ` > `🔄 ` 排序，无活跃任务时取最近更新的已执行任务（`MERGED` 转 `✅ `、`ABORTED` 或无已执行任务时剥离前缀）；按 `workspace_id` 加排他文件锁，实时经 `list_workspaces` 读取最新标题并仅剥离固定受管前缀以保留用户改名，跳过无变更更新后调用 `paseo workspace rename <workspace_id> <title> --json`，异常仅记入 `<run_dir>/logs/notify.log` 且绝不影响交付结果。

- `origin_agent_id`（不可变发起归属）与 `caller_agent_id`（可选回调目标）的捕获、保留与覆写规则见 [状态机、预算熔断与合入终检](./state-machine-and-gates.md#5-resume-语义与并发安全)。

前台以简体中文只读汇报，按 `status --run` 的 `progress.summary`、`progress.tables` 与 `progress.limits_source` 同口径原样展示两张表：进度表 `| 环节 | 当前进展 |` 与四项额度表 `| 轮次额度 | 已用 / 有效上限 |`（固定列全 `开发返工`、`审查返工`、`本地修复`、`CI 修复`，含零消耗项与人工追加，人工追加为 0 时隐藏该行，受 1500 字符限制）。关键步骤通知覆盖持久化状态转换，`WAITING_HUMAN`/`ESCALATED` 须先只读核查证据再等人工决策，`PROGRESS`/`PR_OPENED`/`MERGED` 汇报后无需拍板；故障不改交付结果，日志见 `<run_dir>/logs/notify.log`。完整开 PR 前/后双表样例、认领去重与轮次计算细节见 [状态机、预算熔断与合入终检](./state-machine-and-gates.md#6-交付熔断报告与-paseo-异步回调通知)。变基只记入进度表。沿用审查时，变基后复验通过即进入远端 CI。

### 工作区引导与环境诊断

- **安全引导、外部工作区边界与零污染**：
  - `WORKSPACE_READY` 默认在 `<target_repo>/.worktrees/factory-<run-id>` 建隔离 worktree，若本机存在 `sync-repo-skills.sh` 自动同步技能，并按序执行目标仓声明的 `workspace_setup`（如 `npm ci --prefer-offline`）；若 `init` 显式传 `--use-existing-worktree <path>`（干净非默认分支）则复用并在合入或中止后保留该外部目录，仅自动清理工厂自建临时 worktree。
  - `command_env_template_files` 仅允许加载非敏感模板（如 `.env.example`），内核严格拦截命中 `forbidden_path_globs` 或路径穿越的凭据文件。
  - **子进程 `PYTHONPATH` 隔离**：L1 `cmd_runner.clean_subprocess_env`（复用于 `git_ops` 与目标仓命令执行）在调用目标仓外部命令前自动剥离 `PYTHONPATH` 中指向 `software-factory` 仓库的条目（若剥离后为空则移除该键），防止工厂模块污染目标仓脚本与测试环境；后台守护进程自举 `_spawn_detached_worker` 则显式保留 `PYTHONPATH`。
  - `factory/store.py` 逐项检查 `.factory/`、`.csr/` 与 `.worktrees/`。若外部规则已忽略全部三个目录，则跳过写入。否则将三条规则写入目标仓 `<git-common-dir>/info/exclude` 的受管区块，无需修改目标仓的 `.gitignore`。
  - 脱离运行的监督进程和工作进程以运行目录为工作目录，Paseo 通知和归档命令使用用户主目录，避免清理 worktree 后丢失当前目录。
- **环境诊断与前台入口**：`python3 -m factory.cli doctor` 统一检查 `python`、`git`、`config`、`gh_auth`（校验 `gh auth status` 登录就绪）、`paseo_daemon`、`paseo_config`（由 L3 `PaseoRunner.check_runner_configs` 对照 `paseo provider ls --json` 与 `paseo provider models <provider> --json` 交叉校验配置中的 provider、model、mode ID 与 thinking 选项；优先读取结构化 `modeIds`/`modes[].id`，对展示名清单归一化为合法 slug/alias mode ID 并执行大小写精确匹配，且对无 mode 支持的 provider 拦截显式 mode 配置）与 `csr_home`；前台对话操作规程见 [factory-deliver Skill](../../skills/factory-deliver/SKILL.md) 与 [状态机、预算熔断与合入终检](./state-machine-and-gates.md)。
