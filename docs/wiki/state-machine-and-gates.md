---
title: 状态机、预算熔断与合入终检
category: 状态机与编排
summary: 15+4 状态拓扑、跨仓 DAG 队列与同仓串行合入、VERIFYING 三子步、四路正交预算、执行主体、关键步骤通知与轮次、阶段归档、NO_PROGRESS 判定、6 项 fail-closed 合入终检、三层崩溃守护与 resume 语义
---

# 状态机、预算熔断与合入终检

## 1. 15+4 确定性状态拓扑

所有合法状态与出边硬编码在 `factory/states.py`（L0）的 `State` 枚举与 `ALLOWED_TRANSITIONS` 中，任意非法转移都会被 `assert_transition` 以 `InvalidTransitionError` 拦截：

- **15 个活跃态**：`INTAKE` → `DESIGNING` → `DESIGN_FROZEN` →（可选 `QUEUED`）→ `WORKSPACE_READY` → `IMPLEMENTING` ⇄ `VERIFYING` → `PR_OPENING` → `REVIEWING` ⇄ `RESOLVING` → `REVERIFYING`（失败分支 `LOCAL_FIXING` / `CI_FIXING`）→ `CI_WAITING` ⇄ `CI_FIXING` → `MERGING`。
- **2 个可恢复挂起态**：`WAITING_HUMAN`（用于需求澄清、半自动分诊确认（`csr.auto_resolve: false`），或 `csr.auto_resolve: true` 时 `RESOLVING` 触发 `P0` 误报争议/无法自消的需求歧义安全阀）与 `ESCALATED`（红线/预算/超时/冲突/`NO_PROGRESS` 熔断），均记录 `escalation.paused_from_state`。
- **2 个终态（零出边）**：`MERGED` 与 `ABORTED`。
- **设计冻结内容门禁（`DESIGNING` → `DESIGN_FROZEN`）**：`factory/machine.py` 的 `freeze_design` 在冻结前调用 L2 `context_pack.validate_design_doc`，校验 `design.md` 包含非空实质正文（自动忽略 HTML 注释），不再强卡固定二级标题模板；空白或仅含 HTML 注释即拒绝冻结。

当 `resume --detach` 遇到并发槽满或同仓或全程互斥组忙时，任务记录 `resume_target_state` 并停泊在 `QUEUED`，待空槽释放后由接力调度自动经 `activate_queued_resume` 恢复至原阶段。

## 2. `VERIFYING` 三子步、确定性追加提交与 `REVERIFYING` 路由

为同时满足确定性追加提交、热态 `verify-pass-tree` 印章与零污点 UI 截图，`VERIFYING` 按 `VerifySubstep` 严格顺序执行（是否先规划、如何拆解、是否同步更新 `docs/wiki/` 交由 `IMPLEMENTING` 会话按需承接）：

1. **`COMMIT_AND_VERIFY`**（确定性内核）：先扫描红线，再由 `factory/git_ops.py` 的 `commit_changes` 暂存变动并执行追加提交（相对基线零净变更时 fail-closed 报错；工作区干净时跳过空提交）；随后按 `origin` 的实际推送地址逐个探测同名分支。每次调用 `git ls-remote` 前检查目标地址，遇到内嵌凭据的 HTTP(S) 地址（含多层 Git helper 前缀）即停止，提示改用 Git 凭据助手。探测异常时熔断为 `PRE_VERIFY_REBASE_FAILED`。任一目标已发布该分支时跳过预变基，以便后续正常追加推送。分支未发布时执行 `git_ops.rebase_onto_base(wt, base)`（纯本地 rebase，不使用 `--force-with-lease`）：若发生冲突则自动 `git rebase --abort`、落盘日志至 `<run_dir>/logs/` 并直接熔断 `ESCALATED (MERGE_CONFLICT)`（不扣减 `dev_fix_rounds`）；若触发 `GitError` 熔断 `PRE_VERIFY_REBASE_FAILED`；若 rebase 后相对基线净变更为空则熔断 `PRE_VERIFY_REBASE_NO_CHANGES`。最后运行目标仓全量 `verify` 并为最终 `HEAD^{tree}` 写入 `verify-pass-tree` 印章。
2. **`CAPTURE_AND_CHECK_UI`** 在显式要求（`ui_touched=true`）或变更命中 `ui_evidence.path_globs` 时执行。内核直接派发 `verifying_visual` Agent 遵循目标仓 `AGENTS.md` 与验证规范按影响面取证、逐张查看并将本次相关 PNG 交付至运行目录（严禁污染业务仓 Git，遗留 `commands.ui_evidence` 不再执行）。内核轻校验 PNG 存在非空且工作区干净，视觉缺陷回退 `IMPLEMENTING` / `LOCAL_FIXING`，人工判断进入 `WAITING_HUMAN`。详见[轻量化 UI 验收](./ui-evidence.md)。
3. **`GATES`**（确定性内核）：依次执行 `wiki_index_check`、`pr_docs_check` 与红线复扫，全部通过进入 `PR_OPENING`。

