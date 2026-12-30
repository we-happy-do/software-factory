---
title: 轻量化按需 UI 视觉验收与交付
category: 集成与适配
summary: 触发条件、按需命令或 Agent 拍图、内核轻校验、视觉判定与 gist_git PR 嵌图
---

# 轻量化按需 UI 视觉验收与交付

## 触发条件

`intake.ui_touched=true` 或相对合并基点的变更命中 `ui_evidence.path_globs` 时，在 `COMMIT_AND_VERIFY` 通过后进入 `CAPTURE_AND_CHECK_UI`。两者均未命中时跳过采集、视觉会话与上传。

所有任务（含 UI 任务）统一跳过独立 `AUDIT_AND_WIKI` 会话，直接从 `IMPLEMENTING` 进入 `COMMIT_AND_VERIFY → CAPTURE_AND_CHECK_UI → GATES → PR_OPENING`。

## 最小配置示例

```json
{
  "version": 1,
  "repos": {
    "shop": {
      "root": "/work/shop",
      "commands": {
        "verify": ["python3", "scripts/verify.py"],
        "ui_evidence": ["python3", "scripts/capture_ui.py"]
      },
      "ui_evidence": {
        "path_globs": ["src/ui/**"],
        "output_dir": "test-results/evidence",
        "embed_in_pr_body": false,
        "upload_strategy": "gist_git"
      }
    }
  }
}
```

- `commands.ui_evidence` 为可选项：
  - **已配置**：内核在 `hold_operation(..., "ui_evidence")` 保护下执行该命令，并注入环境变量 `FACTORY_UI_OUTPUT_DIR` 指向 `<run_dir>/ui/<head_sha>/<cycle>`；若命令写入 `ui_evidence.output_dir`，内核自动同步其中的非空 PNG 至运行目录。
  - **未配置或需动态补采**：`verifying_visual` 会话的 Agent 可直接复用业务仓现有 Playwright / 浏览器能力拍图并保存为 `.png` 到 `<run_dir>/ui/<head_sha>/<cycle>`，严禁污染业务仓 Git 工作区。

## 内核轻校验与视觉判定

1. **两条轻校验**：
   - `verifying_visual` 返回 `passed` 时，`<run_dir>/ui/<head_sha>/<cycle>` 下必须存在至少 1 张非空合法 PNG（含 `\x89PNG\r\n\x1a\n` 魔数）；
   - 采集与视觉巡检期间，业务仓 `HEAD` 不得变化且 `git status --porcelain` 必须保持干净。
2. **结果路由**：
   - `status: "passed"`：记录已收集的 PNG 列表并推进至 `GATES` / `PR_OPENING`；
   - `status: "failed"`：将 `defects` / `summary` 记入失败摘要，走既有 `dev_fix_rounds`（初验）或 `local_fix_rounds` / `ci_fix_rounds`（复验）返工；
   - `status: "needs_human"`：暂停进入 `WAITING_HUMAN`，人工确认后 `resume` 续接。

## PR 正文嵌图（`gist_git`）

私有仓默认关闭 `embed_in_pr_body=false`（仅本地视觉验收）。开启 `embed_in_pr_body=true` 且 `upload_strategy="gist_git"` 时：

- `factory/ui_delivery.py` 将已收集的 PNG 上传至同一 secret Gist 并缓存回执；
- 使用 `<!-- factory-ui:start -->` / `<!-- factory-ui:end -->` 标记块更新 PR 正文中的 UI 证据段，保留人工手写内容。
