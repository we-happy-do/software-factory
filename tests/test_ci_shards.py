"""CI partitions must cover discovery exactly once without granting a full stamp."""

import re
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import verify


class CIShardTests(unittest.TestCase):
    def test_both_versions_run_every_shard(self):
        from scripts.ci_shard import SHARDS

        workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
        matrices = re.findall(r"shard: \[(.+?)\]", workflow)
        self.assertEqual(len(matrices), 2)
        for matrix in matrices:
            self.assertCountEqual(matrix.split(", "), SHARDS)
        self.assertIn("verify.py --ci-shard ${{ matrix.shard }}", workflow)
        self.assertIn("-m scripts.ci_shard ${{ matrix.shard }}", workflow)
        self.assertIn("name: verify-summary-${{ matrix.shard }}", workflow)

    def test_required_checks_aggregate_each_matrix(self):
        workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
        jobs = re.split(r"^  [a-z0-9-]+:$", workflow, flags=re.M)
        for matrix, name in (
            ("core-tests", "Full Verify & Evidence Artifact (Python 3.12)"),
            ("python-310-compat", "Python 3.10 Compatibility"),
        ):
            with self.subTest(matrix=matrix):
                matches = [job for job in jobs if f"    name: {name}" in job.splitlines()]
                self.assertEqual(len(matches), 1, name)
                job = matches[0]
                self.assertIn(f"    needs: {matrix}", job.splitlines())
                self.assertIn("    if: ${{ always() }}", job.splitlines())
                self.assertIn("SHARD_RESULT: ${{ needs." + matrix + ".result }}", job)
                self.assertIn('run: test "$SHARD_RESULT" = success', job)
                self.assertNotIn("continue-on-error", workflow)

    def test_partition_preserves_cases_and_future_modules(self):
        from scripts.ci_shard import partition

        cases = [
            type(module, (unittest.TestCase,), {"__module__": module})()
            for module in ("test_origin_agent_binding_e2e", "test_paseo_cleanup",
                           "test_engine_e2e", "test_phase_concurrency_e2e", "future.test_new")
        ]
        groups = partition(unittest.TestSuite([unittest.TestSuite(cases)]))
        self.assertTrue(all(group.countTestCases() for group in groups.values()))
        self.assertCountEqual([case for group in groups.values() for case in group], cases)

    def test_partial_verify_never_stamps(self):
        with (
            patch.object(verify, "_run_step", return_value=(0, 0)) as run,
            patch.object(verify, "write_verify_stamp") as stamp,
        ):
            self.assertEqual(verify.main(["--ci-shard", "origin"]), 0)
            self.assertIn("scripts.ci_shard", run.call_args_list[1].args[1])
            stamp.assert_not_called()
