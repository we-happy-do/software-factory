"""Build and recheck an offline plan from a previously validated freeze."""

from __future__ import annotations

from collections import defaultdict, deque
from copy import deepcopy

from .delivery_contract import DeliveryError, Doc, admit_path, array, digest, fields, strings, text

MAX_ATTEMPTS = 3
_SINGLE = "id change paths preserve excluded proof rollback verify"
_UNIT = (
    _SINGLE
    + " repo covers references risk_tier ui_touched operations provides after shared_intents"
)
_PLAN = (
    "schema_version revision delivery_id freeze_sha256 design_sha256 pins reason units "
    "owners scenarios roots external_dependencies plan_sha256"
)


def unit_key(delivery_id: str, unit_id: str) -> tuple[str, str]:
    return text(delivery_id, "delivery_id"), text(unit_id, "unit.id")


def _expand(frozen: Doc, proposal: Doc) -> list[Doc]:
    if not isinstance(proposal, dict) or "single" not in proposal:
        fields(proposal, "units reason", "proposal")
        return array(proposal["units"], "units")
    fields(proposal, "single reason", "proposal")
    single = fields(proposal["single"], _SINGLE, "single")
    if len(frozen["targets"]) != 1 or len(frozen["criteria"]) != 1:
        raise DeliveryError("INVALID_SINGLE", "single 仅限单仓单验收项，请改用 units")
    return [
        {
            **single,
            "repo": frozen["targets"][0]["repo"],
            "covers": [frozen["criteria"][0]["id"]],
            "risk_tier": frozen["risk_tier"],
            "ui_touched": frozen["ui_touched"],
            "operations": [],
            "references": [],
            "provides": [],
            "after": [],
            "shared_intents": {},
        }
    ]


def _ownership(units: list[Doc], criteria: set[str]) -> dict[str, str]:
    seen = set()
    owners = {}
    for index, unit in enumerate(units):
        fields(unit, _UNIT, f"units[{index}]")
        uid = text(unit["id"], f"units[{index}].id")
        if uid in seen:
            raise DeliveryError("DUPLICATE", f"units 请更换重复 ID {uid}")
        seen.add(uid)
        label = f"units[{uid}]"
        covers = strings(unit["covers"], f"{label}.covers")
        references = strings(unit["references"], f"{label}.references", empty=True)
        if not (covers | references) <= criteria or references & covers:
            raise DeliveryError("INVALID_REFERENCE", f"{label} 请负责已冻结验收项并仅引用他项")
        for cid in sorted(covers):
            if cid in owners:
                raise DeliveryError(
                    "DUPLICATE_OWNER", f"{label}.covers 请移除已由 {owners[cid]} 负责的 {cid}"
                )
            owners[cid] = uid
    missing = criteria - owners.keys()
    if missing:
        raise DeliveryError("UNCOVERED_AC", f"units.covers 请指定负责单元 {sorted(missing)}")
    return owners


def _verify(unit: Doc, policy: Doc, scenarios: list[Doc], label: str) -> None:
    spec = unit["verify"]
    if isinstance(spec, dict) and "scenario_id" in spec:
        key = "scenario_id"
        allowed = {s["id"] for s in scenarios if unit["id"] in s["participants"]}
    else:
        key = "command_key"
        allowed = policy["command_keys"]
    fields(spec, key, f"{label}.verify")
    value = text(spec[key], f"{label}.verify.{key}")
    if value not in allowed:
        raise DeliveryError(
            "INVALID_VERIFY", f"{label}.verify 请将 {value} 改为本仓命令键或本项参与的场景"
        )


def _authorization(frozen: Doc, units: list[Doc], scenarios: list[Doc]) -> None:
    targets = {target["repo"]: set(target["paths"]) for target in frozen["targets"]}
    operations = set(frozen["operations"]) - set(frozen["human_required"])
    writers = defaultdict(list)
    for unit in units:
        label = f"units[{unit['id']}]"
        for key in ("change", "preserve", "excluded", "proof", "rollback", "repo"):
            text(unit[key], f"{label}.{key}")
        repo = unit["repo"]
        if repo not in targets:
            raise DeliveryError("UNKNOWN_REPO", f"{label}.repo 请将 {repo} 改为已批准仓库")
        policy = frozen["facts"][repo]
        if (
            unit["risk_tier"] not in ("tier_a", "tier_b")
            or unit["risk_tier"] < frozen["risk_tier"]
            or not isinstance(unit["ui_touched"], bool)
            or unit["ui_touched"] < frozen["ui_touched"]
        ):
            raise DeliveryError("INVALID_RISK", f"{label} 请满足冻结 risk_tier 与 ui_touched 下限")
        if not strings(unit["operations"], f"{label}.operations", empty=True) <= operations:
            raise DeliveryError(
                "INVALID_OPERATION", f"{label}.operations 请移除未授权或需人工确认的操作"
            )
        _verify(unit, policy, scenarios, label)
        paths = strings(unit["paths"], f"{label}.paths")
        intents = unit["shared_intents"]
        if not isinstance(intents, dict) or not intents.keys() <= paths:
            raise DeliveryError("SHARED_INTENT", f"{label}.shared_intents 请按本项路径填写说明")
        for path, intent in intents.items():
            text(intent, f"{label}.shared_intents[{path}]")
        for path in sorted(paths):
            admit_path(path, policy)
            if path not in targets[repo]:
                raise DeliveryError("OUT_OF_SCOPE", f"{label}.paths 请移除未批准文件 {path}")
            writers[policy["canonical_id"], path].append(unit)
    for (_, path), group in writers.items():
        if len(group) > 1:
            for unit in group:
                if path not in unit["shared_intents"]:
                    raise DeliveryError(
                        "SHARED_INTENT", f"units[{unit['id']}].shared_intents 请说明 {path} 的改动"
                    )


