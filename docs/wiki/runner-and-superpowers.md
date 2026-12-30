---
title: Runner、SCM 适配与 Superpowers / CSR 嵌入
category: 集成与适配
summary: 会话总览与项目视图、文本定位、Paseo 主仓归组、工作区绑定、派发核验与故障续接、GitHubAdapter 与 gist_git 证据上传、Superpowers/CSR 无头契约与多仓配置合并
---

# Runner、SCM 适配与 Superpowers / CSR 嵌入

## 1. 顶层会话隔离与 `PaseoRunner` 双步防重派

`factory/runner/base.py`（L0）定义 `AgentRunner` Protocol（`launch` / `wait` / `inspect` / `logs` / `stop` / `archive`），通过 `factory/runner/__init__.py`（L3）注册工厂解耦宿主实现；全库仅 `factory/runner/paseo.py` 允许调用 `paseo` CLI（`ARCH-005`），其纯 JSON 解析、启动错误抽取与重试判定、锁文件名归一化及配置校验辅助拆分为 L3 `factory/runner/paseo_helpers.py`（零 `paseo` CLI、`subprocess` 与 `fcntl` 调用）。

此外，`PaseoRunner` 提供异步消息发送能力 `send_message(agent_id, message, *, behavior="queue")`（底层调用 `paseo send <agent_id> --behavior <behavior> --no-wait --prompt <message>`，超时 15 秒；为保持既有 `@runtime_checkable` fake 兼容，不扩展 L0 `AgentRunner` Protocol，由调用点通过 `callable(getattr(runner, "send_message", None))` 防护），用于后台引擎向绑定的回调会话推送 `[factory-notify]` 进度回调。

### 主仓项目与工作区

`engine_workspace.py` 核验主仓规范路径、Git 共同目录、worktree 与特性分支。新 Paseo run 首派在 worker 锁内按 daemon 和主仓跨进程加登记锁，不同 provider 和同一主仓的路径别名共用登记锁。登记锁与未决标记共用解析软链接后的 daemon home，取锁后再次核对，独立 home 和不同 host 分开。持久化绑定仍使用原选择器的键，恢复时须沿用原入口并复核项目、工作区与工作树凭证。不能凭路径别名接管旧绑定。升级前若存在旧别名下的未决登记，请先用原入口核查项目清单与请求结果，避免重复登记。只按主仓路径匹配项目，保留自定义名，独立 clone 各自注册。项目创建前写未决标记，失败后先查清单。以明确项目 ID、local 隔离、worktree 路径与可见模式创建专属工作区。Paseo 0.23.0 接受 `--isolation local` 后可将 Git worktree 标为 `worktree`，主仓仍为 `local`。只对已核实的独立执行目录接受这两种回传值。短标题折叠空白后取前 32 个字符，加「🏭 」前缀，冲突时追加从 6 位起的短标识。

