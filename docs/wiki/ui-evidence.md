---
title: 轻量化按需 UI 视觉验收与交付
category: 集成与适配
summary: 触发条件、视觉 Agent 按影响面取证、内核轻校验、迁移说明与 gh --attach 原生 PR 嵌图（设计图与 UI 截图）
---

# 轻量化按需 UI 视觉验收与交付

## 触发条件

`intake.ui_touched=true` 或相对合并基点的变更命中 `ui_evidence.path_globs` 时，在 `COMMIT_AND_VERIFY` 通过后进入 `CAPTURE_AND_CHECK_UI`。两者均未命中时跳过视觉会话与上传。

所有任务（含 UI 任务）统一走极简单主线，直接从 `IMPLEMENTING` 进入 `COMMIT_AND_VERIFY → CAPTURE_AND_CHECK_UI → GATES → PR_OPENING`。

## 最小配置示例

```json
{
  "version": 1,
  "repos": {
    "shop": {
      "root": "/work/shop",
      "commands": {
        "verify": ["python3", "scripts/verify.py"]
      },
      "ui_evidence": {
        "path_globs": ["src/ui/**"],
        "embed_in_pr_body": false
      }
    }
  }
}
```

## 视觉 Agent 按影响面取证

工厂不再预执行 `commands.ui_evidence`、不再注入 `FACTORY_UI_OUTPUT_DIR`，也不再从仓内目录同步截图。进入 `CAPTURE_AND_CHECK_UI` 后，内核直接派发 `verifying_visual` 会话：

- Agent 先阅读目标仓 `AGENTS.md` 与仓内验证规范，结合冻结设计文档、验收标准及相对基线的完整变更确定 UI 影响面；
- 复用目标仓既有验证/浏览器工具按需取证，遵守仓内视口与交互验收要求；除非业务规范或实际影响要求，避免全站截图；
- 逐张查看所拍截图，仅将本次改动相关的非空 `.png` 证据交付至 `<run_dir>/ui/<head_sha>/<cycle>`，严禁修改或污染业务仓 Git 工作区。

## 内核轻校验与视觉判定

1. **两条轻校验**：
   - `verifying_visual` 返回 `passed` 时，`<run_dir>/ui/<head_sha>/<cycle>` 下必须存在至少 1 张非空合法 PNG（含 `\x89PNG\r\n\x1a\n` 魔数）；
   - 视觉取证与巡检期间，业务仓 `HEAD` 不得变化且 `git status --porcelain` 必须保持干净。
2. **结果路由与断点恢复**：
   - `status: "passed"`：记录已收集的 PNG 列表并推进至 `GATES` / `PR_OPENING`；
   - `status: "failed"`：将 `defects` / `summary` 记入失败摘要，走既有 `dev_fix_rounds`（初验）或 `local_fix_rounds` / `ci_fix_rounds`（复验）返工；新提交周期使用新的 `ui/<head_sha>/<cycle>` 目录，隔离旧图；
   - `status: "needs_human"`：暂停进入 `WAITING_HUMAN`，人工确认后 `resume` 续接。

## PR 正文嵌图（`gh --attach` 原生私密附件）

所有 PR 图片（设计白板图与 UI 验收截图）统一走 GitHub CLI 原生 `gh pr create/edit --attach` 通道（`https://github.com/user-attachments/assets/...`），私有仓严格受仓库权限保护，无需 Gist 权限或额外外部存储：

- **设计图区块（默认开启）**：在 `init` / `freeze` 时通过 `--design-diagram <png_path>`（可重复）校验并落盘至 `<run_dir>/design-diagrams/`；首次开 PR 时无论公开仓还是私有仓、无论是否涉 UI，均默认通过 `--attach` 原地替换并写入 `<!-- factory-design-diagrams:start -->` / `<!-- factory-design-diagrams:end -->` 区块。若仅设计图上传失败，内核写告警至 `<run_dir>/logs/pr-attachments.log` 并降级为无设计图继续创建 PR，不阻塞交付。
- **UI 视觉验证证据区块（按仓配置开启）**：开启 `embed_in_pr_body=true` 时，`factory/ui_delivery.py` 将已批准的 PNG 渲染为 `<!-- factory-ui:start -->` / `<!-- factory-ui:end -->` 标准 Markdown 图片引用并经 `--attach` 原地替换；`REVERIFYING` 复验仅更新 UI 区块并仅附本轮新 UI 截图，完整保留「设计图」区块及人工手写正文；开启 `embed_in_pr_body=true` 时 UI 截图上传失败仍维持失败升级语义。

## 从旧版预采集或 `gist_git` 配置迁移

若旧的 `~/.config/software-factory/repos.json`、仓级 `.factory/repo.json` 或历史 `state.json` 仍包含 `commands.ui_evidence`、`ui_evidence.output_dir`、`ui_evidence.upload_strategy` 或 `ui_evidence_gist_id`：

- 工厂**不会执行**遗留的 `commands.ui_evidence`，并会宽容忽略已移除的 `output_dir`、`upload_strategy` 与 `ui_evidence_gist_id` 字段，无需引入兼容开关；
- 建议从配置中删除上述过时键，将取证工具、视口与交互验收规范维护在业务仓 `AGENTS.md` 及仓内验证文档中。
