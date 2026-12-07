# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Comparison slots: a harness may fill several slots, each with its own model."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from arena.api import create_app
from arena.auth import access_token
from arena.config import Config
from arena.evaluation import Plan
from arena.participants import TOO_MANY, addressed_to, output_folder, slot_label
from arena.prompts import for_participant
from arena.service import harness_catalogue_fingerprint
from arena.store import now
from arena.worker import Worker

CODEX_A, CODEX_B, CLAUDE = "gpt-5.2", "gpt-5.1-codex", "us.anthropic.claude-sonnet-4-6"
TWO_CODEX = [{"harness": "codex", "model_id": CODEX_A}, {"harness": "codex", "model_id": CODEX_B},
             {"harness": "claude", "model_id": CLAUDE}]
AMBIGUOUS = "This comparison has more than one Codex slot; choose the slots with participant_ids."


def _catalogue(config):
    return {"id": "model-catalogue", "fingerprint": harness_catalogue_fingerprint(config), "checked_at": 1.0,
            "harnesses": {"codex": {"models": [{"id": CODEX_A, "efforts": ["low", "medium", "high"]},
                                               {"id": CODEX_B, "efforts": ["medium", "high", "xhigh"]}]},
                          "claude": {"models": [{"id": CLAUDE}]}, "kiro": {"models": []}}}


@pytest.fixture
def worker(tmp_path):
    worker = Worker(Config(data_dir=str(tmp_path / "data"), artifact_s3_uri=None))
    worker.store.put("system", _catalogue(worker.config))
    return worker


@pytest.fixture
def client(tmp_path):
    config = Config(data_dir=str(tmp_path / "api"), artifact_s3_uri=None)
    with patch("arena.api.load_config", return_value=config):
        app = create_app()
    with TestClient(app, base_url="http://127.0.0.1",
                    headers={"Authorization": "Bearer " + access_token(config.root)}) as test_client:
        test_client.app.state.service.store.put("system", _catalogue(config))
        yield test_client


def _slots(worker, comparison_id):
    return sorted(worker.store.detail(comparison_id)["runs"], key=lambda run: run["slot"])


def _terminal(worker, participants=TWO_CODEX):
    comparison = worker.service.create("Build a small CLI", participants=participants)
    worker.store.update("comparison", comparison["id"], test_review=None)
    worker.freeze_requirements(comparison["id"])
    for run in comparison["runs"]:
        worker.store.transition(run["id"], "verified_complete", clarified=True,
                                evaluation={"overall": 100},
                                artifacts={"snapshot": "original", "sha256": "original"})
    worker.store.update("comparison", comparison["id"], status="complete")
    return comparison


def _as_stored_before_slots(store, comparison_id):
    """Rewrite a comparison the way earlier releases stored it: no participants, no slots."""
    comparison = store.get("comparison", comparison_id)
    del comparison["participants"]
    store.put("comparison", comparison)
    for run in store.detail(comparison_id)["runs"]:
        del run["slot"]
        store.put("run", run)


class _Stream:
    def __init__(self, lines=()):
        self.lines = list(lines)

    async def readline(self):
        return self.lines.pop(0) if self.lines else b""


class _Process:
    def __init__(self, running=False, lines=(b'{"type":"turn_complete","data":{}}\n',)):
        self.returncode = None if running else 0
        self.stdout = _Stream(lines)
        self.stderr = _Stream()

    async def wait(self):
        self.returncode = 0
        return 0


def _runtime(worker, process=None):
    async def start(run, root, phase):
        (root / "bridge" / "requests").mkdir(parents=True, exist_ok=True)
        (root / "bridge" / "answers").mkdir(parents=True, exist_ok=True)
        return {}

    worker.runtime.start = AsyncMock(side_effect=start)
    worker.runtime.launch = AsyncMock(side_effect=lambda container: process or _Process())
    worker.runtime.stop = AsyncMock()
    worker.runtime.supervise = AsyncMock()


# ── Creating slots ───────────────────────────────────────────────────────────