def _roots(units: list[Doc], checks: Doc) -> list[str]:
    provided = {}
    for unit in units:
        uid = unit["id"]
        provided[uid] = strings(unit["provides"], f"units[{uid}].provides", empty=True)
        for key in sorted(provided[uid]):
            check = checks.get(key)
            if (
                not check
                or check["repo"] != unit["repo"]
                or check["criterion"] not in unit["covers"]
                or (check["kind"] == "file" and check["target"] not in unit["paths"])
            ):
                raise DeliveryError(
                    "INVALID_DEPENDENCY", f"units[{uid}].provides 请核实冻结产物 {key} 归属及路径"
                )
    degree = {}
    children = defaultdict(list)
    for unit in units:
        uid = unit["id"]
        label = f"units[{uid}].after"
        parents = set()
        for i, edge in enumerate(array(unit["after"], label, empty=True)):
            at = f"{label}[{i}]"
            fields(edge, "unit uses check", at)
            parent = text(edge["unit"], f"{at}.unit")
            key = text(edge["check"], f"{at}.check")
            text(edge["uses"], f"{at}.uses")
            if parent == uid or parent in parents or key not in provided.get(parent, ()):
                raise DeliveryError(
                    "INVALID_DEPENDENCY", f"{at} 请核实唯一上游 {parent} 及其产物 {key}"
                )
            parents.add(parent)
            children[parent].append(uid)
        degree[uid] = len(parents)
    roots = sorted(uid for uid, count in degree.items() if not count)
    ready = deque(roots)
    while ready:
        for child in children[ready.popleft()]:
            degree[child] -= 1
            if not degree[child]:
                ready.append(child)
    blocked = sorted(uid for uid, count in degree.items() if count)
    if blocked:
        raise DeliveryError("CYCLIC_DEPENDENCY", f"units.after 请解除循环，受阻单元 {blocked}")
    return roots


def build_plan(frozen: Doc, proposal: Doc, *, revision: int = 1) -> Doc:
    if type(revision) is not int or not 1 <= revision <= MAX_ATTEMPTS:
        raise DeliveryError("INVALID_REVISION", "revision 请提供初稿或两次修订之内的整数版本号")
    units = _expand(frozen, proposal)
    reason = text(proposal["reason"], "proposal.reason")
    owners = _ownership(units, {c["id"] for c in frozen["criteria"]})
    scenarios = [
        {**s, "participants": sorted({owners[cid] for cid in s["criteria"]})}
        for s in frozen["scenarios"]
    ]
    _authorization(frozen, units, scenarios)
    plan = deepcopy(
        {
            "schema_version": 1,
            "revision": revision,
            "delivery_id": frozen["delivery_id"],
            "freeze_sha256": frozen["freeze_sha256"],
            "design_sha256": frozen["design_sha256"],
            "pins": {
                repo: {
                    key: policy[key] for key in ("canonical_id", "base_branch", "pinned_base_sha")
                }
                for repo, policy in frozen["facts"].items()
            },
            "reason": reason,
            "units": units,
            "owners": owners,
            "scenarios": scenarios,
            "roots": _roots(units, frozen["checks"]),
            "external_dependencies": frozen["external_dependencies"],
        }
    )
    plan["plan_sha256"] = digest(plan)
    return plan


def validate_plan(frozen: Doc, plan: Doc) -> None:
    fields(plan, _PLAN, "plan")
    rebuilt = build_plan(
        frozen, {"reason": plan["reason"], "units": plan["units"]}, revision=plan["revision"]
    )
    if type(plan["schema_version"]) is not int or plan != rebuilt:
        raise DeliveryError(
            "PLAN_MISMATCH", f"plan {frozen['delivery_id']} 请按冻结材料重新生成清单和摘要"
        )


def pending_checks(plan: Doc, unit_id: str, results: list[Doc]) -> list[str]:
    """Only trusted callers supply actual producer results for this validated plan."""
    unit = next((item for item in plan["units"] if item["id"] == unit_id), None)
    if unit is None:
        raise DeliveryError("UNKNOWN_UNIT", f"units 请核实单元 ID {unit_id}")
    pending = []
    for edge in unit["after"]:
        statuses = [
            row.get("status")
            for row in array(results, "results", empty=True)
            if isinstance(row, dict)
            and row.get("plan_sha256") == plan["plan_sha256"]
            and row.get("unit") == edge["unit"]
            and row.get("check") == edge["check"]
        ]
        if statuses != ["passed"]:
            pending.append(edge["check"])
    return pending
