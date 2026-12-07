# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Browser checks: a headless browser only with the human's consent, installed outside the repo."""
import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from arena import browser, loopback
from arena.api import create_app
from arena.config import Config
from arena.evaluation import BROWSER_GAP, CandidateTestRunner, Check, Criterion, Plan, browser_refused
from arena.harness_tests import format_fix_feedback
from arena.native_sandbox import Native, turn_browser
from arena.prompts import MANDATORY_TEST, effective_prompt
from arena.auth import access_token
from arena.test_review import (ReviewedCheck, ReviewedTestCode, TestProposal, TestScenario,
                               compile_reviewed_tests, digest, plan_digest)

SHELL = "chromium_headless_shell-1255/chrome-headless-shell-mac-arm64/chrome-headless-shell"


def installed_record(base: Path) -> dict:
    """A browser record as ensure() writes it, with a real executable file."""
    executable = base / "ms-playwright" / SHELL
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    return {"status": "available", "browser": "Chromium headless shell", "playwright": "1.65.3",
            "revision": "1255", "executable": str(executable), "browsers_path": str(base / "ms-playwright"),
            "installed_at": 1.0}


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(data_dir=str(Path(self.enterContext(tempfile.TemporaryDirectory())) / "data"))
        self.calls = []

    def fake_run(self, args, **kwargs):
        self.calls.append(list(map(str, args)))
        if args[1:4] == ["-m", "playwright", "install"]:
            self.assertEqual(kwargs["env"]["PLAYWRIGHT_BROWSERS_PATH"],
                             str(browser.root(self.config) / "ms-playwright"))
            installed_record(browser.root(self.config))
        stdout = "1.65.3\n" if "importlib.metadata" in " ".join(map(str, args)) else ""
        return subprocess.CompletedProcess(args, 0, stdout, "")

    def test_installs_once_into_the_data_directory_and_reuses_it(self):
        with patch("arena.browser.shutil.which", return_value="/usr/local/bin/uv"), \
                patch("arena.browser.subprocess.run", side_effect=self.fake_run):
            first = browser.ensure(self.config)
            second = browser.ensure(self.config)
        self.assertEqual(first["status"], "available")
        self.assertEqual((first["playwright"], first["revision"]), ("1.65.3", "1255"))
        self.assertTrue(Path(first["executable"]).is_relative_to(Path(self.config.root) / "browser"))
        self.assertEqual(second, first)
        # Playwright from PyPI into its own environment, then its Chromium headless shell only.
        self.assertTrue(any(c[1:3] == ["pip", "install"] and c[-1] == "playwright" for c in self.calls))
        self.assertTrue(any(c[-4:] == ["playwright", "install", "--only-shell", "chromium"] for c in self.calls))
        self.assertEqual(len([c for c in self.calls if "install" in c]), 2, "the second call reuses the install")

    def test_a_failed_install_is_reported_and_not_recorded(self):
        def fail(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, "", "network unreachable")
        with patch("arena.browser.shutil.which", return_value="/usr/local/bin/uv"), \
                patch("arena.browser.subprocess.run", side_effect=fail):
            info = browser.ensure(self.config)
        self.assertEqual(info["status"], "unavailable")
        self.assertIn("network unreachable", info["reason"])
        self.assertIsNone(browser.installed(self.config))

    def test_without_uv_nothing_is_installed(self):
        with patch("arena.browser.shutil.which", return_value=None):
            info = browser.ensure(self.config)
        self.assertEqual(info, {"status": "unavailable", "reason": "uv is not installed on this Mac"})