进入 PR 生命周期后的每次代码修改都经 `REVERIFYING`（追加提交 → 全量 `verify` 印章 → 按当前 HEAD 重算触发并共用初验的采集、补拍与逐图审查 → 门禁与红线 → 按批准清单按需复用 Gist 上传 → 常规 `git push`（仅 `MERGING_REBASE` 使用 `--force-with-lease`）→ 按需更新或清理原 PR 的证据段 → 可选 `core.cli resolve-comments` → 通常回到 `REVIEWING`，符合第 4 节沿用条件时直达 `CI_WAITING`）。`REVERIFYING` **绝不执行**验证前 rebase，以保护追加提交历史与 PR 检视评论锚点（`--force-with-lease` 仅限 `MERGING_REBASE` 路径）。其失败路径由 `ReverifyOrigin` 精确分流：

- `RESOLVING` 触发的本地验证失败 → 转入 `LOCAL_FIXING`（携带失败日志尾部，走 `systematic-debugging` 本地修完再回 `REVERIFYING`，避免重入 CSR 分诊）；
- `CI_FIXING` 触发的本地验证失败 → 回退 `CI_FIXING`；
- `MERGING_REBASE` 触发的复检失败 → 转入 `LOCAL_FIXING`，修复后复验并重新审查。

**审查前冲突处理**。派发新 CSR 前，`check_pr_before_review` 检查 PR 是否为 `OPEN`，并对暂时不一致的 HEAD 做有限重试。非开放 PR、持续不匹配的 HEAD 和 SCM 错误分别按 `REVIEW_GATE_PR_NOT_OPEN`、`REVIEW_GATE_SHA_MISMATCH` 和原始错误码升级。重连已有审查或恢复待派发请求时跳过探测。

若 `mergeable=CONFLICTING` 或 `merge_state_status=DIRTY`，内核先复用合入阶段的自动变基，不派发 CSR，也不扣减或补偿审查轮次。变基成功后进入 `REVERIFYING(MERGING_REBASE)`。若有冲突，内核中止变基，在目标基线上准备冲突标记，交给 `LOCAL_FIXING` 修复后再复验。复验通过后以 `--force-with-lease` 更新 PR，重新进入 `REVIEWING`。本地修复额度耗尽时按 `BUDGET_EXHAUSTED` 升级。仅有 `BEHIND` 或 `UNKNOWN` 信号时照常审查。

## 3. 四路正交预算与精确 `NO_PROGRESS` 熔断

`factory/machine.py`（L2 纯函数引擎）维护 4 个互不干扰的预算计数器，杜绝跨阶段误扣与死循环：

| 预算计数器 | 默认上限 | 扣减与重置规则 |
| :--- | :---: | :--- |
| `dev_fix_rounds` | `2` | 仅在 `VERIFYING` 失败回退 `IMPLEMENTING` 时扣减 |
| `review_rounds` | `2` | **仅在 `REVIEWING` 判定 `merge_allowed == False` 时扣减**；`CI_FIXING` 或自动 rebase 后的复审通过直接放行，不会误熔断 |
| `local_fix_rounds` | `2` | 变基冲突或复验失败转 `LOCAL_FIXING` 时扣减；每次进入新一轮 `RESOLVING` 自动归零 |
| `ci_fix_rounds` | `2` | `CI_WAITING` 失败或 `REVERIFYING(origin=CI_FIXING)` 失败转 `CI_FIXING` 时扣减 |

自动变基不设次数上限。加载旧配置和历史状态时忽略 `max_rebase_rounds`、`rebase_rounds`。旧任务因变基额度耗尽而暂停时，可用 `resume` 返回合入终检，无需追加额度。

两条确定性 `NO_PROGRESS` 熔断规则：