Git 工作树和 Paseo 工作区分别证明归属。工厂在仓库管理锁内成功执行 `git worktree add` 后，先在该树专属 Git 管理目录创建随机标记，再将 run、分支、规范路径、管理目录、两处设备号和 inode 以及标记标识原子写入 `<run_dir>/worktree-owner.json`。同步技能和 setup 都在落盘后执行。每条 setup 命令都在取得操作锁后再次核验自建工作树，防止等待期间目录被替换。setup 失败可在原树重试。预先存在的同分支工作树、在原路径重建的树以及回执缺失时都禁止接管。即使 Git 复用管理目录名，随机标记仍须匹配。新自建树在 setup 完成后记录 `worktree_receipt_required`，丢失凭证后禁止继续。旧版无凭证的 Paseo 自建树仅允许无绑定的原 Agent 续接，不能新派。无绑定、无未决派发的旧版非 Paseo 任务可恢复运行。所有无凭证自建树都保留，不能自动删除。显式外部树沿用独立的路径和分支检查。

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
| `planning` | `writing-plans` | 读冻结 `design.md`、`AGENTS.md` 与 `docs/wiki/`，按 `risk_tier` 产出精简 `plan.md` / `plan.json` 与常规 `commit_message`；禁止询问执行方式 |
| `implementing` | `test-driven-development` | 顶层会话按计划遵循 TDD 与刚刚好原则完成代码、单测并跑 `check`；失败在 `dev_fix_rounds` 内自动返工；禁 `git commit`/`git push`/`finishing-a-development-branch` |
| `verifying_audit` | `verification-before-completion` | 按 `risk_tier` 深度完成验收、反过度设计检查（防粗心而非防内鬼）、按需沉淀 `docs/wiki/` 与 `wiki:index`，输出 `commit_message` 与 `ui_scope`；禁擅改棘轮与提交 |
| `verifying_visual` | `verification-before-completion` | 初复验共用只读巡检，按仓库计划检查实际 PNG 的区域、状态与可读性，返回逐图事实与逐项覆盖，见[定向协议](./ui-evidence.md) |
| `reviewing` | `csr-swarm-review` | 顶层会话运行 CSR 图增强两阶段审查，输出 `csr_run_dir`、`final_json_path`、`publish_json_path`；确需人工决策时可返回 `status: "needs_human"` 转入 `WAITING_HUMAN` |
| `resolving` | `csr-pr-comment-resolver`, `receiving-code-review`, `test-driven-development` | 受 `csr.auto_resolve`（默认 `true`）控制：为 `true` 时授权无头全自主分诊（`autonomous_triage=true`），跳过 Step 2 人工确认停顿并保留审计分诊报告落盘与 `P0`/需求歧义 `needs_human` 安全阀；为 `false` 时回退半自动人工确认（需确认写 `status: "needs_human"`）；仅在工作区改码并可填 `csr_post_push_resolve` |
| `local_fixing` / `ci_fixing` | `systematic-debugging`, `verification-before-completion` | 消费本地验证或 CI 失败日志尾部定位根因、补回归测试并本地复现；禁提交推送 |

**CSR 策略完全解耦**：`factory/csr_bridge.py`（L2）只对 `preflight.json` 与 `final.json` 执行严格 fail-closed 校验（核对 `head_sha`、`score_result.merge_allowed` 与 `open_blocking_fps`）并解析 `RESOLVING` 结果状态（`resolved` / `dismissed_only` / `needs_human` / `no_actionable_changes`）；`IntakeSpec.overrides` 支持按次覆盖 `provider`、`csr_review_skill`、`csr_resolve_skill`、`csr_auto_resolve` 与 `merge_method`。

## 3. `GitHubAdapter` 与 `gist_git` 二进制证据上传

`factory/scm/base.py`（L0）定义 `SCMAdapter` Protocol；全库仅 `factory/scm/github.py`（L3）允许调用 `gh` CLI（`ARCH-004`）：

- **幂等 PR 打开与更新**：`create_or_update_pr` 先经 `find_open_pr(head_branch)` 查询已有打开 PR，存在则 `gh pr edit` 更新标题与正文，否则 `gh pr create`，彻底消除崩溃重试时的重复创建错误。
- **CI 聚合与失败日志抓取**：`get_ci_status` 先校验远端 `headRefOid` 与目标 `head_sha` 匹配，汇总 `statusCheckRollup`。即使已上报检查全部成功，`mergeStateStatus` 为 `BLOCKED` 或 `UNKNOWN` 时仍等待。遇到 `BLOCKED` 时按目标分支生效的规则集列出尚未上报的必需检查名称。规则不可读、审批未完成或同名检查的来源不匹配时，仍以 GitHub 的阻塞状态为准。对失败的 GitHub Actions 运行自动执行 `gh run view <run_id> --log-failed` 并截断尾段回传。
- **`gist_git` 二进制 PNG 上传**：首次上传先用 `gh gist create` 创建 secret 占位 Gist 并立即将 `ui_evidence_gist_id` 落盘，随后委托 L1 `git_ops.push_files_to_gist_repo` 在临时目录 clone、拷贝 PNG、commit 并 push（`finally` 必清理临时目录；失败时经 `EvidenceUploadError.gist_id` 保留已建 Gist 供重试），生成固定 commit SHA 的 `raw` URL 嵌入 PR 正文；`REVERIFYING` 重拍截图时复用同一 Gist 刷新。仅发布批准清单中的快照。私有仓默认关闭发布。自定义 SCM 适配器需支持首次发布时的 `create_only` 及重试与复验时的 `expected_pr` 关键字参数。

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
### 会话总览与项目视图

