# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix rounds stop as soon as another fix turn cannot change the result."""
import unittest
from unittest.mock import patch

from arena.harness_tests import failure_signature, unchangeable_failure

import test_test_stage as stage_tests  # a module import, so its tests are not collected twice

LOCKED = {"tests/test_foo.py"}
DENIED_IN_TEST = ("    def test_start(tmp_path):\n>       reservation.bind(('127.0.0.1', 0))\n"
                  "E       PermissionError: [Errno 1] Operation not permitted\n\n"
                  "tests/test_foo.py:12: PermissionError\n1 failed in 0.52s\n")
DENIED_IN_CODE = ("E       PermissionError: [Errno 1] Operation not permitted: '/opt/app/state'\n\n"
                  "app/store.py:9: PermissionError\n1 failed in 0.40s\n")


def check(log, status="failed", **extra):
    return {"id": "c1", "group": "acceptance", "status": status, "exit_code": 1, "log": log,
            "counts": {"failed": 1}, **extra}


class RuleTests(unittest.TestCase):
    def test_what_no_implementation_change_can_alter(self):
        self.assertEqual(unchangeable_failure(check(DENIED_IN_TEST), LOCKED),
                         "a sandbox permission denial in a locked test")
        self.assertEqual(unchangeable_failure(check("Error: listen EPERM: operation not permitted 127.0.0.1:0"),
                                              LOCKED), "a sandbox permission denial in a locked test")
        self.assertEqual(unchangeable_failure(check("", status="infrastructure_error",
                                                    classification="uv is not installed on this Mac"), LOCKED),
                         "uv is not installed on this Mac")

    def test_what_the_implementation_can_still_fix(self):
        # The implementation can stop writing where the sandbox refuses it.
        self.assertIsNone(unchangeable_failure(check(DENIED_IN_CODE), LOCKED))
        self.assertIsNone(unchangeable_failure(check("E       AssertionError: assert 3 == 4"), LOCKED))
        # A file's own permissions (Errno 13) are not the sandbox's refusal.
        self.assertIsNone(unchangeable_failure(check("PermissionError: [Errno 13] Permission denied: 'out.txt'"),
                                               LOCKED))

    def test_the_same_failure_matches_whatever_differs_from_run_to_run(self):
        first = check("E   AssertionError: url=http://127.0.0.1:20672/r at 0x10d634630\n1 failed in 0.52s")
        again = check("E   AssertionError: url=http://127.0.0.1:20680/r at 0x11a0b2f10\n1 failed in 0.61s")
        other = check("E   AssertionError: missing greeting\n1 failed in 0.52s")
        self.assertEqual(failure_signature([first]), failure_signature([again]))
        self.assertNotEqual(failure_signature([first]), failure_signature([other]))


class StageTests(unittest.IsolatedAsyncioTestCase):
    """run_test_stage with fix_rounds=2 and verification results chosen per round."""

    asyncSetUp = stage_tests.TestRoundsExhausted.asyncSetUp
    _write_manifest = stage_tests.TestRoundsExhausted._write_manifest

    async def stage(self, *logs_or_checks):
        phases, results = [], list(logs_or_checks)

        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            phases.append(phase)
            if phase == "test":
                self._write_manifest()
            if phase in stage_tests._TEST_PHASES:
                run = self.w.store.get("run", run_id)
                run["attempts"].append({"id": "t-" + phase, "phase": phase, "active_seconds": 5})
                self.w.store.update("run", run_id, attempts=run["attempts"])
            return "tests_written"

        async def verify(*args, **kwargs):
            item = results.pop(0) if len(results) > 1 else results[0]
            return {"checks": [item if isinstance(item, dict) else check(item)], "environment": {}}

        self.w.phase = fake_phase
        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run", side_effect=verify):
            plan, stop, _ = await self.w.run_test_stage(self.run_id, self.task_spec, self.baseline,
                                                        self.version_dir)
        self.assertIsNotNone(plan)
        return phases.count("fix"), stop

    async def test_a_permission_denial_in_a_locked_test_spends_no_fix_turn(self):
        fixes, stop = await self.stage(DENIED_IN_TEST)
        self.assertEqual((fixes, stop["code"]), (0, "unchangeable_failures"))
        self.assertIn("Stopped after round 0 of 2: another fix turn cannot change", stop["message"])
        self.assertIn("a sandbox permission denial in a locked test", stop["message"])
        self.assertIn("Scored the code from round 0.", stop["message"])

    async def test_an_environment_error_spends_no_fix_turn(self):
        fixes, stop = await self.stage(check("", status="infrastructure_error",
                                             classification="Project packages were not available offline"))
        self.assertEqual((fixes, stop["code"]), (0, "unchangeable_failures"))

    async def test_a_round_that_fails_exactly_as_the_last_one_stops(self):
        fixes, stop = await self.stage("E   AssertionError: port 20672 at 0x10d\n1 failed in 0.5s",
                                       "E   AssertionError: port 20680 at 0x11a\n1 failed in 0.7s")
        self.assertEqual((fixes, stop["code"]), (1, "no_progress"))
        self.assertIn("failed the same way as in round 0", stop["message"])
        self.assertIn("Scored the code from round 1.", stop["message"])

    async def test_a_denial_in_the_implementation_still_gets_a_fix_turn(self):
        fixes, stop = await self.stage(DENIED_IN_CODE)
        self.assertEqual((fixes, stop["code"]), (1, "no_progress"))

    async def test_failures_that_keep_changing_use_every_round(self):
        fixes, stop = await self.stage("E   AssertionError: missing greeting", "E   AssertionError: wrong casing",
                                       "E   AssertionError: extra newline")
        self.assertEqual((fixes, stop["code"]), (2, "rounds_exhausted"))


if __name__ == "__main__":
    unittest.main()
