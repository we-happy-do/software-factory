"""Multi-process E2E tests for Paseo origin_agent_id binding across all dispatch/relay/resume paths.

Exercises the real `factory.cli`, `FactoryEngine`, `PaseoRunner`, `GitHubAdapter`,
`queue_relay`, and `watchdog` (NO `FACTORY_TEST_STUB_MODE`), using deterministic
fake `paseo` and `gh` executables on `PATH` that record actual subprocess
environments seen by `paseo run` and every `paseo send` callback/progress update.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from typing import Any

from factory.models import ActiveAgentRef
from factory.states import State
from factory.store import RunStore, parse_pid_text, probe_lock

_WORKTREE_ROOT = Path(__file__).resolve().parent.parent

_VALID_DESIGN_MD = """# Origin Agent Binding E2E Design

## Intent
Verify origin_agent_id binding and PASEO_WORKSPACE_ID stripping end-to-end.

## Goals / Non-Goals
- Goal: Every stage `paseo run` inherits `origin_agent_id` and strips `PASEO_WORKSPACE_ID`.
- Non-Goal: Altering unrelated runner or queue contracts.

## Constraints
- Python 3.10+ standard library only.

## Approaches
- Approach A (selected): Isolated subprocess env constructed per `paseo run`.

## What's Left to the Builder
- Deterministic multi-process E2E coverage across all dispatch paths.
"""


def _run_git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Origin Binding Test",
            "GIT_AUTHOR_EMAIL": "origin-test@example.com",
            "GIT_COMMITTER_NAME": "Origin Binding Test",
            "GIT_COMMITTER_EMAIL": "origin-test@example.com",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return proc.stdout.strip()


def _init_git_repo_with_remote(base_dir: Path, name: str) -> tuple[Path, Path]:
    repo_dir = base_dir / name
    remote_dir = base_dir / f"{name}.git"
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(repo_dir, "init", "-b", "main")
    _run_git(repo_dir, "config", "user.name", "Origin Binding Test")
    _run_git(repo_dir, "config", "user.email", "origin-test@example.com")
    (repo_dir / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    ratchet = repo_dir / "tests" / "arch" / "ratchet-baseline.json"
    ratchet.parent.mkdir(parents=True, exist_ok=True)
    ratchet.write_text('{"defaultMaxSourceLines": 500}\n', encoding="utf-8")
    _run_git(repo_dir, "add", "-A")
    _run_git(repo_dir, "commit", "-m", f"chore: init {name}")

    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(remote_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    _run_git(repo_dir, "remote", "add", "origin", str(remote_dir))
    _run_git(repo_dir, "push", "-u", "origin", "main")
    return repo_dir, remote_dir


def _build_fake_paseo_script(state_dir: Path) -> str:
    return textwrap.dedent(
        f"""\
        #!{sys.executable}
        from __future__ import annotations

        import fcntl
        import json
        import os
        import re
        import sys
        import tempfile
        import time
        from pathlib import Path

        STATE_DIR = Path({str(state_dir)!r})
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        AGENTS_DIR = STATE_DIR / "agents"
        AGENTS_DIR.mkdir(parents=True, exist_ok=True)
        BEHAVIOR_FILE = STATE_DIR / "paseo_behavior.json"
        RUN_LOG = STATE_DIR / "paseo_run_events.jsonl"
        SEND_LOG = STATE_DIR / "paseo_send_events.jsonl"
        INSPECT_LOG = STATE_DIR / "paseo_inspect_events.jsonl"
        COUNTERS_FILE = STATE_DIR / "paseo_counters.json"
        LOCK_FILE = STATE_DIR / "paseo.lock"


        def _save_agent(path, meta):
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
                json.dump(meta, tmp)
            os.replace(tmp.name, path)


        def _append_jsonl(path: Path, record: dict) -> None:
            with LOCK_FILE.open("a+", encoding="utf-8") as lfh:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
                try:
                    with path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(record, ensure_ascii=False) + "\\n")
                finally:
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


        def _bump_counter(key: str) -> int:
            with LOCK_FILE.open("a+", encoding="utf-8") as lfh:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
                try:
                    data = {{}}
                    if COUNTERS_FILE.is_file():
                        data = json.loads(COUNTERS_FILE.read_text(encoding="utf-8"))
                    val = int(data.get(key, 0)) + 1
                    data[key] = val
                    COUNTERS_FILE.write_text(json.dumps(data), encoding="utf-8")
                    return val
                finally:
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


        def _load_behavior() -> dict:
            if BEHAVIOR_FILE.is_file():
                return json.loads(BEHAVIOR_FILE.read_text(encoding="utf-8"))
            return {{}}


        def _extract_result_path(prompt: str) -> str:
            m = re.search(r"结束前必须将合法 UTF-8 JSON 写入 `([^`]+)`", prompt)
            if m:
                return m.group(1)
            m2 = re.search(r"`([^`]+/results/[^`]+\\.json)`", prompt)
            if m2:
                return m2.group(1)
            return ""


        def _handle_run(args: list[str]) -> int:
            workspace = args[args.index("--workspace")+1] if "--workspace" in args else None
            cwd = json.loads((STATE_DIR / (workspace + ".json")).read_text())["cwd"] if workspace else ""
            title = ""
            labels: dict[str, str] = {{}}
            prompt = ""
            i = 0
            while i < len(args):
                tok = args[i]
                if tok == "--":
                    prompt = " ".join(args[i + 1 :])
                    break
                if tok == "--cwd" and i + 1 < len(args):
                    cwd = args[i + 1]
                    i += 2
                    continue
                if tok == "--title" and i + 1 < len(args):
                    title = args[i + 1]
                    i += 2
                    continue
                if tok == "--label" and i + 1 < len(args):
                    raw = args[i + 1]
                    if "=" in raw:
                        k, v = raw.split("=", 1)
                        labels[k] = v
                    i += 2
                    continue
                i += 1

            run_id = labels.get("factory_run", "")
            stage = labels.get("factory_stage", "")
            round_num = labels.get("factory_round", "1")
            result_path = _extract_result_path(prompt)
            attempt_key = f"run_attempt:{{run_id}}:{{stage}}:{{round_num}}"
            attempt = _bump_counter(attempt_key)

            _append_jsonl(
                RUN_LOG,
                {{
                    "run_id": run_id,
                    "stage": stage,
                    "round": round_num,
                    "attempt": attempt,
                    "workspace_id": workspace,
                    "dispatch": labels.get("factory_dispatch"),
                    "cwd": cwd,
                    "title": title,
                    "has_paseo_agent_id": "PASEO_AGENT_ID" in os.environ,
                    "env_paseo_agent_id": os.environ.get("PASEO_AGENT_ID"),
                    "has_paseo_workspace_id": "PASEO_WORKSPACE_ID" in os.environ,
                    "env_paseo_workspace_id": os.environ.get("PASEO_WORKSPACE_ID"),
                    "env_paseo_host": os.environ.get("PASEO_HOST"),
                    "env_paseo_home": os.environ.get("PASEO_HOME"),
                    "pid": os.getpid(),
                }},
            )

            behavior = _load_behavior()

            # Non-retryable daemon failure for unresolvable origin_agent_id
            fail_origins = behavior.get("fail_daemon_for_origin_ids") or {{}}
            cur_origin = os.environ.get("PASEO_AGENT_ID", "")
            if cur_origin and cur_origin in fail_origins:
                msg = str(fail_origins[cur_origin])
                sys.stderr.write(msg + "\\n")
                return 1

            # Transient AGENT_CREATE_FAILED retry simulation
            transient_map = behavior.get("transient_fail_counts") or {{}}
            stage_key = f"{{run_id}}:{{stage}}"
            if stage_key in transient_map and attempt <= int(transient_map[stage_key]):
                err_payload = {{
                    "error": {{
                        "code": "AGENT_CREATE_FAILED",
                        "message": f"transient daemon busy (attempt {{attempt}})",
                    }}
                }}
                sys.stderr.write(json.dumps(err_payload) + "\\n")
                return 1

            seq = _bump_counter("agent_seq")
            agent_id = f"ag-{{run_id}}-{{stage}}-r{{round_num}}-{{seq}}"
            meta = {{
                "agent_id": agent_id,
                "run_id": run_id,
                "stage": stage,
                "round": round_num,
                "cwd": cwd,
                "result_path": result_path,
                "workspaceId": workspace,
                "labels": labels,
                "status": "running",
            }}
            _save_agent(AGENTS_DIR / f"{{agent_id}}.json", meta)
            sys.stderr.write("Using workspace " + str(workspace))
            if behavior.get("transient_after_create") == stage:
                sys.stderr.write(json.dumps(dict(error=dict(code="AGENT_CREATE_FAILED", message="busy"))))
                return 1
            if behavior.get("duplicate") == stage:
                duplicate = dict(meta, agent_id=agent_id+"-other")
                _save_agent(AGENTS_DIR / (duplicate["agent_id"]+".json"), duplicate)
                Path(result_path).write_bytes(b"unchanged")
                return 1
            if behavior.get("lost_response") == stage:
                return 1
            receipt = dict(agentId=agent_id, cwd=cwd)
            if behavior.get("wrong_id") == stage:
                receipt["agentId"] = "another-agent-id"
            if behavior.get("wrong_cwd") == stage:
                receipt["cwd"] = "/unrelated"
            sys.stdout.write(json.dumps(receipt) + "\\n")
            return 0


        def _complete_stage_work(meta: dict, behavior: dict) -> None:
            run_id = meta["run_id"]
            stage = meta["stage"]
            round_num = int(meta.get("round") or 1)
            cwd = Path(meta["cwd"])
            result_path = Path(meta["result_path"])
            result_path.parent.mkdir(parents=True, exist_ok=True)
            stage_key = f"{{run_id}}:{{stage}}"

            needs_human_once = set(behavior.get("needs_human_once") or [])
            if stage_key in needs_human_once:
                nh_count = _bump_counter(f"needs_human:{{stage_key}}")
                if nh_count == 1:
                    result_path.write_text(
                        json.dumps(
                            {{
                                "status": "needs_human",
                                "needs_human_reason": f"Human approval requested for {{run_id}}/{{stage}}",
                                "summary": "Paused awaiting human decision",
                            }}
                        ),
                        encoding="utf-8",
                    )
                    return

            if stage == "planning":
                result_path.write_text(
                    json.dumps(
                        {{
                            "status": "completed",
                            "commit_message": f"feat(demo): deliver {{run_id}}",
                            "artifacts": ["plan.md"],
                            "summary": "planning completed",
                        }}
                    ),
                    encoding="utf-8",
                )
            elif stage == "implementing":
                target_file = cwd / f"feature-{{run_id}}.txt"
                prev = target_file.read_text(encoding="utf-8") if target_file.is_file() else ""
                target_file.write_text(prev + f"implemented {{run_id}} r{{round_num}}\\n", encoding="utf-8")
                result_path.write_text(
                    json.dumps(
                        {{
                            "status": "completed",
                            "modified_working_tree": True,
                            "summary": "implementing completed",
                        }}
                    ),
                    encoding="utf-8",
                )
            elif stage == "verifying_audit":
                result_path.write_text(
                    json.dumps(
                        {{
                            "status": "passed",
                            "commit_message": f"feat(demo): deliver {{run_id}}",
                            "defects": [],
                            "summary": "verifying_audit passed",
                        }}
                    ),
                    encoding="utf-8",
                )
            elif stage == "reviewing":
                import subprocess
                head_sha = subprocess.check_output(
                    ["git", "-C", str(cwd), "rev-parse", "HEAD"], text=True
                ).strip()
                csr_dir = result_path.parent.parent / f"csr-r{{round_num}}"
                csr_dir.mkdir(parents=True, exist_ok=True)
                (csr_dir / "preflight.json").write_text(
                    json.dumps(
                        {{
                            "round": round_num,
                            "config": {{"strictness": 2}},
                            "pr_info": {{"head_sha": head_sha}},
                        }}
                    ),
                    encoding="utf-8",
                )
                final_path = csr_dir / "final.json"
                final_path.write_text(
                    json.dumps(
                        {{
                            "round": round_num,
                            "strictness": 2,
                            "score_result": {{
                                "merge_allowed": True,
                                "score": 98,
                                "blocking_counts": {{"P0": 0, "P1": 0}},
                                "verdict": "PASS",
                            }},
                            "findings": [],
                        }}
                    ),
                    encoding="utf-8",
                )
                result_path.write_text(
                    json.dumps(
                        {{
                            "status": "completed",
                            "csr_run_dir": str(csr_dir),
                            "final_json_path": str(final_path),
                            "summary": "CSR approved",
                        }}
                    ),
                    encoding="utf-8",
                )
            else:
                result_path.write_text(
                    json.dumps(
                        {{
                            "status": "completed",
                            "modified_working_tree": False,
                            "summary": f"{{stage}} completed",
                        }}
                    ),
                    encoding="utf-8",
                )


        def _handle_wait(args: list[str]) -> int:
            agent_id = args[0]
            meta_file = AGENTS_DIR / f"{{agent_id}}.json"
            if not meta_file.is_file():
                sys.stderr.write(f"Unknown agent {{agent_id}}\\n")
                return 1
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            behavior = _load_behavior()
            stage_key = f"{{meta['run_id']}}:{{meta['stage']}}"

            # Optional gate barrier for deterministic concurrency/queueing tests
            gates = behavior.get("wait_gates") or {{}}
            if stage_key in gates:
                gate_cfg = gates[stage_key]
                ready_file = Path(gate_cfg["ready_file"])
                release_file = Path(gate_cfg["release_file"])
                ready_file.parent.mkdir(parents=True, exist_ok=True)
                ready_file.write_text(f"{{os.getpid()}}\\n", encoding="utf-8")
                deadline = time.monotonic() + 25.0
                while not release_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)

            # Optional abnormal worker crash simulation (SIGKILL parent worker)
            crash_stages = set(behavior.get("crash_worker_on_wait") or [])
            if stage_key in crash_stages:
                import signal
                os.kill(os.getppid(), signal.SIGKILL)
                time.sleep(0.5)
                return 1

            # Optional delay (e.g., to trigger HEARTBEAT callback)
            delays = behavior.get("wait_delay_sec") or {{}}
            if stage_key in delays:
                time.sleep(float(delays[stage_key]))

            _complete_stage_work(meta, behavior)
            meta["status"] = "idle"
            _save_agent(meta_file, meta)
            sys.stdout.write(json.dumps({{"id": agent_id, "status": "completed", "exitCode": 0}}) + "\\n")
            return 0


        def _handle_inspect(args: list[str]) -> int:
            agent_id = args[0]
            _append_jsonl(
                INSPECT_LOG,
                {{
                    "agent_id": agent_id,
                    "has_paseo_agent_id": "PASEO_AGENT_ID" in os.environ,
                    "env_paseo_agent_id": os.environ.get("PASEO_AGENT_ID"),
                }},
            )
            meta_file = AGENTS_DIR / f"{{agent_id}}.json"
            if not meta_file.is_file():
                sys.stderr.write(f"Unknown agent {{agent_id}}\\n")
                return 1
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            if _load_behavior().get("join_during_inspect"):
                other = dict(meta, agent_id="late-user", labels={{}})
                _save_agent(AGENTS_DIR / "late-user.json", other)
            if _load_behavior().get("warn_inspect"):
                sys.stderr.write("incomplete inspection")
            status = meta.get("status", "completed")
            sys.stdout.write(json.dumps({{"Id": agent_id, "Status": status, "Cwd": meta["cwd"],
                "Archived": bool(meta.get("archivedAt")), "ArchivedAt": meta.get("archivedAt"),
                "PendingPermissions": ["ask"] if _load_behavior().get("permission_idle")==meta.get("stage","-") else []}}) + "\\n")
            return 0


        def _handle_send(args: list[str]) -> int:
            target = args[0]
            behavior = ""
            prompt = ""
            i = 1
            while i < len(args):
                if args[i] == "--behavior" and i + 1 < len(args):
                    behavior = args[i + 1]
                    i += 2
                    continue
                if args[i] == "--prompt" and i + 1 < len(args):
                    prompt = args[i + 1]
                    i += 2
                    continue
                i += 1
            ev_match = re.search(r"\\[factory-notify\\]\\s+([A-Z_]+)", prompt)
            rid_match = re.search(r"^repo=.+? run_id=`([\\w.-]+)` State: [A-Z_]+$", prompt, re.MULTILINE)
            _append_jsonl(
                SEND_LOG,
                {{
                    "target_agent_id": target,
                    "behavior": behavior,
                    "event": ev_match.group(1) if ev_match else "",
                    "run_id": rid_match.group(1) if rid_match else "",
                    "prompt": prompt,
                    "env_paseo_agent_id": os.environ.get("PASEO_AGENT_ID"),
                }},
            )
            sys.stdout.write(json.dumps({{"ok": True}}) + "\\n")
            return 0


        def main() -> int:
            args = sys.argv[1:]
            if not args:
                return 1
            cmd = args[0]
            if cmd in ("project", "workspace", "ls"):
                def option(flag):
                    return args[args.index(flag)+1]
                if cmd == "ls":
                    rows = []
                    for file in AGENTS_DIR.glob("*.json"):
                        m = json.loads(file.read_text())
                        aid = m["agent_id"]
                        rows.append(dict(id=aid, shortId=aid[:7], background=False,
                                         workspaceId=m.get("workspaceId"), labels=m.get("labels", {{}}),
                                         cwd=m["cwd"], status=m["status"],
                                         waitingOn=int(_load_behavior().get("waiting_idle")==m.get("stage","-")),
                                         backgroundWork=dict(count=int(_load_behavior().get("busy_idle")==m.get("stage","-"))),
                                         archivedAt=m.get("archivedAt")))
                    print(json.dumps(rows))
                elif args[1] == "create":
                    key = cmd + "-" + str(_bump_counter(cmd))
                    if cmd == "project":
                        item = dict(projectId=key, name=Path(args[2]).name, path=args[2])
                    else:
                        project = json.loads((STATE_DIR / (option("--project") + ".json")).read_text())
                        item = dict(workspaceId=key, project=project["name"], cwd=option("--path"),
                                    name=option("--title"), background=False, isolation=option("--isolation"), status="done")
                    tmp = STATE_DIR / (key+".tmp")
                    tmp.write_text(json.dumps(item))
                    tmp.replace(STATE_DIR / (key+".json"))
                    print(json.dumps(item))
                elif args[1] == "archive" and "--force" not in args:
                    if spy := _load_behavior().get("observe_state"):
                        state = json.loads(Path(spy).read_text())
                        _append_jsonl(STATE_DIR / "archive.jsonl", dict(
                            workspace=args[2], delivery=state["state"], exists=Path(state["worktree_path"]).exists(),
                            archive=state["paseo_workspace"]["archive_status"]))
                    if _load_behavior().get("fail_archive"):
                        return 1
                    (STATE_DIR / (args[2]+".json")).rename(STATE_DIR / (args[2]+".archived"))
                    if not _load_behavior().get("leave_members_open"):
                        for path in AGENTS_DIR.glob("*.json"):
                            member = json.loads(path.read_text())
                            if member.get("workspaceId") == args[2]:
                                member["status"] = "closed"
                                member.setdefault("archivedAt", "2026-12-29T00:00:00Z")
                                _save_agent(path, member)
                    if _load_behavior().get("replace_workspace"):
                        ws = json.loads((STATE_DIR / (args[2]+".archived")).read_text())
                        ws["workspaceId"] = "workspace-user"
                        (STATE_DIR / "workspace-user.json").write_text(json.dumps(ws))
                    if _load_behavior().get("join_after_archive"):
                        meta = json.loads(next(AGENTS_DIR.glob("*.json")).read_text())
                        meta.update(agent_id="after-archive", status="running", labels={{}})
                        _save_agent(AGENTS_DIR / "after-archive.json", meta)
                    if _load_behavior().get("lose_archive_ack"):
                        return 1
                    print(json.dumps(dict(workspaceId=args[2], status="archived", archivedAt="2026-12-29T00:00:00Z")))
                else:
                    return 1
                return 0
            if cmd == "run":
                return _handle_run(args[1:])
            if cmd == "wait":
                return _handle_wait(args[1:])
            if cmd == "inspect":
                return _handle_inspect(args[1:])
            if cmd == "send":
                return _handle_send(args[1:])
            if cmd == "logs":
                sys.stdout.write("[]\\n")
                return 0
            if cmd in {{"stop", "archive"}}:
                path = AGENTS_DIR / (args[1]+".json")
                item = json.loads(path.read_text())
                if cmd == "stop":
                    if _load_behavior().get("fail_stop"):
                        return 1
                    item["status"] = "closed"
                else:
                    _append_jsonl(STATE_DIR / "agent-archive.jsonl", dict(agent=args[1]))
                    if spy := _load_behavior().get("observe_stage"):
                        state = json.loads(Path(spy).read_text())
                        _append_jsonl(STATE_DIR / "stages.jsonl", dict(agent=args[1], state=state))
                    item["status"] = "closed"
                    item["archivedAt"] = "2026-12-29T00:00:00Z"
                    if not _load_behavior().get("lose_stage_ack"):
                        print(json.dumps(dict(agentId=args[1], status="archived", archivedAt=item["archivedAt"])))
                _save_agent(path, item)
                return 0
            if cmd == "status":
                sys.stdout.write(json.dumps({{"localDaemon": "running", "connectedDaemon": "reachable", "providers": []}}) + "\\n")
                return 0
            sys.stderr.write(f"Unsupported fake paseo command: {{args!r}}\\n")
            return 1


        if __name__ == "__main__":
            raise SystemExit(main())
        """
    )


def _build_fake_gh_script(state_dir: Path) -> str:
    return textwrap.dedent(
        f"""\
        #!{sys.executable}
        from __future__ import annotations

        import fcntl
        import json
        import subprocess
        import sys
        from pathlib import Path

        STATE_DIR = Path({str(state_dir)!r})
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        GH_DB = STATE_DIR / "gh_prs.json"
        GH_LOCK = STATE_DIR / "gh.lock"


        def _git(*args: str) -> str:
            return subprocess.check_output(["git", *args], text=True).strip()


        def _load_db() -> dict:
            if GH_DB.is_file():
                return json.loads(GH_DB.read_text(encoding="utf-8"))
            return {{"next_num": 1, "prs": {{}}}}


        def _save_db(db: dict) -> None:
            GH_DB.write_text(json.dumps(db, ensure_ascii=False, indent=2), encoding="utf-8")


        def _repo_key() -> str:
            return _git("rev-parse", "--git-common-dir")


        def _pr_snapshot(pr: dict) -> dict:
            return {{
                "number": pr["number"],
                "url": pr["url"],
                "state": pr["state"],
                "isDraft": False,
                "headRefName": pr["head"],
                "baseRefName": pr["base"],
                "headRefOid": pr["head_sha"],
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "title": pr["title"],
                "body": pr["body"],
            }}


        def main() -> int:
            args = sys.argv[1:]
            if not args:
                return 1
            if args[:2] == ["auth", "status"]:
                sys.stdout.write("Logged in to github.com as test-user\\n")
                return 0
            if args[0] != "pr" or len(args) < 2:
                sys.stderr.write(f"Unsupported fake gh command: {{args!r}}\\n")
                return 1

            sub = args[1]
            with GH_LOCK.open("a+", encoding="utf-8") as lfh:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
                try:
                    db = _load_db()
                    rkey = _repo_key()
                    if sub == "list":
                        head = ""
                        for i in range(2, len(args) - 1):
                            if args[i] == "--head":
                                head = args[i + 1]
                        items = [
                            _pr_snapshot(pr)
                            for pr in db["prs"].values()
                            if pr["repo_key"] == rkey and pr["state"] == "OPEN" and (not head or pr["head"] == head)
                        ]
                        sys.stdout.write(json.dumps(items) + "\\n")
                        return 0

                    if sub == "create":
                        base = "main"
                        head = ""
                        title = ""
                        body = ""
                        i = 2
                        while i < len(args) - 1:
                            if args[i] == "--base":
                                base = args[i + 1]
                                i += 2
                            elif args[i] == "--head":
                                head = args[i + 1]
                                i += 2
                            elif args[i] == "--title":
                                title = args[i + 1]
                                i += 2
                            elif args[i] == "--body":
                                body = args[i + 1]
                                i += 2
                            else:
                                i += 1
                        num = int(db["next_num"])
                        db["next_num"] = num + 1
                        head_sha = _git("rev-parse", "HEAD")
                        url = f"https://github.com/example/demo/pull/{{num}}"
                        db["prs"][str(num)] = {{
                            "number": num,
                            "url": url,
                            "state": "OPEN",
                            "repo_key": rkey,
                            "base": base,
                            "head": head,
                            "head_sha": head_sha,
                            "title": title,
                            "body": body,
                            "merge_sha": None,
                        }}
                        _save_db(db)
                        sys.stdout.write(url + "\\n")
                        return 0

                    if sub == "edit":
                        num = args[2]
                        pr = db["prs"][num]
                        i = 3
                        while i < len(args) - 1:
                            if args[i] == "--title":
                                pr["title"] = args[i + 1]
                                i += 2
                            elif args[i] == "--body":
                                pr["body"] = args[i + 1]
                                i += 2
                            else:
                                i += 1
                        pr["head_sha"] = _git("rev-parse", "HEAD")
                        _save_db(db)
                        return 0

                    if sub == "view":
                        num = args[2]
                        pr = db["prs"][num]
                        fields = ""
                        for i in range(3, len(args) - 1):
                            if args[i] == "--json":
                                fields = args[i + 1]
                        if "statusCheckRollup" in fields:
                            out = {{
                                "statusCheckRollup": [
                                    {{"name": "ci", "bucket": "pass", "state": "SUCCESS"}}
                                ],
                                "headRefOid": pr["head_sha"],
                                "mergeStateStatus": "CLEAN",
                            }}
                        elif "mergeCommit" in fields:
                            out = {{"mergeCommit": {{"oid": pr["merge_sha"] or pr["head_sha"]}}}}
                        else:
                            out = _pr_snapshot(pr)
                        sys.stdout.write(json.dumps(out) + "\\n")
                        return 0

                    if sub == "merge":
                        num = args[2]
                        pr = db["prs"][num]
                        head_sha = pr["head_sha"]
                        pr["state"] = "MERGED"
                        pr["merge_sha"] = head_sha
                        _save_db(db)
                        # Best-effort fast-forward origin/main if ancestor so auto-pull works
                        remote_url = _git("remote", "get-url", "origin")
                        check_anc = subprocess.run(
                            ["git", "-C", remote_url, "merge-base", "--is-ancestor", "refs/heads/main", head_sha],
                            capture_output=True,
                            check=False,
                        )
                        if check_anc.returncode == 0:
                            subprocess.run(
                                ["git", "-C", remote_url, "update-ref", "refs/heads/main", head_sha],
                                capture_output=True,
                                check=False,
                            )
                        return 0

                    sys.stderr.write(f"Unsupported fake gh pr subcommand: {{sub!r}}\\n")
                    return 1
                finally:
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


        if __name__ == "__main__":
            raise SystemExit(main())
        """
    )


class _E2EHarness:
    """Isolated multi-process E2E harness with real CLI and fake paseo/gh on PATH."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.state_dir = tmp_path / "fake-state"
        self.bin_dir = tmp_path / "bin"
        self.queue_dir = tmp_path / "queue-state"
        self.lock_dir = tmp_path / "paseo-locks"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.queue_dir.mkdir(parents=True, exist_ok=True)
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        self.design_path = tmp_path / "design.md"
        self.design_path.write_text(_VALID_DESIGN_MD, encoding="utf-8")
        self.run_dirs: list[Path] = []
        self.gate_release_files: list[Path] = []
        self.gate_ready_files: list[Path] = []
        self._install_fake_binaries()

    def _install_fake_binaries(self) -> None:
        paseo_bin = self.bin_dir / "paseo"
        script = self.bin_dir / "paseo.py"
        script.write_text(_build_fake_paseo_script(self.state_dir), encoding="utf-8")
        # Help and one-line JSON inventories need no Python interpreter.
        paseo_bin.write_text(textwrap.dedent(f"""\
            #!/bin/sh
            if [ "$2" = --help ] || [ "$3" = --help ]; then
                echo '--json --workspace --label --no-wait --global --all --background --no-background --isolation --project --path --title'
                exit 0
            fi
            case "$1 $2" in
              "project ls"|"workspace ls")
                printf '['
                sep=''
                for file in {shlex.quote(str(self.state_dir))}/"$1"-*.json; do
                    [ -f "$file" ] || continue
                    IFS= read -r row < "$file" || [ -n "$row" ] || exit 1
                    printf '%s%s' "$sep" "$row"
                    sep=','
                done
                echo ']'
                exit 0 ;;
            esac
            exec {shlex.quote(sys.executable)} -S {shlex.quote(str(script))} "$@"
            """), encoding="utf-8")
        paseo_bin.chmod(paseo_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        gh_bin = self.bin_dir / "gh"
        gh_bin.write_text(_build_fake_gh_script(self.state_dir), encoding="utf-8")
        gh_bin.chmod(gh_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def set_behavior(self, payload: dict[str, Any]) -> None:
        gates = payload.get("wait_gates")
        if isinstance(gates, dict):
            for gate_cfg in gates.values():
                if isinstance(gate_cfg, dict):
                    rel = gate_cfg.get("release_file")
                    if isinstance(rel, str) and rel.strip():
                        rel_path = Path(rel)
                        if rel_path not in self.gate_release_files:
                            self.gate_release_files.append(rel_path)
                    rdy = gate_cfg.get("ready_file")
                    if isinstance(rdy, str) and rdy.strip():
                        rdy_path = Path(rdy)
                        if rdy_path not in self.gate_ready_files:
                            self.gate_ready_files.append(rdy_path)
        (self.state_dir / "paseo_behavior.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def write_config(
        self,
        repos: dict[str, dict[str, Any]],
        *,
        max_concurrent_runs: int = 2,
        heartbeat_interval_sec: int = 0,
        auto_pull_on_merge: bool = False,
    ) -> Path:
        cfg_path = self.tmp_path / "repos.json"
        enriched_repos: dict[str, dict[str, Any]] = {}
        for name, entry in repos.items():
            merged = dict(entry)
            merged.setdefault(
                "commands",
                {
                    "check": [sys.executable, "-c", "pass"],
                    "verify": [sys.executable, "-c", "pass"],
                },
            )
            enriched_repos[name] = merged
        payload = {
            "version": 1,
            "defaults": {
                "base_branch": "main",
                "merge_method": "squash",
                "delete_branch_on_merge": True,
                "runner": {
                    "type": "paseo",
                    "default_provider": "better-paseo-antigravity",
                    "stage_timeout_sec": 120,
                    "archive_agent_on_done": False,
                },
                "budgets": {
                    "ci_poll_interval_sec": 1,
                    "ci_timeout_sec": 30,
                },
                "queue": {
                    "max_concurrent_runs": max_concurrent_runs,
                    "max_concurrent_runs_per_repo": 2,
                    "max_concurrent_verifications": 2,
                    "pre_verify_merge_wait_sec": 1,
                    "weight": 1,
                    "concurrency_group": None,
                    "auto_pull_on_merge": auto_pull_on_merge,
                    "state_dir": str(self.queue_dir),
                },
                "notifications": {
                    "desktop_notify": False,
                    "paseo_events": ["WAITING_HUMAN", "ESCALATED", "MERGED", "HEARTBEAT"],
                    "heartbeat_interval_sec": heartbeat_interval_sec,
                },
            },
            "repos": enriched_repos,
        }
        cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return cfg_path

    def make_env(
        self,
        *,
        paseo_agent_id: str | None = None,
        paseo_workspace_id: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        env = os.environ.copy()
        env.pop("FACTORY_TEST_STUB_MODE", None)
        env.pop("PASEO_HOST", None)
        env.pop("PASEO_HOME", None)
        env.pop("PASEO_AGENT_ID", None)
        env.pop("PASEO_WORKSPACE_ID", None)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["PYTHONPATH"] = str(_WORKTREE_ROOT)
        env["FACTORY_QUEUE_DIR"] = str(self.queue_dir)
        env["FACTORY_PASEO_LOCK_DIR"] = str(self.lock_dir)
        env["FACTORY_SYNC_SKILLS_SCRIPT"] = str(self.tmp_path / "nonexistent-sync-skills.sh")
        if paseo_agent_id is not None:
            env["PASEO_AGENT_ID"] = paseo_agent_id
        if paseo_workspace_id is not None:
            env["PASEO_WORKSPACE_ID"] = paseo_workspace_id
        if extra:
            env.update(extra)
        return env

    def invoke_cli(
        self,
        argv: list[str],
        *,
        paseo_agent_id: str | None = None,
        paseo_workspace_id: str | None = None,
        extra_env: dict[str, str] | None = None,
        timeout: float = 120.0,
    ) -> tuple[int, dict[str, Any]]:
        env = self.make_env(
            paseo_agent_id=paseo_agent_id,
            paseo_workspace_id=paseo_workspace_id,
            extra=extra_env,
        )
        proc = subprocess.run(
            [sys.executable, "-m", "factory.cli", *argv],
            cwd=str(_WORKTREE_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        raw = proc.stdout.strip()
        if not raw:
            raise AssertionError(
                f"CLI {argv} produced empty stdout (rc={proc.returncode}), stderr={proc.stderr!r}"
            )
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise AssertionError(f"Expected JSON dict from CLI {argv}, got {type(parsed).__name__}")
        return proc.returncode, parsed

    def init_and_freeze(
        self,
        repo_name: str,
        title: str,
        cfg_path: Path,
        *,
        paseo_agent_id: str | None = None,
        paseo_workspace_id: str | None = None,
        after: list[str] | None = None,
        extra_init_args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[str, Path, dict[str, Any]]:
        cmd = [
            "init",
            "--repo",
            repo_name,
            "--title",
            title,
            "--design-file",
            str(self.design_path),
            "--config",
            str(cfg_path),
        ]
        for dep in after or []:
            cmd.extend(["--after", dep])
        if extra_init_args:
            cmd.extend(extra_init_args)
        rc, out = self.invoke_cli(
            cmd,
            paseo_agent_id=paseo_agent_id,
            paseo_workspace_id=paseo_workspace_id,
            extra_env=extra_env,
        )
        if rc != 0:
            raise AssertionError(f"init failed: {out}")
        run_id = str(out["run_id"])
        run_dir = Path(str(out["run_dir"]))
        self.run_dirs.append(run_dir)
        rc_f, out_f = self.invoke_cli(
            ["freeze", "--run", str(run_dir), "--config", str(cfg_path)],
            paseo_agent_id=paseo_agent_id,
            paseo_workspace_id=paseo_workspace_id,
            extra_env=extra_env,
        )
        if rc_f != 0:
            raise AssertionError(f"freeze failed: {out_f}")
        return run_id, run_dir, out

    def read_run_events(self, run_id: str | None = None) -> list[dict[str, Any]]:
        log_path = self.state_dir / "paseo_run_events.jsonl"
        if not log_path.is_file():
            return []
        events = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if run_id is not None:
            return [ev for ev in events if ev.get("run_id") == run_id]
        return events

    def read_send_events(self, run_id: str | None = None) -> list[dict[str, Any]]:
        log_path = self.state_dir / "paseo_send_events.jsonl"
        if not log_path.is_file():
            return []
        events = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if run_id is not None:
            return [ev for ev in events if ev.get("run_id") == run_id]
        return events

    def read_inspect_events(self) -> list[dict[str, Any]]:
        log_path = self.state_dir / "paseo_inspect_events.jsonl"
        if not log_path.is_file():
            return []
        return [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def wait_for_run_settled(
        self,
        run_dir: Path,
        expected_states: set[State],
        *,
        timeout: float = 40.0,
    ) -> dict[str, Any]:
        store = RunStore(run_dir)
        deadline = time.monotonic() + timeout
        last_state: str = "UNKNOWN"
        while time.monotonic() < deadline:
            with contextlib.suppress(Exception):
                st = store.load_state()
                last_state = st.state.value
                if st.state in expected_states:
                    # Wait for supervisor/worker pid files and lock to clear so zero children linger
                    locked, _ = probe_lock(store.lock_path)
                    sup_alive = False
                    sup_pid_file = run_dir / "supervisor.pid"
                    if sup_pid_file.is_file():
                        spid = parse_pid_text(sup_pid_file.read_text(encoding="utf-8", errors="replace"), exclude_self=True)
                        sup_alive = spid is not None and self._is_pid_alive(spid)
                    wrk_alive = False
                    wrk_pid_file = run_dir / "worker.pid"
                    if wrk_pid_file.is_file():
                        wpid = parse_pid_text(wrk_pid_file.read_text(encoding="utf-8", errors="replace"), exclude_self=True)
                        wrk_alive = wpid is not None and self._is_pid_alive(wpid)
                    if not locked and not sup_alive and not wrk_alive:
                        return st.to_dict()
            time.sleep(0.08)
        raise AssertionError(
            f"Run {run_dir.name} did not settle to {[s.value for s in expected_states]} "
            f"within {timeout}s (last_state={last_state})"
        )

    @staticmethod
    def wait_for_file(path: Path, *, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.is_file():
                return
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for marker file: {path}")

    def _terminate_pid(self, pid: int, *, kill_group_if_leader: bool = False) -> None:
        if not self._is_pid_alive(pid):
            return
        my_pgid = os.getpgrp()
        target_pgid: int | None = None
        if kill_group_if_leader:
            with contextlib.suppress(OSError):
                pgid = os.getpgid(pid)
                if pgid == pid and pgid != my_pgid:
                    target_pgid = pgid
        with contextlib.suppress(OSError):
            if target_pgid is not None:
                os.killpg(target_pgid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 2.0
        while self._is_pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        if self._is_pid_alive(pid):
            with contextlib.suppress(OSError):
                if target_pgid is not None:
                    os.killpg(target_pgid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)

    def cleanup_processes(self) -> None:
        # Unblock any gated fake `paseo wait` children first so they exit immediately
        for release_file in self.gate_release_files:
            with contextlib.suppress(OSError):
                if release_file.parent.is_dir() and not release_file.exists():
                    release_file.write_text("cleanup-release\n", encoding="utf-8")

        for run_dir in self.run_dirs:
            for pid_name in ("supervisor.pid", "worker.pid"):
                pid_file = run_dir / pid_name
                if not pid_file.is_file():
                    continue
                with contextlib.suppress(OSError):
                    pid = parse_pid_text(pid_file.read_text(encoding="utf-8", errors="replace"), exclude_self=True)
                    if pid is not None:
                        self._terminate_pid(pid, kill_group_if_leader=(pid_name == "supervisor.pid"))

        for ready_file in self.gate_ready_files:
            if not ready_file.is_file():
                continue
            with contextlib.suppress(OSError):
                pid = parse_pid_text(ready_file.read_text(encoding="utf-8", errors="replace"), exclude_self=True)
                if pid is not None:
                    self._terminate_pid(pid)


class AgentInventoryTests(unittest.TestCase):
    def test_reader_with_open_record_observes_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "fake.py"
            script.write_text(_build_fake_paseo_script(root))
            record = root / "agents" / "session.json"
            record.parent.mkdir()
            record.write_text('{"status":"running"}')
            with record.open() as snapshot:
                subprocess.run([sys.executable, script, "stop", "session"], check=True)
                self.assertEqual(json.load(snapshot)["status"], "running")
            self.assertEqual(json.loads(record.read_text())["status"], "closed")

    def test_invoke_cli_default_timeout_and_override(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            harness = _E2EHarness(Path(tmp))
            fake_proc = subprocess.CompletedProcess(
                args=["python", "-m", "factory.cli", "status"],
                returncode=0,
                stdout='{"ok": true}\n',
                stderr="",
            )
            with mock.patch("tests.test_origin_agent_binding_e2e.subprocess.run", return_value=fake_proc) as run_mock:
                rc, out = harness.invoke_cli(["status"])
                self.assertEqual(rc, 0)
                self.assertEqual(out, {"ok": True})
                self.assertEqual(run_mock.call_args.kwargs["timeout"], 120.0)

                harness.invoke_cli(["status"], timeout=15.0)
                self.assertEqual(run_mock.call_args.kwargs["timeout"], 15.0)


class TestOriginAgentBindingE2E(unittest.TestCase):
    def _make_harness(self, prefix: str) -> tuple[Path, _E2EHarness]:
        tmp_dir = tempfile.TemporaryDirectory(prefix=prefix)
        # LIFO addCleanup: cleanup_processes ALWAYS runs before tmp_dir.cleanup()
        self.addCleanup(tmp_dir.cleanup)
        tmp_path = Path(tmp_dir.name)
        harness = _E2EHarness(tmp_path)
        self.addCleanup(harness.cleanup_processes)
        return tmp_path, harness
    def _assert_all_stages_bound(
        self,
        events: list[dict[str, Any]],
        *,
        expected_origin: str | None,
        min_stages: set[str] | None = None,
    ) -> None:
        self.assertTrue(events, "Expected at least one paseo run invocation")
        self.assertEqual(len({e["workspace_id"] for e in events}), 1)
        for event in events:
            self.assertTrue(event["workspace_id"])
            self.assertTrue(event["dispatch"])
            self.assertEqual(Path(event["cwd"]).name, "factory-" + event["run_id"])
        if min_stages is not None:
            seen_stages = {str(ev["stage"]) for ev in events}
            self.assertTrue(
                min_stages.issubset(seen_stages),
                f"Missing expected stages {min_stages - seen_stages}; seen={seen_stages}",
            )
        for ev in events:
            self.assertFalse(
                ev["has_paseo_workspace_id"],
                f"PASEO_WORKSPACE_ID leaked into paseo run: {ev}",
            )
            if expected_origin is None:
                self.assertFalse(
                    ev["has_paseo_agent_id"],
                    f"Expected PASEO_AGENT_ID absent, got {ev}",
                )
            else:
                self.assertTrue(
                    ev["has_paseo_agent_id"],
                    f"Expected PASEO_AGENT_ID={expected_origin!r}, absent in {ev}",
                )
                self.assertEqual(
                    ev["env_paseo_agent_id"],
                    expected_origin,
                    f"Wrong PASEO_AGENT_ID in paseo run: {ev}",
                )

    def test_01_foreground_direct_run_from_another_dialogue(self) -> None:
        host, home = "http://daemon.test:9999", "/tmp/paseo-home-test"
        for selectors in ({"PASEO_HOST": host}, {"PASEO_HOME": home}, {"PASEO_HOST": host, "PASEO_HOME": home}):
            with self.subTest(selectors=selectors):
                self._foreground(selectors)

    def _foreground(self, selectors):
        orig_env_snapshot = dict(os.environ)
        tmp_path, harness = self._make_harness("sf-e2e-fg-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        cfg_path = harness.write_config({"repo-a": {"root": str(repo_a), "base_branch": "main"}})

        run_a, dir_a, init_out = harness.init_and_freeze(
            "repo-a",
            "Foreground task A",
            cfg_path,
            paseo_agent_id="dialogue-alpha",
            paseo_workspace_id="ws-alpha",
        )
        self.assertEqual(init_out["origin_agent_id"], "dialogue-alpha")
        self.assertEqual(init_out["caller_agent_id"], "dialogue-alpha")

        rc, run_out = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
            extra_env=selectors,
        )
        self.assertEqual(rc, 0, run_out)
        if len(selectors) == 2:
            self.assertEqual(run_out["state"], State.ESCALATED.value)
            self.assertFalse(harness.read_run_events(run_a))
            return
        self.assertEqual(run_out["state"], State.MERGED.value)

        events = harness.read_run_events(run_a)
        self._assert_all_stages_bound(
            events,
            expected_origin="dialogue-alpha",
            min_stages={"implementing", "reviewing"},
        )
        for ev in events:
            self.assertEqual(ev["env_paseo_host"], selectors.get("PASEO_HOST"))
            self.assertEqual(ev["env_paseo_home"], selectors.get("PASEO_HOME"))
        binding = RunStore(dir_a).load_state().paseo_workspace
        self.assertEqual({e["workspace_id"] for e in events}, {binding.workspace_id})
        self.assertEqual({e["cwd"] for e in events}, {str(repo_a / ".worktrees" / f"factory-{run_a}")})
        self.assertEqual(len(set(binding.agent_ids)), len(events))
        self.assertEqual(binding.archive_status, "done")
        self.assertIsNone(binding.recovery)
        self.assertFalse(Path(binding.path).exists())
        self.assertTrue((harness.state_dir / (binding.workspace_id + ".archived")).exists())
        self.assertEqual(dict(os.environ), orig_env_snapshot)

    def test_02_immediate_detached_run_from_another_dialogue(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-det-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        cfg_path = harness.write_config({"repo-a": {"root": str(repo_a), "base_branch": "main"}})

        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a",
            "Detached task A",
            cfg_path,
            paseo_agent_id="dialogue-alpha",
            paseo_workspace_id="ws-alpha",
        )

        rc, out = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc, 0, out)
        self.assertFalse(out.get("queued", False))

        harness.wait_for_run_settled(dir_a, {State.MERGED})
        events = harness.read_run_events(run_a)
        self._assert_all_stages_bound(
            events,
            expected_origin="dialogue-alpha",
            min_stages={"implementing", "reviewing"},
        )

    def test_03_batch_dispatch_and_concurrent_multi_task_isolation(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-batch-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        repo_b, _ = _init_git_repo_with_remote(tmp_path, "repo-b")
        cfg_path = harness.write_config(
            {
                "repo-a": {"root": str(repo_a), "base_branch": "main", "delete_branch_on_merge": False},
                "repo-b": {"root": str(repo_b), "base_branch": "main", "delete_branch_on_merge": False},
            },
            max_concurrent_runs=2,
        )

        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a", "Concurrent A", cfg_path, paseo_agent_id="dialogue-alpha", paseo_workspace_id="ws-alpha"
        )
        run_b, dir_b, _ = harness.init_and_freeze(
            "repo-b", "Concurrent B", cfg_path, paseo_agent_id="dialogue-beta", paseo_workspace_id="ws-beta"
        )

        ready_a = tmp_path / "ready-a"
        ready_b = tmp_path / "ready-b"
        release_all = tmp_path / "release-all"
        harness.set_behavior(
            {
                "wait_gates": {
                    f"{run_a}:implementing": {"ready_file": str(ready_a), "release_file": str(release_all)},
                    f"{run_b}:implementing": {"ready_file": str(ready_b), "release_file": str(release_all)},
                }
            }
        )

        rc, out = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--run", str(dir_b), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-gamma",
            paseo_workspace_id="ws-gamma",
        )
        self.assertEqual(rc, 0, out)

        # Both runs are genuinely executing concurrently before we release the barrier
        harness.wait_for_file(ready_a)
        harness.wait_for_file(ready_b)
        release_all.write_text("go\n", encoding="utf-8")

        harness.wait_for_run_settled(dir_a, {State.MERGED})
        harness.wait_for_run_settled(dir_b, {State.MERGED})

        events_a = harness.read_run_events(run_a)
        events_b = harness.read_run_events(run_b)
        bindings = [RunStore(d).load_state().paseo_workspace for d in (dir_a, dir_b)]
        self.assertEqual(len({b.workspace_id for b in bindings}), 2)
        for binding in bindings:
            self.assertEqual(binding.archive_status, "done")
        self._assert_all_stages_bound(
            events_a,
            expected_origin="dialogue-alpha",
            min_stages={"implementing", "reviewing"},
        )
        self._assert_all_stages_bound(
            events_b,
            expected_origin="dialogue-beta",
            min_stages={"implementing", "reviewing"},
        )
        for ev in harness.read_run_events():
            self.assertNotEqual(ev["env_paseo_agent_id"], "dialogue-gamma")

    def test_04_capacity_blocked_auto_relay_on_worker_exit(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-cap-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        repo_b, _ = _init_git_repo_with_remote(tmp_path, "repo-b")
        cfg_path = harness.write_config(
            {
                "repo-a": {"root": str(repo_a), "base_branch": "main"},
                "repo-b": {"root": str(repo_b), "base_branch": "main"},
            },
            max_concurrent_runs=1,
        )

        run_b, dir_b, _ = harness.init_and_freeze(
            "repo-b", "Holder B", cfg_path, paseo_agent_id="dialogue-beta", paseo_workspace_id="ws-beta"
        )
        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a", "Queued A", cfg_path, paseo_agent_id="dialogue-alpha", paseo_workspace_id="ws-alpha"
        )

        ready_b = tmp_path / "ready-b"
        release_b = tmp_path / "release-b"
        harness.set_behavior(
            {
                "wait_gates": {
                    f"{run_b}:implementing": {"ready_file": str(ready_b), "release_file": str(release_b)},
                }
            }
        )

        rc_b, out_b = harness.invoke_cli(
            ["run", "--run", str(dir_b), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc_b, 0, out_b)
        harness.wait_for_file(ready_b)

        rc_a, out_a = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-gamma",
            paseo_workspace_id="ws-gamma",
        )
        self.assertEqual(rc_a, 0, out_a)
        self.assertTrue(out_a.get("queued"), out_a)
        self.assertEqual(out_a["state"], State.QUEUED.value)

        release_b.write_text("go\n", encoding="utf-8")

        harness.wait_for_run_settled(dir_b, {State.MERGED})
        harness.wait_for_run_settled(dir_a, {State.MERGED})

        self._assert_all_stages_bound(
            harness.read_run_events(run_b),
            expected_origin="dialogue-beta",
            min_stages={"implementing", "reviewing"},
        )
        self._assert_all_stages_bound(
            harness.read_run_events(run_a),
            expected_origin="dialogue-alpha",
            min_stages={"implementing", "reviewing"},
        )

    def test_05_dependency_blocked_auto_relay_on_upstream_merged(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-dep-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        repo_b, _ = _init_git_repo_with_remote(tmp_path, "repo-b")
        cfg_path = harness.write_config(
            {
                "repo-a": {"root": str(repo_a), "base_branch": "main"},
                "repo-b": {"root": str(repo_b), "base_branch": "main"},
            },
            max_concurrent_runs=2,
        )

        run_b, dir_b, _ = harness.init_and_freeze(
            "repo-b", "Upstream B", cfg_path, paseo_agent_id="dialogue-beta", paseo_workspace_id="ws-beta"
        )
        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a",
            "Downstream A",
            cfg_path,
            paseo_agent_id="dialogue-alpha",
            paseo_workspace_id="ws-alpha",
            after=[run_b],
        )

        rc_a, out_a = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-gamma",
            paseo_workspace_id="ws-gamma",
        )
        self.assertEqual(rc_a, 0, out_a)
        self.assertTrue(out_a.get("queued"), out_a)
        self.assertEqual(out_a["blocking_reason"], "WAITING_DEPENDENCY")

        rc_b, out_b = harness.invoke_cli(
            ["run", "--run", str(dir_b), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc_b, 0, out_b)

        harness.wait_for_run_settled(dir_b, {State.MERGED})
        harness.wait_for_run_settled(dir_a, {State.MERGED})

        self._assert_all_stages_bound(
            harness.read_run_events(run_a),
            expected_origin="dialogue-alpha",
            min_stages={"implementing", "reviewing"},
        )

    def test_06_manual_queue_dispatch_from_another_dialogue(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-qdisp-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        repo_b, _ = _init_git_repo_with_remote(tmp_path, "repo-b")
        cfg_path = harness.write_config(
            {
                "repo-a": {"root": str(repo_a), "base_branch": "main"},
                "repo-b": {"root": str(repo_b), "base_branch": "main"},
            },
            max_concurrent_runs=2,
        )

        run_b, dir_b, _ = harness.init_and_freeze(
            "repo-b", "Upstream B", cfg_path, paseo_agent_id="dialogue-beta", paseo_workspace_id="ws-beta"
        )
        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a",
            "Manual dispatch A",
            cfg_path,
            paseo_agent_id="dialogue-alpha",
            paseo_workspace_id="ws-alpha",
            after=[run_b],
        )
        rc_enq, out_enq = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-alpha",
            paseo_workspace_id="ws-alpha",
        )
        self.assertEqual(rc_enq, 0, out_enq)
        self.assertTrue(out_enq.get("queued"), out_enq)
        self.assertEqual(out_enq["state"], State.QUEUED.value)
        self.assertEqual(out_enq["blocking_reason"], "WAITING_DEPENDENCY")

        # Mark upstream B MERGED without auto-relay so manual `queue dispatch` from dialogue-gamma dispatches A
        store_b = RunStore(dir_b)
        st_b = store_b.load_state()
        st_b.state = State.MERGED
        store_b.save_state(st_b)

        rc_disp, out_disp = harness.invoke_cli(
            ["queue", "dispatch", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-gamma",
            paseo_workspace_id="ws-gamma",
        )
        self.assertEqual(rc_disp, 0, out_disp)
        dispatched_ids = [d["run_id"] for d in out_disp.get("dispatched", [])]
        self.assertIn(run_a, dispatched_ids, out_disp)

        harness.wait_for_run_settled(dir_a, {State.MERGED})
        self._assert_all_stages_bound(
            harness.read_run_events(run_a),
            expected_origin="dialogue-alpha",
            min_stages={"implementing", "reviewing"},
        )

    def test_07_cross_dialogue_resume_notifications_and_progress(self) -> None:
        cases = [
            ("default", [], "dialogue-alpha", True),
            ("redirected", ["--notify-agent", "dialogue-notify"], "dialogue-notify", True),
            ("disabled", ["--no-notify-agent"], None, False),
        ]
        for label, extra_resume_flags, expected_caller, expect_callbacks in cases:
            with self.subTest(mode=label):
                tmp_path, harness = self._make_harness(f"sf-e2e-res-{label}-")
                repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
                cfg_path = harness.write_config(
                    {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                    max_concurrent_runs=2,
                    heartbeat_interval_sec=1,
                )

                run_a, dir_a, _ = harness.init_and_freeze(
                    "repo-a",
                    f"Resume {label}",
                    cfg_path,
                    paseo_agent_id="dialogue-alpha",
                    paseo_workspace_id="ws-alpha",
                )
                harness.set_behavior({"needs_human_once": [f"{run_a}:implementing"]})

                rc_pause, out_pause = harness.invoke_cli(
                    ["run", "--run", str(dir_a), "--config", str(cfg_path)],
                    paseo_agent_id="dialogue-alpha",
                    paseo_workspace_id="ws-alpha",
                )
                self.assertEqual(rc_pause, 0, out_pause)
                self.assertEqual(out_pause["state"], State.WAITING_HUMAN.value)

                pre_resume_run_count = len(harness.read_run_events(run_a))
                pre_resume_send_count = len(harness.read_send_events(run_a))

                rc_res, out_res = harness.invoke_cli(
                    [
                        "resume",
                        "--run",
                        str(dir_a),
                        "--note",
                        "approved",
                        "--detach",
                        "--config",
                        str(cfg_path),
                        *extra_resume_flags,
                    ],
                    paseo_agent_id="dialogue-beta",
                    paseo_workspace_id="ws-beta",
                )
                self.assertEqual(rc_res, 0, out_res)
                self.assertEqual(out_res["origin_agent_id"], "dialogue-alpha")
                self.assertEqual(out_res["caller_agent_id"], expected_caller)
                self.assertEqual(RunStore(dir_a).load_state().management_mode, "conversation")

                harness.wait_for_run_settled(dir_a, {State.MERGED})

                rc_st, out_st = harness.invoke_cli(
                    ["status", "--run", str(dir_a), "--config", str(cfg_path)],
                    paseo_agent_id="dialogue-beta",
                )
                self.assertEqual(rc_st, 0, out_st)
                self.assertEqual(out_st["origin_agent_id"], "dialogue-alpha")
                self.assertEqual(out_st["caller_agent_id"], expected_caller)

                post_resume_runs = harness.read_run_events(run_a)[pre_resume_run_count:]
                self._assert_all_stages_bound(
                    post_resume_runs,
                    expected_origin="dialogue-alpha",
                    min_stages={"implementing", "reviewing"},
                )

                post_resume_sends = harness.read_send_events(run_a)[pre_resume_send_count:]
                if expect_callbacks:
                    events_sent = {ev["event"] for ev in post_resume_sends}
                    self.assertNotIn("HEARTBEAT", events_sent, post_resume_sends)
                    self.assertIn("PROGRESS", events_sent, post_resume_sends)
                    self.assertIn("MERGED", events_sent, post_resume_sends)
                    for ev in post_resume_sends:
                        self.assertEqual(ev["target_agent_id"], expected_caller, ev)
                else:
                    self.assertEqual(post_resume_sends, [], f"Expected zero callbacks when disabled, got {post_resume_sends}")

    def test_08_cross_dialogue_resume_requeued_and_auto_relayed(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-resq-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        repo_b, _ = _init_git_repo_with_remote(tmp_path, "repo-b")
        cfg_path = harness.write_config(
            {
                "repo-a": {"root": str(repo_a), "base_branch": "main"},
                "repo-b": {"root": str(repo_b), "base_branch": "main"},
            },
            max_concurrent_runs=1,
        )

        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a", "Paused A", cfg_path, paseo_agent_id="dialogue-alpha", paseo_workspace_id="ws-alpha",
            extra_init_args=["--management-mode", "project", "--no-archive-agent-on-done"],
        )
        run_b, dir_b, _ = harness.init_and_freeze(
            "repo-b", "Slot holder B", cfg_path, paseo_agent_id="dialogue-beta", paseo_workspace_id="ws-beta"
        )

        ready_b = tmp_path / "ready-b"
        release_b = tmp_path / "release-b"
        harness.set_behavior(
            {
                "needs_human_once": [f"{run_a}:implementing"],
                "wait_gates": {
                    f"{run_b}:implementing": {"ready_file": str(ready_b), "release_file": str(release_b)},
                },
            }
        )

        # Pause Run A in WAITING_HUMAN
        rc_p, out_p = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--config", str(cfg_path)],
            paseo_agent_id="dialogue-alpha",
        )
        self.assertEqual(rc_p, 0, out_p)
        self.assertEqual(out_p["state"], State.WAITING_HUMAN.value)
        pre_resume_count = len(harness.read_run_events(run_a))

        # Occupy the single slot with Run B
        rc_b, out_b = harness.invoke_cli(
            ["run", "--run", str(dir_b), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc_b, 0, out_b)
        harness.wait_for_file(ready_b)

        config = json.loads(cfg_path.read_text())
        config["repos"]["repo-a"].update(
            notifications={"management_mode": "conversation"}, runner={"archive_agent_on_done": True}
        )
        cfg_path.write_text(json.dumps(config))

        # Resume Run A from dialogue-gamma -> queued with resume_target_state
        rc_res, out_res = harness.invoke_cli(
            ["resume", "--run", str(dir_a), "--note", "go", "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-gamma",
            paseo_workspace_id="ws-gamma",
        )
        self.assertEqual(rc_res, 0, out_res)
        self.assertTrue(out_res.get("queued"), out_res)
        self.assertEqual(out_res["state"], State.QUEUED.value)
        queued_state = RunStore(dir_a).load_state()
        self.assertEqual(queued_state.resume_target_state, State.IMPLEMENTING)
        self.assertEqual(queued_state.management_mode, "project")
        self.assertIs(queued_state.archive_agent_on_done, False)

        release_b.write_text("go\n", encoding="utf-8")

        harness.wait_for_run_settled(dir_b, {State.MERGED})
        harness.wait_for_run_settled(dir_a, {State.MERGED})

        settled = RunStore(dir_a).load_state()
        self.assertEqual(settled.management_mode, "project")
        self.assertIs(settled.archive_agent_on_done, False)
        resumed_events = harness.read_run_events(run_a)[pre_resume_count:]
        self._assert_all_stages_bound(
            resumed_events,
            expected_origin="dialogue-alpha",
            min_stages={"implementing", "reviewing"},
        )

    def test_09_abnormal_supervisor_crash_relay(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-crash-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        repo_b, _ = _init_git_repo_with_remote(tmp_path, "repo-b")
        cfg_path = harness.write_config(
            {
                "repo-a": {"root": str(repo_a), "base_branch": "main"},
                "repo-b": {"root": str(repo_b), "base_branch": "main"},
            },
            max_concurrent_runs=1,
        )

        run_b, dir_b, _ = harness.init_and_freeze(
            "repo-b", "Crashing B", cfg_path, paseo_agent_id="dialogue-beta", paseo_workspace_id="ws-beta"
        )
        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a", "Queued A", cfg_path, paseo_agent_id="dialogue-alpha", paseo_workspace_id="ws-alpha"
        )

        ready_b = tmp_path / "ready-b"
        release_b = tmp_path / "release-b"
        harness.set_behavior(
            {
                "wait_gates": {
                    f"{run_b}:implementing": {"ready_file": str(ready_b), "release_file": str(release_b)},
                },
                "crash_worker_on_wait": [f"{run_b}:implementing"],
            }
        )

        rc_b, out_b = harness.invoke_cli(
            ["run", "--run", str(dir_b), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc_b, 0, out_b)
        harness.wait_for_file(ready_b)

        rc_a, out_a = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--detach", "--config", str(cfg_path)],
            paseo_agent_id="dialogue-gamma",
            paseo_workspace_id="ws-gamma",
        )
        self.assertEqual(rc_a, 0, out_a)
        self.assertTrue(out_a.get("queued"), out_a)

        # Release B -> B's worker dies with SIGKILL -> supervisor escalates & relays A
        release_b.write_text("crash-now\n", encoding="utf-8")

        b_final = harness.wait_for_run_settled(dir_b, {State.ESCALATED})
        self.assertIsNotNone(b_final["active_agent"])
        ref = b_final["active_agent"]
        self.assertEqual(ref["round_num"], 1)
        self.assertEqual(ref["result_path"], str(dir_b / "results/implementing-r1.json"))
        self.assertEqual((b_final.get("escalation") or {}).get("code"), "WORKER_CRASHED")
        harness.wait_for_run_settled(dir_a, {State.MERGED})
        harness.set_behavior({"needs_human_once": [f"{run_b}:implementing"]})
        store = RunStore(dir_b)
        paused = store.load_state()
        from factory.machine import apply_resume
        from factory.models import RepoConfig
        from factory.queue_scheduler import park_resumed_in_queue
        resumed = apply_resume(paused, RepoConfig("repo-b", str(repo_b)))
        store.save_state(park_resumed_in_queue(paused, resumed, queued_at="2026-12-29T00:00:00Z"))
        _, restored = harness.invoke_cli(["run", "--run", str(dir_b), "--config", str(cfg_path)])
        self.assertEqual(restored["state"], "WAITING_HUMAN")
        self.assertEqual(len(harness.read_run_events(run_b)), 1)
        self.assertEqual(store.load_state().paseo_workspace.agent_ids, [ref["agent_id"]])
        self.assertTrue(Path(ref["result_path"]).is_file())

        self._assert_all_stages_bound(
            harness.read_run_events(run_a),
            expected_origin="dialogue-alpha",
            min_stages={"implementing", "reviewing"},
        )

    def test_10a_unbound_or_blank_origin_with_notify_agent_never_infers_origin(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-unbound-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        cfg_path = harness.write_config({"repo-a": {"root": str(repo_a), "base_branch": "main"}})

        run_a, dir_a, init_out = harness.init_and_freeze(
            "repo-a",
            "Unbound origin task",
            cfg_path,
            paseo_agent_id="   ",
            paseo_workspace_id="ws-init",
            extra_init_args=["--notify-agent", "notify-x"],
        )
        self.assertIsNone(init_out["origin_agent_id"])
        self.assertEqual(init_out["caller_agent_id"], "notify-x")

        rc, out = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["state"], State.MERGED.value)

        self._assert_all_stages_bound(
            harness.read_run_events(run_a),
            expected_origin=None,
            min_stages={"implementing", "reviewing"},
        )
        sends = harness.read_send_events(run_a)
        self.assertTrue(any(ev["event"] == "MERGED" and ev["target_agent_id"] == "notify-x" for ev in sends), sends)

    def test_10b_legacy_state_json_without_origin_agent_id(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-legacy-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        cfg_path = harness.write_config({"repo-a": {"root": str(repo_a), "base_branch": "main"}})

        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a", "Legacy task", cfg_path, paseo_agent_id="dialogue-alpha"
        )
        # Simulate legacy state.json created before origin_agent_id existed
        state_path = dir_a / "state.json"
        raw_state = json.loads(state_path.read_text(encoding="utf-8"))
        raw_state.pop("origin_agent_id", None)
        raw_state["caller_agent_id"] = "legacy-notify"
        state_path.write_text(json.dumps(raw_state, indent=2), encoding="utf-8")

        rc, out = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["state"], State.MERGED.value)

        self._assert_all_stages_bound(
            harness.read_run_events(run_a),
            expected_origin=None,
            min_stages={"implementing", "reviewing"},
        )

    def test_10c_unresolvable_origin_agent_id_escalates_without_fallback(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-unres-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        cfg_path = harness.write_config({"repo-a": {"root": str(repo_a), "base_branch": "main"}})

        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a", "Ghost origin task", cfg_path, paseo_agent_id="dialogue-ghost"
        )
        harness.set_behavior(
            {
                "fail_daemon_for_origin_ids": {
                    "dialogue-ghost": "Error: parent agent 'dialogue-ghost' not found on daemon"
                }
            }
        )

        rc, out = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["state"], State.ESCALATED.value)
        self.assertEqual(out["escalation_code"], "RUNNER_UNAVAILABLE")

        events = harness.read_run_events(run_a)
        self.assertEqual(len(events), 1, f"Expected single non-fallback attempt, got {events}")
        self._assert_all_stages_bound(events, expected_origin="dialogue-ghost")

    def test_10d_transient_agent_create_failed_retries_preserve_origin_env(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-retry-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        cfg_path = harness.write_config({"repo-a": {"root": str(repo_a), "base_branch": "main"}})

        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a", "Transient retry task", cfg_path, paseo_agent_id="dialogue-alpha"
        )
        harness.set_behavior({"transient_fail_counts": {f"{run_a}:implementing": 2}})

        rc, out = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["state"], State.MERGED.value)

        events = harness.read_run_events(run_a)
        planning_events = [ev for ev in events if ev["stage"] == "implementing"]
        self.assertEqual(len({e["dispatch"] for e in planning_events}), 1)
        self.assertIsNotNone(RunStore(dir_a).load_state().paseo_workspace)
        self.assertEqual(len(RunStore(dir_a).load_state().paseo_workspace.agent_ids), len(events)-2)
        self.assertEqual(RunStore(dir_a).load_state().management_mode, "conversation")
        self.assertEqual(len(planning_events), 3, f"Expected 3 planning attempts (2 retries), got {planning_events}")
        self._assert_all_stages_bound(
            events,
            expected_origin="dialogue-alpha",
            min_stages={"implementing", "reviewing"},
        )

    def test_10e_existing_active_agent_continuation_skips_paseo_run(self) -> None:
        self._continue_active()

    def _continue_active(self) -> None:
        tmp_path, harness = self._make_harness("sf-e2e-active-")
        repo_a, _ = _init_git_repo_with_remote(tmp_path, "repo-a")
        cfg_path = harness.write_config({"repo-a": {"root": str(repo_a), "base_branch": "main"}})

        run_a, dir_a, _ = harness.init_and_freeze(
            "repo-a", "Active continuation task", cfg_path, paseo_agent_id="dialogue-alpha"
        )
        # Prepare a real git worktree and persist state in PLANNING with an existing active_agent
        wt_dir = repo_a / ".worktrees" / f"factory-{run_a}"
        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        branch = f"factory/{run_a}"
        from factory.git_ops import prepare_worktree

        prepare_worktree(repo_a, run_a, branch, "main")
        (wt_dir / "feature.txt").write_text("preexisting change\n", encoding="utf-8")

        pre_agent_id = f"ag-preexisting-{run_a}"
        result_path = dir_a / "results" / "implementing-r1.json"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(
            json.dumps(
                {
                    "status": "completed",
                    "commit_message": f"feat(demo): deliver {run_a}",
                    "artifacts": ["plan.md"],
                    "summary": "preexisting planning completed",
                }
            ),
            encoding="utf-8",
        )
        agents_dir = harness.state_dir / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        (agents_dir / f"{pre_agent_id}.json").write_text(
            json.dumps(
                {
                    "agent_id": pre_agent_id,
                    "run_id": run_a,
                    "stage": "implementing",
                    "round": "1",
                    "cwd": str(wt_dir),
                    "result_path": str(result_path),
                    "status": "completed",
                }
            ),
            encoding="utf-8",
        )

        store = RunStore(dir_a)
        st = store.load_state()
        st.state = State.IMPLEMENTING
        st.worktree_path = str(wt_dir)
        st.branch = branch
        st.created_worktree_by_factory = True
        st.active_agent = ActiveAgentRef(
            agent_id=pre_agent_id,
            state=State.IMPLEMENTING,
            substep=None,
            round_num=1,
            provider="better-paseo-antigravity",
            result_path=str(result_path),
            launched_at="2026-12-29T00:00:00Z",
        )
        store.save_state(st)

        rc, out = harness.invoke_cli(
            ["run", "--run", str(dir_a), "--config", str(cfg_path)],
            paseo_agent_id="dialogue-beta",
            paseo_workspace_id="ws-beta",
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["state"], State.MERGED.value)

        inspect_events = harness.read_inspect_events()
        self.assertTrue(
            any(ev["agent_id"] == pre_agent_id for ev in inspect_events),
            f"Expected paseo inspect for {pre_agent_id}, got {inspect_events}",
        )
        run_events = harness.read_run_events(run_a)
        self.assertFalse(
            any(ev["stage"] == "implementing" for ev in run_events),
            f"Expected NO paseo run for reused planning stage, got {run_events}",
        )
        self._assert_all_stages_bound(
            run_events,
            expected_origin="dialogue-alpha",
            min_stages={"reviewing"},
        )


if __name__ == "__main__":
    unittest.main()