`overview` 只读枚举已登记主仓。默认按发起会话精确过滤，缺少身份时提示指定 `--repo` 或 `--all`，不猜测项目。指定项目或全局查询需用户明确要求。`--pending` 查看待处理任务，`--history` 包括历史，`--budgets` 列出五项额度。发起会话保持不变，改绑和关闭只影响收件人。同名任务以项目和运行目录区分。

配置 `notifications.management_mode` 支持 `conversation` 和 `project`。前者是新任务默认值，消息先列主体，后者先列项目工作区定位。旧状态没有该字段时按项目展示。顶层 `management_mode` 在同一层配置中优先。阶段归档独立配置 `runner.archive_agent_on_done`，默认为 `false`。初始化可用 `--management-mode`、`--archive-agent-on-done` 或 `--no-archive-agent-on-done` 覆盖，旧任务未保存归档选项时使用恢复时生效的仓库配置。恢复前请核对归档开关，升级后启用归档也会影响旧任务的后续阶段。切换视图不迁移任务。

查看 `status --run` 的 `execution` 与 `navigation`。只有证据新鲜且与当前轮次一致时才按已确认主体汇报，`starting`、`awaiting_receipt`、`last_seen` 和 `unknown` 不代表某个代理仍在工作。原生父 ID 比对固定的发起会话。主仓项目复用、独立可见工作区、跨阶段绑定及两端快捷入口须分别核验，离线用例无法证明客户端支持。手机和桌面的代理、工作区入口均未实测放行，当前使用文本定位。通过 `navigation.location` 在原 daemon 核对项目、工作区、阶段和完整代理 ID。禁止按标题猜测对象、拼接链接或以展示结果授权控制操作。

