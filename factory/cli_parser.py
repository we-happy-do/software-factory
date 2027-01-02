"""L4 command line argument registration."""

import argparse
from typing import Any

from factory import models


def register_commands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="command", required=True)
    specs: dict[str, tuple[str, tuple[tuple[str, dict[str, Any]], ...]]] = {
        "init": (
            "Initialize a new factory run",
            (
                *[
                    (f, {"default": None})
                    for f in (
                        "--repo",
                        "--title",
                        "--summary",
                        "--intake",
                        "--use-existing-worktree",
                        "--config",
                    )
                ],
                ("--ui-touched", {"action": "store_true"}),
                ("--acceptance", {"action": "append", "default": None}),
                ("--after", {"action": "append", "default": None}),
                ("--design-diagram", {"action": "append", "default": None}),
            ),
        ),
        "freeze": (
            "Freeze design document before background execution",
            (
                ("--run", {"required": True}),
                ("--design-diagram", {"action": "append", "default": None}),
                ("--frozen-by", {"choices": ("human", "policy"), "default": "human"}),
                ("--after", {"action": "append", "default": None}),
                ("--config", {"default": None}),
            ),
        ),
        "run": (
            "Run orchestration loop (foreground or --detach)",
            (
                ("--run", {"action": "append", "required": True}),
                ("--after", {"action": "append", "default": None}),
                ("--config", {"default": None}),
            ),
        ),
        "resume": (
            "Resume a WAITING_HUMAN or ESCALATED run",
            (
                ("--run", {"required": True}),
                *[(f, {"default": None}) for f in ("--decision-file", "--note", "--config")],
                ("--extra-rounds", {"type": int, "default": 0}),
                *[
                    (f, {"action": "store_true"})
                    for f in ("--allow-ratchet-once", "--reverify", "--accept-review", "--detach")
                ],
            ),
        ),
        "retry-cleanup": (
            "Retry terminal cleanup",
            (("--run", {"required": True}), ("--config", {"default": None})),
        ),
        "abort": (
            "Stop active worker/agent and abort a run",
            (
                ("--run", {"required": True}),
                ("--reason", {"default": "aborted by user"}),
                ("--config", {"default": None}),
            ),
        ),
        "doctor": (
            "Check runtime environment, auth, daemon, and config",
            (("--config", {"default": None}),),
        ),
    }
    for cmd_name, (help_txt, arg_specs) in specs.items():
        p = sub.add_parser(cmd_name, help=help_txt)
        for flag, kw in arg_specs:
            p.add_argument(flag, **kw)
        if cmd_name in {"init", "freeze"}:
            p.add_argument("--design-file", "--design", dest="design_file", default=None)
        if cmd_name == "init":
            p.add_argument("--management-mode", choices=models.MANAGEMENT_MODES)
            p.add_argument(
                "--archive-agent-on-done", action=argparse.BooleanOptionalAction, default=None
            )
        if cmd_name == "run":
            run_grp = p.add_mutually_exclusive_group(required=False)
            run_grp.add_argument("--detach", action="store_true")
            run_grp.add_argument("--supervised", action="store_true", help=argparse.SUPPRESS)
        if cmd_name in {"init", "resume"}:
            notify_grp = p.add_mutually_exclusive_group(required=False)
            notify_grp.add_argument("--notify-agent", default=None)
            notify_grp.add_argument("--no-notify-agent", action="store_true")
    overview = sub.add_parser("overview", help="只读查看当前发起会话的任务", allow_abbrev=False)
    scope = overview.add_mutually_exclusive_group()
    scope.add_argument("--repo", metavar="NAME_OR_ROOT")
    scope.add_argument("--all", action="store_true")
    for flag in ("--pending", "--budgets", "--history"):
        overview.add_argument(flag, action="store_true")
    overview.add_argument("--config")
    p_status = sub.add_parser("status", help="Inspect a single run or list runs in a repo")
    st_grp = p_status.add_mutually_exclusive_group(required=True)
    for flag in ("--run", "--repo"):
        st_grp.add_argument(flag, default=None)
    p_status.add_argument("--config", default=None)
    p_wd = sub.add_parser("watchdog", help="Scan repos and escalate runs with dead workers")
    wd_grp = p_wd.add_mutually_exclusive_group(required=False)
    wd_grp.add_argument("--repo", default=None)
    wd_grp.add_argument("--all", action="store_true")
    p_wd.add_argument("--config", default=None)
    p_wd.add_argument("--dry-run", action="store_true")
    p_retro = sub.add_parser("retro", help="只读聚合近期返工与人工介入复盘数据", allow_abbrev=False)
    retro_scope = p_retro.add_mutually_exclusive_group(required=False)
    retro_scope.add_argument("--repo", metavar="NAME_OR_ROOT", default=None)
    retro_scope.add_argument("--all", action="store_true")
    p_retro.add_argument("--days", type=int, default=7)
    p_retro.add_argument("--config", default=None)
    qsub = sub.add_parser(
        "queue", help="Inspect, enqueue, or dispatch cross-repo DAG queue"
    ).add_subparsers(dest="queue_command", required=True)
    for qname, qhelp, qargs in (
        (
            "status",
            "Show global or per-repo queue status",
            (("--repo", {"default": None}), ("--config", {"default": None})),
        ),
        (
            "enqueue",
            "Enqueue one or more frozen runs and dispatch eligible ones",
            (
                ("--run", {"action": "append", "required": True}),
                ("--after", {"action": "append", "default": None}),
                ("--config", {"default": None}),
            ),
        ),
        (
            "dispatch",
            "Reconcile queue and dispatch eligible runs",
            (("--config", {"default": None}),),
        ),
    ):
        qp = qsub.add_parser(qname, help=qhelp)
        for flag, kw in qargs:
            qp.add_argument(flag, **kw)
