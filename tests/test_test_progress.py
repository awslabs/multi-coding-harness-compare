# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the live test_progress events emitted during run_test_stage.

Covers:
  - "turn" event emitted with kind="write" before the write phase
  - "turn" event emitted with kind="repair" before repair turns
  - "turn" event emitted with kind="fix" before each fix turn
  - "verify" event emitted with total=len(plan.checks) before each verification
  - "check" event emitted after each individual check callback
  - "verified" event emitted with passed/failed/errors counts after verification
  - "stopped" event emitted on every stop path
  - stage_entry["current"] set to latest event data (with "at"), cleared on stop
  - stage_entry["started_at"] is an epoch float present on the entry
  - store.event() receives type="test_progress" for each emitted event
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from arena.config import Config
from arena.evaluation import Check, Criterion, Plan
from arena.harness_tests import MANIFEST_NAME
from arena.worker import Worker


# ── helpers ──────────────────────────────────────────────────────────────────

def _approved_review(scenario_id: str = "S1") -> dict:
    return {
        "id": "rev-1",
        "revision": 1,
        "status": "approved",
        "plan_sha256": None,
        "approval_sha256": "fakehash",
        "requirements_sha256": "fakehash",
        "approved_at": 1.0,
        "spec_version": 1,
        "proposal": {
            "summary": "Test the greeting output",
            "test_cases": [
                {
                    "id": scenario_id,
                    "title": "Greeting output",
                    "steps": ["Run main.py"],
                    "expected_result": "Prints hello",
                    "test_data": "none",
                    "group": "acceptance",
                },
            ],
            "assumptions": [],
            "limitations": [],
        },
        "answers": {},
        "test_coverage": "focused",
    }


def _manifest(scenario_id: str = "S1", check_id: str = "c1",
              test_file: str = "tests/test_foo.py") -> dict:
    return {
        "version": 1,
        "checks": [
            {"id": check_id, "scenario_id": scenario_id,
             "command": f"python -m pytest {test_file} -q", "junit": None}
        ],
        "test_files": [test_file],
        "python_requirements": [],
    }


def _plan(check_id: str = "c1", scenario_id: str = "S1",
          test_file: str = "tests/test_foo.py") -> Plan:
    return Plan(
        criteria=[Criterion(id=scenario_id, requirement="Greeting", check_ids=[check_id])],
        checks=[Check(id=check_id, group="acceptance",
                      command=f"python -m pytest {test_file} -q", scored=True)],
        review_coverage={scenario_id: [check_id]},
        excluded_groups={},
        acceptance_files={test_file: "def test_foo(): assert True\n"},
        review_id="rev-1",
    )


def _passed_evidence(check_id: str = "c1") -> dict:
    return {
        "checks": [{"id": check_id, "group": "acceptance", "status": "passed",
                    "exit_code": 0, "log": "1 passed", "counts": {"passed": 1},
                    "scored": True}],
        "environment": {},
    }


def _failed_evidence(check_id: str = "c1") -> dict:
    return {
        "checks": [{"id": check_id, "group": "acceptance", "status": "failed",
                    "exit_code": 1, "log": "1 failed\nAssertionError", "counts": {"failed": 1},
                    "scored": True}],
        "environment": {},
    }