def test_same_harness_slots_with_different_models_get_one_run_each(worker):
    comparison = worker.service.create("Build a CLI", participants=[
        {"harness": "codex", "model_id": CODEX_A},
        {"harness": "codex", "model_id": CODEX_B, "effort": "xhigh"},
        {"harness": "claude", "model_id": CLAUDE}])
    runs = _slots(worker, comparison["id"])
    assert [(run["slot"], run["harness"], run["requested_model"]) for run in runs] == [
        (1, "codex", CODEX_A), (2, "codex", CODEX_B), (3, "claude", CLAUDE)]
    assert [run["requested_effort"] for run in runs] == [None, "xhigh", None]
    assert [worker.config.harness_for_run(run).model for run in runs] == [CODEX_A, CODEX_B, CLAUDE]
    assert all(run["project_output"] for run in runs)
    assert comparison["harnesses"] == ["codex", "codex", "claude"]
    assert comparison["participants"] == [
        {"slot": run["slot"], "run_id": run["id"], "harness": run["harness"],
         "model_id": run["requested_model"], "effort": run["requested_effort"],
         "configuration_choice": run["configuration_choice"]} for run in runs]
    # Harness-keyed maps cannot describe two Codex slots.
    assert "models" not in comparison and "efforts" not in comparison
    submitted = next(event for event in worker.store.events(comparison["id"])
                     if event["type"] == "submitted")
    assert submitted["data"]["participants"] == comparison["participants"]
    assert submitted["data"]["harnesses"] == ["codex", "codex", "claude"]
    assert "models" not in submitted["data"]


def test_a_harness_may_fill_every_slot_with_the_same_model(worker):
    comparison = worker.service.create("Build a CLI", participants=[{"harness": "kiro"}] * 3)
    runs = _slots(worker, comparison["id"])
    assert [run["slot"] for run in runs] == [1, 2, 3]
    assert len({run["id"] for run in runs}) == 3
    assert {run["harness"] for run in runs} == {"kiro"}


def test_mixed_harnesses_keep_their_submission_order(worker):
    comparison = worker.service.create("Build a CLI", participants=[
        {"harness": "kiro"}, {"harness": "claude", "model_id": CLAUDE, "configuration_choice": "none"}])
    assert comparison["harnesses"] == ["kiro", "claude"]
    # One slot per harness keeps the harness-keyed maps that earlier readers use.
    assert comparison["models"] == {"kiro": None, "claude": CLAUDE}
    assert set(comparison["efforts"]) == {"kiro", "claude"}
    runs = _slots(worker, comparison["id"])
    assert [(run["slot"], run["harness"]) for run in runs] == [(1, "kiro"), (2, "claude")]
    assert runs[1]["configuration_choice"] == "none"


def test_slot_model_and_effort_errors_name_the_slot(worker):
    with pytest.raises(ValueError, match=r"^Slot 2 \(Codex\): Unsupported model 'gpt-unknown' for codex"):
        worker.service.create("Build a CLI", participants=[
            {"harness": "codex", "model_id": CODEX_A}, {"harness": "codex", "model_id": "gpt-unknown"}])
    with pytest.raises(ValueError, match=r"^Slot 1 \(Codex\): gpt-5\.2 does not support effort xhigh"):
        worker.service.create("Build a CLI", participants=[
            {"harness": "codex", "model_id": CODEX_A, "effort": "xhigh"}])
    assert worker.store.list("comparison") == []
    assert worker.store.list("run") == []


@pytest.mark.parametrize("participants,message", [
    ([{"harness": "codex"}] * 4, "A comparison supports at most 3 slots."),
    ([], "Select at least one comparison slot."),
    ([{"harness": "gemini"}], "Slot 1: choose Claude Code, Codex, Kiro or GitHub Copilot."),
])
def test_invalid_slots_create_nothing(worker, participants, message):
    with patch("arena.service.prepare_outputs") as prepare:
        with pytest.raises(ValueError) as error:
            worker.service.create("Build a CLI", participants=participants)
    assert str(error.value) == message
    prepare.assert_not_called()
    assert worker.store.list("comparison") == []
    assert worker.store.list("run") == []


def test_repeated_harness_slots_get_their_own_output_folders(worker):
    comparison = worker.service.create("Build a CLI", participants=[
        {"harness": "codex"}, {"harness": "codex"}, {"harness": "kiro"}])
    folders = {run["slot"]: Path(run["project_output"]["path"]).name for run in comparison["runs"]}
    assert folders == {1: "codex", 2: "codex-2", 3: "kiro"}