当前 `PaseoRunner.readonly_snapshot()` 返回 `None`，详情查询不会为了刷新定位而启动 daemon。总览读取本地观测。代理和 CI 等待的观测超过 15 秒即失去时效，即使 worker 仍持锁，也只能报告上次观测或预期动作。排查空链接时，分别核对适配器能否提供只读身份快照和客户端是否通过[分端验收](./verification-and-ci.md#跨仓管理回调与客户端验收)。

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

默认模板见 [repos.example.json](../../config/repos.example.json)。事件名须属于 `VALID_PASEO_NOTIFY_EVENTS`；旧间隔须为非负整数，布尔值和其他类型均触发 `ConfigError`。

关键步骤以保存成功的状态转换为准，覆盖规划、开发、初验、建 PR 与首轮审查、整改、复审、本地修复、远端 CI 等待与修复、全量复验、变基后复验和合入。内部验证子步及准备动作会合并。长阶段等待、CI 轮询、资源等待刷新、同状态重复保存和重连同一 Agent 保持静默。已订阅的 `PR_OPENED` 与首轮审查合为一条，`WAITING_HUMAN`、`ESCALATED` 和 `MERGED` 保留各自的事件及可用报告、证据，同一转换最多发一条。

- `factory.cli init` 独立捕获去除首尾空白的环境变量 `PASEO_AGENT_ID` 写入 `RunState.origin_agent_id`（纯空白视作 `None`），并默认将 `RunState.caller_agent_id` 初始化为 `origin_agent_id`；`--notify-agent <id>`（空白串 fail-closed 报 `INVALID_ARGUMENTS`）与 `--no-notify-agent` 仅覆盖或禁用 `caller_agent_id`，绝不修改 `origin_agent_id`。`factory.cli resume` 默认**保留**既有 `caller_agent_id`（包含 `None` 禁用态），不再从当前恢复者的 `PASEO_AGENT_ID` 自动刷新；`--notify-agent` / `--no-notify-agent` 同样仅修改或清除 `caller_agent_id`，`origin_agent_id` 全程不可变。旧版缺失 `origin_agent_id` 或 `caller_agent_id` 的 `state.json` 兼容加载为 `None`（绝不从 `caller_agent_id` 推断填充 `origin_agent_id`）。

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

`WAITING_HUMAN` 和 `ESCALATED` 先只读核查报告及证据，再等待用户明确决策。`PROGRESS`、`PR_OPENED` 和 `MERGED` 汇报后无需拍板。未经用户确认，禁止执行 `factory.cli resume`、`factory.cli abort` 或改码。 进度仅发给 `caller_agent_id`，无绑定时不发。`origin_agent_id` 记录任务归属。进度渲染、发送和通知日志故障不改变交付结果，普通进度发送与阶段等待独立执行。可查 `<run_dir>/logs/notify.log`；日志追加失败时静默容错。已启用的宿主机 watchdog 每 5 分钟巡检继续运行。

### 工作区引导与环境诊断

- **安全引导、外部工作区边界与零污染**：
  - `WORKSPACE_READY` 默认在 `<target_repo>/.worktrees/factory-<run-id>` 建隔离 worktree，若本机存在 `sync-repo-skills.sh` 自动同步技能，并按序执行目标仓声明的 `workspace_setup`（如 `npm ci --prefer-offline`）；若 `init` 显式传 `--use-existing-worktree <path>`（干净非默认分支）则复用并在合入或中止后保留该外部目录，仅自动清理工厂自建临时 worktree。
  - `command_env_template_files` 仅允许加载非敏感模板（如 `.env.example`），内核严格拦截命中 `forbidden_path_globs` 或路径穿越的凭据文件。
  - **子进程 `PYTHONPATH` 隔离**：L1 `cmd_runner.clean_subprocess_env`（复用于 `git_ops` 与目标仓命令执行）在调用目标仓外部命令前自动剥离 `PYTHONPATH` 中指向 `software-factory` 仓库的条目（若剥离后为空则移除该键），防止工厂模块污染目标仓脚本与测试环境；后台守护进程自举 `_spawn_detached_worker` 则显式保留 `PYTHONPATH`。
  - `factory/store.py` 自动将 `.factory/` 写入目标仓 `<git-common-dir>/info/exclude` 的受管区块，保证 `git status` 干净。
- **环境诊断与前台入口**：`python3 -m factory.cli doctor` 统一检查 `python`、`git`、`config`、`gh_auth`（具备定向能力且开启 PR 嵌入时按当前活跃账号校验 `gist` scope 并探测 `gist.github.com` 的 `git credential fill` 就绪度）、`paseo_daemon`、`paseo_config`（由 L3 `PaseoRunner.check_runner_configs` 对照 `paseo provider ls --json` 与 `paseo provider models <provider> --json` 交叉校验配置中的 provider、model、mode ID 与 thinking 选项；优先读取结构化 `modeIds`/`modes[].id`，对展示名清单归一化为合法 slug/alias mode ID 并执行大小写精确匹配，且对无 mode 支持的 provider 拦截显式 mode 配置）与 `csr_home`；前台对话操作规程见 [factory-deliver Skill](../../skills/factory-deliver/SKILL.md) 与 [状态机、预算熔断与合入终检](./state-machine-and-gates.md)。