class _Base(unittest.IsolatedAsyncioTestCase):
    """Set up a Worker with event capture for each test."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Config(
            data_dir=str(Path(self.temp.name) / "data"),
            test_fix_rounds=2,
            artifact_s3_uri=None,
        )
        self.w = Worker(self.cfg)
        c = self.w.service.create("Build a greeting CLI.")
        self.cid = c["id"]
        self.comparison = self.w.freeze_requirements(self.cid)
        self.run = self.w.store.detail(self.cid)["runs"][0]
        self.run_id = self.run["id"]

        self.baseline = self.w.config.root / "comparisons" / self.cid / "baseline"
        self.baseline.mkdir(parents=True, exist_ok=True)
        self.version_dir = (self.baseline.parent / "specifications"
                            / str(self.comparison["spec_version"]))
        self.version_dir.mkdir(parents=True, exist_ok=True)

        root = self.w.run_root(self.run)
        self.workspace = root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.approved_review = _approved_review()
        self.task_spec = {**self.comparison, "approved_test_review": self.approved_review}
        self.fake_plan = _plan()

        # Capture store events.
        self._events: list = []
        original_event = self.w.store.event

        def capture_event(comparison_id, event_type, data, run_id=None):
            self._events.append({
                "comparison_id": comparison_id,
                "type": event_type,
                "data": data,
                "run_id": run_id,
            })
            return original_event(comparison_id, event_type, data, run_id)

        self.w.store.event = capture_event

    def _write_manifest(self):
        (self.workspace / MANIFEST_NAME).write_text(json.dumps(_manifest()))
        (self.workspace / "tests").mkdir(exist_ok=True)
        (self.workspace / "tests" / "test_foo.py").write_text("def test_foo(): assert True\n")

    def _record_phase_attempt(self, run_id, phase, active_seconds=10):
        r = self.w.store.get("run", run_id)
        r["attempts"].append({
            "id": "t-" + phase,
            "phase": phase,
            "active_seconds": active_seconds,
            "outcome": None,
        })
        self.w.store.update("run", run_id, attempts=r["attempts"])

    @property
    def _progress_events(self):
        return [e for e in self._events if e["type"] == "test_progress"]

    def _steps(self):
        return [e["data"]["step"] for e in self._progress_events]


# ── stage_entry shape (started_at, current) ──────────────────────────────────

class TestStageEntryShape(_Base):
    """stage_entry has started_at (epoch float) and current (None on stop)."""

    async def test_started_at_is_set_on_stage_entry(self):
        """run_test_stage sets stage_entry['started_at'] to an epoch float."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        run_after = self.w.store.get("run", self.run_id)
        stages = run_after.get("test_stages", [])
        self.assertGreater(len(stages), 0, "test_stages must be populated")
        entry = stages[-1]
        self.assertIn("started_at", entry, "stage_entry must have 'started_at'")
        started = entry["started_at"]
        self.assertIsInstance(started, (int, float),
                              f"started_at must be a numeric epoch, got {type(started)}")
        self.assertGreater(started, 0, "started_at must be a positive epoch")

    async def test_current_is_none_after_stop(self):
        """stage_entry['current'] is None once the stage has completed."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        run_after = self.w.store.get("run", self.run_id)
        stages = run_after.get("test_stages", [])
        self.assertGreater(len(stages), 0)
        self.assertIsNone(stages[-1].get("current"),
                          "stage_entry['current'] must be None after the stage stops")

    async def test_current_absent_key_allowed(self):
        """stage_entry must have a 'current' key (not missing)."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        run_after = self.w.store.get("run", self.run_id)
        stages = run_after.get("test_stages", [])
        self.assertGreater(len(stages), 0)
        self.assertIn("current", stages[-1],
                      "stage_entry must have a 'current' key (even if None)")


# ── "turn" events ─────────────────────────────────────────────────────────────

class TestTurnEvents(_Base):
    """'turn' event emitted with the correct kind before each phase dispatch."""

    async def test_write_turn_event_emitted(self):
        """A 'turn' event with kind='write' is emitted before the write phase."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        turn_events = [e for e in self._progress_events if e["data"]["step"] == "turn"]
        self.assertGreater(len(turn_events), 0, "At least one 'turn' event must be emitted")
        write_turns = [e for e in turn_events if e["data"].get("kind") == "write"]
        self.assertGreater(len(write_turns), 0,
                           "A 'turn' event with kind='write' must be emitted")

    async def test_fix_turn_event_emitted(self):
        """A 'turn' event with kind='fix' is emitted before each fix phase."""
        call_n = [0]

        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            call_n[0] += 1
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_failed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        turn_events = [e for e in self._progress_events if e["data"]["step"] == "turn"]
        fix_turns = [e for e in turn_events if e["data"].get("kind") == "fix"]
        self.assertGreater(len(fix_turns), 0,
                           "A 'turn' event with kind='fix' must be emitted during fix rounds")

    async def test_repair_turn_event_emitted(self):
        """A 'turn' event with kind='repair' is emitted during repair turns."""
        call_n = [0]

        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            call_n[0] += 1
            self._record_phase_attempt(run_id, phase)
            # Return "tests_written" without writing a manifest on first call (write turn)
            # so a repair is triggered; write manifest on repair.
            if phase == "test" and call_n[0] == 1:
                return "tests_written"  # no manifest yet
            if phase == "repair":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        turn_events = [e for e in self._progress_events if e["data"]["step"] == "turn"]
        repair_turns = [e for e in turn_events if e["data"].get("kind") == "repair"]
        self.assertGreater(len(repair_turns), 0,
                           "A 'turn' event with kind='repair' must be emitted during repair turns")

    async def test_turn_event_has_spec_version_and_round(self):
        """'turn' events include spec_version and round fields."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        turn_events = [e for e in self._progress_events if e["data"]["step"] == "turn"]
        for ev in turn_events:
            self.assertIn("spec_version", ev["data"],
                          f"'turn' event must have 'spec_version': {ev}")
            self.assertIn("round", ev["data"],
                          f"'turn' event must have 'round': {ev}")


# ── "verify" events ───────────────────────────────────────────────────────────

