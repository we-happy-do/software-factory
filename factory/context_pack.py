"""L2 pure Superpowers & CSR stage brief packager with deterministic byte capping."""

from __future__ import annotations

import json
import shlex

from factory.models import IntakeSpec, RepoConfig, RunState
from factory.states import State, VerifySubstep

_DEFAULT_STAGE_SKILLS: dict[str, list[str]] = {
    "implementing": ["test-driven-development"],
    "verifying_visual": ["verification-before-completion"],
    "reviewing": ["csr-swarm-review"],
    "resolving": [
        "csr-pr-comment-resolver",
        "receiving-code-review",
        "test-driven-development",
    ],
    "local_fixing": ["systematic-debugging", "verification-before-completion"],
    "ci_fixing": ["systematic-debugging", "verification-before-completion"],
}

_TRUNCATION_SUFFIX = "\n...[truncated]"


def _strip_html_comments_line(line: str, in_comment: bool) -> tuple[str, bool]:
    out: list[str] = []
    idx = 0
    n = len(line)
    while idx < n:
        if in_comment:
            end = line.find("-->", idx)
            if end == -1:
                return "".join(out), True
            in_comment = False
            idx = end + 3
        else:
            start = line.find("<!--", idx)
            if start == -1:
                out.append(line[idx:])
                break
            out.append(line[idx:start])
            in_comment = True
            idx = start + 4
    return "".join(out), in_comment


