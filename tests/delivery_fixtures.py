"""Synthetic materials for offline delivery tests."""

from copy import deepcopy
from typing import Any

Doc = dict[str, Any]


def mutate(doc: Doc, dotted_path: str, value: Any) -> Doc:
    copy = deepcopy(doc)
    node: Any = copy
    *parts, last = dotted_path.split(".")
    for part in parts:
        node = node[int(part) if isinstance(node, list) else part]
    node[int(last) if isinstance(node, list) else last] = deepcopy(value)
    return copy


def materials() -> tuple[Doc, bytes, Doc]:
    design = """# 恢复
## Intent
保留故障回执
## Goals / Non-Goals
保存失败步骤，暂不重派
## Constraints
离线
## Approaches
选择持久化回执，放弃内存缓存
## What's Left to the Builder
确定回执格式
""".encode()
    request = {
        "schema_version": 1,
        "delivery_id": "D1",
        "intent": "保留故障回执",
        "criteria": [{"id": "AC1", "text": "进程中断后仍能读回失败步骤"}],
        "targets": [
            {
                "repo": "factory",
                "base_branch": "main",
                "paths": ["factory/recovery.py", "tests/test_recovery.py"],
            }
        ],
        "risk_tier": "tier_b",
        "ui_touched": True,
        "operations": [],
        "human_required": ["merge"],
        "checks": {},
        "external_dependencies": [],
        "scenarios": [],
        "planner_id": "planner",
    }
    facts = {
        "factory": {
            "canonical_id": "git-factory",
            "base_branch": "main",
            "pinned_base_sha": "a" * 40,
            "command_keys": ["verify"],
            "forbidden_path_globs": ["private/**", "**/.env*"],
            "ratchet_paths": ["tests/arch/ratchet-baseline.json"],
        }
    }
    return request, design, facts


def one() -> Doc:
    return {
        "reason": "只需保存步骤回执",
        "single": {
            "id": "A",
            "change": "故障分类与可恢复回执",
            "paths": ["factory/recovery.py", "tests/test_recovery.py"],
            "preserve": "保留既有恢复流程",
            "excluded": "不自动重派",
            "proof": "进程中断后仍能读回失败步骤",
            "rollback": "回退对应提交",
            "verify": {"command_key": "verify"},
        },
    }


def three() -> Doc:
    units = [
        {**one()["single"], "covers": ["AC1"], "after": [], "provides": ["recovery-receipt-v1"]},
        {
            "id": "B",
            "change": "审查发布续做",
            "covers": ["AC2"],
            "paths": ["factory/csr_bridge.py", "tests/test_publish.py"],
            "after": [{"unit": "A", "uses": "已落盘的步骤回执", "check": "recovery-receipt-v1"}],
            "proof": "发布中断后仅补未发意见",
            "provides": [],
        },
        {
            "id": "C",
            "change": "延长固定时限",
            "covers": ["AC3"],
            "paths": ["config/repos.example.json", "tests/test_timeouts.py"],
            "after": [],
            "proof": "假时钟验证新时限",
            "provides": [],
        },
    ]
    for unit in units:
        unit.update(
            repo="factory",
            references=[],
            risk_tier="tier_b",
            ui_touched=True,
            operations=[],
            shared_intents={},
            preserve="保留旧配置",
            excluded="不自动重派",
            rollback="回退对应提交",
            verify={"command_key": "verify"},
        )
    return {"reason": "恢复、续做和时限可分别验收", "units": units}


def three_materials() -> tuple[Doc, bytes, Doc]:
    request, design, facts = materials()
    request["criteria"] += [
        {"id": "AC2", "text": "发布中断后仅补未发意见"},
        {"id": "AC3", "text": "假时钟验证新时限"},
    ]
    request["targets"][0]["paths"] += [
        "factory/csr_bridge.py",
        "tests/test_publish.py",
        "config/repos.example.json",
        "tests/test_timeouts.py",
    ]
    request["checks"]["recovery-receipt-v1"] = {
        "repo": "factory",
        "criterion": "AC1",
        "kind": "interface",
        "target": "RecoveryReceipt",
    }
    request["scenarios"] = [
        {"id": "resume", "criteria": ["AC1", "AC2"], "expected": "重启发布不重复"}
    ]
    return request, design, facts


def review_for(plan: Doc) -> Doc:
    return {
        "plan_sha256": plan["plan_sha256"],
        "revision": plan["revision"],
        "reviewer_id": "auditor",
        "units": [
            {
                "id": u["id"],
                "outcomes": [u["change"]],
                "main_works": True,
                "reason": "回退本项仍可使用原入口",
            }
            for u in plan["units"]
        ],
        "edges": [
            {
                "consumer": u["id"],
                "unit": e["unit"],
                "check": e["check"],
                "needed": True,
                "reason": "续做须读回失败步骤",
            }
            for u in plan["units"]
            for e in u["after"]
        ],
    }