- **代码树停滞**：`IMPLEMENTING` 重试、`RESOLVING(status="resolved")`、`LOCAL_FIXING` 或 `CI_FIXING` 完成后，若工作区内容树指纹（含暂存与未暂存）与进入前一致，立即熔断 `ESCALATED (NO_PROGRESS)`；`RESOLVING(status="no_actionable_changes")` 同样直接熔断。
- **审查指纹停滞**：`RESOLVING(status="dismissed_only")` 允许无改码直通 `REVIEWING`；但若连续两轮 `REVIEWING` 针对同一 `head_sha` 产出完全相同的非空 `open_blocking_fps`，立即熔断 `ESCALATED (NO_PROGRESS)`。
- **局部审查震荡早停**：若相邻两轮不同 `head_sha` 的有效审查结果均存在阻塞、无 `P0`、明细与阻塞数/指纹完全一致、全部集中在同一规范化文件、阻塞总数未下降，且同一类别内既有旧指纹消失又有新指纹出现，内核在扣减下一轮 `review_rounds` 预算前直接进入 `WAITING_HUMAN (NEEDS_HUMAN)`，在 `reason` 中展示文件、类别、两轮 SHA 及 ID/标题演变对比，并给出两条恢复路径：`resume --note "<指导>" --detach`（直接进入 `RESOLVING` 定向整改并沿用 `review_rounds` 预算检查，避免原地重复审查误触 `NO_PROGRESS`）或 `resume --accept-review --note "<接受原因>" --detach`（或 `--decision-file`）。

**合入冲突动态检视额度补偿（`factory/review_budget.py`）**：

- **配置与有效上限公式**：新增配置键 `budgets.max_conflict_review_compensations`（非负整数，默认 `3`，`0` 表示关闭；旧配置缺省回退 `3`）。`review_rounds` 有效上限为 `effective_limit = base_limit (max_review_rounds) + manual_extra (extra_budgets.review_rounds) + conflict_compensated (conflict_review_compensations)`，已用计数 `budgets.review_rounds` 永不回滚；自动补偿与人工 `--extra-rounds` 独立记账、互不重复计算，且其余四路正交预算完全不受影响。
- **挂起装配与幂等结算**：仅当 `MERGING` 阶段遇到真实 `MERGE_CONFLICT` 且使当前已获 CSR 放行的 PR HEAD（`last_review_merge_allowed == True` 且 `last_review_head_sha == head_sha`）失效时，才装配 `pending_conflict_review_compensation`；在人工解决冲突并经 `resume --reverify` 完成全量 `verify`、门禁与推送、以同 PR 的非空新 HEAD（`new_head != invalidated_head`）完成 `REVERIFYING(MERGING_REBASE) -> REVIEWING` 时，原子结算 `+1` 并按 `(pr_number, invalidated_head_sha)` 去重（受 `max_conflict_review_compensations` 上限约束，重跑、重试失败或排队停泊绝不重复发放）。未改 HEAD 或走非冲突路径（如无冲突 `BEHIND` rebase、其他错误或直接 `MERGED`）时自动清空 `pending`，杜绝泄漏。
- **安全不变量与兼容边界**：重入 `REVIEWING` 时强制清除旧审批标记（`last_review_merge_allowed = False`），绝不复用旧 HEAD 的审查放行；`NO_PROGRESS` 熔断优先级保持不变；加载缺少新字段的旧版 `state.json` 平滑回退为 `0` / `None` / `[]`，绝不追溯补发历史冲突额度。

## 4. 合入前 6 项 fail-closed 终检

`factory/engine_stages.py` 的 `handle_merging` 在调用 `SCMAdapter.merge_pr` 前逐项执行 fail-closed 终检，任一项不满足即拒绝合入：

1. **工作区与 HEAD 一致**：worktree `git status --porcelain` 为空，且本地 `HEAD` 与 PR `head_sha` 及运行状态一致。
2. **CSR 审查有效且未过期**：`last_review_merge_allowed == True` 且 `last_review_head_sha == HEAD`。
3. **本地验收与印章匹配**：`last_verified_head_sha` / `last_verified_tree_sha` 与当前 `HEAD` / `HEAD^{tree}` 一致；目标仓存在 `verify-pass-tree` 印章文件时必须校验通过。
4. **文档门禁全绿**：`wiki_index_check` 与 `pr_docs_check` 全部返回 0。
5. **红线与棘轮扫描通过**：`base_branch..HEAD`（含重命名追踪）未触碰 `forbidden_path_globs`，且未在无当前单次指纹豁免下修改 `ratchet_paths`。
6. **远端 PR、基线新鲜度与 CI 就绪（同仓串行 `MERGING` 锁内）**：在持有该规范仓库唯一跨进程 `fcntl.flock` 合入锁（`WAITING_MERGE_LOCK`；无法解析规范仓库标识时 fail-closed 熔断 `MERGE_LOCK_IDENTITY_UNRESOLVED`）期间执行终检。除校验 PR 状态为 `OPEN`、非 draft、无合并冲突及全部 required status checks 为 `SUCCESS` 外，内核还执行**新鲜基线祖先检查**（`git fetch origin <base_branch>` + `git merge-base --is-ancestor`，失败则熔断 `MERGE_GATE_BASE_CHECK_FAILED`）：
   - **捕捉最新同行合入**：即使远端 PR `merge_state_status` 仍暂时上报 `CLEAN`，只要本地检测到 `base_included == False`（同行刚合入新提交），即触发 `git rebase` 并**先释放同仓合入锁**再进入 `REVERIFYING(MERGING_REBASE)`；变基冲突时按第 2 节的流程转入本地修复，非冲突 `GitError` 熔断 `MERGE_REBASE_FAILED`。
   - **沿用正常审查**：仅在合入终检时，当前 HEAD 已获 CSR 批准且无阻塞项，基线与 PR 自共同祖先起变动的文件没有交集（重命名同时检查新旧路径），自动变基无冲突，且变基前后 PR 的路径、模式与完整对象 ID 逐字节一致时，保留审查行并作废旧 CI。全量复验及推送完成后 HEAD 仍与变基结果一致，才把批准绑定到新 HEAD，直接进入远端 CI。每次沿用均在交付报告中记录来源和目标 SHA，可连续沿用。人工放行、证据不全、复验中断、HEAD 偏离或修复改码均须重审。
   - **过时 `BEHIND` 复核（fail-closed）**：若 `base_included == True` 但 PR 状态仍上报 `BEHIND`，内核执行只读 PR 状态刷新复核；若刷新后仍未转绿，直接 fail-closed 熔断 `MERGE_GATE_STALE_BEHIND`，**不执行空操作 rebase**。