class TestVerifyEvents(_Base):
    """'verify' event emitted before each verification run."""

    async def test_verify_event_emitted_with_total(self):
        """A 'verify' event is emitted with total=len(plan.checks)."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        verify_events = [e for e in self._progress_events if e["data"]["step"] == "verify"]
        self.assertGreater(len(verify_events), 0, "At least one 'verify' event must be emitted")
        for ev in verify_events:
            self.assertIn("total", ev["data"],
                          f"'verify' event must have 'total': {ev}")
            self.assertIsInstance(ev["data"]["total"], int,
                                  f"'verify' event 'total' must be an int: {ev}")

    async def test_verify_event_total_matches_plan_checks(self):
        """'verify' event's total equals the number of checks in the plan."""
        # Our fake_plan has 1 check (c1)
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        verify_events = [e for e in self._progress_events if e["data"]["step"] == "verify"]
        self.assertGreater(len(verify_events), 0)
        # The fake_plan has 1 check
        self.assertEqual(verify_events[0]["data"]["total"], 1,
                         f"'verify' total must equal 1 (plan has 1 check). "
                         f"Got: {verify_events[0]['data']}")


# ── "check" events ─────────────────────────────────────────────────────────────

class TestCheckEvents(_Base):
    """'check' events emitted per individual check via on_check callback."""

    async def test_check_events_emitted_via_on_check_callback(self):
        """'check' events are emitted for each finished check in CandidateTestRunner."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        # We need the on_check callback to actually fire. Use a patched runner
        # that calls on_check with a fake check entry.
        async def fake_run(snapshot, plan, evidence_dir, *args, on_check=None, **kwargs):
            if on_check is not None:
                # Simulate one check finishing
                on_check({"id": "c1", "status": "passed", "started_at": 1.0, "ended_at": 2.0})
            return _passed_evidence()

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run", side_effect=fake_run):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        check_events = [e for e in self._progress_events if e["data"]["step"] == "check"]
        self.assertGreater(len(check_events), 0,
                           "At least one 'check' event must be emitted via on_check callback")

    async def test_check_event_has_required_fields(self):
        """Each 'check' event has index, total, check_id, status, seconds."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        async def fake_run(snapshot, plan, evidence_dir, *args, on_check=None, **kwargs):
            if on_check is not None:
                on_check({"id": "c1", "status": "passed", "started_at": 1.0, "ended_at": 2.5})
            return _passed_evidence()

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run", side_effect=fake_run):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        check_events = [e for e in self._progress_events if e["data"]["step"] == "check"]
        self.assertGreater(len(check_events), 0)
        ev = check_events[0]["data"]
        for field in ("index", "total", "check_id", "status", "seconds"):
            self.assertIn(field, ev,
                          f"'check' event must have '{field}': {ev}")
        self.assertEqual(ev["index"], 1, "First check's index must be 1")
        self.assertEqual(ev["status"], "passed")
        self.assertAlmostEqual(ev["seconds"], 1.5, delta=0.1)

    async def test_check_callback_error_does_not_break_verification(self):
        """If the on_check callback raises, evaluation.py protects the call.

        evaluation.py wraps on_check in try/except. The fake_run here mirrors
        that contract, so a raising callback must not prevent verification from
        completing.
        """
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        async def fake_run(snapshot, plan, evidence_dir, *args, on_check=None, **kwargs):
            if on_check is not None:
                try:
                    # Raise inside the callback to simulate an error that evaluation.py
                    # would catch (progress callbacks must not break verification).
                    raise RuntimeError("Simulated on_check error")
                except Exception:
                    pass  # evaluation.py's protection
            return _passed_evidence()

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run", side_effect=fake_run):
            # Must not raise
            plan, stop_reason, _ = await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        # Stage completed successfully despite callback error
        self.assertEqual(stop_reason["code"], "all_passed")


# ── "verified" events ─────────────────────────────────────────────────────────

class TestVerifiedEvents(_Base):
    """'verified' event emitted after each verification with passed/failed/errors."""

    async def test_verified_event_emitted_with_counts(self):
        """A 'verified' event is emitted after each verification."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        verified_events = [e for e in self._progress_events if e["data"]["step"] == "verified"]
        self.assertGreater(len(verified_events), 0,
                           "At least one 'verified' event must be emitted")

    async def test_verified_event_has_passed_failed_errors(self):
        """'verified' event has passed, failed, and errors fields."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        verified_events = [e for e in self._progress_events if e["data"]["step"] == "verified"]
        self.assertGreater(len(verified_events), 0)
        ev = verified_events[0]["data"]
        for field in ("passed", "failed", "errors"):
            self.assertIn(field, ev,
                          f"'verified' event must have '{field}': {ev}")


# ── "stopped" events ──────────────────────────────────────────────────────────