class PromptTests(unittest.TestCase):
    review = {"id": "r", "proposal": {"summary": "s", "test_cases": [
        {"id": "E1", "title": "Clean start", "steps": ["Start"], "expected_result": "Up",
         "test_data": "Fresh copy", "end_to_end": True}]}}
    task = {"prompt": "Build a web app", "answers": [], "spec_version": 1}

    def test_summary_and_instructions_never_carry_host_paths(self):
        record = installed_record(Path(tempfile.mkdtemp()))
        summary = browser.summary(record, True)
        self.assertEqual(summary, {"approved": True, "status": "available", "browser": "Chromium headless shell",
                                   "playwright": "1.65.3", "revision": "1255"})
        text = browser.instructions(summary)
        self.assertNotIn(record["browsers_path"], text)
        self.assertIn("MCHC_BROWSER_EXECUTABLE", text)
        self.assertIn("playwright==1.65.3", text)
        self.assertIn("--no-sandbox", text)

    def test_write_tests_prompt_says_which_way_to_drive_web_pages(self):
        default = effective_prompt(self.task, "write_tests", approved_review=self.review)
        self.assertIn("BROWSER CHECKS: not approved", default)
        self.assertIn("drive web pages over HTTP", default)
        approved = effective_prompt(self.task, "write_tests", approved_review={
            **self.review, "browser": {"approved": True, "status": "available", "playwright": "1.65.3"}})
        self.assertIn("BROWSER CHECKS: approved", approved)
        failed = effective_prompt(self.task, "write_tests", approved_review={
            **self.review, "browser": {"approved": True, "status": "unavailable", "reason": "offline"}})
        self.assertIn("no browser could be installed (offline)", failed)
        # The end-to-end rules say how to drive pages without one.
        self.assertIn("load each page over HTTP", MANDATORY_TEST)

    def test_fix_feedback_flags_end_to_end_failures_and_restates_the_browser_rules(self):
        failing = [{"id": "E1-check", "scenario_id": "E1", "scenario_title": "Clean start",
                    "end_to_end": True, "command": "pytest", "exit_code": 1, "counts": {}, "log_tail": "x"}]
        text = format_fix_feedback(failing, ["tests/test_e2e.py"], 1, 5,
                                   browser={"approved": False, "status": "not_requested"})
        self.assertIn("END-TO-END:", text)
        self.assertIn("BROWSER CHECKS: not approved", text)
        plain = format_fix_feedback([{**failing[0], "end_to_end": False}], [], 1, 5)
        self.assertNotIn("END-TO-END:", plain)
        self.assertNotIn("BROWSER CHECKS", plain)


class PlanTests(unittest.TestCase):
    def compile(self, review_fields):
        proposal = TestProposal(summary="s", test_cases=[TestScenario(
            id="E1", title="Clean start", steps=["Start"], expected_result="Up", test_data="Fresh copy",
            end_to_end=True)])
        code = ReviewedTestCode(checks=[ReviewedCheck(id="E1-check", scenario_id="E1", command="pytest")],
                                acceptance_files={"t.py": "assert True\n"})
        return compile_reviewed_tests(code, {"id": "r", "proposal": proposal.model_dump(), **review_fields})

    def test_the_plan_carries_the_approvals_consent(self):
        self.assertFalse(self.compile({}).browser_checks)
        self.assertTrue(self.compile({"browser_checks": True}).browser_checks)

    def test_saved_plans_keep_their_recorded_digest(self):
        # A plan saved before end_to_end and browser_checks existed hashes as it did then.
        legacy = {"criteria": [{"id": "c", "requirement": "Works", "check_ids": ["k"]}],
                  "checks": [{"id": "k", "group": "acceptance", "command": "pytest"}]}
        recorded = Plan.model_validate(legacy).model_dump()
        recorded.pop("browser_checks")
        recorded["criteria"][0].pop("end_to_end")
        self.assertEqual(plan_digest(legacy), digest(recorded))
        self.assertNotEqual(plan_digest({**legacy, "browser_checks": True}), plan_digest(legacy))