## 5. `resume` 语义与并发安全

- **单运行排他锁与崩溃恢复**：后台引擎持有 `<run_dir>/worker.lock` 的非阻塞 `fcntl.flock`；若进程被 `SIGKILL`，内核自动释放文件锁，重跑 `run` 不会死锁。`state.json` 截断或损坏时抛出 `StoreCorruptionError` fail-closed，绝不覆盖历史。
- **精确 `resume` 路由（`machine.apply_resume`）**：
  - `WAITING_HUMAN`：传 `--decision-file` 或 `--note` 原位重入 `paused_from_state`，将人工决策注入下一阶段 `brief.md`，不扣 `review_rounds`（若为局部审查震荡早停，则直接路由至 `RESOLVING` 并沿用 `review_rounds` 预算检查）。
  - `resume --accept-review`（人工接受当前非 `P0` 审查结果）：仅允许 `WAITING_HUMAN` / `ESCALATED` 中由 `REVIEWING` 或 `RESOLVING` 有效阻塞结果引起的暂停；要求已有 PR、非空理由（`--note` 或非空 `--decision-file`）、无 `active_agent` / `pending_dispatch`，与 `--reverify` / `--extra-rounds` 互斥，且当前 `head_sha` 必须等于非空 `last_review_head_sha` 并具备完整非 `P0` 阻塞明细（拒绝 `P0`、未知严重度、无关故障及证据不全，禁止用当前 SHA 补写缺失依据）。校验通过后仅将 `last_review_merge_allowed` 置真并进入 `CI_WAITING`，在 `history` 与 `delivery-report.md` 明示接受原因、SHA 与豁免指纹（保留 CSR 原始评分及发现）；Gate 2 与远端 CI/印章/工作区/红线/基线检查不变，后续 CI 修复或变基产生新提交后自动失效并重新审查。
  - `ESCALATED`（`BUDGET_EXHAUSTED` 与 `NO_PROGRESS` 区分及 `--extra-rounds`）：`BUDGET_EXHAUSTED` 表示对应正交预算耗尽，未传 `--extra-rounds` 时内核默认追加 `+1` 轮（或按 `--extra-rounds N` 追加对应阶段预算）；`NO_PROGRESS` 表示工作区树无实质改动、`no_actionable_changes` 或同一 `head_sha` 连续两轮产出相同阻塞指纹。`--extra-rounds N` 仅应在核对 `<run_dir>/escalation-report.md` 与证据日志确认存在真实收敛进展并获用户明确授权后使用；`NO_PROGRESS` 严禁盲目加轮次，需先查因、提供 `--note`/`--decision-file` 指导或线下修复，必要时 `abort` 拆分。
  - `ESCALATED`（棘轮拦截）：需在用户明确批准后显式传 `--allow-ratchet-once`，由内核计算当前变更指纹并授予单次豁免。
  - `MERGE_CONFLICT` 手工恢复与 `--reverify` 路由：**`resume --reverify` 复验本身不会代为解决冲突**。标准恢复清单为：① 只读核对 `<run_dir>/escalation-report.md`、冲突日志（如 `*-rebase-conflict.log`）、目标基线分支（`origin/<base_branch>`）与远端 HEAD；② 由人工在目标 worktree 完成冲突解决、清理冲突标记并确认代码与提交状态符合预期；③ 执行 `resume --run <run_dir> --reverify --detach`。`--reverify` 要求工作区已完成初始化（`worktree_path` 与 `branch` 非空，不可用于 `WORKSPACE_READY` 失败前）：已有 PR（`pr_number` 非空）路由至 `REVERIFYING`（其中 `MERGING` / `MERGE_CONFLICT` 恢复后置 `reverify_origin=MERGING_REBASE`，执行追加提交、全量 `verify` 印章、门禁、`--force-with-lease` 推送并重入 `REVIEWING`）；开 PR 前（`pr_number` 为空）路由至 `VERIFYING`（`COMMIT_AND_VERIFY` 子步）。
