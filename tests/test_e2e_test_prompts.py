# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Focused tests for end-to-end scenario support in harness-facing test-stage prompts.

Covers:
  - MANDATORY_TEST contains an END-TO-END SCENARIOS section with the key rules:
    separate OS process, fresh copy, no --python/UV_PYTHON, fail-not-skip, process-group teardown
  - MANDATORY_TEST re-run paragraph mentions interpreter pinning
  - _write_tests_prompt includes end_to_end field per scenario (False by default, True when set)
  - fix_tests_prompt carries end_to_end on each failing check's summary
  - fix_tests_prompt adds an END-TO-END NOTE when any failing check is e2e (absent otherwise)
"""
import json
import unittest

from arena.prompts import (
    MANDATORY_TEST,
    effective_prompt,
    fix_tests_prompt,
    mandatory_test,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _task():
    return {"prompt": "Build a web app", "answers": [], "spec_version": 1}


def _review(e2e_scenario=False, extra_scenario=False):
    """Minimal approved review; set e2e_scenario=True for an end_to_end scenario."""
    test_cases = [
        {
            "id": "S1",
            "title": "Unit check",
            "group": "acceptance",
            "end_to_end": False,
            "steps": ["Call the function"],
            "expected_result": "Returns 42",
            "test_data": "input=0",
        },
    ]
    if e2e_scenario:
        test_cases.append({
            "id": "S2",
            "title": "Clean start",
            "group": "acceptance",
            "end_to_end": True,
            "steps": ["Run uv run python main.py"],
            "expected_result": "Server starts on port 8000",
            "test_data": "",
        })
    if extra_scenario:
        test_cases.append({
            "id": "S3",
            "title": "Primary journey",
            "group": "acceptance",
            "end_to_end": True,
            "steps": ["POST /api/task"],
            "expected_result": "Returns 201",
            "test_data": "",
        })
    return {
        "id": "review-001",
        "proposal": {
            "summary": "Tests for the web app",
            "test_cases": test_cases,
            "assumptions": [],
            "limitations": [],
        },
        "answers": {},
        "test_coverage": "comprehensive",
    }


def _failing_check(scenario_id, e2e=False):
    return {
        "id": f"{scenario_id}-check",
        "scenario_id": scenario_id,
        "command": "python -m pytest tests/test_app.py -q",
        "exit_code": 1,
        "counts": {"passed": 0, "failed": 1, "errored": 0},
        "log_tail": f"FAILED tests/test_app.py::{scenario_id}\n1 failed in 0.5s",
    }


# ── MANDATORY_TEST content tests ──────────────────────────────────────────────

class MandatoryTestE2ESectionTests(unittest.TestCase):
    """MANDATORY_TEST must contain an END-TO-END SCENARIOS section with key rules."""

    def _text(self):
        # Use mandatory_test() to verify the placeholder is substituted in the section too.
        return mandatory_test({})

    def test_e2e_section_heading_present(self):
        self.assertIn("END-TO-END SCENARIOS", MANDATORY_TEST)

    def test_e2e_section_requires_separate_process(self):
        lower = MANDATORY_TEST.lower()
        # Must mention starting a separate OS process or subprocess
        self.assertTrue(
            "separate" in lower or "subprocess" in lower or "start_new_session" in lower,
            "END-TO-END section should require a separate OS process",
        )

    def test_e2e_section_requires_start_new_session(self):
        # Specific subprocess flag for process-group management
        self.assertIn("start_new_session", MANDATORY_TEST)

    def test_e2e_section_requires_fresh_copy(self):
        lower = MANDATORY_TEST.lower()
        # Must mention copying the workspace (fresh copy, no existing .venv, etc.)
        self.assertTrue(
            "copy" in lower or "temporary directory" in lower or "tmp" in lower,
            "END-TO-END section should require a fresh copy of the workspace",
        )

    def test_e2e_section_excludes_venv(self):
        # Must mention excluding .venv from the copy
        self.assertIn(".venv", MANDATORY_TEST)

    def test_e2e_section_forbids_python_flag(self):
        # Must say not to add --python
        self.assertIn("--python", MANDATORY_TEST)

    def test_e2e_section_forbids_uv_python_env(self):
        # Must say not to set UV_PYTHON
        self.assertIn("UV_PYTHON", MANDATORY_TEST)

    def test_e2e_section_requires_fail_not_skip(self):
        lower = MANDATORY_TEST.lower()
        # Must say startup failure must FAIL, never skip or xfail
        self.assertIn("skip", lower)
        self.assertIn("xfail", lower)
        self.assertTrue(
            "fail" in lower,
            "END-TO-END section should require FAIL on startup failure",
        )

    def test_e2e_section_requires_process_group_teardown(self):
        # Must mention os.killpg for process-group termination in finally
        self.assertIn("os.killpg", MANDATORY_TEST)
        self.assertIn("finally", MANDATORY_TEST)

    def test_e2e_section_mentions_readiness_deadline(self):
        # Must mention a readiness deadline (120 s)
        self.assertIn("120", MANDATORY_TEST)

    def test_e2e_section_requires_public_interface(self):
        lower = MANDATORY_TEST.lower()
        self.assertIn("public interface", lower)

    def test_e2e_section_forbids_virtual_env(self):
        self.assertIn("VIRTUAL_ENV", MANDATORY_TEST)

    def test_local_services_placeholder_still_replaced(self):
        # Confirm that mandatory_test() replaces {local_services} even with the new section.
        result = mandatory_test({})
        self.assertNotIn("{local_services}", result)
        self.assertIn("port from 8000 to 9000", result)


class MandatoryTestInterpreterParagraphTests(unittest.TestCase):
    """MANDATORY_TEST re-run paragraph must mention interpreter pinning."""

    def test_re_run_mentions_python_version(self):
        lower = MANDATORY_TEST.lower()
        # Must mention .python-version or requires-python
        self.assertTrue(
            ".python-version" in MANDATORY_TEST or "requires-python" in MANDATORY_TEST,
            "Re-run paragraph should mention interpreter pinning (.python-version or requires-python)",
        )

    def test_re_run_mentions_architecture(self):
        lower = MANDATORY_TEST.lower()
        # Must mention version and architecture to be pinned
        self.assertIn("architecture", lower)

    def test_re_run_says_not_the_one_in_your_environment(self):
        # Must clarify that the interpreter differs from the harness environment
        self.assertIn("not the one in your environment", MANDATORY_TEST)


# ── _write_tests_prompt end_to_end field tests ───────────────────────────────

class WriteTestsPromptEndToEndFieldTests(unittest.TestCase):
    """_write_tests_prompt must include end_to_end field per scenario."""

    def _prompt_scenarios(self, review):
        """Parse the JSON block from the write-tests prompt; return the scenarios list."""
        prompt = effective_prompt(_task(), "write_tests", approved_review=review)
        # The JSON block follows the intro and plugin block.
        # Find the first '{' to locate the JSON object.
        start = prompt.index("{")
        # The JSON ends before the MANDATORY block; find its boundary by parsing.
        blob = json.loads(prompt[start:prompt.index("BEGIN MANDATORY TEST INSTRUCTIONS") - 2])
        return blob["test_specification"]["scenarios"]

    def test_non_e2e_scenario_has_end_to_end_false(self):
        scenarios = self._prompt_scenarios(_review(e2e_scenario=False))
        s1 = next(s for s in scenarios if s["id"] == "S1")
        self.assertIn("end_to_end", s1)
        self.assertFalse(s1["end_to_end"])

    def test_e2e_scenario_has_end_to_end_true(self):
        scenarios = self._prompt_scenarios(_review(e2e_scenario=True))
        s2 = next(s for s in scenarios if s["id"] == "S2")
        self.assertIn("end_to_end", s2)
        self.assertTrue(s2["end_to_end"])

    def test_mixed_scenarios_carry_correct_flags(self):
        scenarios = self._prompt_scenarios(_review(e2e_scenario=True))
        by_id = {s["id"]: s for s in scenarios}
        self.assertFalse(by_id["S1"]["end_to_end"])
        self.assertTrue(by_id["S2"]["end_to_end"])

    def test_missing_end_to_end_key_in_case_defaults_to_false(self):
        """A case with no end_to_end key should produce False, not an error."""
        review_no_flag = {
            "id": "r1",
            "proposal": {
                "summary": "Tests",
                "test_cases": [
                    {"id": "S1", "title": "Basic", "group": "acceptance",
                     "steps": ["step"], "expected_result": "ok", "test_data": ""},
                ],
                "assumptions": [], "limitations": [],
            },
            "answers": {},
            "test_coverage": "focused",
        }
        scenarios = self._prompt_scenarios(review_no_flag)
        self.assertFalse(scenarios[0]["end_to_end"])

    def test_truthy_end_to_end_value_coerced_to_bool(self):
        """Non-boolean truthy values (e.g. 1) are coerced to True."""
        review_truthy = {
            "id": "r1",
            "proposal": {
                "summary": "Tests",
                "test_cases": [
                    {"id": "S1", "title": "E2E", "group": "acceptance",
                     "end_to_end": 1,
                     "steps": ["step"], "expected_result": "ok", "test_data": ""},
                ],
                "assumptions": [], "limitations": [],
            },
            "answers": {},
            "test_coverage": "focused",
        }
        scenarios = self._prompt_scenarios(review_truthy)
        self.assertIs(scenarios[0]["end_to_end"], True)


# ── fix_tests_prompt end_to_end tests ────────────────────────────────────────

class FixTestsPromptEndToEndTests(unittest.TestCase):
    """fix_tests_prompt must carry end_to_end per failing check and add a note for e2e failures."""

    def _prompt(self, failing_checks, review=None):
        return fix_tests_prompt(
            _task(), review or _review(e2e_scenario=True),
            failing_checks=failing_checks,
            locked_paths=["tests/test_app.py"],
            round_k=1, total_rounds=2,
        )

    def _check_summaries(self, prompt):
        """Parse the FAILING CHECKS JSON block from the prompt."""
        marker = "FAILING CHECKS:\n"
        start = prompt.index(marker) + len(marker)
        # The JSON block ends at "LOCKED TEST FILES"
        end = prompt.index("\n\nLOCKED TEST FILES")
        return json.loads(prompt[start:end])

    def test_non_e2e_check_has_end_to_end_false(self):
        checks = [_failing_check("S1")]
        summaries = self._check_summaries(self._prompt(checks))
        self.assertFalse(summaries[0]["end_to_end"])

    def test_e2e_check_has_end_to_end_true(self):
        checks = [_failing_check("S2")]
        summaries = self._check_summaries(self._prompt(checks))
        self.assertTrue(summaries[0]["end_to_end"])

    def test_e2e_note_absent_when_no_e2e_failure(self):
        checks = [_failing_check("S1")]
        prompt = self._prompt(checks)
        self.assertNotIn("END-TO-END NOTE", prompt)

    def test_e2e_note_present_when_e2e_check_fails(self):
        checks = [_failing_check("S2")]
        prompt = self._prompt(checks)
        self.assertIn("END-TO-END NOTE", prompt)

    def test_e2e_note_mentions_implementation_or_project_setup(self):
        checks = [_failing_check("S2")]
        prompt = self._prompt(checks)
        lower = prompt.lower()
        self.assertIn("implementation", lower)
        self.assertIn("project setup", lower)

    def test_e2e_note_absent_when_failing_checks_empty(self):
        prompt = self._prompt([])
        self.assertNotIn("END-TO-END NOTE", prompt)

    def test_e2e_note_present_when_mixed_failing_checks(self):
        """Note appears when at least one failing check is e2e, even among non-e2e ones."""
        checks = [_failing_check("S1"), _failing_check("S2")]
        prompt = self._prompt(checks)
        self.assertIn("END-TO-END NOTE", prompt)

    def test_non_e2e_scenario_not_in_review_defaults_to_false(self):
        """A check whose scenario_id is not in the review defaults end_to_end to False."""
        checks = [_failing_check("UNKNOWN")]
        summaries = self._check_summaries(self._prompt(checks))
        self.assertFalse(summaries[0]["end_to_end"])

    def test_e2e_note_says_fix_not_the_test(self):
        """The e2e note must direct the harness to fix implementation, not the test."""
        checks = [_failing_check("S2")]
        prompt = self._prompt(checks)
        lower = prompt.lower()
        # Note must tell harness not to fix the test
        self.assertIn("not the test", lower)

    def test_fix_prompt_still_does_not_mention_budget(self):
        """Existing constraint: fix_tests_prompt must not mention 'budget'."""
        checks = [_failing_check("S2")]
        prompt = self._prompt(checks)
        self.assertNotIn("budget", prompt.lower())

    def test_fix_prompt_still_says_fix_implementation(self):
        """Existing constraint: fix_tests_prompt must mention 'implementation'."""
        checks = []
        prompt = self._prompt(checks)
        self.assertIn("implementation", prompt.lower())


if __name__ == "__main__":
    unittest.main()