# ── API ──────────────────────────────────────────────────────────────────────

def test_api_creates_one_run_per_slot_and_reports_labels(client):
    response = client.post("/api/comparisons", json={"prompt": "Build a CLI", "participants": TWO_CODEX})
    assert response.status_code == 201
    created = response.json()
    assert [(p["slot"], p["harness"], p["model_id"]) for p in created["participants"]] == [
        (1, "codex", CODEX_A), (2, "codex", CODEX_B), (3, "claude", CLAUDE)]
    runs = {run["id"]: run for run in created["runs"]}
    assert [runs[p["run_id"]]["slot"] for p in created["participants"]] == [1, 2, 3]
    report = client.get(f"/api/comparisons/{created['id']}").json()
    assert [p["label"] for p in report["participants"]] == [
        f"Slot 1 · Codex · {CODEX_A}", f"Slot 2 · Codex · {CODEX_B}", f"Slot 3 · Claude Code · {CLAUDE}"]
    assert sorted((d["slot"], d["label"], d["requested_model"]) for d in report["material_differences"]) == [
        (p["slot"], p["label"], p["model_id"]) for p in report["participants"]]


def test_api_rejects_more_than_three_slots_with_the_limit(client):
    response = client.post("/api/comparisons",
                           json={"prompt": "Build a CLI", "participants": [{"harness": "kiro"}] * 4})
    assert response.status_code == 422
    assert [error["msg"] for error in response.json()["detail"]] == [
        "Value error, A comparison supports at most 3 slots."]
    assert TOO_MANY == "A comparison supports at most 3 slots."
    assert client.app.state.service.store.list("comparison") == []


@pytest.mark.parametrize("body", [
    {"participants": []},
    {"participants": [{"harness": "codex", "enabled": True}]},
    {"participants": [{"harness": "codex", "model_id": "  "}]},
    {"participants": [{"harness": "gemini"}]},
    {"participants": [{"harness": "codex", "effort": "extreme"}]},
    {"participants": [{"harness": "codex"}], "harnesses": ["codex"]},
    {"participants": [{"harness": "codex"}], "models": {}},
    {"participants": [{"harness": "codex"}], "efforts": {"codex": "high"}},
    {"participants": [{"harness": "codex"}], "configuration_choices": {"codex": "none"}},
])
def test_api_rejects_invalid_slots(client, body):
    response = client.post("/api/comparisons", json={"prompt": "Build a CLI", **body})
    assert response.status_code == 422
    assert client.app.state.service.store.list("comparison") == []


def test_legacy_request_keeps_canonical_slots_and_harness_maps(client):
    created = client.post("/api/comparisons", json={
        "prompt": "Build a CLI", "harnesses": ["kiro", "claude"], "models": {"claude": CLAUDE}}).json()
    assert created["harnesses"] == ["claude", "kiro"]
    assert created["models"] == {"claude": CLAUDE, "kiro": None}
    assert [(p["slot"], p["harness"]) for p in created["participants"]] == [(1, "claude"), (2, "kiro")]
    revision = client.post(f"/api/comparisons/{created['id']}/revisions",
                           json={"text": "Add colors", "harnesses": ["kiro"]})
    assert revision.status_code == 200
    kiro = next(p["run_id"] for p in created["participants"] if p["harness"] == "kiro")
    answer = revision.json()["answers"][-1]
    assert (answer["harnesses"], answer["participant_ids"]) == (["kiro"], [kiro])


def test_api_follow_up_recipients(client):
    created = client.post("/api/comparisons", json={"prompt": "Build a CLI", "participants": TWO_CODEX}).json()
    path = f"/api/comparisons/{created['id']}/revisions"
    first = created["participants"][0]["run_id"]
    ambiguous = client.post(path, json={"text": "Change", "harnesses": ["codex"]})
    assert (ambiguous.status_code, ambiguous.json()["detail"]) == (400, AMBIGUOUS)
    for body in ({"participant_ids": None}, {"participant_ids": []}, {"participant_ids": [first] * 4},
                 {"participant_ids": [first], "harnesses": ["claude"]}):
        assert client.post(path, json={"text": "Change", **body}).status_code == 422
    assert client.post(path, json={"text": "Change", "participant_ids": ["unknown"]}).status_code == 400
    assert client.app.state.service.store.list("question") == []
    accepted = client.post(path, json={"text": "Change", "participant_ids": [first]})
    assert accepted.status_code == 200
    assert accepted.json()["answers"][-1]["participant_ids"] == [first]


