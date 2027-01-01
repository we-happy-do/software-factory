"""Persistence of transition timestamps."""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from factory.models import RunState
from factory.states import State
from factory.store import RunStore


class TransitionTimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = RunStore(Path(tmp.name))
        self.state = RunState("r", "alpha", State.REVIEWING, history=[{"to": "REVIEWING"}])

    def test_resume_stamps_only_appended_entries_and_preserves_explicit_times(self):
        self.store.write_json_atomic(self.store.state_path, self.state.to_dict())
        state = self.store.load_state()
        state.updated_at = "2026-12-31T00:00:30Z"
        state.history.extend([{"to": "RESOLVING", "at": "2026-12-31T00:00:10Z"}, {"to": "VERIFYING"}])
        self.store.save_state(state)
        state.updated_at = "2026-12-31T00:01:00Z"
        self.store.save_state(state)
        self.assertEqual(self.store.load_state().history, [
            {"to": "REVIEWING"},
            {"to": "RESOLVING", "at": "2026-12-31T00:00:10Z"},
            {"to": "VERIFYING", "at": "2026-12-31T00:00:30Z"},
        ])

    def test_first_save_uses_current_utc_when_updated_at_empty(self):
        before = datetime.now(timezone.utc).replace(microsecond=0)
        self.store.save_state(self.state)
        entry = self.store.load_state().history[0]
        self.assertIn("at", entry)
        at = datetime.fromisoformat(entry["at"].replace("Z", "+00:00"))
        self.assertEqual(at.tzinfo, timezone.utc)
        self.assertLessEqual(before, at)
        self.assertLessEqual(at, datetime.now(timezone.utc))

    def test_corrupt_previous_json_counts_as_empty(self):
        self.store.state_path.write_text("{", encoding="utf-8")
        self.state.updated_at = "2026-12-31T00:00:00Z"
        self.store.save_state(self.state)
        self.assertEqual(self.store.load_state().history[0].get("at"), self.state.updated_at)
