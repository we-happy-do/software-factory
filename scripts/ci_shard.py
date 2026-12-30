"""Run one CI partition of the same unittest discovery used by local verification."""

import argparse
import unittest

MODULES = {
    "origin": {"test_origin_agent_binding_e2e"},
    "cleanup": {"test_paseo_cleanup", "test_worktree_ownership"},
    "engine": {"test_engine_e2e", "test_group_concurrency_e2e"},
    "queue": {"test_phase_concurrency_e2e", "test_queue_relay_e2e"},
}
SHARDS = (*MODULES, "other")


def partition(suite):
    groups = {name: unittest.TestSuite() for name in SHARDS}

    def add(test):
        if isinstance(test, unittest.TestSuite):
            for child in test:
                add(child)
            return
        module = type(test).__module__
        name = next((key for key, modules in MODULES.items() if module in modules), "other")
        groups[name].addTest(test)

    add(suite)
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shard", choices=SHARDS)
    shard = parser.parse_args().shard
    loader = unittest.TestLoader()
    suite = loader.discover("tests")
    if loader.errors:
        parser.error("\n".join(loader.errors))
    group = partition(suite)[shard]
    if not group.countTestCases():
        parser.error(f"Empty CI shard: {shard}")
    return int(not unittest.TextTestRunner(verbosity=2).run(group).wasSuccessful())


if __name__ == "__main__":
    raise SystemExit(main())