@pytest.mark.parametrize("heartbeat", [now(), 0])
def test_slots_need_a_worker_that_announces_them(client, heartbeat):
    service = client.app.state.service
    assert client.get("/api/system").json()["participant_selection"] == {
        "supported": True, "worker_ready": True, "max_slots": 3}
    created = client.post("/api/comparisons", json={"prompt": "Build a CLI", "participants": TWO_CODEX}).json()
    older = {"id": "worker", "heartbeat": heartbeat, "test_coverage_version": 1, "harness_selection_version": 1}
    service.store.put("system", older)
    status = client.get("/api/system").json()
    assert status["participant_selection"]["worker_ready"] is False
    assert status["harness_selection"]["worker_ready"] is True
    assert client.post("/api/comparisons", json={"prompt": "Two", "participants": TWO_CODEX}).status_code == 409
    response = client.post(f"/api/comparisons/{created['id']}/revisions",
                           json={"text": "Add colors", "participant_ids": [created["participants"][0]["run_id"]]})
    assert response.status_code == 409
    assert len(service.store.list("comparison")) == 1
    assert service.store.list("question") == []
    # Requests in the earlier format still reach an older worker.
    assert client.post("/api/comparisons", json={"prompt": "Three", "harnesses": ["codex"]}).status_code == 201
    service.store.put("system", {**older, "participant_selection_version": 1})
    assert client.get("/api/system").json()["participant_selection"]["worker_ready"] is True
    assert client.post("/api/comparisons", json={"prompt": "Four", "participants": TWO_CODEX}).status_code == 201


def test_worker_heartbeat_announces_participant_selection(worker):
    class Stop(Exception):
        pass

    startup = {}

    async def recovery():
        startup.update(worker.store.get("system", "worker"))

    with patch.object(worker, "recovery", recovery), patch.object(worker.store, "list", side_effect=Stop):
        with pytest.raises(Stop):
            asyncio.run(worker.serve())
    looping = worker.store.get("system", "worker")
    assert "harness_capacity" in looping and "harness_capacity" not in startup
    for heartbeat in (startup, looping):
        assert heartbeat["participant_selection_version"] == 1
        assert heartbeat["harness_selection_version"] == 1


# ── Follow-ups ───────────────────────────────────────────────────────────────

def test_follow_up_to_one_codex_slot_revives_only_that_run(worker):
    comparison = _terminal(worker)
    first, second, claude = _slots(worker, comparison["id"])
    result = worker.service.revise(comparison["id"], "Only the first Codex slot", participant_ids=[first["id"]])
    runs = {run["id"]: run for run in result["runs"]}
    assert runs[first["id"]]["status"] == "queued"
    assert runs[first["id"]]["requested_spec_version"] == 2
    assert runs[first["id"]]["artifact_history"][0]["evaluation"] == {"overall": 100}
    for untouched in (second, claude):
        assert runs[untouched["id"]]["status"] == "verified_complete"
        assert runs[untouched["id"]]["requested_spec_version"] == 1
    answer = result["answers"][-1]
    assert answer["participant_ids"] == [first["id"]]
    assert "harnesses" not in answer  # "codex" would also name the second slot
    assert worker.service.report(comparison["id"])["follow_ups"][-1]["participant_ids"] == [first["id"]]
    spec = worker.freeze_requirements(comparison["id"])
    assert "Only the first Codex slot" in json.dumps(
        worker.run_specification(spec, runs[first["id"]])["answers"])
    for untouched in (second, claude):
        assert "Only the first Codex slot" not in json.dumps(
            worker.run_specification(spec, runs[untouched["id"]])["answers"])