- **会话归属（`origin_agent_id`）与通知目标（`caller_agent_id`）分离及 `resume` 保持语义**：
  - `RunState.origin_agent_id` 由 `factory.cli init` 独立捕获去首尾空白的 `PASEO_AGENT_ID`（空/纯空白为 `None`），跨越 `run`、排队、暂停、`resume`、重试与崩溃接力全程持久化且不可变，并在 `init`、`status --run` 与 `resume` 返回 JSON 中暴露。
  - `RunState.caller_agent_id` 专用于异步回调目标：`init` 默认将其设为 `origin_agent_id`；`--notify-agent` / `--no-notify-agent` 仅影响 `caller_agent_id`，绝不修改 `origin_agent_id`。
  - `resume` 默认**原样保留**既有 `caller_agent_id`（包括曾通过 `--no-notify-agent` 禁用的 `None` 状态），不会从恢复操作发起会话的 `PASEO_AGENT_ID` 自动刷新；传入 `--notify-agent <id>` 或 `--no-notify-agent` 仅修改/禁用后续通知，绝不改变 `origin_agent_id`（可在 `status --run` 与 `resume` 输出中核验 `origin_agent_id` 与 `caller_agent_id`）。
  - **向后兼容**：旧版缺失 `origin_agent_id` 字段的 `state.json` 加载为 `None`（绝不从 `caller_agent_id` 推断回填），使后续阶段启动保持未绑定状态并剥离派发进程的 `PASEO_AGENT_ID` 与 `PASEO_WORKSPACE_ID`。

## 6. 交付/熔断报告与 Paseo 异步回调通知

L4 `factory/reporting.py` 统一负责落盘交付报告（`<run_dir>/delivery-report.md`）、挂起/熔断报告（`<run_dir>/escalation-report.md`）以及桌面通知和发给所绑定通知会话的尽力而为（best-effort）Paseo 异步回调：

- **检视额度明细与可观测性**：`factory.cli status --run` 同步输出结构化 `review_budget` 拆解（`base_limit`、`used`、`manual_extra`、`conflict_compensated`、`compensation_cap`、`effective_limit`、`remaining`、`pending_compensation`）；`delivery-report.md` 与 `escalation-report.md` 均包含 `## 检视额度明细` 章节及冲突补偿触发原因与新旧 HEAD SHA 追踪记录（含跳过原因），便于审计每次额度变化。

排查漏报时，先查 `<run_dir>/logs/notify.log` 和 `status --run`。引擎在渲染前排他创建 `logs/notify-<历史条数>-<状态>.claimed`，同一转换只尝试一次。标记仅说明已认领，无法证明会话收到消息。渲染失败、发送失败或认领后进程中断时，重连不会补发。

关键步骤以保存成功的状态转换为准，覆盖开发、初验、建 PR 与首轮审查、整改、复审、本地修复、远端 CI 等待与修复、全量复验、变基后复验和合入。内部验证子步及准备动作会合并。长阶段等待、CI 轮询、资源等待刷新、同状态重复保存和重连同一 Agent 保持静默。已订阅的 `PR_OPENED` 与首轮审查合为一条，`WAITING_HUMAN`、`ESCALATED` 和 `MERGED` 保留各自的事件及可用报告、证据，同一转换最多发一条。 进度视图根据持久化历史与当前状态生成。真实回退、新一轮和从暂停恢复后的实际推进可以再次通知。沿用审查的变基只标记旧 CI 失效，其他变基或改码同时标记旧审查与 CI 失效，合入后移除待办。

