"""Strict decoders for the Paseo workspace CLI. Never infer ownership from a display name."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Any, TypeVar

from factory.models import AgentStatus
from factory.runner.base import RunnerError
from factory.runner.paseo_helpers import (
    _extract_agent_id,
    _extract_status_text,
    evaluate_daemon_status_payload,
)

WORKSPACE_COMMANDS = {
    "run": {"--workspace", "--no-wait", "--label"},
    "ls": {"--global", "--all"},
    "project ls": set(),
    "project create": set(),
    "workspace ls": {"--background"},
    "workspace create": {"--isolation", "--project", "--path", "--title", "--no-background"},
    "workspace archive": set(),
}


@dataclass(frozen=True)
class Project:
    id: str
    path: str
    name: str


@dataclass(frozen=True)
class Workspace:
    id: str
    project_id: str | None
    path: str
    title: str
    background: bool
    project_name: str = ""
    isolation: str = "local"
    status: str = "ready"
    server_id: str | None = None
    accessible: bool | None = None
    aliases_consistent: bool = field(default=True, compare=False)


@dataclass(frozen=True)
class Agent:
    id: str
    workspace_id: str | None
    cwd: str
    status: str
    labels: dict[str, str]
    background_work: dict[str, int] | None = None
    waiting_on: int | None = None
    archived_at: str | None = None
    background: bool = False
    aliases_consistent: bool = field(default=True, compare=False)


Row = dict[str, Any]
Record = TypeVar("Record", Project, Workspace, Agent)


def unsupported(field: str) -> RunnerError:
    return RunnerError(f"Cannot verify Paseo CLI {field}", code="PASEO_UNSUPPORTED")


def _unique(pairs: list[tuple[str, Any]]) -> Row:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise unsupported("duplicate JSON keys")
    return obj


def _decode(raw: str) -> Any:
    try:
        return json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise unsupported("JSON") from None


def receipt(raw: str) -> Row:
    row = _decode(raw)
    if not isinstance(row, dict) or row.get("error") or row.get("warnings"):
        raise unsupported("receipt")
    return row


def inventory(raw: str, parse: Callable[[Row], Record]) -> list[Record]:
    rows = _decode(raw)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise unsupported("inventory")
    records = [parse(row) for row in rows]
    if len({r.id for r in records}) != len(records):
        raise unsupported("duplicate IDs")
    return records


def _text(row: Row, key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise unsupported(key)
    return value


def identifier(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_:-]*", value):
        raise unsupported("ID")
    return value


def _path(row: Row, key: str, home: str | None = None) -> str:
    value = _text(row, key)
    if home and (value == "~" or value.startswith("~/")):
        value = home + value[1:]
    if not PurePath(value).is_absolute():
        raise unsupported(key)
    return value


def project(row: Row) -> Project:
    return Project(identifier(row.get("projectId")), _path(row, "path"), _text(row, "name"))


def _consistent_aliases(row: Row, *fields: str) -> bool:
    """Preserve ambiguous display evidence without changing canonical CLI control fields."""
    canonical = {key.lower(): key for key in ("workspaceId", "cwd", "background", "status", *fields)}
    for key, value in row.items():
        spelling = key.replace("_", "").lower()
        if spelling == "agentid" and "id" in canonical:
            spelling = "id"
        if spelling == "state":
            spelling = "status"
        expected = canonical.get(spelling)
        if expected and key != expected and (
            expected not in row or type(value) is not type(row[expected]) or value != row[expected]
        ):
            return False
    return True


def workspace(row: Row) -> Workspace:
    if not isinstance(row.get("background"), bool):
        raise unsupported("background")
    return Workspace(
        identifier(row.get("workspaceId")),
        identifier(row["projectId"]) if "projectId" in row else None,
        _path(row, "cwd"),
        _text(row, "name"),
        row["background"],
        _text(row, "project"),
        _text(row, "isolation"),
        _text(row, "status"),
        server_identity(row),
        accessible(row),
        _consistent_aliases(row, "projectId", "name", "project", "isolation"),
    )


def agent(row: Row, home: str) -> Agent:
    agent_id = identifier(row.get("id"))
    if len(agent_id) <= 7 or row.get("shortId") != agent_id[:7]:
        raise unsupported("agent ID")
    labels = row.get("labels")
    if not isinstance(labels, dict) or not all(isinstance(v, str) for v in labels.values()):
        raise unsupported("labels")
    if "workspaceId" not in row or not isinstance(row.get("background"), bool):
        raise unsupported("agent membership")
    work = row.get("backgroundWork")
    if "backgroundWork" in row and (
        not isinstance(work, dict)
        or "count" not in work
        or any(type(v) is not int or v < 0 for v in work.values())
    ):
        raise unsupported("backgroundWork")
    waiting = row.get("waitingOn")
    if "waitingOn" in row and (type(waiting) is not int or waiting < 0):
        raise unsupported("waitingOn")
    return Agent(
        agent_id,
        identifier(row["workspaceId"]) if row["workspaceId"] is not None else None,
        _path(row, "cwd", home),
        _text(row, "status"),
        labels,
        work,
        waiting,
        _text(row, "archivedAt") if row.get("archivedAt") is not None else None,
        row["background"],
        _consistent_aliases(row, "id", "shortId", "labels", "backgroundWork", "waitingOn", "archivedAt"),
    )


def check_inspect_fields(
    agent: Agent, raw: dict[str, Any], *, stopping: bool = False, allow_background: bool = False
) -> None:
    # An individual stage may already be archived before its workspace.
    closed = bool(agent.archived_at)
    expected = {
        "id": agent.id,
        "agentId": agent.id,
        "workspaceId": agent.workspace_id,
        "cwd": agent.cwd,
        "status": agent.status,
        "background": agent.background if allow_background else False,
        "pendingPermissions": [],
        "archived": closed,
        "archivedAt": agent.archived_at,
        "waitingOn": agent.waiting_on,
        "backgroundWork": agent.background_work,
    }
    if stopping and agent.status in {"initializing", "running"}:
        pending = field_value(raw, "PendingPermissions", "pendingPermissions", "pending_permissions")
        if isinstance(pending, list):
            expected["pendingPermissions"] = pending
    expected = {k.lower(): value for k, value in expected.items()}
    expected["state"] = agent.status
    for key, value in raw.items():
        field = key.replace("_", "").lower()
        if field in expected and (
            type(value) is not type(expected[field]) or value != expected[field]
        ):
            raise ValueError("Conflicting inspection evidence")


def check_activity(
    agent: Agent, raw: dict[str, Any], *, archived: bool, attention: bool, allow_background: bool = False
) -> None:
    check_inspect_fields(agent, raw, allow_background=allow_background)
    closed = bool(agent.archived_at)
    if archived and (
        not closed or agent.status != "closed" or not {"Archived", "ArchivedAt", "PendingPermissions"} <= raw.keys()
    ):
        raise ValueError("Unconfirmed archived member")
    if agent.background_work is not None:
        if (
            not agent.background_work
            or any(agent.background_work.values())
            or agent.waiting_on != 0
        ):
            raise ValueError("Unsafe activity counters")
        if not attention:
            return
    # Paseo 0.23 omits zero background work and, once archived, the waiting count.
    if (
        not {"PendingPermissions", "Archived", "ArchivedAt"} <= raw.keys()
        or (
            agent.status != ("closed" if closed else "idle")
            and not (allow_background and not closed and agent.status == "completed")
        )
        or agent.waiting_on != (None if closed else 0)
    ):
        raise ValueError("Incomplete activity evidence")


def stage_receipt(raw: str, expected: str) -> str:
    row = receipt(raw)
    if not _consistent_aliases(row, "agentId", "archivedAt", "archived") or row.get("archived", True) is not True:
        raise unsupported("contradictory stage archive receipt")
    if row.get("agentId") != expected or any(
        row[k] != expected for k in ("id", "Id", "AgentId", "agent_id") if k in row
    ):
        raise unsupported("stage archive identity")
    if row.get("status") == "failed":
        raise RunnerError("Stage archive rejected", code="ARCHIVE_FAILED")
    if row.get("status") != "archived" or row.get("ok", True) is not True:
        raise unsupported("stage archive acknowledgement")
    return _text(row, "archivedAt")


def confirm_archive(raw: str, expected: str) -> None:
    row = receipt(raw)
    if row.get("workspaceId") != expected or row.get("status") != "archived":
        raise unsupported("archive acknowledgement")
    _text(row, "archivedAt")


_TIMEOUT_MARKERS: tuple[str, ...] = ("timed out", "timeout", "deadline exceeded")
_DAEMON_ERROR_MARKERS: tuple[str, ...] = (
    "econnrefused",
    "enoent",
    "not running",
    "cannot connect",
    "failed to connect",
    "daemon",
)


def parse_json_dict(stdout: str, *, context: str) -> dict[str, Any]:
    stripped = stdout.strip()
    if not stripped:
        raise RunnerError(
            f"Empty JSON stdout from paseo {context}",
            code="RUNNER_UNAVAILABLE",
        )
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        snippet = stripped[:200]
        raise RunnerError(
            f"Malformed JSON from paseo {context}: {snippet!r}",
            code="RUNNER_UNAVAILABLE",
        ) from exc
    if not isinstance(parsed, dict):
        raise RunnerError(
            f"Expected JSON object from paseo {context}, got {type(parsed).__name__}",
            code="RUNNER_UNAVAILABLE",
        )
    return parsed


def wait_timeout(agent_id: str, returncode: int, stdout: str, stderr: str) -> AgentStatus | None:
    raw_payload: dict[str, Any] = {}
    if stdout.strip():
        try:
            maybe = json.loads(stdout.strip())
            if isinstance(maybe, dict):
                raw_payload = maybe
        except json.JSONDecodeError:
            raw_payload = {}
    status_from_json = _extract_status_text(raw_payload) if raw_payload else None
    combined_low = f"{stdout}\n{stderr}".lower()
    is_daemon_err = any(m in combined_low for m in _DAEMON_ERROR_MARKERS)
    is_timeout = status_from_json == "timeout" or (
        not is_daemon_err and any(m in combined_low for m in _TIMEOUT_MARKERS)
    )
    if is_timeout:
        return AgentStatus(
            agent_id=_extract_agent_id(raw_payload) or agent_id,
            status="timeout",
            exit_code=returncode,
            raw=raw_payload or {"stderr": stderr.strip(), "stdout": stdout.strip()},
        )
    return None


def daemon_health(raw: str) -> tuple[bool, str]:
    try:
        payload = _decode(raw)
    except RunnerError:
        return False, "paseo status returned invalid JSON"
    if not isinstance(payload, dict):
        return False, "paseo status returned non-object JSON"

    return evaluate_daemon_status_payload(payload)

def json_list(raw: str, context: str, list_keys: tuple[str, ...]) -> tuple[list[Row] | None, str | None]:
    try:
        parsed = _decode(raw)
    except RunnerError:
        return None, f"paseo {context} returned invalid JSON"
    items: Any = parsed if isinstance(parsed, list) else (
        next((parsed[k] for k in list_keys if isinstance(parsed.get(k), list)), None)
        if isinstance(parsed, dict)
        else None
    )
    if not isinstance(items, list):
        return None, f"paseo {context} returned unexpected JSON shape"
    return [item for item in items if isinstance(item, dict)], None


def field_value(row: Row, *names: str) -> Any:
    """Require exact agreement across spellings, including boolean types."""
    values = [row[name] for name in names if name in row]
    if not values or any(type(v) is not type(values[0]) or v != values[0] for v in values):
        return None
    return values[0]


def server_identity(row: Row) -> str | None:
    value = field_value(row, "ServerId", "serverId", "server_id", "serverID", "ServerID")
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{8,128}", value) else None


def accessible(row: Row) -> bool | None:
    value = field_value(row, "Accessible", "accessible")
    return value if isinstance(value, bool) else None


def native_parent(row: Row, origin: str | None) -> str:
    keys = ("ParentAgentId", "parentAgentId", "parent_agent_id", "ParentId", "parentId", "parent_id")
    if not origin or not any(k in row for k in keys):
        return "unknown"
    return "verified" if field_value(row, *keys) == origin else "conflict"


def native_title(row: Row) -> str | None:
    title = field_value(row, "Title", "title")
    return title if isinstance(title, str) and title.isprintable() and "://" not in title else None


def active_inspection(raw: Row, status: str) -> bool:
    for key in ("WaitingOn", "waitingOn", "waiting_on"):
        if key in raw and (type(raw[key]) is not int or raw[key] != 0):
            return False
    for key in ("BackgroundWork", "backgroundWork", "background_work"):
        if key in raw:
            work = raw[key]
            if not isinstance(work, dict) or "count" not in work or any(
                type(value) is not int or value != 0 for value in work.values()
            ):
                return False
    return (accessible(raw) is True
            and field_value(raw, "Archived", "archived") is False
            and any(k in raw for k in ("ArchivedAt", "archivedAt"))
            and all(raw.get(k) is None for k in ("ArchivedAt", "archivedAt"))
            and field_value(raw, "PendingPermissions", "pendingPermissions") == []
            and field_value(raw, "Status", "status", "state") == status)