def test_only_the_addressed_codex_slot_is_prompted_with_its_follow_up(worker):
    async def scenario():
        comparison = worker.service.create("Build a CLI", participants=TWO_CODEX)
        first, second, _ = _slots(worker, comparison["id"])
        # Sent before the requirements are frozen, both slots stay on version 1.
        worker.service.revise(comparison["id"], "First Codex slot only", participant_ids=[first["id"]])
        spec = worker.freeze_requirements(comparison["id"])
        assert spec["spec_version"] == 1
        plan = Plan.model_validate(spec["development_plan"])
        _runtime(worker)
        prompts = {}
        for run in (first, second):
            (worker.run_root(run) / "workspace").mkdir(parents=True)
            with patch("arena.worker.initialize_checkout", AsyncMock()):
                assert await worker.phase(run["id"], "develop", spec, plan) == "implemented"
            prompts[run["id"]] = worker.store.get("run", run["id"])["attempts"][-1]["prompt"]
        assert "First Codex slot only" in prompts[first["id"]]
        assert "First Codex slot only" not in prompts[second["id"]]

    asyncio.run(scenario())


@pytest.mark.parametrize("recipient,expected", [(0, "implemented"), (1, "revised")])
def test_inflight_turn_restarts_only_for_its_own_slot(worker, recipient, expected):
    async def scenario():
        comparison = worker.service.create("Build a CLI", participants=TWO_CODEX)
        spec = worker.freeze_requirements(comparison["id"])
        # Unfrozen, a follow-up keeps the version; only its recipients may restart.
        worker.store.update("comparison", comparison["id"], frozen=False)
        plan = Plan.model_validate(spec["development_plan"])
        slots = _slots(worker, comparison["id"])
        second = slots[1]
        (worker.run_root(second) / "workspace").mkdir(parents=True)
        process = _Process(running=True)
        _runtime(worker, process)

        async def follow_up_during_turn(container):
            worker.service.revise(comparison["id"], "Selected new instruction",
                                  participant_ids=[slots[recipient]["id"]])
            process.returncode = 0

        worker.runtime.supervise = AsyncMock(side_effect=follow_up_during_turn)
        with patch("arena.worker.initialize_checkout", AsyncMock()):
            assert await worker.phase(second["id"], "develop", spec, plan) == expected

    asyncio.run(scenario())


def test_legacy_harness_follow_up_is_ambiguous_with_two_codex_slots(worker):
    comparison = _terminal(worker)
    with pytest.raises(ValueError) as error:
        worker.service.revise(comparison["id"], "Codex change", harnesses=["codex"])
    assert str(error.value) == AMBIGUOUS
    assert worker.store.list("question") == []
    assert worker.store.get("comparison", comparison["id"])["answers"] == []
    # A harness that fills one slot still names it.
    first, second, claude = _slots(worker, comparison["id"])
    result = worker.service.revise(comparison["id"], "Claude change", harnesses=["claude"])
    runs = {run["id"]: run for run in result["runs"]}
    assert runs[claude["id"]]["status"] == "queued"
    assert runs[first["id"]]["status"] == runs[second["id"]]["status"] == "verified_complete"
    assert result["answers"][-1]["participant_ids"] == [claude["id"]]


def test_follow_up_recipients_must_be_slots_of_this_comparison(worker):
    comparison = _terminal(worker)
    other = worker.service.create("Another CLI", participants=[{"harness": "kiro"}])
    first = _slots(worker, comparison["id"])[0]
    for participant_ids, message in (
            ([], "Select at least one comparison slot."),
            ([other["runs"][0]["id"]], "Select only slots participating in this comparison."),
            ([first["id"], first["id"]], "Slot selections must not contain duplicates.")):
        with pytest.raises(ValueError) as error:
            worker.service.revise(comparison["id"], "Change", participant_ids=participant_ids)
        assert str(error.value) == message
    assert worker.store.list("question") == []
    assert worker.store.get("comparison", comparison["id"])["answers"] == []


# ── Questions and answers ────────────────────────────────────────────────────

