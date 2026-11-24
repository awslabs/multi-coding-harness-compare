# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for arena/run_status.py and the GET/POST /api/runs/{id}/status endpoints.

Covers:
  - snapshot() for a developing run with Claude text + native events
  - snapshot() for a testing run mid-verification (stage current step "check")
  - snapshot() for a finished run (turn is null, terminal status)
  - 404 for an unknown run id
  - POST /api/runs/{id}/status with explain mocked: success path
  - POST /api/runs/{id}/status with explain mocked: failure path
"""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from arena.api import create_app
from arena.auth import access_token
from arena.config import Config
from arena.store import Store


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_client(cfg: Config):
    with patch("arena.api.load_config", return_value=cfg):
        app = create_app()
    token = access_token(cfg.root)
    return TestClient(app, base_url="http://127.0.0.1",
                      headers={"Authorization": f"Bearer {token}"})


def _seed_comparison(store: Store, cmp_id: str) -> dict:
    c = {"id": cmp_id, "status": "developing", "created_at": time.time()}
    store.put("comparison", c)
    return c


def _seed_run(store: Store, run_id: str, cmp_id: str, **kwargs) -> dict:
    run = {
        "id": run_id,
        "comparison_id": cmp_id,
        "slot": 1,
        "harness": "claude",
        "status": "developing",
        "note": None,
        "error": None,
        "model": None,
        "attempts": [],
        "test_stages": [],
        **kwargs,
    }
    store.put("run", run)
    return run


# ---------------------------------------------------------------------------
# snapshot() unit tests (direct calls, no HTTP)
# ---------------------------------------------------------------------------

class TestStageWhenNotRunning(unittest.TestCase):
    """A stage that ended, or a run that stopped mid-stage, has no live step or running clock."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "data")
        _seed_comparison(self.store, "c1")

    def _stage(self, run_status, stage_status):
        _seed_run(self.store, "r1", "c1", status=run_status, test_stages=[{
            "spec_version": 1, "status": stage_status, "started_at": time.time() - 3600,
            "used_seconds": 900, "rounds": [{"number": 0, "kind": "write"}],
            "current": {"step": "turn", "kind": "write", "round": 0, "at": time.time() - 3500}}])
        from arena.run_status import snapshot
        return snapshot(self.store, "r1")["stage"]

    def test_a_finished_stage_reports_time_spent_not_a_growing_clock(self):
        stage = self._stage("evaluated_failed", "complete")
        self.assertIsNone(stage["step"])
        self.assertIsNone(stage["elapsed_seconds"])
        self.assertEqual(stage["used_seconds"], 900)

    def test_a_run_that_stopped_mid_stage_keeps_no_live_step(self):
        stage = self._stage("failed", "testing")
        self.assertIsNone(stage["step"])
        self.assertIsNone(stage["round"])

    def test_checks_that_did_not_pass_or_fail_count_as_errors(self):
        _seed_run(self.store, "r2", "c1", status="testing", test_stages=[{
            "spec_version": 1, "status": "testing", "started_at": time.time(),
            "rounds": [], "current": {"step": "check", "round": 0, "index": 2, "total": 2,
                                      "check_id": "b", "status": "infrastructure_error"}}])
        for index, status in ((1, "passed"), (2, "infrastructure_error")):
            self.store.event("c1", "test_progress", {"step": "check", "round": 0, "index": index,
                                                     "total": 2, "check_id": "x", "status": status}, "r2")
        from arena.run_status import snapshot
        checks = snapshot(self.store, "r2")["stage"]["checks"]
        self.assertEqual((checks["done"], checks["passed"], checks["failed"], checks["errors"]),
                         (2, 1, 0, 1))

    def test_status_queries_use_the_comparison_index(self):
        with self.store.connect() as db:
            plan = " ".join(str(r[-1]) for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT seq FROM events WHERE comparison_id=? AND run_id=? "
                "ORDER BY seq DESC LIMIT 5", ("c1", "r1")))
        self.assertIn("event_comparison", plan)


