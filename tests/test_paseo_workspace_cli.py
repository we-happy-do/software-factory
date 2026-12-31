"""Paseo 0.23 CLI formatter contracts. Live daemon validation is separate."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.runner.base import RunnerError
from factory.runner.paseo import PaseoRunner

PROJECT = {"projectId": "P", "path": "/main", "kind": "git", "name": "Custom"}
WORKSPACE = {
    "workspaceId": "W",
    "project": "Custom",
    "name": "🏭 Test",
    "cwd": "/wt",
    "isolation": "local",
    "background": False,
    "status": "ready",
}
AGENT = {
    "id": "123456789",
    "shortId": "1234567",
    "workspaceId": "W",
    "cwd": "~/wt",
    "labels": {"factory_run": "r"},
    "status": "idle",
    "backgroundWork": {"count": 1},
    "waitingOn": 2,
    "archivedAt": None,
    "background": True,
}
HELP = "--json --global --all --workspace --label --no-wait --isolation --path --project --title --no-background --background"


class TestWorkspaceCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = PaseoRunner(home="/daemon")
        self.calls: list[list[str]] = []
        self.probes = []
        self.help = HELP
        self.reply = ""
        self.stderr = ""
        self.workspaces = None
        proc = patch("factory.runner.paseo.subprocess.run", side_effect=self.run_cli)
        proc.start()
        self.addCleanup(proc.stop)

    def run_cli(self, cmd, *, env, timeout, **kwargs):
        self.assertNotIn("PASEO_WORKSPACE_ID", env)
        self.assertNotIn("PASEO_AGENT_ID", env)
        self.assertEqual(cmd[-2:], ["--home", "/daemon"])
        self.assertGreater(timeout, 0)
        if "--help" in cmd:
            self.probes.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, self.help, "")
        self.calls.append(cmd[1:-2])
        if cmd[1:3] == ["workspace", "ls"] and self.workspaces is not None:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.workspaces), self.stderr)
        return subprocess.CompletedProcess(cmd, 0, self.reply, self.stderr)

    @patch.dict(os.environ, {"PASEO_AGENT_ID": "other", "PASEO_WORKSPACE_ID": "other"})
    def test_workspace_cli_boundaries(self):
        self.reply = json.dumps(PROJECT)
        self.assertEqual(self.runner.create_project(Path("/main")), "P")
        self.reply = json.dumps(WORKSPACE)
        self.assertEqual(self.runner.create_workspace("P", Path("/wt"), "🏭 Test"), "W")
        self.workspaces = [WORKSPACE]
        self.reply = '{"workspaceId":"W","status":"archived","archivedAt":"2026-01-01T00:00:00Z"}'
        self.runner.archive_workspace("W")
        self.assertEqual(
            self.calls,
            [
                ["project", "create", "/main", "--json"],
                [
                    "workspace",
                    "create",
                    "--isolation",
                    "local",
                    "--project",
                    "P",
                    "--path",
                    "/wt",
                    "--title",
                    "🏭 Test",
                    "--no-background",
                    "--json",
                ],
                ["workspace", "ls", "--background", "--json"],
                ["workspace", "archive", "W", "--json"],
            ],
        )
        self.assertEqual(os.environ["PASEO_WORKSPACE_ID"], "other")

    def test_workspace_inventory_preserves_project_name_and_agent_activity(self):
        self.reply = json.dumps([PROJECT])
        self.assertEqual(self.runner.list_projects()[0].name, "Custom")
        self.reply = json.dumps([WORKSPACE])
        ws = self.runner.list_workspaces()[0]
        self.assertEqual(
            (ws.project_id, ws.project_name, ws.path, ws.title), (None, "Custom", "/wt", "🏭 Test")
        )
        self.reply = json.dumps([AGENT])
        agent = self.runner.list_agents()[0]
        self.assertEqual(
            (agent.cwd, agent.waiting_on, agent.background_work, agent.created_at),
            (str(Path.home() / "wt"), 2, {"count": 1}, None),
        )
        self.reply = json.dumps([dict(AGENT, createdAt="2026-12-31T08:00:00Z")])
        agent_with_created = self.runner.list_agents()[0]
        self.assertEqual(agent_with_created.created_at, "2026-12-31T08:00:00Z")
        self.assertEqual(
            self.calls,
            [
                ["project", "ls", "--json"],
                ["workspace", "ls", "--background", "--json"],
                ["ls", "--global", "--all", "--json"],
                ["ls", "--global", "--all", "--json"],
            ],
        )

    def test_bad_inventory_never_means_empty(self):
        for raw in (
            "[",
            "[{}]",
            '{"projects":[],"hasMore":true}',
            "[false]",
            json.dumps([dict(PROJECT, path=False)]),
            json.dumps([dict(PROJECT, projectId="ab…")]),
            json.dumps([PROJECT, dict(PROJECT, path="/other")]),
        ):
            self.reply = raw
            with self.subTest(raw=raw), self.assertRaises(RunnerError) as caught:
                self.runner.list_projects()
            self.assertEqual(caught.exception.code, "PASEO_UNSUPPORTED")
        self.reply = json.dumps([dict(AGENT, id=AGENT["shortId"])])
        with self.assertRaises(RunnerError):
            self.runner.list_agents()
        self.reply = json.dumps([dict(AGENT, createdAt="")])
        with self.assertRaises(RunnerError):
            self.runner.list_agents()
        self.reply = json.dumps([dict(WORKSPACE, background=0)])
        with self.assertRaises(RunnerError):
            self.runner.list_workspaces()

    def test_only_successful_probes_cached_per_runner(self):
        self.help = HELP.replace("--workspace", "--workspace-id")
        with self.assertRaises(RunnerError):
            self.runner.check_workspace_support()
        self.help = HELP
        self.runner.check_workspace_support()
        count = len(self.probes)
        self.runner.check_workspace_support()
        self.assertEqual(len(self.probes), count)
        self.help = ""
        with self.assertRaises(RunnerError):
            PaseoRunner(home="/daemon").check_workspace_support()

    def test_write_requires_support_and_acknowledgement(self):
        self.help = HELP.replace("--workspace", "--workspace-id")
        with self.assertRaises(RunnerError):
            self.runner.create_project(Path("/main"))
        self.assertEqual(self.calls, [])
        self.help = HELP
        self.workspaces = [WORKSPACE]
        self.reply = '{"workspaceId":"other","status":"archived","archivedAt":"2026-01-01T00:00:00Z"}'
        with self.assertRaises(RunnerError):
            self.runner.archive_workspace("W")

    def test_archive_requires_timestamp(self):
        self.workspaces = [WORKSPACE]
        self.reply = '{"workspaceId":"W","status":"archived"}'
        with self.assertRaises(RunnerError):
            self.runner.archive_workspace("W")

    def test_partial_query_warning_rejects_empty_inventories(self):
        self.reply = "[]"
        self.stderr = "partial query failure"
        for query in (
            self.runner.list_projects,
            self.runner.list_workspaces,
            self.runner.list_agents,
        ):
            with self.subTest(query=query.__name__), self.assertRaises(RunnerError):
                query()

    def test_agent_id_requires_distinct_matching_short_id(self):
        missing = AGENT.copy()
        del missing["shortId"]
        for row in (dict(missing, id="1234567"), missing, dict(AGENT, shortId="7654321")):
            self.reply = json.dumps([row])
            with self.subTest(row=row), self.assertRaises(RunnerError):
                self.runner.list_agents()

    def test_archive_rejects_plain_prefix_or_missing_workspace_before_write(self):
        self.reply = (
            '{"workspaceId":"abc1234","status":"archived","archivedAt":"2026-01-01T00:00:00Z"}'
        )
        for rows in (
            [dict(WORKSPACE, workspaceId="abc12345678")],
            [],
            [dict(WORKSPACE, workspaceId="abc1234", background=True)],
        ):
            self.workspaces = rows
            with self.subTest(rows=rows), self.assertRaises(RunnerError):
                self.runner.archive_workspace("abc1234")
        self.assertFalse(any(cmd[:2] == ["workspace", "archive"] for cmd in self.calls))

    def test_target_key_effective_configuration(self):
        with patch.dict(os.environ, {"PASEO_HOST": "remote", "PASEO_HOME": ""}):
            key = PaseoRunner().target_key()
            self.assertEqual(key, PaseoRunner(host="remote").target_key())
            self.assertNotEqual(key, PaseoRunner(host="different").target_key())
            self.assertNotIn("remote", key)
            explicit_home = self.runner.target_key()
        with patch.dict(os.environ, {"PASEO_HOST": "", "PASEO_HOME": "/daemon/."}):
            self.assertEqual(explicit_home, PaseoRunner().target_key())
            self.assertEqual(key, PaseoRunner(host="remote").target_key())
        with patch.dict(os.environ, {"PASEO_HOST": "", "PASEO_HOME": ""}):
            self.assertEqual(PaseoRunner(home="~/.paseo").target_key(), PaseoRunner().target_key())