def test_questions_reach_the_slots_that_share_their_history(worker):
    comparison = worker.service.create("Build a CLI", participants=TWO_CODEX)
    first, second, claude = _slots(worker, comparison["id"])
    worker.service.revise(comparison["id"], "First Codex slot only", participant_ids=[first["id"]])
    request = {"turn_key": "turn", "kind": "requirement", "question": "Which output format?", "choices": []}
    asked_first = worker.service.register_question(first, {**request, "id": "mail-1"})
    asked_second = worker.service.register_question(second, {**request, "id": "mail-2"})
    asked_claude = worker.service.register_question(claude, {**request, "id": "mail-3"})
    assert asked_first["participant_ids"] == [first["id"]]
    assert "harnesses" not in asked_first
    assert asked_second["id"] == asked_claude["id"] != asked_first["id"]
    assert asked_claude["participant_ids"] == [second["id"], claude["id"]]
    assert [m["run_id"] for m in asked_claude["mappings"]] == [second["id"], claude["id"]]
    worker.service.answer(asked_first["id"], "JSON")
    current = worker.store.get("comparison", comparison["id"])
    answer = current["answers"][-1]
    assert (answer["participant_ids"], answer["origins"]) == ([first["id"]], [first["id"]])
    assert "JSON" in json.dumps(for_participant(current, first)["answers"])
    assert "JSON" not in json.dumps(for_participant(current, second)["answers"])
    assert "JSON" not in json.dumps(for_participant(current, claude)["answers"])


def test_a_shared_answer_is_delivered_to_each_asking_slot(worker):
    comparison = worker.service.create("Build a CLI", participants=TWO_CODEX)
    slots = _slots(worker, comparison["id"])
    first, second = slots[:2]
    request = {"kind": "requirement", "question": "Which output format?", "choices": []}
    question = worker.service.register_question(first, {**request, "id": "mail-1", "turn_key": "turn-1"})
    again = worker.service.register_question(second, {**request, "id": "mail-2", "turn_key": "turn-2"})
    assert again["id"] == question["id"]
    assert question["participant_ids"] == [run["id"] for run in slots]
    worker.service.answer(question["id"], "JSON")
    answer = worker.store.get("comparison", comparison["id"])["answers"][-1]
    assert answer["participant_ids"] == [run["id"] for run in slots]
    assert answer["origins"] == [first["id"], second["id"]]
    for run, mailbox, turn in ((first, "mail-1", "turn-1"), (second, "mail-2", "turn-2")):
        asyncio.run(worker.mailbox(worker.store.get("run", run["id"]), turn))
        delivered = worker.run_root(run) / "bridge" / "answers" / (mailbox + ".json")
        assert json.loads(delivered.read_text()) == {"answer": "JSON"}
    assert not (worker.run_root(first) / "bridge" / "answers" / "mail-2.json").exists()
    assert not (worker.run_root(second) / "bridge" / "answers" / "mail-1.json").exists()


# ── Comparisons stored before slots ──────────────────────────────────────────

def test_comparison_stored_before_slots_still_reports_and_routes(worker):
    comparison = _terminal(worker, participants=None)
    comparison_id = comparison["id"]
    _as_stored_before_slots(worker.store, comparison_id)
    stored = worker.store.get("comparison", comparison_id)
    stored["answers"].append({"question_id": "earlier", "question": "User specification revision",
                              "answer": "Earlier Kiro-only change", "origins": [], "kind": "follow_up",
                              "harnesses": ["kiro"]})
    worker.store.put("comparison", stored)
    report = worker.service.report(comparison_id)
    runs = {run["harness"]: run for run in report["runs"]}
    assert report["participants"] == [
        {"slot": slot, "run_id": runs[harness]["id"], "harness": harness, "model_id": None,
         "effort": runs[harness]["requested_effort"],
         "configuration_choice": runs[harness]["configuration_choice"],
         "label": f"Slot {slot} · {name} · Default model"}
        for slot, (harness, name) in enumerate((("claude", "Claude Code"), ("codex", "Codex"), ("kiro", "Kiro")), 1)]
    assert {d["harness"]: d["slot"] for d in report["material_differences"]} == {"claude": 1, "codex": 2, "kiro": 3}
    assert report["follow_ups"][-1]["harnesses"] == ["kiro"]
    assert "Earlier Kiro-only change" in json.dumps(for_participant(stored, runs["kiro"])["answers"])
    assert "Earlier Kiro-only change" not in json.dumps(for_participant(stored, runs["codex"])["answers"])
    assert worker.run_label(runs["kiro"]) == "Slot 3 · Kiro · Default model"
    worker.service.revise(comparison_id, "Codex change", harnesses=["codex"])
    after = {run["harness"]: run for run in worker.store.detail(comparison_id)["runs"]}
    assert after["codex"]["status"] == "queued"
    assert after["claude"]["status"] == after["kiro"]["status"] == "verified_complete"
    answer = worker.store.get("comparison", comparison_id)["answers"][-1]
    assert (answer["harnesses"], answer["participant_ids"]) == (["codex"], [runs["codex"]["id"]])
    assert "participants" not in worker.store.get("comparison", comparison_id)