class TestReadableActivity(unittest.TestCase):
    """Each harness's tool calls read as commands, files and tools, as the user would say them."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "data")
        _seed_comparison(self.store, "c1")
        _seed_run(self.store, "r1", "c1")
        root = "/var/tmp/mchc/r1/workspace/"
        for kind, data in (
            ("native", {"message_type": "AssistantMessage", "content": [
                {"type": "text", "text": "Running the tests."},
                {"id": "t1", "name": "Bash", "input": {"command": "python -m pytest -q"}},
                {"id": "t2", "name": "Edit", "input": {"file_path": root + "agent.py"}}]}),
            ("native", {"method": "item/started", "params": {"item": {
                "type": "commandExecution", "command": "pytest tests -q"}}}),
            ("native", {"method": "item/completed", "params": {"item": {
                "type": "fileChange", "changes": [{"path": root + "tests/test_agent.py"}]}}}),
            ("native", {"method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call", "kind": "execute", "title": "Running pytest",
                "locations": []}}}),
            ("diagnostic", {"text": "urllib3 NotOpenSSLWarning"}),
            ("text", {"text": "All tests "}),
            ("text", {"text": "pass now."}),
            ("test_progress", {"step": "check", "round": 1, "index": 3, "total": 8,
                               "check_id": "S2-1", "status": "passed", "seconds": 2.5}),
        ):
            self.store.event("c1", kind, data, "r1")

    def test_recent_reads_like_a_developer_would_describe_it(self):
        from arena.run_status import snapshot
        recent = [(r["kind"], r["text"]) for r in snapshot(self.store, "r1")["recent"]]
        self.assertEqual(recent, [
            ("command", "python -m pytest -q"), ("file", "Edit agent.py"),
            ("command", "pytest tests -q"), ("file", "tests/test_agent.py"),
            ("command", "Running pytest"), ("text", "All tests pass now."),
            ("test", "check 3/8 passed: S2-1 (2.5s)")])

    def test_headline_names_the_last_action(self):
        from arena.run_status import snapshot
        self.store.update("run", "r1", attempts=[{"id": "a", "phase": "develop",
                                                  "started_at": time.time() - 30, "ended_at": None}])
        self.assertIn("last action: Running pytest", snapshot(self.store, "r1")["headline"])


class TestSnapshotDeveloping(unittest.TestCase):
    """snapshot() for a developing run with an open attempt and mixed events."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Config(data_dir=str(Path(self.temp.name) / "data"),
                          artifact_s3_uri=None)
        self.store = Store(self.cfg.root)
        self.cmp_id = "cmp001"
        self.run_id = "run001"
        _seed_comparison(self.store, self.cmp_id)
        t0 = time.time() - 250
        _seed_run(self.store, self.run_id, self.cmp_id,
                  status="developing",
                  model="claude-3-7-sonnet",
                  attempts=[{"id": "attempt1", "phase": "develop",
                              "started_at": t0, "ended_at": None,
                              "active_seconds": 0}])
        # Emit a mix of events: Claude text, a native Claude event (should be filtered out),
        # and a Codex commandExecution native event (should appear as "command").
        self.store.event(self.cmp_id, "text",
                         {"text": "Reading existing code..."}, self.run_id)
        self.store.event(self.cmp_id, "native",
                         {"message_type": "AssistantMessage",
                          "content": [{"type": "tool_use", "name": "Bash"}]},
                         self.run_id)
        self.store.event(self.cmp_id, "text",
                         {"text": "Writing new function."}, self.run_id)
        self.store.event(self.cmp_id, "native",
                         {"method": "item/commandExecution/requestApproval",
                          "params": {"command": "pytest"}},
                         self.run_id)

    def test_snapshot_shape(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertEqual(snap["run_id"], self.run_id)
        self.assertEqual(snap["comparison_id"], self.cmp_id)
        self.assertEqual(snap["harness"], "claude")
        self.assertEqual(snap["status"], "developing")
        self.assertIsNone(snap["stage"])

    def test_open_attempt_produces_turn(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertIsNotNone(snap["turn"])
        self.assertEqual(snap["turn"]["phase"], "develop")
        self.assertGreater(snap["turn"]["elapsed_seconds"], 200)

    def test_recent_filters_claude_native_and_includes_text(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        kinds = [r["kind"] for r in snap["recent"]]
        texts = [r["text"] for r in snap["recent"]]
        # Claude AssistantMessage native event is filtered out by the activity filter.
        self.assertNotIn("AssistantMessage", texts)
        # Text events appear.
        self.assertIn("text", kinds)
        # Codex commandExecution appears as "command".
        self.assertIn("command", kinds)

    def test_headline_mentions_elapsed(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        # Headline should mention the elapsed time.
        self.assertIn("m", snap["headline"])  # 250 s → "4m 10s"

    def test_last_activity_at_set(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertIsNotNone(snap["last_activity_at"])


class TestSnapshotTestingMidVerify(unittest.TestCase):
    """snapshot() for a testing run where the app is verifying a check."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Config(data_dir=str(Path(self.temp.name) / "data"),
                          artifact_s3_uri=None)
        self.store = Store(self.cfg.root)
        self.cmp_id = "cmp002"
        self.run_id = "run002"
        _seed_comparison(self.store, self.cmp_id)
        t0 = time.time()
        # Stage current has step "check" (emitted by the worker).
        stage_entry = {
            "spec_version": 1,
            "status": "testing",
            "started_at": t0 - 60,
            "used_seconds": 10,
            "rounds": [{"number": 2, "kind": "fix", "active_seconds": 10, "outcome": None,
                        "validation_errors": [], "verification": None, "lock_violations": []}],
            "lock": None,
            "lock_violations": [],
            "evaluated_round": None,
            "stop_reason": None,
            "review": None,
            "current": {
                "step": "check",
                "spec_version": 1,
                "round": 2,
                "index": 3,
                "total": 8,
                "check_id": "check-auth",
                "status": "failed",
                "at": t0,
            },
        }
        _seed_run(self.store, self.run_id, self.cmp_id,
                  status="testing",
                  test_stages=[stage_entry])
        # Emit test_progress events to match the round.
        for i in range(1, 4):
            st = "passed" if i < 3 else "failed"
            self.store.event(self.cmp_id, "test_progress", {
                "step": "check", "spec_version": 1, "round": 2,
                "index": i, "total": 8, "check_id": f"check-{i}",
                "status": st, "seconds": 0.5,
            }, self.run_id)

    def test_stage_present(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertIsNotNone(snap["stage"])

    def test_stage_round_and_kind(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        stage = snap["stage"]
        self.assertEqual(stage["round"], 2)
        self.assertEqual(stage["kind"], "fix")
        self.assertEqual(stage["step"], "check")

    def test_checks_accumulate_from_events(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        checks = snap["stage"]["checks"]
        self.assertIsNotNone(checks)
        self.assertEqual(checks["done"], 3)
        self.assertEqual(checks["passed"], 2)
        self.assertEqual(checks["failed"], 1)

    def test_current_check_populated(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        cc = snap["stage"]["current_check"]
        self.assertIsNotNone(cc)
        self.assertEqual(cc["index"], 3)
        self.assertEqual(cc["total"], 8)
        self.assertEqual(cc["check_id"], "check-auth")

    def test_headline_describes_check_progress(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertIn("verifying check", snap["headline"])
        self.assertIn("of 8", snap["headline"])

    def test_no_open_attempt(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertIsNone(snap["turn"])


class TestSnapshotFinishedRun(unittest.TestCase):
    """snapshot() for a run with a terminal status and a closed attempt."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Config(data_dir=str(Path(self.temp.name) / "data"),
                          artifact_s3_uri=None)
        self.store = Store(self.cfg.root)
        self.cmp_id = "cmp003"
        self.run_id = "run003"
        _seed_comparison(self.store, self.cmp_id)
        t0 = time.time() - 300
        _seed_run(self.store, self.run_id, self.cmp_id,
                  status="verified_complete",
                  note="All checks passed",
                  attempts=[{"id": "a1", "phase": "develop",
                              "started_at": t0, "ended_at": t0 + 290,
                              "active_seconds": 290}])

    def test_turn_is_none_for_closed_attempt(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertIsNone(snap["turn"])

    def test_status_and_note_carried(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertEqual(snap["status"], "verified_complete")
        self.assertEqual(snap["note"], "All checks passed")

    def test_headline_mentions_finished(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertIn("Finished", snap["headline"])

    def test_no_stage(self):
        from arena.run_status import snapshot
        snap = snapshot(self.store, self.run_id)
        self.assertIsNone(snap["stage"])


# ---------------------------------------------------------------------------
# API endpoint tests (via TestClient)
# ---------------------------------------------------------------------------

class TestStatusAPI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Config(data_dir=str(Path(self.temp.name) / "data"),
                          artifact_s3_uri=None)
        # Seed the store before creating the app so the app's Service finds the data.
        store = Store(self.cfg.root)
        _seed_comparison(store, "cmpA")
        _seed_run(store, "runA", "cmpA", status="developing")
        self.client = _make_client(self.cfg)

    def test_get_known_run_returns_200(self):
        resp = self.client.get("/api/runs/runA/status")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["run_id"], "runA")
        self.assertIn("headline", body)
        self.assertIn("recent", body)

    def test_get_unknown_run_returns_404(self):
        resp = self.client.get("/api/runs/no-such-run/status")
        self.assertEqual(resp.status_code, 404)

    def test_post_unknown_run_returns_404(self):
        resp = self.client.post("/api/runs/no-such-run/status")
        self.assertEqual(resp.status_code, 404)

    def test_post_explain_success(self):
        # Mock explain() to avoid a real model call.
        with patch("arena.run_status.explain",
                   new=AsyncMock(return_value="The harness is developing.")):
            resp = self.client.post("/api/runs/runA/status")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("explanation", body)
        self.assertEqual(body["explanation"], "The harness is developing.")
        self.assertNotIn("explanation_error", body)

    def test_post_explain_failure_returns_explanation_error(self):
        # Mock explain() to raise, simulating a model error.
        with patch("arena.run_status.explain",
                   new=AsyncMock(side_effect=RuntimeError("model unavailable"))):
            resp = self.client.post("/api/runs/runA/status")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("explanation_error", body)
        self.assertNotIn("explanation", body)
        self.assertIn("model unavailable", body["explanation_error"])


if __name__ == "__main__":
    unittest.main()
