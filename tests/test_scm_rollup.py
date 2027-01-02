import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.scm.github import GitHubAdapter


class TestLatestChecks(unittest.TestCase):
    old = "2027-01-01T10:00:00Z"
    new = "2027-01-01T10:01:00Z"

    def setUp(self):
        self.cancelled = {"name": "lint", "status": "COMPLETED", "conclusion": "CANCELLED", "completedAt": self.old}
        self.success = {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": self.new}

    def aggregate(self, *entries):
        head = "a" * 40
        data = {"headRefOid": head, "mergeStateStatus": "CLEAN", "statusCheckRollup": entries}
        response = subprocess.CompletedProcess(["gh"], 0, json.dumps(data), "")
        with patch("factory.scm.github.subprocess.run", return_value=response):
            return GitHubAdapter().get_ci_status(Path("/tmp"), 12, head)

    def test_new_success_supersedes_cancellation_even_in_reverse_order(self):
        ci = self.aggregate(self.success, self.cancelled)
        self.assertEqual((ci.state, ci.passed_checks, ci.total_checks), ("SUCCESS", 1, 1))
        self.assertEqual(ci.failed_checks, [])

    def test_new_unfinished_run_supersedes_cancellation(self):
        for status in ("IN_PROGRESS", "PENDING", "QUEUED"):
            with self.subTest(status=status):
                current = {"name": "lint", "status": status, "completedAt": None, "startedAt": self.new}
                ci = self.aggregate(current, self.cancelled)
                self.assertEqual((ci.state, ci.pending_checks, ci.total_checks), ("PENDING", ["lint"], 1))

    def test_zero_completion_time_does_not_hide_new_running_check(self):
        current = {"name": "lint", "status": "IN_PROGRESS", "conclusion": "",
                   "completedAt": "0001-01-01T00:00:00Z", "startedAt": self.new}
        for previous in (self.cancelled, dict(self.success, completedAt=self.old)):
            with self.subTest(previous=previous["conclusion"]):
                ci = self.aggregate(current, previous)
                self.assertEqual((ci.state, ci.pending_checks, ci.total_checks), ("PENDING", ["lint"], 1))

    def test_only_or_latest_failure_remains_visible(self):
        for conclusion in ("CANCELLED", "FAILURE", "TIMED_OUT"):
            latest = dict(self.success, conclusion=conclusion)
            for history in ([], [dict(self.success, completedAt=self.old)]):
                with self.subTest(conclusion=conclusion, history=history):
                    ci = self.aggregate(latest, *history)
                    self.assertEqual((ci.state, ci.total_checks), ("FAILURE", 1))
                    self.assertEqual(ci.failed_checks[0]["status"], conclusion)

    def test_different_workflows_keep_same_name_independent(self):
        ci = self.aggregate(dict(self.cancelled, workflowName="B"), dict(self.success, workflowName="A"))
        self.assertEqual((ci.state, ci.passed_checks, ci.total_checks), ("FAILURE", 1, 2))

    def test_context_uses_creation_time_and_stays_separate_from_check(self):
        current = {"context": "lint", "state": "SUCCESS", "createdAt": self.new}
        ci = self.aggregate(current, dict(current, state="FAILURE", createdAt=self.old), self.success)
        self.assertEqual((ci.state, ci.passed_checks), ("SUCCESS", 2))

    def test_workflow_named_status_cannot_hide_failed_context(self):
        ci = self.aggregate({"context": "lint", "state": "FAILURE"}, dict(self.success, workflowName="status"))
        self.assertEqual((ci.state, ci.total_checks), ("FAILURE", 2))

    def test_last_entry_wins_when_times_match_or_are_missing(self):
        for time in (None, self.old):
            with self.subTest(time=time):
                ci = self.aggregate(dict(self.cancelled, completedAt=time), dict(self.success, completedAt=time))
                self.assertEqual((ci.state, ci.total_checks), ("SUCCESS", 1))

    def test_newer_in_progress_run_supersedes_older_cancelled_run_with_later_completed_at(self):
        older_cancelled = {
            "name": "lint",
            "status": "COMPLETED",
            "conclusion": "CANCELLED",
            "startedAt": "2027-01-01T10:00:00Z",
            "completedAt": "2027-01-01T10:00:35Z",
        }
        newer_running = {
            "name": "lint",
            "status": "IN_PROGRESS",
            "completedAt": None,
            "startedAt": "2027-01-01T10:00:30Z",
        }
        for order_name, entries in (
            ("old_then_new", (older_cancelled, newer_running)),
            ("new_then_old", (newer_running, older_cancelled)),
        ):
            with self.subTest(order=order_name):
                ci = self.aggregate(*entries)
                self.assertEqual((ci.state, ci.pending_checks, ci.total_checks), ("PENDING", ["lint"], 1))
                self.assertEqual(ci.failed_checks, [])

    def test_newer_created_at_supersedes_older_cancelled_run_with_later_completed_at(self):
        older_cancelled = {
            "name": "lint",
            "status": "COMPLETED",
            "conclusion": "CANCELLED",
            "createdAt": "2027-01-01T10:00:00Z",
            "completedAt": "2027-01-01T10:00:35Z",
        }
        newer_queued = {
            "name": "lint",
            "status": "QUEUED",
            "completedAt": None,
            "createdAt": "2027-01-01T10:00:30Z",
        }
        ci = self.aggregate(older_cancelled, newer_queued)
        self.assertEqual((ci.state, ci.pending_checks, ci.total_checks), ("PENDING", ["lint"], 1))

    def test_same_started_at_prefers_later_completed_at(self):
        running = {
            "name": "lint",
            "status": "IN_PROGRESS",
            "startedAt": self.old,
            "completedAt": None,
        }
        finished = {
            "name": "lint",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "startedAt": self.old,
            "completedAt": self.new,
        }
        for entries in ((running, finished), (finished, running)):
            with self.subTest(first_status=entries[0]["status"]):
                ci = self.aggregate(*entries)
                self.assertEqual((ci.state, ci.passed_checks, ci.total_checks), ("SUCCESS", 1, 1))