def test_questions_stored_before_slots_still_collect_matching_requests(worker):
    comparison = worker.service.create("Build a CLI")
    comparison_id = comparison["id"]
    _as_stored_before_slots(worker.store, comparison_id)
    runs = {run["harness"]: run for run in worker.store.detail(comparison_id)["runs"]}
    worker.store.put("question", {
        "id": "earlier", "comparison_id": comparison_id, "kind": "requirement", "spec_version": 1,
        "harnesses": ["claude", "codex", "kiro"], "question": "Which output format?", "choices": [],
        "schema": None, "fingerprint": "which output format?", "created_at": now(), "answer": None,
        "mappings": [{"run_id": runs["claude"]["id"], "harness": "claude", "session_id": None,
                      "turn_key": "turn", "mailbox_id": "mail-claude", "native_id": None}]})
    question = worker.service.register_question(runs["kiro"], {
        "id": "mail-kiro", "turn_key": "turn", "kind": "requirement",
        "question": "Which  output format?", "choices": []})
    assert question["id"] == "earlier"
    assert [m["run_id"] for m in question["mappings"]] == [runs["claude"]["id"], runs["kiro"]["id"]]
    worker.service.answer("earlier", "JSON")
    answer = worker.store.get("comparison", comparison_id)["answers"][-1]
    assert answer["harnesses"] == ["claude", "codex", "kiro"]
    assert "participant_ids" not in answer
    assert answer["origins"] == [runs["claude"]["id"], runs["kiro"]["id"]]


# ── Worker texts and helpers ─────────────────────────────────────────────────

def test_worker_texts_name_the_slot(worker):
    comparison = worker.service.create("Build a CLI", participants=TWO_CODEX)
    first, second, _ = _slots(worker, comparison["id"])
    worker.retain_previous_implementation(second["id"], 1)
    assert worker.store.get("run", second["id"])["evaluation_scope_note"] == (
        "Implementation saved for specification v1. A follow-up sent to other slots changed the shared "
        f"evaluation; Slot 2 · Codex · {CODEX_B} was not sent that follow-up.")
    (worker.run_root(first) / "bridge").mkdir(parents=True)
    session = json.dumps({"type": "session", "data": {"session_id": "s1", "model": "gpt-4.1"}}).encode() + b"\n"
    asyncio.run(worker.receive(_Process(lines=[session]), worker.store.get("run", first["id"])))
    event = next(e for e in worker.store.events(comparison["id"]) if e["type"] == "model_mismatch")
    assert event["data"]["message"].startswith(
        f"Slot 1 · Codex · {CODEX_A} ran gpt-4.1 instead of the requested {CODEX_A}.")


def test_output_folders_number_repeated_harnesses_in_slot_order():
    runs = [{"id": "a", "harness": "codex", "slot": 3}, {"id": "b", "harness": "kiro", "slot": 2},
            {"id": "c", "harness": "codex", "slot": 1}]
    assert [output_folder(runs, run) for run in runs] == ["codex-2", "kiro", "codex"]
    legacy = [{"id": "x", "harness": "claude"}]
    assert output_folder(legacy, legacy[0]) == "claude"


def test_addressed_to_prefers_run_ids_then_harness_names():
    run = {"id": "r1", "harness": "codex"}
    assert addressed_to({"participant_ids": ["r1"], "harnesses": ["kiro"]}, run)
    assert not addressed_to({"participant_ids": ["r2"], "harnesses": ["codex"]}, run)
    assert addressed_to({"harnesses": ["codex"]}, run)
    assert not addressed_to({"harnesses": ["kiro"]}, run)
    assert addressed_to({}, run)


def test_slot_labels_show_the_model_or_the_default():
    assert slot_label({"slot": 2, "harness": "codex", "model_id": CODEX_A}) == f"Slot 2 · Codex · {CODEX_A}"
    assert slot_label({"slot": 1, "harness": "claude", "model_id": None}) == \
        "Slot 1 · Claude Code · Default model"
