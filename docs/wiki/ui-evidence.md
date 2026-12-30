---
title: 业务仓定向 UI 视觉验收与交付
category: 集成与适配
summary: 协议 v1 的触发条件、旧命令迁移、场景与视口选择、逐图审查、定向补拍、离线验收、恢复和批准清单发布
---

# 业务仓定向 UI 视觉验收与交付

## 何时需要接入

`intake.ui_touched=true` 或相对合并基点的变更命中 `ui_evidence.path_globs` 即要求验收。重命名检查两端。两者均未命中时跳过采集、视觉会话和上传。若复验发现旧展示已失效，仍要清理工厂维护的 PR 段落。

旧配置可加载。触发后若未声明整数版本 1、缺少有效命令或启用了不支持的发布策略，工厂以 `UI_CAPABILITY_MISSING` 阻断，旧命令调用次数为零。以下是用户配置的最小接入示例，沿用工厂默认配置。请替换本地根目录和仓内已有命令。

```json
{
  "version": 1,
  "repos": {
    "shop": {
      "root": "/work/shop",
      "commands": {
        "verify": ["python3", "scripts/verify.py"],
        "ui_evidence": ["python3", "scripts/cart_evidence.py"]
      },
      "ui_evidence": {
        "protocol_version": 1,
        "path_globs": ["src/cart/**"],
        "supports_retake": true,
        "embed_in_pr_body": false,
        "upload_strategy": "gist_git"
      }
    }
  }
}
```

私有仓默认关闭发布。保留 `embed_in_pr_body=false` 仍执行本地验收。开启前须确认图片可外发，secret Gist 的链接持有者可以访问图片。只有可发布配置才需要 doctor 检查 Gist 授权和推送凭据。

## 迁移旧截图命令

1. 在业务仓维护入口，读取环境变量 `FACTORY_UI_REQUEST` 指向的 UTF-8 JSON。使用条款、可见要求和变更路径筛选已有路由、测试标签或 E2E 用例。由业务仓决定区域、交互、视口与顺序。若现有命令只支持全站扫描，先在仓内为它加过滤能力或包装定向 E2E，再声明版本。工厂不生成脚本。
2. **先选后拍**。向请求的绝对 `output_dir` 写入 `plan.json`，再执行选中的场景。旧配置的同名目录不参与发现。无法表达必验项时在 `uncovered` 列出缺项并停止，不得用无关页面顶替。命令执行失败应返回非零退出码。
3. 将 PNG 写入当次目录。导入已有产物时先确认来自本次验证版本和指定场景，逐个复制为独立文件，在 `source` 中说明来源。只登记规范相对路径，禁止越界、链接、重复路径和重复槽位。最后通过临时文件原子替换 `capture.json`。不得污染工作树、改变 HEAD 或校验印章。
4. 仅在能保留原计划并按缺口补拍时声明 `supports_retake=true`。先离线验证，再按需开启 PR 嵌入。

## 一次验收的数据

以下 Python 代码块可依次执行，变量对应同名 JSON 对象。文件实际用 UTF-8 JSON 编码。示例只构造数据，版本、路径和图片摘要为示意值，接入时使用工厂请求和实际文件字节。只有计划、图片和采集结果由业务命令生成。

### 请求与计划

验收会话把每条 `ac:N` 对应到一个或多个可见项，非视觉条款放入 `non_visual`，例如 `{"source":"ac:2","reason":"仅影响日志"}`。也可引用 `design:章节` 或 `diff:相对路径`。同一条款的互斥状态使用不同 ID 和相同的非空 `exclusive_group`，分场景取证。例如折叠计数、展开列表、删除确认分别拍摄，确认框须显示对象名称和不可恢复提示。此处以单视口购物车为例。

```python
import hashlib
import json

def digest(obj):
    data = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()

identity = dict(schema_version=1, run_id="shop-demo", head_sha="a"*40, cycle=1, attempt=0)
base = "ui/" + identity["head_sha"] + "/1"
expected = "空购物车显示继续购物按钮"
scope = dict(items=[dict(id="empty", source="ac:1", expected=expected, exclusive_group=None)],
             non_visual=[])
request = dict(**identity, base_sha="b"*40, criteria=[expected], scope=scope,
               design_context=[dict(source="ac:1", expected=expected)],
               changed_files=["src/cart/view.tsx"], gaps=[], prior_plan_sha256=None,
               output_dir="/runs/shop-demo/" + base + "/a0/out")

view = dict(id="phone", width=390, height=844)
scene = dict(id="cart", title="购物车", region="主栏", state="空",
             expected=expected, item_ids=["empty"], order=0, viewports=[view])
plan_body = dict(scenes=[scene], uncovered=[])
plan = dict(**identity, **plan_body)
```

### 实际记录和补拍分支

`plan_sha256` 只覆盖 `scenes` 和 `uncovered`。两个清单都原样回显五个身份字段。每个场景的每个视口形成一个必验槽位。

```python
slot = dict(scene_id="cart", viewport_id="phone")
file = dict(**slot, path="cart.png", source="fresh")
capture = dict(**identity, plan_sha256=digest(plan_body), files=[file], gaps=[])
gap = dict(**slot, reason="首拍未捕获空态")
incomplete = dict(capture, files=[], gaps=[gap])
retry_request = dict(request, attempt=1, gaps=[gap], prior_plan=plan_body,
                     prior_plan_sha256=digest(plan_body), additions=[],
                     output_dir="/runs/shop-demo/" + base + "/a1/out")
```