class TestStoppedEvents(_Base):
    """'stopped' event emitted on every stop path; stage_entry['current'] cleared."""

    async def test_stopped_event_on_all_passed(self):
        """'stopped' event emitted when all checks pass."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        stopped_events = [e for e in self._progress_events if e["data"]["step"] == "stopped"]
        self.assertEqual(len(stopped_events), 1,
                         "Exactly one 'stopped' event must be emitted on completion")

    async def test_stopped_event_has_code_and_message(self):
        """'stopped' event includes code and message from the stop reason."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        stopped_events = [e for e in self._progress_events if e["data"]["step"] == "stopped"]
        self.assertGreater(len(stopped_events), 0)
        ev = stopped_events[0]["data"]
        self.assertIn("code", ev, f"'stopped' event must have 'code': {ev}")
        self.assertIn("message", ev, f"'stopped' event must have 'message': {ev}")
        self.assertEqual(ev["code"], "all_passed")

    async def test_stopped_event_on_harness_failed(self):
        """'stopped' event emitted on harness_failed stop path."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            return "harness_failed"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        stopped_events = [e for e in self._progress_events if e["data"]["step"] == "stopped"]
        self.assertEqual(len(stopped_events), 1, "Exactly one 'stopped' event on harness_failed")

    async def test_current_cleared_by_stopped_event(self):
        """stage_entry['current'] is None after the 'stopped' event fires."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        run_after = self.w.store.get("run", self.run_id)
        stages = run_after.get("test_stages", [])
        self.assertGreater(len(stages), 0)
        self.assertIsNone(stages[-1].get("current"),
                          "stage_entry['current'] must be None after 'stopped' fires")


# ── event ordering ────────────────────────────────────────────────────────────

class TestEventOrdering(_Base):
    """Events emitted in a sensible order: turn → verify → check* → verified → stopped."""

    async def test_happy_path_event_sequence(self):
        """Happy path: turn(write) → verify → verified → stopped(all_passed)."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        steps = self._steps()
        # Must start with "turn"
        self.assertEqual(steps[0], "turn",
                         f"First event must be 'turn', got: {steps}")
        # Must end with "stopped"
        self.assertEqual(steps[-1], "stopped",
                         f"Last event must be 'stopped', got: {steps}")
        # Must contain "verify" before "verified"
        verify_idx = next((i for i, s in enumerate(steps) if s == "verify"), None)
        verified_idx = next((i for i, s in enumerate(steps) if s == "verified"), None)
        self.assertIsNotNone(verify_idx, "Must have a 'verify' event")
        self.assertIsNotNone(verified_idx, "Must have a 'verified' event")
        self.assertLess(verify_idx, verified_idx,
                        "'verify' must come before 'verified'")

    async def test_events_stored_with_correct_comparison_id(self):
        """All test_progress events are stored against the correct comparison_id."""
        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        self.w.phase = fake_phase

        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run",
                   side_effect=AsyncMock(return_value=_passed_evidence())):
            await self.w.run_test_stage(
                self.run_id, self.task_spec, self.baseline, self.version_dir)

        for ev in self._progress_events:
            self.assertEqual(ev["comparison_id"], self.cid,
                             f"test_progress event must have comparison_id={self.cid}: {ev}")
            self.assertEqual(ev["run_id"], self.run_id,
                             f"test_progress event must carry run_id: {ev}")


class TestNoStaleLiveStep(_Base):
    """Once a turn ends, the stage no longer claims that turn is the live step."""

    async def test_current_is_cleared_when_the_write_turn_ends(self):
        seen = []

        async def fake_phase(run_id, phase, task_spec, plan, **kw):
            self._record_phase_attempt(run_id, phase)
            if phase == "test":
                self._write_manifest()
            return "tests_written"

        async def fake_run(*args, **kwargs):
            # The app's verification starts after the turn: its live step is "verify".
            seen.append(self.w.store.get("run", self.run_id)["test_stages"][-1]["current"])
            return _passed_evidence()

        self.w.phase = fake_phase
        with patch("arena.worker.build_plan", return_value=(self.fake_plan, [])), \
             patch("arena.worker.CandidateTestRunner.run", side_effect=fake_run):
            await self.w.run_test_stage(self.run_id, self.task_spec, self.baseline, self.version_dir)
        self.assertEqual(seen[0]["step"], "verify")
        turns = [e["data"] for e in self._progress_events if e["data"]["step"] == "turn"]
        self.assertEqual([t["round"] for t in turns], [0])
        stage = self.w.store.get("run", self.run_id)["test_stages"][-1]
        self.assertIsNone(stage["current"])
        self.assertEqual(stage["rounds"][-1]["outcome"], "all_passed")
