# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Comparison slots through the real worker: each slot runs with its own model, a follow-up
reaches only the slot it names, and the code lands in codex/, codex-2/ and kiro/.

Only the native process transport, the planner, the baseline checks and the judge are fakes.
"""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from arena.bridge import atomic_json
from arena.config import Config
from arena.evaluation import default_plan
from arena.project_outputs import OUTPUT_MARKER, PROJECT_METADATA
from arena.service import harness_catalogue_fingerprint
from arena.worker import Worker

CODEX_A, CODEX_B, KIRO_C = "gpt-5.2", "gpt-5.1-codex", "claude-sonnet-4.5"
SLOTS = [{"harness": "codex", "model_id": CODEX_A}, {"harness": "codex", "model_id": CODEX_B},
         {"harness": "kiro", "model_id": KIRO_C}]
FOLLOW_UP = "Slot two prints its greeting in color."


@pytest.fixture
def worker(tmp_path):
    worker = Worker(Config(data_dir=str(tmp_path / "data"), artifact_s3_uri=None))
    worker.store.put("system", {
        "id": "model-catalogue", "fingerprint": harness_catalogue_fingerprint(worker.config),
        "checked_at": 1.0, "harnesses": {"codex": {"models": [{"id": CODEX_A}, {"id": CODEX_B}]},
                                         "kiro": {"models": [{"id": KIRO_C}]}, "claude": {"models": []}}})
    return worker


class _Stream:
    def __init__(self, lines=()):
        self.lines = list(lines)

    async def readline(self):
        return self.lines.pop(0) if self.lines else b""


class _Process:
    """A native turn that has finished; its events wait on stdout."""
    returncode = 0

    def __init__(self, events):
        self.stdout = _Stream([json.dumps(event).encode() + b"\n" for event in events])
        self.stderr = _Stream()

    async def wait(self):
        return 0


def _code(model, answers=()):
    return f"print('hello from {model}')\n" + "".join(f"# {answer}\n" for answer in answers)


def _native(worker):
    """Act as the native harness: read the turn the worker wrote for the run, then finish it."""
    turns = []

    async def start(run, root, phase):
        (root / "bridge" / "requests").mkdir(parents=True, exist_ok=True)
        (root / "bridge" / "answers").mkdir(parents=True, exist_ok=True)
        return {}

    async def launch(container):
        run = worker.store.get("run", container.removeprefix("arena-"))
        root = worker.run_root(run)
        turn = json.loads((root / "bridge" / "turn.json").read_text())
        answers = [a["answer"] for a in json.loads(
            (root / "bridge" / "specification.json").read_text())["shared_answers"]]
        model = turn["config"]["model"]
        turns.append({"run_id": run["id"], "phase": turn["phase"], "harness": turn["harness"], "model": model,
                      "session_id": turn["session_id"], "prompt": turn["prompt"], "answers": answers})
        if turn["phase"] == "clarify":
            atomic_json(root / "bridge" / "requests" / f"ready-{turn['turn_key']}.json",
                        {"type": "ready", "turn_key": turn["turn_key"], "assumptions": []})
        else:
            (root / "workspace" / "main.py").write_text(_code(model, answers))
        return _Process([{"type": "session", "data": {"session_id": "session-" + run["id"], "model": model}},
                         {"type": "turn_complete", "data": {}}])

    worker.runtime.start = AsyncMock(side_effect=start)
    worker.runtime.launch = AsyncMock(side_effect=launch)
    worker.runtime.stop = AsyncMock()
    worker.runtime.supervise = AsyncMock()
    return turns


def _compare(worker, comparison_id):
    async def prepare(spec, baseline, config):
        return default_plan(spec, baseline), {"source": "controlled planner"}

    async def checks(*args, **kwargs):
        return {"checks": [], "environment": {}}

    async def evaluate(run_id, spec, plan, baseline_results, **kwargs):
        worker.store.transition(run_id, "verified_complete",
                                evaluation={"overall": 100, "spec_version": spec["spec_version"]})

    with patch("arena.worker.initialize_checkout", AsyncMock()), \
            patch("arena.worker.prepare_plan", side_effect=prepare), \
            patch("arena.worker.CandidateTestRunner.run", side_effect=checks), \
            patch.object(worker, "evaluate_run", side_effect=evaluate):
        asyncio.run(worker.compare(comparison_id))


def _slots(worker, comparison_id):
    return sorted(worker.store.detail(comparison_id)["runs"], key=lambda run: run["slot"])


def _completed(worker):
    """Create the three-slot comparison and run it to completion through the worker."""
    comparison = worker.service.create("Build a greeting CLI", participants=SLOTS)
    worker.store.update("comparison", comparison["id"], test_review=None)
    turns = _native(worker)
    _compare(worker, comparison["id"])
    return comparison, turns


def _marker(project, folder):
    return json.loads((project / folder / OUTPUT_MARKER).read_text())


def test_each_slot_runs_with_its_own_model_and_publishes_to_its_own_folder(worker):
    comparison, turns = _completed(worker)
    runs = _slots(worker, comparison["id"])
    assert [(run["slot"], run["harness"], run["requested_model"]) for run in runs] == [
        (1, "codex", CODEX_A), (2, "codex", CODEX_B), (3, "kiro", KIRO_C)]
    assert len({str(worker.run_root(run)) for run in runs}) == 3
    # Every turn of a slot, clarification and development, was configured with that slot's model.
    assert {run["id"]: [(t["phase"], t["harness"], t["model"]) for t in turns if t["run_id"] == run["id"]]
            for run in runs} == {
        runs[0]["id"]: [("clarify", "codex", CODEX_A), ("develop", "codex", CODEX_A)],
        runs[1]["id"]: [("clarify", "codex", CODEX_B), ("develop", "codex", CODEX_B)],
        runs[2]["id"]: [("clarify", "kiro", KIRO_C), ("develop", "kiro", KIRO_C)]}
    for run in runs:
        assert run["status"] == "verified_complete"
        assert (run["model"], run["session_id"]) == (run["requested_model"], "session-" + run["id"])
        assert not run.get("model_mismatch")
        assert (worker.run_root(run) / "workspace" / "main.py").read_text() == _code(run["requested_model"])
    assert not [e for e in worker.store.events(comparison["id"]) if e["type"] == "model_mismatch"]
    # The published code of each slot is in its own project folder.
    project = Path(comparison["project_directory"])
    folders = ["codex", "codex-2", "kiro"]
    assert sorted(path.name for path in project.iterdir()) == sorted([PROJECT_METADATA, *folders])
    for run, folder in zip(runs, folders):
        assert (project / folder / "main.py").read_text() == _code(run["requested_model"])
        marker = _marker(project, folder)
        assert (marker["status"], marker["run_id"], marker["slot"], marker["folder"], marker["harness"]) == (
            "published", run["id"], run["slot"], folder, run["harness"])
        assert run["project_output"]["path"] == str(project / folder)
    report = worker.service.report(comparison["id"])
    assert report["status"] == "complete"
    reported = {run["id"]: run for run in report["runs"]}
    assert [reported[run["id"]]["project_output"]["status"] for run in runs] == ["published"] * 3
    assert [p["label"] for p in report["participants"]] == [
        f"Slot 1 · Codex · {CODEX_A}", f"Slot 2 · Codex · {CODEX_B}", f"Slot 3 · Kiro · {KIRO_C}"]


def test_follow_up_to_slot_two_reaches_only_its_run_and_its_folder(worker):
    comparison, turns = _completed(worker)
    comparison_id = comparison["id"]
    first, second, kiro = _slots(worker, comparison_id)
    project = Path(comparison["project_directory"])
    published = {folder: (project / folder / "main.py").read_text() for folder in ("codex", "codex-2", "kiro")}
    worker.service.revise(comparison_id, FOLLOW_UP, participant_ids=[second["id"]])
    follow_up = worker.store.get("comparison", comparison_id)["answers"][-1]
    assert (follow_up["participant_ids"], "harnesses" in follow_up) == ([second["id"]], False)
    turns.clear()
    _compare(worker, comparison_id)
    # Only slot 2 ran again: one development turn in its own session, still with its own model.
    assert [(t["run_id"], t["phase"], t["model"], t["session_id"]) for t in turns] == [
        (second["id"], "develop", CODEX_B, "session-" + second["id"])]
    assert FOLLOW_UP in turns[0]["prompt"]
    assert turns[0]["answers"] == [FOLLOW_UP]
    after = {run["id"]: run for run in _slots(worker, comparison_id)}
    revised = after[second["id"]]
    assert (revised["status"], revised["spec_version"], revised["evaluation"]["spec_version"]) == (
        "verified_complete", 2, 2)
    assert revised["follow_ups_delivered"] == [follow_up["question_id"]]
    assert revised["artifact_history"][-1]["spec_version"] == 1
    for run in (first, kiro):
        untouched = after[run["id"]]
        # Still only the clarification and development turns of the first pass.
        assert [attempt["phase"] for attempt in run["attempts"]] == ["clarify", "develop"]
        assert untouched["attempts"] == run["attempts"]
        assert (untouched["status"], untouched["spec_version"]) == ("verified_complete", 1)
        assert not untouched.get("follow_ups_delivered")
        bridge = worker.run_root(run) / "bridge"
        for name in ("turn.json", "specification.json"):
            assert FOLLOW_UP not in (bridge / name).read_text()
    # Slot 2's folder holds its revised code; the other folders keep the code they had.
    assert (project / "codex-2" / "main.py").read_text() == _code(CODEX_B, [FOLLOW_UP])
    assert (_marker(project, "codex-2")["run_id"], _marker(project, "codex-2")["spec_version"]) == (second["id"], 2)
    for folder, run in (("codex", first), ("kiro", kiro)):
        assert (project / folder / "main.py").read_text() == published[folder]
        assert (_marker(project, folder)["run_id"], _marker(project, folder)["spec_version"]) == (run["id"], 1)
    kept = [json.loads((copy / OUTPUT_MARKER).read_text())
            for copy in (project / PROJECT_METADATA / "history" / "codex-2").iterdir()]
    assert {(m["run_id"], m["status"], m["spec_version"]) for m in kept} == {
        (second["id"], "pending", 1), (second["id"], "published", 1)}
    # When slot 1 runs again for its own follow-up, slot 2's follow-up still does not reach it.
    worker.service.revise(comparison_id, "Slot one prints in bold.", participant_ids=[first["id"]])
    turns.clear()
    _compare(worker, comparison_id)
    assert [(t["run_id"], t["phase"], t["model"]) for t in turns] == [(first["id"], "develop", CODEX_A)]
    assert turns[0]["answers"] == ["Slot one prints in bold."]
    assert FOLLOW_UP not in turns[0]["prompt"]
    assert (project / "codex" / "main.py").read_text() == _code(CODEX_A, ["Slot one prints in bold."])
    assert (project / "codex-2" / "main.py").read_text() == _code(CODEX_B, [FOLLOW_UP])
    # Its code is kept, but it is not scored against a history it was not sent (as on main).
    first_now = worker.store.get("run", first["id"])
    assert first_now["status"] == "evaluated_incomplete"
    assert first_now["evaluation_scope_note"].endswith(
        f"Slot 1 · Codex · {CODEX_A} was not sent that follow-up.")