class ClassificationTests(unittest.TestCase):
    def test_a_browser_the_sandbox_would_not_start_is_an_environment_gap(self):
        for log in (
            # Codex: Playwright with the Mac's Chrome.
            "E   [pid=1][err]   Reason: tried: '/Applications/Google Chrome.app/Contents/Frameworks/Google Chrome "
            "Framework.framework/Versions/1/Libraries/libaperitif.dylib' (file system sandbox blocked open())",
            # Chromium without the rendezvous rule.
            "[FATAL:base/apple/mach_port_rendezvous_mac.cc:159] Check failed: kr == KERN_SUCCESS. bootstrap_check_in "
            "org.chromium.Chromium.MachPortRendezvousServer.39413: Permission denied (1100)",
            # Playwright's own browser, not installed.
            "playwright._impl._errors.Error: BrowserType.launch: Executable doesn't exist at /x/chromium/chrome"):
            with self.subTest(log=log[:40]):
                self.assertEqual(browser_refused("noise\n" + log + "\nmore"), BROWSER_GAP)

    def test_other_refusals_and_failures_stay_the_checks_own(self):
        self.assertIsNone(browser_refused("Reason: tried: '/usr/local/lib/libfoo.dylib' (file system sandbox "
                                          "blocked open())"))
        self.assertIsNone(browser_refused("AssertionError: expected Chrome to show 'Ready to approve'"))


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "snapshot").mkdir()
        (self.root / "snapshot" / "app.py").write_text("print('app')\n")
        self.enterContext(patch.object(loopback, "LOCK", self.root / "lock"))
        self.enterContext(patch.object(loopback, "POLL_SECONDS", .01))
        self.config = Config(data_dir=str(self.root / "state"), artifact_s3_uri=None, check_parallelism=1)
        self.browsers = []

    async def run_plan(self, browser_checks, log="ok", code=0):
        async def execute(name, execution, acceptance, regression, command, cancellation=None, **kw):
            if name.startswith("arena-prepare-"):
                return 0, "tools ready", ""
            self.browsers.append(kw.get("browser"))
            return code, log, ""
        plan = Plan(criteria=[Criterion(id="E1", requirement="Clean start", check_ids=["E1-check"])],
                    checks=[Check(id="E1-check", group="acceptance", command="pytest -q")],
                    excluded_groups={g: "none" for g in ("candidate", "project", "regression")},
                    browser_checks=browser_checks)
        with patch("arena.native_sandbox.Native.check", new=AsyncMock(return_value={})), \
                patch("arena.native_sandbox.Native.execute_check", side_effect=execute), \
                patch("arena.check_python.prepare_check_python", new=AsyncMock(return_value={})):
            return await CandidateTestRunner(self.config).run(self.root / "snapshot", plan, self.root / "evidence")

    async def test_only_approved_tests_get_the_installed_browser(self):
        record = installed_record(browser.root(self.config))
        (browser.root(self.config) / browser.RECORD).write_text(json.dumps(record))
        without = await self.run_plan(False)
        self.assertEqual(self.browsers, [None])
        self.assertEqual(without["environment"]["browser"], {"approved": False, "status": "not_requested"})
        approved = await self.run_plan(True)
        self.assertEqual(self.browsers[-1], record)
        self.assertEqual(approved["environment"]["browser"]["status"], "available")
        self.assertNotIn("executable", approved["environment"]["browser"])

    async def test_a_refused_browser_is_not_scored_as_the_candidates_failure(self):
        result = await self.run_plan(False, code=1, log=(
            "Reason: tried: '/Applications/Google Chrome.app/Contents/Frameworks/x.dylib' "
            "(file system sandbox blocked open())"))
        check = result["checks"][0]
        self.assertEqual((check["status"], check["classification"]), ("infrastructure_error", BROWSER_GAP))


class SandboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_check_with_the_browser_gets_its_folder_rules_and_variables(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(loopback, "LOCK", root / "lock"))
        evidence = root / "evidence"
        for name in ("checkout", "acceptance", "regression", "wheels"):
            (evidence / name).mkdir(parents=True)
        record = installed_record(root / "browser")
        native = Native(Config(data_dir=str(root / "state")))
        seen = {}

        async def launch(name, args=None):
            job = native.jobs[name]
            seen[name] = (Path(job["policy"]).read_text(), dict(job["env"]))
            raise RuntimeError("stop before running")
        with patch.object(native, "launch", side_effect=launch):
            for name, given in (("plain", None), ("browser", record)):
                with self.assertRaises(RuntimeError):
                    await native.execute_check(name, evidence / "checkout", evidence / "acceptance",
                                               evidence / "regression", "true", browser=given)
        plain_policy, plain_env = seen["plain"]
        policy, env = seen["browser"]
        self.assertNotIn("MachPortRendezvousServer", plain_policy)
        self.assertNotIn("MCHC_BROWSER_EXECUTABLE", plain_env)
        self.assertIn("MachPortRendezvousServer", policy)
        self.assertIn(record["browsers_path"], policy)
        self.assertEqual(env["MCHC_BROWSER_EXECUTABLE"], record["executable"])
        self.assertEqual(env["PLAYWRIGHT_BROWSERS_PATH"], record["browsers_path"])

    def test_only_test_stage_turns_of_approved_tests_get_the_browser(self):
        record = {"status": "available", "executable": "/x", "browsers_path": "/y", "playwright": "1"}
        run = {"test_browser": record}
        self.assertEqual(turn_browser(run, "test"), record)
        self.assertEqual(turn_browser(run, "fix"), record)
        self.assertIsNone(turn_browser(run, "develop"))
        self.assertIsNone(turn_browser({}, "test"))
        self.assertIsNone(turn_browser({"test_browser": {"status": "unavailable"}}, "test"))


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(data_dir=str(Path(self.enterContext(tempfile.TemporaryDirectory())) / "data"),
                          artifact_s3_uri=None)
        with patch("arena.api.load_config", return_value=self.cfg):
            self.app = create_app()
        self.service = self.app.state.service
        self.client = self.enterContext(TestClient(self.app, base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + access_token(self.cfg.root)}))

    def awaiting(self):
        c = self.service.create("Build a web app")
        review = c["test_review"]
        review.update(status="awaiting_review", proposal=TestProposal(summary="s", test_cases=[TestScenario(
            id="E1", title="Clean start", steps=["Start the app"], expected_result="It answers",
            test_data="Fresh copy", end_to_end=True)]).model_dump())
        self.service.store.update("comparison", c["id"], test_review=review, status="planning")
        return c["id"], review["id"]

    def test_consent_is_given_with_the_approval_and_belongs_to_it(self):
        cid, rid = self.awaiting()
        response = self.client.post(f"/api/comparisons/{cid}/test-review/approve",
                                    json={"review_id": rid, "answers": {}, "browser_checks": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["test_review"]["browser_checks"])
        changed = self.client.post(f"/api/comparisons/{cid}/test-review/approve",
                                   json={"review_id": rid, "answers": {}, "browser_checks": False})
        self.assertEqual(changed.status_code, 400)
        self.assertIn("browser checks", changed.json()["detail"])

    def test_without_consent_no_browser_is_allowed(self):
        cid, rid = self.awaiting()
        response = self.client.post(f"/api/comparisons/{cid}/test-review/approve",
                                    json={"review_id": rid, "answers": {}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["test_review"]["browser_checks"])


if __name__ == "__main__":
    unittest.main()


from tests.test_fixlist_acceptance import _Base, _passed_evidence  # noqa: E402


class TestStageTests(_Base):
    async def stage(self, browser_checks, record=None):
        self.task_spec["approved_test_review"] = {**self.approved_review, "browser_checks": browser_checks}
        prompts = []

        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            prompts.append((task_spec.get("approved_test_review") or {}).get("browser"))
            # The turn's runtime reads the run's browser record (native_sandbox.turn_browser).
            prompts.append(self.w.store.get("run", run_id).get("test_browser"))
            self._write_manifest()
            return "tests_written"
        self.w.phase = fake_phase
        ensure = patch("arena.worker.browser.ensure", return_value=record)
        with ensure as ensured, \
                patch("arena.worker.CandidateTestRunner.run", new=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(self.run_id, self.task_spec, self.baseline, self.version_dir)
        stage = self.w.store.get("run", self.run_id)["test_stages"][-1]
        return ensured, prompts, stage

    async def test_consent_installs_the_browser_and_the_stage_uses_it(self):
        record = installed_record(Path(self.temp.name) / "browser")
        ensured, prompts, stage = await self.stage(True, record)
        ensured.assert_called_once()
        view, turn_record = prompts[0], prompts[1]
        self.assertEqual((view["approved"], view["status"], view["playwright"]), (True, "available", "1.65.3"))
        self.assertEqual(turn_record, record)
        self.assertEqual(stage["browser"], view)
        self.assertNotIn(record["browsers_path"], json.dumps(stage["browser"]))

    async def test_without_consent_nothing_is_installed(self):
        ensured, prompts, stage = await self.stage(False)
        ensured.assert_not_called()
        self.assertEqual(prompts[0], {"approved": False, "status": "not_requested"})
        self.assertIsNone(prompts[1])
        self.assertEqual(stage["browser"], {"approved": False, "status": "not_requested"})