`notifications.paseo_events` 默认订阅 `WAITING_HUMAN`、`ESCALATED`、`MERGED` 和 `PROGRESS`，可选订阅 `PR_OPENED`。显式白名单整表覆盖，`[]` 关闭全部回调，列表无 `PROGRESS` 或 `HEARTBEAT` 时维持进度静默。旧白名单的 `HEARTBEAT` 在 `notifications.heartbeat_interval_sec` 大于零时兼容映射为关键步骤进度。旧间隔设为 `0` 时，只有沿用旧 `HEARTBEAT` 订阅（未显式订阅 `PROGRESS`）或未配置显式白名单的旧配置继续按此设置保持进度静默。需要启用进度时，在显式白名单加入 `PROGRESS`，或把原有 `HEARTBEAT` 改为 `PROGRESS`，并保留想接收的其他事件。`PROGRESS` 独立于旧间隔。升级保留用户配置原文，旧间隔只为迁移读取，Paseo 定时推送已取消。

用简体中文只读汇报，原样展示两张表。通过 `status --run` 读取 JSON 中的 `progress.summary` 和 `progress.tables`，按同一口径展示。受整条消息 1500 字符限制，长历史在回调中可能比手动巡检折叠更多旧记录。可从 `progress.limits_source` 确认上限来自仓库配置（`config`）或默认值（`defaults`）。 回调正文最多 1500 字符，优先折叠旧历史并保留当前动作、待办、四项额度、必要告警和只读要求。四项额度都列出，包括零消耗项。有效上限包含对应的人工追加，审查返工还计入已结算的冲突补偿，待结算补偿仍保留在 `review_budget.pending_compensation`。审查序号按实际审查计，审查通过不扣返工轮次，本地修复按当前整改轮计。若前两轮均进入整改，第三轮返回阻塞结果时触发预算熔断，追加一轮恢复后应显示第四轮审查，审查返工为 2 / 3。第四轮通过时仍为 2 / 3。

变基后复验中断时，恢复同一次复验仍显示“变基后复验”。该次复验通过后，若后续审查通过但远端 CI 超时，执行 `resume --reverify` 启动的是新一轮“全量复验”。直接恢复和排队恢复都应保留先前的变基记录，后续通过或转入本地修复时均沿用新一轮的名称。

**开 PR 前**（节选，已确认开发代理）

[factory-notify] PROGRESS · 🏭 demo · 优化队列 · 开发 · 🔄 进行中

| 环节 | 当前进展 |
| --- | --- |
| 准备工作区 | ✅ 已准备 |
| 开发 | 🔄 进行中 |
| 初验 | ⏳ 待完成 |
| 建 PR | ⏳ 待完成 |
| 审查 | ⏳ 待完成 |
| 远端 CI | ⏳ 待完成 |
| 最终合入 | ⏳ 待完成 |

| 轮次额度 | 已用 / 有效上限 |
| --- | --- |
| 开发返工 | 0 / 2 |
| 审查返工 | 0 / 2 |
| 本地修复 | 0 / 2 |
| CI 修复 | 0 / 2 |

审查返工：人工追加 +0 · 冲突补偿 +0

主体：阶段代理 · 动作：正在开发 · 阶段定位 · 开发 r1 · `agent-demo01`

定位：🏭 优化队列 · IMPLEMENTING · `workspace-demo01`

**开 PR 后**（节选）

