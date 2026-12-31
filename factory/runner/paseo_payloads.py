"""Strict decoders for the Paseo workspace CLI. Never infer ownership from a display name."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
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
    created_at: str | None = None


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
        _text(row, "createdAt") if row.get("createdAt") is not None else None,
    )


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


def server_identity(row: Row) -> str | None:
    for name in ("ServerId", "serverId", "server_id", "serverID", "ServerID"):
        value = row.get(name)
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{8,128}", value):
            return value
    return None
