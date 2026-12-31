---
title: 轻量化按需 UI 视觉验收与交付
category: 集成与适配
summary: 触发条件、视觉 Agent 按影响面取证、内核轻校验、迁移说明与 gist_git PR 嵌图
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
        "embed_in_pr_body": false,
        "upload_strategy": "gist_git"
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

## PR 正文嵌图（`gist_git`）

私有仓默认关闭 `embed_in_pr_body=false`（仅本地视觉验收）。开启 `embed_in_pr_body=true` 且 `upload_strategy="gist_git"` 时：

- `factory/ui_delivery.py` 将已收集的 PNG 上传至同一 secret Gist 并缓存回执；
- 使用 `<!-- factory-ui:start -->` / `<!-- factory-ui:end -->` 标记块更新 PR 正文中的 UI 证据段，保留人工手写内容。

## 从旧版预采集配置迁移

若旧的 `~/.config/software-factory/repos.json` 或仓级 `.factory/repo.json` 仍包含 `commands.ui_evidence` 或 `ui_evidence.output_dir`：

- 工厂**不会执行**遗留的 `commands.ui_evidence`，并会宽容忽略已移除的 `ui_evidence.output_dir` 字段，无需引入兼容开关；
- 建议从配置中删除 `commands.ui_evidence` 与 `ui_evidence.output_dir`，将取证工具、视口与交互验收规范维护在业务仓 `AGENTS.md` 及仓内验证文档中。