def validate_design_doc(text: str) -> None:
    """Validate that a design document has non-empty substantive content (excluding HTML comments)."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Design document content must be non-empty before freezing")
    in_c = False
    for line in text.splitlines():
        vis, in_c = _strip_html_comments_line(line, in_c)
        if vis.strip():
            return
    raise ValueError("Design document content must be non-empty before freezing")


def stage_config_key(stage: State, substep: VerifySubstep | None = None) -> str:
    """Map a lifecycle stage (and optional VERIFYING substep) to its RepoConfig key."""
    if stage in {State.VERIFYING, State.REVERIFYING} and substep == VerifySubstep.CAPTURE_AND_CHECK_UI:
        return "verifying_visual"
    return stage.value.lower()


def _resolve_stage_skills(
    stage: State,
    substep: VerifySubstep | None,
    intake: IntakeSpec,
    repo_cfg: RepoConfig,
) -> list[str]:
    key = stage_config_key(stage, substep)
    configured = repo_cfg.stage_skills.get(key)
    skills = list(configured) if configured else list(_DEFAULT_STAGE_SKILLS.get(key, []))

    if stage == State.REVIEWING and intake.overrides.csr_review_skill:
        override = intake.overrides.csr_review_skill.strip()
        if override:
            non_csr = [s for s in skills if not s.startswith(("csr::", "csr-"))]
            skills = [override, *non_csr]
    elif stage == State.RESOLVING and intake.overrides.csr_resolve_skill:
        override = intake.overrides.csr_resolve_skill.strip()
        if override:
            non_csr = [s for s in skills if not s.startswith(("csr::", "csr-"))]
            skills = [override, *non_csr]
    return skills


def _stage_specific_contract(
    stage: State,
    substep: VerifySubstep | None,
    intake: IntakeSpec,
    state: RunState,
    repo_cfg: RepoConfig,
) -> list[str]:
    if stage == State.IMPLEMENTING:
        return [
            "- 依据冻结设计文档与验收标准，自主决定是否按需调用 `writing-plans` 等技能梳理步骤；遵循 `test-driven-development`（红灯先行、最小实现）与刚刚好原则完成代码与单测，不为假想需求新增抽象层、跨仓框架或零信任防内鬼协议。",
            "- 若改动影响对外行为、配置或命令，顺手按需更新 `docs/wiki/` 与 `wiki:index`；仅修改工作区并执行目标仓快检命令（`check`），严禁执行 `git commit`、`git push` 或调用 `finishing-a-development-branch`。",
            "- 若遇到真正无法自洽的需求歧义，写 `status: \"needs_human\"` 与 `needs_human_reason` 后退出。",
        ]
    if stage_config_key(stage, substep) == "verifying_visual":
        return [
            "- 先阅读目标仓 `AGENTS.md` 与仓内验证规范，结合冻结设计文档、验收标准以及相对基线分支的完整变更确定 UI 影响面。",
            "- 复用目标仓既有验证/浏览器工具按需取证，遵守仓内规定的视口与交互验收要求；除非业务规范或实际影响范围要求，避免全站截图。",
            "- 逐张查看所拍截图，仅将本次改动相关的非空 `.png` 证据交付至下方指定的 UI 截图目录；严禁修改、提交或污染目标仓 Git 工作区。",
            "- 对照冻结设计文档与验收标准判定可见界面是否符合预期：通过填 `status: \"passed\"`；发现缺陷填 `status: \"failed\"` 并在 `defects` 列出具体问题；需人工确认填 `status: \"needs_human\"` 与 `needs_human_reason`。",
        ]
    if stage == State.REVIEWING:
        intent_file_arg = shlex.quote(intake.design.spec_path.strip())
        return [
            f"- 针对 PR #{state.pr_number}（head_sha={state.head_sha or 'unknown'}）完整执行 CSR 图增强两阶段审查（优先使用 CSR 目录 `{repo_cfg.csr_home}`，目录不存在时使用 PATH 中的 `code-swarm-review`）；调用 `code-swarm-review preflight` 时必须传入 `--intent-file {intent_file_arg}`，将冻结设计稿作为业务诉求注入 CSR。",
            "- 完成后将 `csr_run_dir`、`final_json_path`、`publish_json_path` 写入 `result_path` 退出；若确需人工决策（如发布权限受限），写 `status: \"needs_human\"` 与 `needs_human_reason` 退出；严禁直接合并或改写分支提交。",
        ]
    if stage == State.RESOLVING:
        auto_resolve = (
            intake.overrides.csr_auto_resolve
            if intake.overrides.csr_auto_resolve is not None
            else repo_cfg.csr_auto_resolve
        )
        skill_line = (
            f"- 严格遵循所配 CSR 评论处理技能与 `receiving-code-review` / `test-driven-development` 纪律"
            f"（优先使用 CSR 目录 `{repo_cfg.csr_home}`，目录不存在时使用 PATH 中的 `code-swarm-review`）；按上游技能用 `fetch-comments --pr <ref> --repo-root <root>` 拉取评论，"
            "依据本轮审查结果筛选阻塞项并保持原 `item_id` 与后续分诊文件一致。"
        )
        if auto_resolve:
            return [
                skill_line,
                "- 已授权无头全自主分诊模式（`autonomous_triage=true`）：跳过所配 CSR 评论处理技能的 Step 2 人工确认停顿，"
                "直接读码评估 → 落盘审计用分诊报告（`triage_report_path`）与 `triage.json` → "
                '仅在存在 `vote == "down"` 且需本 PR 消噪的阻塞 `P1`/`P2` 条目时调用 `dismiss-comments` 发送显式 `dismiss <ID>: <reason>`（零表情反应；全判 `up` 修复时无需调用）→ '
                '仅对 `vote == "up"` 修改工作区代码并补回归单测（严禁 `git commit`、`git push`）→ '
                "如需推送后自动执行 `resolve-comments`，在 `csr_post_push_resolve` 中填齐 `comments`/`decisions`/`resolutions` 路径，无需时填 `null`。",
                "- 唯一保留的 `needs_human` 安全阀：仅当遇到无法自洽的真实需求歧义或作者无法自消的 `P0` 误报争议时，"
                '才允许返回 `status: "needs_human"` 与 `triage_report_path`；`P0` 绝不可单方面驳回或忽略，`vote == "down"` 严禁改码也不得列入 `resolutions.json`。',
            ]
        return [
            skill_line,
            '- 若当前技能要求人工确认分诊表且尚未提供人类决策，写 `status: "needs_human"` 与 `triage_report_path` 退出。',
            '- 若已获人工确认，仅在存在 `vote == "down"` 且需本 PR 消噪的阻塞 `P1`/`P2` 条目时调用 `dismiss-comments` 发送显式 `dismiss <ID>: <reason>`（零表情反应；`P0` 不可单方面驳回），仅对 `vote == "up"` 在工作区修改代码并补回归单测（严禁 `git commit`、`git push`）；如需推送后自动执行 `resolve-comments`，在 `csr_post_push_resolve` 中填齐 `comments`/`decisions`/`resolutions` 路径，无需时填 `null`。',
        ]
    if stage in {State.LOCAL_FIXING, State.CI_FIXING}:
        return [
            "- 按 `systematic-debugging` 读取失败摘要定位根因，补齐回归测试并在本地复现验证（`verification-before-completion`）。",
            "- 严禁 `git commit`、`git push` 或调用 `finishing-a-development-branch`；仅改工作区并写 `result_path` 退出。",
        ]
    return ["- 仅在当前阶段职责范围内执行并按要求写 `result_path` 退出。"]


def _result_schema_for_stage(stage: State, substep: VerifySubstep | None) -> dict[str, object]:
    if stage == State.REVIEWING:
        return {
            "status": "completed | needs_human",
            "csr_run_dir": "<path or null>",
            "final_json_path": "<path/to/final.json or null>",
            "publish_json_path": "<path/to/publish.json or null>",
            "needs_human_reason": "<reason when status=needs_human else null>",
            "summary": "<concise summary>",
        }
    if stage == State.RESOLVING:
        return {
            "status": "resolved | dismissed_only | needs_human | no_actionable_changes",
            "modified_working_tree": True,
            "triage_report_path": "<path or null>",
            "csr_post_push_resolve": {
                "comments": "<path/to/comments.json (or set csr_post_push_resolve to null if unused)>",
                "decisions": "<path/to/triage.json>",
                "resolutions": "<path/to/resolutions.json>",
            },
            "summary": "<concise summary>",
        }
    if stage_config_key(stage, substep) == "verifying_visual":
        return {
            "status": "passed | failed | needs_human",
            "defects": ["<可见缺陷说明（若 failed）>"],
            "needs_human_reason": "<reason when status=needs_human else null>",
            "summary": "<concise visual check summary>",
        }
    return {
        "status": "completed | needs_human | failed",
        "modified_working_tree": True,
        "needs_human_reason": "<reason when status=needs_human else null>",
        "summary": "<concise summary>",
    }


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = _TRUNCATION_SUFFIX.encode("utf-8")
    if max_bytes <= len(suffix_bytes):
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    keep = max_bytes - len(suffix_bytes)
    prefix = encoded[:keep].decode("utf-8", errors="ignore")
    return prefix + _TRUNCATION_SUFFIX


def _format_commands_block(repo_cfg: RepoConfig) -> str:
    lines: list[str] = []
    for key in ("check", "verify", "wiki_index_check", "pr_docs_check"):
        cmd = repo_cfg.commands.get(key)
        if cmd:
            lines.append(f"- `{key}`: `{shlex.join(cmd)}`")
    return "\n".join(lines) if lines else "- （未配置显式命令，请遵循目标仓 AGENTS.md）"


def render_stage_brief(
    *,
    stage: State,
    substep: VerifySubstep | None,
    intake: IntakeSpec,
    state: RunState,
    repo_cfg: RepoConfig,
    result_path: str,
    failure_summary: str | None = None,
    human_decision: str | None = None,
    ui_review_ref: str | None = None,
) -> str:
    """Render a deterministic, byte-capped stage brief embedding Superpowers/CSR contracts."""
    max_bytes = repo_cfg.budgets.brief_max_bytes
    if max_bytes <= 0:
        raise ValueError(f"repo_cfg.budgets.brief_max_bytes must be > 0, got {max_bytes}")

    skills = _resolve_stage_skills(stage, substep, intake, repo_cfg)
    stage_label = f"{stage.value}/{substep.value}" if substep is not None else stage.value

    header_lines = [
        f"# Software Factory Stage Brief — {stage_label}",
        "",
        f"- **Run ID**: `{intake.run_id}`",
        f"- **Repo**: `{repo_cfg.name}` (base: `{state.base_branch}`)",
        f"- **Branch**: `{state.branch or 'pending'}`",
        f"- **UI Touched**: `{intake.ui_touched}`",
        f"- **Design Spec**: `{intake.design.spec_path}`",
    ]
    cp = state.ui_checkpoint or {}
    if state.pr_number is not None:
        head = cp.get("head_sha") if stage == State.REVERIFYING and substep else state.head_sha
        header_lines.append(
            f"- **PR**: `#{state.pr_number}` ({state.pr_url or ''}) | **HEAD SHA**: `{head or ''}`"
        )
    header_block = "\n".join(header_lines)

    skill_items = ", ".join(f"`{s}`" for s in skills) if skills else "`(none)`"
    skills_block = "\n".join(
        [
            "## Assigned Skills",
            f"本阶段必须加载并严格遵循以下技能：{skill_items}",
        ]
    )

    ratchet_list = ", ".join(f"`{p}`" for p in repo_cfg.ratchet_paths) or "`(none)`"
    contract_lines = [
        "## Headless Stage Contract",
        "- 禁止交互式提问或等待人工终端输入；遇到必须人工介入的场景请按 JSON 契约写 `status: \"needs_human\"` 后退出。",
        "- 严禁执行 `git commit`、`git push`、`finishing-a-development-branch`、`--no-verify` 或 `SKIP_VERIFY_GUARD=1`（统一由后台内核完成提交、印章与推送）。",
        f"- 严禁未经授权修改棘轮文件（{ratchet_list}），严禁读取/复制任何 `.env*`（非 `.example`/`.sample`）或 `.config.json` 凭据文件。",
        *_stage_specific_contract(stage, substep, intake, state, repo_cfg),
    ]
    if ui_review_ref and stage_config_key(stage, substep) == "verifying_visual":
        contract_lines.append(f"- UI 截图目录：`{ui_review_ref}`")
    contract_block = "\n".join(contract_lines)
    schema_json = json.dumps(_result_schema_for_stage(stage, substep), ensure_ascii=False, indent=2)
    output_block = f"## Required JSON Output\n结束前必须将合法 UTF-8 JSON 写入 `{result_path}`，结构如下：\n```json\n{schema_json}\n```"

    criteria_lines = [f"- {c}" for c in intake.acceptance_criteria] or ["- （以冻结设计文档为准）"]
    task_body = "\n".join([f"**Title**: {intake.title}", f"**Summary**: {intake.summary}", "**Acceptance Criteria**:", *criteria_lines, "**Repo Commands**:", _format_commands_block(repo_cfg)])
    # Variable sections ordered by priority when trimming to brief_max_bytes:
    # human_decision (highest) -> task context -> failure_summary (truncated first if huge).
    variable_sections: list[tuple[str, str]] = []
    if human_decision and human_decision.strip():
        variable_sections.append(("## Human Decision", human_decision.strip()))
    variable_sections.append(("## Task Context", task_body))
    if failure_summary and failure_summary.strip():
        variable_sections.append(("## Failure Summary", failure_summary.strip()))

    fixed_prefix = "\n\n".join([header_block, skills_block, contract_block])
    fixed_suffix = output_block

    full_parts = [fixed_prefix, *(f"{h}\n{b}" for h, b in variable_sections), fixed_suffix]
    full_rendered = "\n\n".join(full_parts) + "\n"
    if len(full_rendered.encode("utf-8")) <= max_bytes:
        return full_rendered

    # Budget-aware deterministic packing: always protect fixed_prefix + fixed_suffix.
    fixed_overhead = len((fixed_prefix + "\n\n" + fixed_suffix + "\n").encode("utf-8"))
    if fixed_overhead > max_bytes:
        if stage_config_key(stage, substep) == "verifying_visual":
            raise ValueError(
                f"verifying_visual 固定简报段 ({fixed_overhead}B) 超过 brief_max_bytes ({max_bytes}B)"
            )
        return _truncate_utf8(full_rendered, max_bytes)

    remaining = max_bytes - fixed_overhead
    packed_vars: list[str] = []
    for idx, (heading, body) in enumerate(variable_sections):
        slots_left = len(variable_sections) - idx
        sec_prefix = f"{heading}\n"
        sec_overhead = len(f"\n\n{sec_prefix}".encode())
        if remaining <= sec_overhead + 16:
            break
        # Reserve fair share for remaining sections while letting earlier higher-priority
        # sections (e.g., human_decision) fit in full if compact.
        body_bytes = len(body.encode("utf-8"))
        avail_for_this = remaining - sec_overhead
        if slots_left > 1:
            fair_cap = min(avail_for_this, max(avail_for_this // slots_left, 256))
            budget = min(avail_for_this, body_bytes, fair_cap)
        else:
            budget = avail_for_this
        clipped_body = _truncate_utf8(body, budget)
        sec_text = f"{sec_prefix}{clipped_body}"
        packed_vars.append(sec_text)
        remaining -= len(f"\n\n{sec_text}".encode())

    rendered = "\n\n".join([fixed_prefix, *packed_vars, fixed_suffix]) + "\n"
    return _truncate_utf8(rendered, max_bytes)
