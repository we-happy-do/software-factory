"""Offline review and replay of caller-supplied delivery history. No execution authority."""

from __future__ import annotations

from posixpath import normpath

from .delivery_contract import DeliveryError, Doc, array, digest, fields, strings, text
from .delivery_plan import MAX_ATTEMPTS, build_plan, unit_key, validate_plan

_REJECTIONS = {"BUNDLED_OUTCOMES", "BROKEN_MAIN", "FALSE_DEPENDENCY"}


def _decision(row: Doc, key: str, label: str) -> bool | None:
    text(row["reason"], f"{label}.reason")
    value = row[key]
    if value is not None and not isinstance(value, bool):
        raise DeliveryError("INVALID_REVIEW", f"{label}.{key} 请填写布尔值或用 null 表示不确定")
    return value


def _review_units(plan: Doc, review: Doc) -> list[DeliveryError]:
    remaining = {u["id"] for u in plan["units"]}
    issues = []
    for i, row in enumerate(array(review["units"], "review.units", empty=True)):
        fields(row, "id outcomes main_works reason", f"review.units[{i}]")
        uid = text(row["id"], f"review.units[{i}].id")
        label = f"review.units[{uid}]"
        if uid not in remaining:
            raise DeliveryError("REVIEW_MISMATCH", f"{label} 请移除重复或未知单元")
        remaining.remove(uid)
        outcomes = strings(row["outcomes"], f"{label}.outcomes", empty=True)
        works = _decision(row, "main_works", label)
        if len(outcomes) > 1:
            issues.append(DeliveryError("BUNDLED_OUTCOMES", f"{label}.outcomes 请拆分独立结果"))
        if works is False:
            issues.append(
                DeliveryError("BROKEN_MAIN", f"{label}.main_works 请保证单独合入后主干可用")
            )
        if not outcomes or works is None:
            issues.append(
                DeliveryError("UNCERTAIN_REVIEW", f"{label} 请人工确认独立结果与主干可用性")
            )
    if remaining:
        raise DeliveryError("REVIEW_MISMATCH", f"review.units 请补审单元 {sorted(remaining)}")
    return issues


def _review_edges(plan: Doc, review: Doc) -> list[DeliveryError]:
    remaining = {(u["id"], e["unit"], e["check"]) for u in plan["units"] for e in u["after"]}
    issues = []
    for i, row in enumerate(array(review["edges"], "review.edges", empty=True)):
        label = f"review.edges[{i}]"
        fields(row, "consumer unit check needed reason", label)
        edge = (
            text(row["consumer"], f"{label}.consumer"),
            text(row["unit"], f"{label}.unit"),
            text(row["check"], f"{label}.check"),
        )
        if edge not in remaining:
            raise DeliveryError("REVIEW_MISMATCH", f"{label} 请移除重复或未知依赖 {edge}")
        remaining.remove(edge)
        needed = _decision(row, "needed", label)
        if needed is False:
            issues.append(
                DeliveryError("FALSE_DEPENDENCY", f"{label} 请移除未真实消费的依赖 {edge}")
            )
        if needed is None:
            issues.append(DeliveryError("UNCERTAIN_REVIEW", f"{label} 请人工核实依赖 {edge}"))
    if remaining:
        raise DeliveryError("REVIEW_MISMATCH", f"review.edges 请补审依赖 {sorted(remaining)}")
    return issues


def assess_boundary(
    frozen: Doc, plan: Doc, review: Doc | None, *, before_export: bool = False
) -> str:
    """Review identities are supplied by a trusted caller. A deferred review never clears export."""
    validate_plan(frozen, plan)
    if review is None:
        if before_export:
            raise DeliveryError(
                "REVIEW_REQUIRED", f"plan {plan['plan_sha256']} 请在导出前补齐独立复核"
            )
        if (
            len(plan["pins"]) == len(plan["units"]) == len(frozen["criteria"]) == 1
            and not plan["external_dependencies"]
            and not plan["units"][0]["after"]
            and not any(len(s["participants"]) > 1 for s in plan["scenarios"])
        ):
            return "deferred_to_audit"
        return "review_required"

    fields(review, "plan_sha256 revision reviewer_id units edges", "review")
    if (
        type(review["revision"]) is not int
        or review["revision"] != plan["revision"]
        or review["plan_sha256"] != plan["plan_sha256"]
    ):
        raise DeliveryError(
            "REVIEW_MISMATCH",
            f"review 请针对版本 {plan['revision']} 的摘要 {plan['plan_sha256']} 重新复核",
        )
    if text(review["reviewer_id"], "review.reviewer_id") == frozen["planner_id"]:
        raise DeliveryError("SELF_REVIEW", "review.reviewer_id 请由规划者以外的独立验收者复核")
    issues = _review_units(plan, review) + _review_edges(plan, review)
    if issues:
        raise next((issue for issue in issues if issue.code == "UNCERTAIN_REVIEW"), issues[0])
    return "reviewed"


def _failure(exc: DeliveryError, revision: int, plan: Doc | None) -> Doc:
    human = revision == MAX_ATTEMPTS or exc.code == "UNCERTAIN_REVIEW"
    return {
        "ok": False,
        "dispatchable": False,
        "status": "needs_human" if human else "replan",
        "boundary": "unresolved" if exc.code == "UNCERTAIN_REVIEW" else "rejected",
        "plan": plan,
        "error_code": exc.code,
        "message": f"第 {revision} 版 {exc}",
    }