[factory-notify] PROGRESS · 🏭 demo · 优化队列 · [PR #101](https://github.com/example/demo/pull/101) · CI 修复 · ✅ 已完成，全量复验 · 🔄 进行中

| 环节 | 当前进展 |
| --- | --- |
| 准备工作区 | ✅ 已准备 |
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
| 审查返工 | 1 / 2 |
| 本地修复 | 1 / 2 |
| CI 修复 | 1 / 2 |

`WAITING_HUMAN` 和 `ESCALATED` 先只读核查报告及证据，再等待用户明确决策。`PROGRESS`、`PR_OPENED` 和 `MERGED` 汇报后无需拍板。未经用户确认，禁止执行 `factory.cli resume`、`factory.cli abort` 或改码。 进度仅发给 `caller_agent_id`，无绑定时不发。`origin_agent_id` 记录任务归属。进度渲染、发送和通知日志故障不改变交付结果，普通进度发送与阶段等待独立执行。可查 `<run_dir>/logs/notify.log`；日志追加失败时静默容错。已启用的宿主机 watchdog 每 5 分钟巡检继续运行。

## 7. 三层崩溃保护与死进程守护

为避免后台任务因未捕获异常、OOM/`SIGKILL` 或宿主机重启而静默“假活”，内核在 L4 提供三层确定性崩溃保护（零外部守护进程、零额外 LLM 开销）：

1. **引擎内异常兜底（`RUNTIME_ERROR`）**：`FactoryEngine.run_until_pause` 在单步执行外层捕获意外 `Exception`，将完整堆栈落盘至 `<run_dir>/logs/runtime-error.log`，随即调用 `machine.escalate(..., "RUNTIME_ERROR", ...)` 持久化为 `ESCALATED`，并通过 `finalize_run_reports_and_notify` 生成 `escalation-report.md` 与桌面 / Paseo `[factory-notify]` 告警。
2. **内置零轮询轻量监督进程（`WORKER_CRASHED`）**：`factory.cli run --detach`（及 `resume --detach`）先拉起监督进程（`supervisor.pid`，日志 `<run_dir>/logs/supervisor.log`），由其启动实际 worker 子进程（`worker.pid`，日志 `<run_dir>/logs/worker.log`）并阻塞等待 `wait()`。若 worker 非正常退出（如 OOM、`SIGKILL` 或进程崩溃）且状态仍为活跃态，监督进程立即加锁核验并熔断为 `ESCALATED (WORKER_CRASHED)`、落盘报告、推送通知并触发队列接力释放并发槽；用户主动 `factory.cli abort` 时优先向监督进程发送 `SIGTERM` 协同停止 worker，避免误报 `WORKER_CRASHED` 并清理 PID 文件。
3. **确定性跨仓死进程巡检（`factory.cli watchdog` → `WORKER_DEAD`）**：面向宿主机重启或监督进程本身失活的兜底防线。`watchdog`（支持 `--all` / `--repo` / `--dry-run`）扫描配置清单和队列注册表中仓库的 `.factory/runs/*`，自动跳过 `INTAKE`/`DESIGNING`、未启动过的 `DESIGN_FROZEN`/`QUEUED`、挂起态与终态；先通过非阻塞 `fcntl.flock` 探测 `worker.lock` 并校验 `supervisor.pid` 是否为存活的 `factory.cli` 进程，确认无活进程后在 `store.acquire_lock()` 排他锁内二次重载 `state.json` 防 TOCTOU 竞态，幂等熔断为 `ESCALATED (WORKER_DEAD)` 并落盘报告与推送告警。如需配置可选的用户级 systemd 定时器，详见 [scripts/systemd/README.md](../../scripts/systemd/README.md)。

## 8. 跨仓 DAG 依赖队列、同仓串行合入与零守护进程接力

`factory/queue_policy.py`（L2 纯函数 `CapacityTracker`）、`factory/queue_scheduler.py`（L2 纯函数）、`factory/queue_store.py` / `factory/repo_identity.py` / `factory/phase_locks.py`（L1 原子存储、规范仓库标识与同仓 `MERGING` 串行锁）与 `factory/queue_relay.py` / `factory/queue_relay_helpers.py`（L4 接力协调器）共同提供零守护进程的跨仓 DAG 队列与同仓串行合入保护：

- **DAG 依赖校验**：`init` / `freeze` / `run` / `queue enqueue` 支持可重复 `--after <run_id_or_dir>`，在 `scheduler.lock` 保护下校验存在性（`DEPENDENCY_NOT_FOUND`）、同名唯一性（`AMBIGUOUS_DEPENDENCY`）与全图无环（`CYCLIC_DEPENDENCY`）；前台 `run` 与队列派发统一经 `CapacityTracker` 执行相同的依赖、容量与工作区冲突门禁（未 `MERGED` 上游 fail-closed 拒绝 `DEPENDENCY_NOT_SATISFIED`），并记录派发租约（由已派发监督进程拉起的 worker 不会重复计数自身）。
- **多级并发配额防线**：按 `(queued_at or created_at, run_id)` FIFO 公平选优，严格执行四项约束——全局权重上限 `max_concurrent_runs`（默认 `6`，单项 `weight` 默认 `1`，`CONCURRENCY_LIMIT`，空载 `used_weight == 0` 时允许单个超大权重任务保底启动防止永久饿死）、同规范仓库并发上限 `max_concurrent_runs_per_repo`（默认 `2`，按规范化 Git `--git-common-dir` 聚合计数；无法解析仓库标识时强制降级为 `1` 且禁止额外并发）、同 `concurrency_group` 全程互斥（`CONCURRENCY_GROUP_BUSY`），以及工作区路径/分支冲突拦截。未派发且未加锁的 `DESIGN_FROZEN` 及 `DESIGNING`/`WAITING_HUMAN`/`ESCALATED`/`MERGED`/`ABORTED` 不占用并发槽位。
- **同仓串行合入锁（`factory/phase_locks.py`）**：每个规范仓库通过跨进程 `fcntl.flock` 文件锁仅允许 `1` 个 run 进入 `MERGING` 终检与合入，配合第 4 节的新鲜基线祖先检查与过时 `BEHIND` 复核杜绝竞态合入；需要 `MERGING_REBASE` 时先释放合入锁再转入 `REVERIFYING`。进程崩溃退出时由内核自动释放文件锁。
- **严格锁偏序与向后兼容**：全局 `scheduler.lock`、单 run `worker.lock` 与同仓合入锁严格遵循无死锁偏序——**绝不在持有 `worker.lock` 或合入锁时获取 `scheduler.lock`；绝不在 `scheduler.lock` 内等待合入锁**。派发子进程后在释放 `scheduler.lock` 前原子写入 `dispatched_pid` 租约，杜绝并发双拉起与配额超发。旧版 `repos.json` 与 `state.json` 中的历史并发字段（如 `phase_wait`、`concurrency_metrics`、`max_concurrent_verifications`、`pre_verify_merge_wait_sec`、`group_policies`）自动宽容忽略，平滑兼容加载。
- **接力时机与 `auto_pull_on_merge`**：在 `run --detach`、`queue enqueue`、`queue dispatch`、`resume --detach`、`abort` 及任意后台 worker 退出释放 `worker.lock` 后的 `on_worker_exit` 自动触发接力；若终态为 `MERGED` 且 `auto_pull_on_merge=true`，先对干净且位于 `base_branch` 的主仓安全执行 `git pull --ff-only`（脏工作区或非默认分支自动跳过且不破坏 `MERGED`），再解锁并拉起下游。
- **失败与暂停传播隔离**：上游进入 `WAITING_HUMAN`（`BLOCKED_UPSTREAM_PAUSED`）、`ESCALATED`（`BLOCKED_UPSTREAM_ESCALATED`）或 `ABORTED`（`BLOCKED_UPSTREAM_ABORTED`）时，直接与传递下游保持受阻并在 `queue status` 中精准标出 `blocking_runs` 与 `root_blockers`（以及聚合的 `paused_or_failed_blockers`），完全不影响无依赖独立任务填补空槽继续推进；上游经 `resume` 最终 `MERGED` 后下游自动解锁。
- **大需求拆分实战与 `--after` 纪律**：共享模板已默认将 `implementing.timeout_sec` 设为 `5400`（其余阶段默认 `1800`）。超大规模需求应按**可独立验收的结果**拆分为多个有界 run：存在明确前置产物/代码/契约依赖时通过 `--after <upstream_run_id>` 串联（仅上游进入 `MERGED` 时解锁下游）；同仓无真实依赖的独立任务可直接并发投递，由同仓配额与 `MERGING` 串行锁自动协调，无需用 `--after` 人为错峰。

相关参考：[架构分层与机器守卫](./architecture-and-guards.md)、[Runner、SCM 适配与 Superpowers / CSR 嵌入](./runner-and-superpowers.md)、[AGENTS.md](../../AGENTS.md)。

## Paseo 暂停、恢复与终态清理

- `status --run` 返回独立的 `paseo_workspace`，例如 `{"phase":"bound","archive_status":"pending","pending_dispatch":{"stage":"IMPLEMENTING","round_num":1,"substep":null}}`。完整 run ID、工作区 ID、不可变发起会话 `origin_agent_id` 和可选回调目标 `caller_agent_id` 分开核查。暂停与熔断均保留工作区。重启和队列恢复优先续接原轮次和结果文件，未决派发禁止 `--reverify`。
- `PASEO_BINDING_INVALID`、`PASEO_BINDING_UNCERTAIN` 或 `PASEO_DISPATCH_UNCERTAIN` 时检查原 daemon、主仓项目、worktree、Agent 清单与标签。仅在证据恢复且获准后 `resume`。若无法确认，先人工核查活动，再决定是否 `abort`。
- 阶段级 `archive_agent_on_done` 开启时，阶段正常完成（非 `needs_human`）且通过输出校验后，由 `engine_dispatch.py` 直接 best-effort 调用 `runner.archive(agent_id)`，自动跳过发起与回调会话（`origin_agent_id` / `caller_agent_id` / `protected_agent_ids`）；失败仅记录至 `logs/stage-archive.log`，绝不阻断状态推进或终态清理。
- `engine_cleanup.py` 在 worker 锁内先落盘 `MERGED` 或 `ABORTED`。终态清理尽力停止活跃 Agent、尽力归档本次专属 Paseo 工作区，再对位于 `.worktrees/factory-<run_id>` 的自建工作树执行 `git worktree remove --force`（合入且开启 `delete_branch_on_merge` 时同步安全删除本地分支），外部 `--use-existing-worktree` 始终保留。
- `archive_status` 从 `pending` 经 `archiving`、`archived` 到 `done`。清理异常不回滚终态，仅记录至 `logs/paseo-cleanup.log` 与 `paseo_workspace.recovery`，可在核对后执行 `python3 -m factory.cli retry-cleanup --run <run_dir>` 重试。
