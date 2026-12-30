"""Synthetic IDs and inventories test the contract only, never client support."""
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from factory.engine_workspace import ensure_workspace
from factory.execution import Observation
from factory.models import ActiveAgentRef, AgentStatus
from factory.queue_relay_helpers import build_run_status_payload
from factory.runner import paseo_payloads as payloads
from factory.runner.paseo import PaseoRunner
from factory.states import State
from tests import test_paseo_workspace_binding as fixtures

SERVER = "server-123456"
WS = "workspace-123456"
AID = "agent-123456"
BOTH = frozenset({"agent", "workspace"})


class NavigationTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.BindingTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.st, self.cfg, self.runner = fixture.state, fixture.cfg, fixture.runner
        self.runner.creation_identity = (WS, SERVER)
        create = self.runner.create_workspace

        def register(*args):
            create(*args)
            self.runner.workspaces[0] = replace(self.runner.workspaces[0], id=WS)
            return WS

        self.runner.create_workspace = register
        self.binding = ensure_workspace(*fixture.args, self.runner)
        self.fixture = fixture
        self.st.state = State.PLANNING
        self.st.origin_agent_id = "parent-123456"
        self.st.active_agent = ActiveAgentRef(AID, State.PLANNING, dispatch_token=AID)
        self.binding.agent_ids = [AID]
        self.obs = Observation("alive", "agent", "running", fresh=True, consistent=True)

    def prepare(self):
        self.assertTrue(hasattr(self.binding, "server_id"))
        self.binding.server_id = SERVER
        self.runner.workspaces[0] = replace(self.runner.workspaces[0], server_id=SERVER, accessible=True)
        labels = dict(factory_run="a", factory_stage="planning", factory_round="1", factory_dispatch=AID)
        self.agent = payloads.Agent(AID, WS, self.binding.path, "running", labels, waiting_on=0)
        self.raw = dict(Id=AID, Cwd=self.binding.path, WorkspaceId=WS, Status="running",
                        ParentAgentId="parent-123456", Archived=False, ArchivedAt=None,
                        PendingPermissions=[], Accessible=True, Title="真实标题", ServerId=SERVER)
        self.runner.readonly_snapshot = lambda deadline: self.runner
        self.runner.list_agents = lambda: [self.agent]
        self.runner.inspect = lambda aid: AgentStatus(aid, "running", raw=self.raw)
        self.runner.server_id = SERVER

    def observe(self):
        from factory.paseo_observation import observe_target
        before = self.st.to_dict()
        result = observe_target(self.st, self.cfg, self.runner, obs=self.obs)
        self.assertEqual(before, self.st.to_dict())
        return result

    def test_capability_intersection_and_independent_routes(self):
        self.prepare()
        from factory.navigation import links
        obs, proof = self.observe()
        self.assertEqual(obs.agent_name, "真实标题")
        self.assertEqual(proof.parent, "verified")
        phone, desktop = BOTH, frozenset({"workspace"})
        self.assertEqual(links(proof, phone & desktop), {"workspace": "paseo://h/server-123456/workspace/workspace-123456"})
        self.assertEqual(links(proof, phone)["agent"], "paseo://h/server-123456/agent/agent-123456")
        self.assertEqual(links(proof, frozenset()), {})
        for bad in ("short", "1234567", "abc/defg", "abc%2fdef", "abc\ndefg", "abc?defg", "abc#defg"):
            self.assertEqual(links(replace(proof, server_id=bad), BOTH), {})

    def test_same_selector_different_daemon(self):
        self.prepare()
        from factory.navigation import links
        self.runner.server_id = "replaced-123"
        self.assertEqual(links(self.observe()[1], BOTH), {})
        self.runner.server_id = SERVER
        for changes in (dict(Archived=True), dict(Accessible=False), dict(Cwd="/other"),
                        dict(PendingPermissions=["pending"]), dict(WaitingOn=2), dict(parentAgentId="different"),
                        dict(ParentAgentId="different")):
            with self.subTest(changes=changes), patch.dict(self.raw, changes):
                proof = self.observe()[1]
                self.assertEqual(set(links(proof, BOTH)), {"workspace"})
        self.runner.list_agents = lambda: []
        self.assertEqual(links(self.observe()[1], BOTH), {})

    def test_conflicts_and_stale_observations(self):
        self.prepare()
        from factory.navigation import links
        self.raw.pop("ParentAgentId")
        self.assertEqual(self.observe()[1].parent, "unknown")
        self.raw["ParentAgentId"] = "another-123"
        self.assertEqual(self.observe()[1].parent, "conflict")
        self.raw["ParentAgentId"] = self.st.origin_agent_id
        self.st.active_agent.round_num = 2
        self.assertNotIn("agent", links(self.observe()[1], BOTH))
        self.st.active_agent.round_num = 1
        self.runner.list_agents = lambda: [self.agent, replace(self.agent, id="another-123", workspace_id="elsewhere")]
        self.assertNotIn("agent", links(self.observe()[1], BOTH))
        self.binding.receipt_id = "replaced"
        self.assertEqual(links(self.observe()[1], BOTH), {})

    def test_binding_requires_original_receipt(self):
        self.assertTrue(hasattr(self.binding, "server_id"))
        self.runner.workspaces[0] = replace(self.runner.workspaces[0], server_id=SERVER)
        self.assertIsNone(self.fixture.restart().server_id)
        self.runner.workspaces.clear()
        self.st.paseo_workspace = None
        create = self.runner.create_workspace

        def register(*args):
            result = create(*args)
            self.runner.workspaces[0] = replace(self.runner.workspaces[0], server_id=SERVER)
            return result

        self.runner.create_workspace = register
        self.assertEqual(ensure_workspace(*self.fixture.args, self.runner).server_id, SERVER)

    def test_offline_navigation(self):
        payload = build_run_status_payload(self.st, self.cfg, obs=self.obs)
        self.assertIn("navigation", payload)
        self.assertEqual(payload["navigation"]["links"], {})
        self.assertIn(WS, payload["navigation"]["location"])
        self.runner = PaseoRunner()
        self.binding.server_id = SERVER
        with patch("subprocess.run") as run:
            self.assertEqual(self.observe()[0], self.obs)
            run.assert_not_called()

    def test_daemon_duplicate_key(self):
        data = '{"connectedDaemon":"reachable","serverId":"1","serverId":"2"}'
        with patch("subprocess.run") as run:
            run.return_value.stdout = data
            run.return_value.returncode = 0
            self.assertFalse(PaseoRunner().check_daemon_health()[0])
        self.assertIsNone(payloads.server_identity(json.loads(data) | {"server_id": "3"}))

    def test_recent_inspection_keeps_only_parent_verdict_and_title(self):
        from factory.execution_probe import ExecutionProbe, read_observation
        self.prepare()
        store = self.fixture.store
        with store.acquire_lock():
            probe = ExecutionProbe(store)
            self.raw["Labels"] = self.agent.labels
            from datetime import datetime, timezone
            inspected = AgentStatus(AID, "running", raw=self.raw, observed_at=datetime.now(timezone.utc).isoformat())
            probe.record(self.st, "agent", inspected=inspected)
            obs = read_observation(store, self.st)
            self.assertEqual(obs.agent_name, "真实标题")
            payload = build_run_status_payload(self.st, self.cfg, obs=obs)
            self.assertEqual(payload["navigation"]["parent"], "verified")
            self.assertEqual(payload["navigation"]["links"], {})
            probe.record(self.st, "agent", inspected=inspected, observed_at="2020-01-01T00:00:00+00:00")
            self.assertIsNone(read_observation(store, self.st).agent_name)
            with patch.dict(self.raw["Labels"], factory_stage="implementing"):
                probe.record(self.st, "agent", inspected=inspected)
                self.assertIsNone(read_observation(store, self.st).agent_name)
            self.raw["serverId"] = "wrong-123456"
            probe.record(self.st, "agent", inspected=inspected)
            self.assertIsNone(read_observation(store, self.st).agent_name)

    def test_paused_and_terminal_location(self):
        for stage in (State.ESCALATED, State.WAITING_HUMAN, State.ABORTED, State.MERGED):
            self.st.state = stage
            nav = build_run_status_payload(self.st, self.cfg, obs=self.obs)["navigation"]
            self.assertEqual(nav["status"], "inactive")
            self.assertEqual(nav["links"], {})

    def test_foreign_inspection_never_verifies_native_parent(self):
        self.prepare()
        for change in (dict(ServerId="other-123456"), dict(Accessible=False), dict(Archived=True)):
            with self.subTest(change=change), patch.dict(self.raw, change):
                obs, proof = self.observe()
                self.assertEqual(proof.parent, "unknown")
                self.assertEqual(build_run_status_payload(self.st, self.cfg, obs=obs, proof=proof)["navigation"]["parent"], "unknown")

    def test_inventory_alias_conflicts_invalidate_display_only(self):
        from factory.engine_dispatch import _reconcile
        from factory.engine_workspace import verify_binding
        from factory.navigation import links

        self.prepare()
        ws = dict(workspaceId=WS, projectId="P", name="task", cwd=self.binding.path, background=False,
                  project="自定义", isolation="local", status="ready", serverId=SERVER, accessible=True)
        agent = dict(id=AID, shortId=AID[:7], workspaceId=WS, cwd=self.binding.path, labels=self.agent.labels,
                     status="running", waitingOn=0, background=False)
        self.runner.list_workspaces = lambda: [payloads.workspace(ws)]
        self.runner.list_agents = lambda: [payloads.agent(agent, "/home")]
        self.assertEqual(set(links(self.observe()[1], BOTH)), BOTH)
        for row in (ws, agent):
            for change in (dict(WorkspaceId="another-123"), dict(Background=True), dict(Cwd="/other"),
                           dict(background=False, Background=0), dict(Status="archived")):
                with self.subTest(row=row, change=change), patch.dict(row, change):
                    self.assertEqual(verify_binding(self.st, self.cfg, self.runner).id, WS)
                    self.assertEqual(_reconcile(self.st, self.runner)[0].agent_id, AID)
                    self.assertEqual(links(self.observe()[1], BOTH), {})