def _attempt(frozen: Doc, proposal: Doc, revision: int, review: Doc | None) -> Doc:
    try:
        plan = build_plan(frozen, proposal, revision=revision)
    except DeliveryError as exc:
        if review is not None:
            raise DeliveryError(
                "REVIEW_MISMATCH", f"review 第 {revision} 版无有效清单，请移除孤立复核"
            ) from exc
        if exc.code == "INVALID_FIELDS":
            raise
        return _failure(exc, revision, None)
    try:
        boundary = assess_boundary(frozen, plan, review)
    except DeliveryError as exc:
        if exc.code not in _REJECTIONS and exc.code != "UNCERTAIN_REVIEW":
            raise
        return _failure(exc, revision, plan)
    return {
        "ok": True,
        "dispatchable": False,
        "plan": plan,
        "boundary": boundary,
        "status": "review_required" if boundary == "review_required" else "preview",
        "pending": {
            "review": None if boundary == "reviewed" else plan["plan_sha256"],
            "external_dependencies": list(plan["external_dependencies"]),
        },
    }


def preview(frozen: Doc, proposals: list[Doc], reviews: list[Doc]) -> Doc:
    """Number attempts locally, including drafts rejected before a digest existed."""
    array(proposals, "proposals")
    if len(proposals) > MAX_ATTEMPTS:
        raise DeliveryError("INVALID_REVISION", "proposals 最多修正两次，请转人工处理")
    indexed = {}
    for i, review in enumerate(array(reviews, "reviews", empty=True)):
        revision = review.get("revision") if isinstance(review, dict) else None
        if type(revision) is not int or not 1 <= revision <= len(proposals) or revision in indexed:
            raise DeliveryError(
                "REVIEW_MISMATCH", f"reviews[{i}].revision 请匹配唯一有效的提案版本"
            )
        indexed[revision] = review
    result = _attempt(frozen, proposals[0], 1, indexed.get(1))
    for revision, proposal in enumerate(proposals[1:], start=2):
        if result["status"] != "replan":
            raise DeliveryError(
                "INVALID_REVISION", f"proposals 第 {revision - 1} 版未退回，请勿追加修订"
            )
        result = _attempt(frozen, proposal, revision, indexed.get(revision))
    return result


def _binding_keys(row: Doc, label: str) -> list[tuple[str, ...]]:
    repo = text(row["canonical_id"], f"{label}.canonical_id")
    path = text(row["worktree"], f"{label}.worktree")
    branch = text(row["branch"], f"{label}.branch").removeprefix("refs/heads/")
    if not path.startswith("/") or not branch:
        raise DeliveryError("BINDING_CONFLICT", f"{label} 请提供绝对工作树路径与分支名")
    keys: list[tuple[str, ...]] = [
        ("run_id", text(row["run_id"], f"{label}.run_id")),
        ("worktree", normpath("/" + path.lstrip("/"))),
        ("branch", repo, branch),
    ]
    if row["pr"] is not None:
        pr = fields(row["pr"], "platform repo number", f"{label}.pr")
        if type(pr["number"]) is not int or pr["number"] <= 0:
            raise DeliveryError("BINDING_CONFLICT", f"{label}.pr.number 请填写正整数")
        keys.append(
            (
                "pr",
                text(pr["platform"], f"{label}.pr.platform").casefold(),
                text(pr["repo"], f"{label}.pr.repo").casefold(),
                str(pr["number"]),
            )
        )
    return keys


def _check_digest(plan: Doc) -> None:
    if (
        not isinstance(plan, dict)
        or type(plan.get("revision")) is not int
        or not 1 <= plan["revision"] <= MAX_ATTEMPTS
    ):
        raise DeliveryError("INVALID_REVISION", "plan.revision 请提供初稿或两次修订之内的清单")
    if plan.get("plan_sha256") != digest({k: v for k, v in plan.items() if k != "plan_sha256"}):
        raise DeliveryError("PLAN_MISMATCH", "plan.plan_sha256 请核对原始清单摘要")


def check_revision(previous: Doc, current: Doc, *, activated: bool, bindings: list[Doc]) -> None:
    """Check two validated plans against a supplied snapshot of immutable bindings."""
    _check_digest(previous)
    _check_digest(current)
    if any(
        previous[k] != current[k] for k in ("delivery_id", "freeze_sha256", "design_sha256", "pins")
    ):
        raise DeliveryError("INVALID_REVISION", "plan 请沿用同一冻结和固定基线")
    valid = (
        previous["plan_sha256"] == current["plan_sha256"]
        if activated
        else current["revision"] == previous["revision"] + 1
    )
    if type(activated) is not bool or not valid:
        raise DeliveryError(
            "INVALID_REVISION", "plan.revision 请按连续版本修订，激活后仅可重放原清单"
        )
    prior = {u["id"]: u for u in previous["units"]}
    revised = {u["id"]: u for u in current["units"]}
    owners = set()
    resources: set[tuple[str, ...]] = set()
    for i, row in enumerate(array(bindings, "bindings", empty=True)):
        label = f"bindings[{i}]"
        fields(row, "delivery_id unit_id canonical_id run_id worktree branch pr", label)
        owner = unit_key(row["delivery_id"], row["unit_id"])
        delivery, uid = owner
        if owner in owners:
            raise DeliveryError("BINDING_CONFLICT", f"{label} 请勿重复绑定或改绑 {owner}")
        owners.add(owner)
        if delivery == current["delivery_id"] and (
            uid not in prior
            or prior[uid] != revised.get(uid)
            or current["pins"][prior[uid]["repo"]]["canonical_id"] != row["canonical_id"]
        ):
            raise DeliveryError("BINDING_CONFLICT", f"{label} 请保留已绑定单元 {owner} 及其仓库")
        for key in _binding_keys(row, label):
            if key in resources:
                raise DeliveryError(
                    "BINDING_CONFLICT", f"{label}.{key[0]} 请勿复用已绑定资源 {owner}"
                )
            resources.add(key)
