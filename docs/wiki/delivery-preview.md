---
title: 交付清单冻结与只读预览
category: 集成与适配
summary: 单项与三项示例、人工批准摘要、版本与路径冲突检查、独立验收清单、范围与依赖错误处理
---

# 交付清单冻结与只读预览

## 使用边界

前台对齐五段设计、稳定验收 ID、授权文件、操作权限和人工确认项。核对每个注册仓的本地 `origin/<base_branch>`，按冻结输出中的 `pinned_base_sha` 阅读对应版本的 AGENTS、Wiki 和有关源码。先解决阻塞其他单元的未知项，再按能独立验收、上线和回退的结果划分。若拆开会破坏主干，保留在同一项。共享文件须说明各自意图，文件数不作为拆分依据。

两条命令只读，均不拉取基线、不执行配置命令、不创建工作树或运行、不写队列。材料使用独立目录内的普通文件，每份至多 4 MiB，禁止链接和敏感路径。JSON 为 UTF-8 对象，键不可重复。仅使用受信配置与受信前台提供的真实身份，CLI 校验 ID 不同及摘要绑定，无法证明操作者身份。人工批准时请独立保存 `frozen.freeze_sha256`。导入时从批准记录取值，禁止临时从待导入文件提取。

## 离线复跑

在软件工厂源码根目录运行下面的合成示例。它在临时目录生成完整请求、提案与复核 JSON，模拟独立保管摘要和复核通过。实际使用必须先由人工核对并批准，再由独立验收者逐项判断结果、主干可用性和依赖必要性。请勿把示例的自动填值用于真实审批。

```bash
python3 - <<'PY'
import json, subprocess, sys, tempfile
from pathlib import Path
from tests.delivery_fixtures import materials, one, three_materials, three, review_for
from tests.test_cli_e2e import _init_git_repo, _run_git

with tempfile.TemporaryDirectory() as temp:
    d = Path(temp)
    repo = _init_git_repo(d / "repo")
    _run_git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    def save(name, data):
        path = d / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
        print(name, path.read_text(encoding="utf8"))
        return path
    config = save("repos.json", {"repos": {"factory": {
        "root": str(repo), "commands": {"verify": ["python3", "scripts/verify.py"]}}}})
    design = d / "design.md"
    def call(command, *args):
        output = subprocess.check_output([sys.executable, "-m", "factory.cli", command,
            "--config", config, "--design-file", design, *args])
        return json.loads(output)
    for (request, body, _), proposal in [(materials(), one()), (three_materials(), three())]:
        design.write_bytes(body)
        req = save("request.json", request)
        prop = save("proposal.json", proposal)
        fresh = call("delivery-preview", "--request", req, "--proposal", prop)
        print(fresh["boundary"], fresh["plan"]["roots"])
        frozen = call("delivery-freeze", "--request", req)
        approved = frozen["frozen"]["freeze_sha256"]
        saved = save("frozen.json", frozen)
        args = ["--frozen", saved, "--expected-freeze-sha256", approved, "--proposal", prop]
        assert call("delivery-preview", *args) == fresh
        review = save("review.json", review_for(fresh["plan"]))
        result = call("delivery-preview", *args, "--review", review)
        print(result["boundary"], result["dispatchable"])
PY
```

单项 A 的 `deferred_to_audit` 表示独立复核可延至验收，外发前必须完成。三项中 A、C 为根，B 消费 A 的回执，`review_required` 表示待独立复核。查看 `pending` 核对待审摘要及外部依赖。即使 `reviewed`，`dispatchable` 也恒为 false。每次退回按顺序重复传入 `--proposal`，对应的 `--review` 按版本和清单摘要绑定，最多修正两次。需要人工时停止修订并确认。

## 独立验收清单

- 核对同一冻结摘要下的完整退回记录，仅接受初稿和两次修订。预览按本次提供的历史计数，不保存跨调用的修订次数。激活后只允许原清单重放。
- 按仓核对所有单元的新增路径。冻结与导入均拒绝同仓同时列出 `newfeature` 和 `newfeature/code.py`，即使分属不同单元。可列出同目录的兄弟文件，每个单元仅可使用冻结范围内的文件。对共享文件逐项核对改动意图与回退方式。
- 复核前固定一组完整材料。并发预览不提供跨文件事务，遇到写入中断、摘要不符或基线变化时，保留原件并从同一批准记录重新核验。
- `check_scope` 使用调用方提供的 Git 快照。核实本轮基线与 HEAD 的唯一共同祖先、已提交差异、暂存区、工作区及未跟踪文件，重命名核对两端。范围通过后仍须复核同一文件内的独立目标。

## 排错与回退

预览成功退出 0，材料非法、退回或需人工退出 1，参数错误退出 2。根据 `error_code` 和 `message` 定位字段与单元。

| 错误 | 修正 |
| --- | --- |
| `INVALID_REVISION` | 版本仅允许整数 1–3。检查上一版是否退回，重算摘要不能延长修订次数 |
| `INVALID_PATH` | 检查仓内相对路径及所有单元的文件清单，移除同时用作目录的文件名 |
| `UNCOVERED_AC` | 在 covers 为遗漏验收 ID 指定唯一负责单元 |
| `CYCLIC_DEPENDENCY` | 核实受阻单元的产物关系，移除闭环或重新划分 |
| `FALSE_DEPENDENCY` | 删除未真实消费的边，仅保留有实际用途和可信检查的依赖 |
| `OUT_OF_SCOPE` | 移除未授权文件，确需扩权时重新取得人工批准 |
| `BUNDLED_OUTCOMES` | 将可分别上线和回退的独立结果拆开，再独立复核 |

缺本地引用时核实注册仓、分支与本地引用，禁止用 HEAD 代替。冻结摘要、基线或授权变化时重新对齐材料并取得批准。停止使用这两个显式入口即可回退，旧数据无需迁移。原有 init、freeze 和 run 仍独立使用，预览不授予派发或外发权限。