若首次返回 `incomplete`，补拍请求如 `retry_request`。补拍计划保留原场景、顺序与视口，仅可为新增项追加场景。仅返回缺口和新增项的图片，工厂合并已通过快照后重新审查整批。每个 run、已验证 HEAD 的同一周期最多补拍一次。未支持补拍或补拍后仍缺证据会触发 `UI_EVIDENCE_INCOMPLETE`。

### 首拍成功时的审查和批准

工厂按清单登记快照，生成 `batch`。只读会话按 `review-input.json` 的 `snapshot_root` 打开实际图片，结合设计、差异与要求返回逐图可见事实。逐项列出全部已通过槽位。图片摘要使用原始 PNG 字节，批次摘要覆盖添加 `batch_sha256` 前的对象。

```python
sha = "c"*64
snapshot = dict(file, path=f"{base}/a0/000000-{sha}.png", sha256=sha, attempt=0)
batch = dict(**identity, scope_sha256=digest(scope), plan=plan_body,
             plan_sha256=digest(plan_body), files=[snapshot], gaps=[], excluded=[])
batch["batch_sha256"] = digest(batch)
image = dict(**slot, sha256=sha, facts="主栏显示空购物车和继续购物按钮",
             relevant=True, region_ok=True, state_ok=True, layout_ok=True,
             typography_ok=True, unclipped=True, style_ok=True, readable=True,
             verdict="pass", reason="按钮完整可读")
items = [dict(id="empty", covered=True, slots=[slot], reason="手机视口空态通过")]
review = dict(status="passed", batch_sha256=batch["batch_sha256"], images=[image],
              items=items, additions=[], defects=[], needs_human_reason=None)
ref = base + "/a0/review-r1.json"
approved = dict(**identity, tree_sha="d"*40, base_sha=request["base_sha"],
                batch_sha256=batch["batch_sha256"], review_ref=ref,
                review_sha256=digest(review), scope=scope, batch=batch,
                files=[dict(snapshot, order=0, review_ref=ref)], items=items, review=review)
```

错图或无关图片用 `gap` 或 `exclude` 并说明原因，可见缺陷用 `defect` 并填写 `defects`。漏项放入 `additions`，格式与必验项相同。存在缺口或缺陷时总体返回 `failed`。无法判断可返回 `{"status":"needs_human","needs_human_reason":"请确认空态文案"}`。仅有总体通过、漏审、重复摘要或条款与图片结论矛盾都不能获批。

## 离线验收

在工厂仓库运行 `python3 -W error -m unittest tests.test_ui_e2e -v`。测试使用临时 Git 仓库和模拟的视觉会话、SCM，不会向外发布图片。

- 三种互斥状态各有两个视口。首拍漏掉删除确认时，补拍只返回该场景的两张图。复核全部六张后，按批准顺序比对模拟上传的文件摘要与 PR 中的链接，排除另外 40 张无关图。代码变化后，复验在新 HEAD 重做同样的检查。
- 补拍后仍是错误画面、复验漏审或沿用旧版本时，当前批次不得上传。另一个购物车样例只要求单视口一张图。
- 接入时先关闭嵌入，用业务仓自己的命令验证路径和文件大小。单个 JSON 读取上限为 8 MiB，单张 PNG 上限为 64 MiB，解压后的扫描行数据上限为 128 MiB。不同槽位不得用相同字节的图片重复证明。

## 恢复与交付

初验与复验共用上述流程。运行目录下 `ui/<head_sha>/<cycle>/a0` 和 `a1` 分隔首拍与补拍。普通恢复复用已记录的命令成功结果、会话和人工决定，不重置补拍次数。身份或快照失效时检查本地引用与日志，按提示用 `resume --reverify` 完整验证并开启新周期。

首拍之前若缺少 `ui_scope` 或清单无效，工厂以 `INVALID_STAGE_OUTPUT` 暂停。执行 `resume` 后，原阶段复用 `verifying_audit` 只读补审，依据冻结设计、验收原文和合并基点至当前 HEAD 的完整差异重提清单，保留已有有效必验项。确认 HEAD、工作树、基点和验证印章未变化后才采集。此处也可用 `resume --reverify`，新周期仍需完成补审。

门禁后只读取本周期 `approved.json`，复核 HEAD、树、印章、审查结果、清单与逐图摘要。开启嵌入时按文件身份匹配同一 Gist 和提交的固定链接，再按场景顺序和视口定义更新工厂段落，保留用户文字。上传后编辑失败会暂停，恢复重新校验已保存的回执，不自动重复上传。

自定义 SCM 适配器须支持 `create_or_update_pr(..., *, expected_pr: PRSnapshot | None = None, create_only: bool = False)`。首次发布时若尚无 PR，`create_only=True` 禁止编辑随后出现的 PR。重试与复验提供原 PR 快照时，更新前复查原 PR 仍开放、身份、HEAD 和正文未变化，否则报 `PR_UPDATE_FAILED`，禁止改写其他 PR 或新建替代。工厂核对回执中的 PR 身份、HEAD 和完整正文。GitHub 的复查与写入之间仍可能发生并发编辑。
