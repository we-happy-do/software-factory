"""L2 pure Superpowers & CSR stage brief packager with deterministic byte capping."""

from __future__ import annotations

import json
import shlex

from factory.models import IntakeSpec, RepoConfig, RunState
from factory.states import State, VerifySubstep

_DEFAULT_STAGE_SKILLS: dict[str, list[str]] = {
    "planning": ["writing-plans"],
    "implementing": ["subagent-driven-development", "test-driven-development"],
    "verifying_audit": ["verification-before-completion"],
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


def stage_config_key(stage: State, substep: VerifySubstep | None = None) -> str:
    """Map a lifecycle stage (and optional VERIFYING substep) to its RepoConfig key."""
    if stage == State.VERIFYING:
        if substep == VerifySubstep.CAPTURE_AND_CHECK_UI:
            return "verifying_visual"
        return "verifying_audit"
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
    if stage == State.PLANNING:
        return [
            "- 通读冻结设计文档、`AGENTS.md` 与 `docs/wiki/`，在运行目录产出 `plan.md` 与结构化 `plan.json`（含规范常规 `commit_message`）。",
            "- 无头模式禁止询问 inline 还是 subagent 执行；直接落盘并写入 `result_path` 退出。",
        ]
    if stage == State.IMPLEMENTING:
        return [
            "- 按 `plan.json` 使用 `subagent-driven-development` 与 `test-driven-development`（红灯先行、最小实现）在工作区完成代码与单测。",
            "- 仅修改工作区并执行目标仓快检命令（`check`）；严禁执行 `git commit`、`git push` 或调用 `finishing-a-development-branch`。",
            "- 若遇到真正无法自洽的需求歧义，写 `status: \"needs_human\"` 与 `needs_human_reason` 后退出。",
        ]
    if stage == State.VERIFYING and substep == VerifySubstep.CAPTURE_AND_CHECK_UI:
        return [
            "- 只读视觉巡检：使用 `read_file` 逐张检查已采集的 `1280x800` 与 `1920x1080` PNG 截图布局、文字截断、对比度与交互态。",
            "- 严禁修改任何代码文件；发现缺陷输出 `status: \"failed\"` 与详细 `defects` 列表，全部正常则输出 `status: \"passed\"`。",
        ]
    if stage == State.VERIFYING:
        tier_line = (
            "- 风险档位 `tier_b`（完整对抗验收清单）：强制逐项核验状态机不变量、权限与边界条件、并发/故障恢复、负向回归测试，并同步更新 `docs/wiki/` 与 `wiki:index`。"
            if intake.risk_tier == "tier_b"
            else "- 风险档位 `tier_a`（聚焦验收清单）：逐条核对验收标准与局部回归测试，同步更新 `docs/wiki/` 与 `wiki:index`。"
        )
        return [
            tier_line,
            "- 产出校验后的单条常规提交信息 `commit_message`；严禁 `git commit`、`git push` 或擅自放宽 `ratchet-baseline.json`。",
        ]
    if stage == State.REVIEWING:
        return [
            f"- 针对 PR #{state.pr_number}（head_sha={state.head_sha or 'unknown'}）完整执行 CSR 图增强两阶段审查（CSR 路径：`{repo_cfg.csr_home}`）。",
            "- 完成后将 `csr_run_dir`、`final_json_path`、`publish_json_path` 写入 `result_path` 退出；严禁直接合并或改写分支提交。",
        ]
    if stage == State.RESOLVING:
        return [
            f"- 严格遵循所配 CSR 评论处理技能与 `receiving-code-review` / `test-driven-development` 纪律（CSR 路径：`{repo_cfg.csr_home}`）。",
            "- 若当前技能要求人工确认分诊表且尚未提供人类决策，写 `status: \"needs_human\"` 与 `triage_report_path` 退出。",
            "- 若已获人工确认或处于全自主模式，仅在工作区修改代码并补回归单测（严禁 `git commit`、`git push`）；如需推送后自动执行 `resolve-comments`，在 `csr_post_push_resolve` 中填齐 `comments`/`decisions`/`resolutions` 路径，无需时填 `null`。",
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
            "status": "completed",
            "csr_run_dir": "<path>",
            "final_json_path": "<path/to/final.json>",
            "publish_json_path": "<path/to/publish.json or null>",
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
    if stage == State.VERIFYING and substep == VerifySubstep.CAPTURE_AND_CHECK_UI:
        return {
            "status": "passed | failed | needs_human",
            "defects": ["<defect description if failed>"],
            "needs_human_reason": "<reason when status=needs_human else null>",
            "summary": "<concise visual inspection summary>",
        }
    if stage == State.VERIFYING:
        return {
            "status": "passed | failed | needs_human",
            "commit_message": "feat(<scope>): <conventional summary>",
            "defects": ["<defect description if failed>"],
            "needs_human_reason": "<reason when status=needs_human else null>",
            "summary": "<concise audit & wiki summary>",
        }
    if stage == State.PLANNING:
        return {
            "status": "completed | needs_human",
            "commit_message": "feat(<scope>): <conventional summary>",
            "artifacts": ["plan.md", "plan.json"],
            "needs_human_reason": "<reason when status=needs_human else null>",
            "summary": "<concise plan summary>",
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
    for key in ("check", "verify", "wiki_index_check", "pr_docs_check", "pr_commits_check"):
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
        f"- **Risk Tier**: `{intake.risk_tier}` | **UI Touched**: `{intake.ui_touched}`",
        f"- **Design Spec**: `{intake.design.spec_path}`",
    ]
    if state.pr_number is not None:
        header_lines.append(
            f"- **PR**: `#{state.pr_number}` ({state.pr_url or ''}) | **HEAD SHA**: `{state.head_sha or ''}`"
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
    contract_block = "\n".join(contract_lines)

    schema_json = json.dumps(
        _result_schema_for_stage(stage, substep), ensure_ascii=False, indent=2
    )
    output_block = "\n".join(
        [
            "## Required JSON Output",
            f"结束前必须将合法 UTF-8 JSON 写入 `{result_path}`，结构如下：",
            "```json",
            schema_json,
            "```",
        ]
    )

    criteria_lines = [f"- {c}" for c in intake.acceptance_criteria] or ["- （以冻结设计文档为准）"]
    task_body = "\n".join(
        [
            f"**Title**: {intake.title}",
            f"**Summary**: {intake.summary}",
            "**Acceptance Criteria**:",
            *criteria_lines,
            "**Repo Commands**:",
            _format_commands_block(repo_cfg),
        ]
    )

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
    if fixed_overhead >= max_bytes:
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
