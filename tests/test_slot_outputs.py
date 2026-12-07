# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Project output folders when a harness fills several slots: codex/, codex-2/, codex-3/."""
import json
import shutil

import pytest

from arena.config import Config
from arena.isolation import tree_hash
from arena.project_outputs import OUTPUT_MARKER, PROJECT_METADATA, output_marker, prepare_outputs
from arena.service import harness_catalogue_fingerprint
from arena.store import uid
from arena.worker import Worker

CODEX_A, CODEX_B = "gpt-5.2", "gpt-5.1-codex"
SLOTS = [{"harness": "codex", "model_id": CODEX_A}, {"harness": "codex", "model_id": CODEX_B},
         {"harness": "kiro"}]


@pytest.fixture
def worker(tmp_path):
    worker = Worker(Config(data_dir=str(tmp_path / "data"), artifact_s3_uri=None,
                           repository_roots=[str(tmp_path)]))
    worker.store.put("system", {
        "id": "model-catalogue", "fingerprint": harness_catalogue_fingerprint(worker.config),
        "checked_at": 1.0, "harnesses": {"codex": {"models": [{"id": CODEX_A}, {"id": CODEX_B}]},
                                         "claude": {"models": []}, "kiro": {"models": []}}})
    return worker


@pytest.fixture
def project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("print('original')\n")
    return project.resolve()


def _slots(worker, comparison):
    return sorted(worker.store.detail(comparison["id"])["runs"], key=lambda run: run["slot"])


def _publish(worker, run, code):
    """Save a snapshot for the run, as the worker does after a turn, and publish it."""
    snapshot = worker.run_root(run) / "artifacts" / uid()
    snapshot.mkdir(parents=True)
    (snapshot / "main.py").write_text(code)
    worker.store.update("run", run["id"], artifacts={"snapshot": str(snapshot), "sha256": tree_hash(snapshot)})
    return worker.service.publish_run_output(run["id"])


def _history(project, folder):
    """Earlier copies kept for a folder: {(run ID, status): main.py, or None for a reservation}."""
    root = project / PROJECT_METADATA / "history" / folder
    kept = {}
    for copy in (root.iterdir() if root.exists() else ()):
        marker = json.loads((copy / OUTPUT_MARKER).read_text())
        code = copy / "main.py"
        kept[marker["run_id"], marker["status"]] = code.read_text() if code.exists() else None
    return kept


def _statuses(worker, comparison):
    """Each slot's project output status as the report shows it."""
    reported = {run["id"]: run for run in worker.service.report(comparison["id"])["runs"]}
    return [reported[run["id"]]["project_output"]["status"] for run in _slots(worker, comparison)]


def _baseline(worker, comparison):
    baseline = worker.config.root / "comparisons" / comparison["id"] / "baseline"
    return sorted(str(path.relative_to(baseline)) for path in baseline.rglob("*") if path.is_file())


def test_same_harness_slots_reserve_and_publish_their_own_folders(worker, project):
    comparison = worker.service.create("Build a CLI", repository=str(project), participants=SLOTS)
    runs = _slots(worker, comparison)
    folders = ["codex", "codex-2", "kiro"]
    for run, folder in zip(runs, folders):
        assert (run["project_output"]["folder"], run["project_output"]["path"]) == (folder, str(project / folder))
        marker = output_marker(project / folder)
        assert (marker["status"], marker["run_id"], marker["harness"], marker["folder"], marker["slot"]) == (
            "pending", run["id"], run["harness"], folder, run["slot"])
    for run in runs:
        _publish(worker, run, f"# slot {run['slot']}\n")
    for run, folder in zip(runs, folders):
        assert (project / folder / "main.py").read_text() == f"# slot {run['slot']}\n"
        assert output_marker(project / folder)["status"] == "published"
        # The reservation it replaced is kept in that folder's own history.
        assert _history(project, folder) == {(run["id"], "pending"): None}
    assert _statuses(worker, comparison) == ["published"] * 3
    assert sorted(path.name for path in project.iterdir()) == [".mchc", "app.py", "codex", "codex-2", "kiro"]


def test_later_comparisons_supersede_and_keep_earlier_slot_folders(worker, project):
    first = worker.service.create("Build a CLI", repository=str(project), participants=SLOTS)
    old = _slots(worker, first)
    for run in old:
        _publish(worker, run, f"# first, slot {run['slot']}\n")
    # One Codex slot takes over codex/ only; codex-2/ and kiro/ keep the first comparison's code.
    second = worker.service.create("Build it again", repository=str(project), participants=[{"harness": "codex"}])
    [single] = _slots(worker, second)
    assert output_marker(project / "codex")["run_id"] == single["id"]
    assert _history(project, "codex") == {(old[0]["id"], "pending"): None,
                                          (old[0]["id"], "published"): "# first, slot 1\n"}
    assert (project / "codex-2" / "main.py").read_text() == "# first, slot 2\n"
    assert _statuses(worker, first) == ["superseded", "published", "published"]
    # Two Codex slots take over both Codex folders; each earlier copy moves to its folder's history.
    third = worker.service.create("Build it once more", repository=str(project),
                                  participants=[{"harness": "codex"}, {"harness": "codex"}])
    new = _slots(worker, third)
    assert [output_marker(project / folder)["run_id"] for folder in ("codex", "codex-2", "kiro")] == [
        new[0]["id"], new[1]["id"], old[2]["id"]]
    assert _history(project, "codex")[single["id"], "pending"] is None
    assert _history(project, "codex-2") == {(old[1]["id"], "pending"): None,
                                            (old[1]["id"], "published"): "# first, slot 2\n"}
    assert _statuses(worker, first) == ["superseded", "superseded", "published"]
    assert _statuses(worker, second) == ["superseded"]
    # A late result from an earlier comparison never takes a folder back.
    assert _publish(worker, old[1], "# late\n")["status"] == "superseded"
    assert output_marker(project / "codex-2")["run_id"] == new[1]["id"]
    assert not (project / "codex-2" / "main.py").exists()
    # Nor can an older task reserve a newer task's folders: codex-2/ alone refuses it.
    shutil.rmtree(project / "codex")
    with pytest.raises(ValueError, match="A newer task already owns this project's output folders"):
        prepare_outputs(project, first, old)
    assert output_marker(project / "codex-2")["run_id"] == new[1]["id"]
    assert not (project / "codex").exists()


def test_baselines_leave_out_generated_slot_folders(worker, project):
    first = worker.service.create("Build a CLI", repository=str(project), participants=SLOTS)
    for run in _slots(worker, first):
        _publish(worker, run, "# generated\n")
    later = worker.service.create("Extend the CLI", repository=str(project), participants=[{"harness": "kiro"}])
    assert _baseline(worker, later) == ["app.py"]
    with pytest.raises(ValueError, match="above multi-coding-harness-compare's harness output folders"):
        worker.service.repository_path(str(project / "codex-2"))


def test_a_user_folder_named_codex_2_stays_part_of_the_project(worker, project):
    (project / "codex-2").mkdir()
    (project / "codex-2" / "notes.md").write_text("mine\n")
    comparison = worker.service.create("Build a CLI", repository=str(project), participants=[{"harness": "codex"}])
    assert _baseline(worker, comparison) == ["app.py", "codex-2/notes.md"]
    # A second Codex slot needs that folder, so the comparison is refused, as for a user's codex/ folder.
    with pytest.raises(ValueError, match="Cannot save codex-2 output: .* is not a multi-coding-harness-compare"):
        worker.service.create("Build a CLI", repository=str(project), participants=SLOTS)
    assert (project / "codex-2" / "notes.md").read_text() == "mine\n"
    assert output_marker(project / "codex")["run_id"] == comparison["runs"][0]["id"]
    assert [c["id"] for c in worker.store.list("comparison")] == [comparison["id"]]


def test_runs_reserved_before_slots_publish_to_their_harness_folder(worker, project):
    comparison = worker.service.create("Build a CLI", repository=str(project), harnesses=["codex"])
    run = worker.store.detail(comparison["id"])["runs"][0]
    # Reserved the way earlier releases did: no slot, and no folder in the record or the marker.
    legacy = {key: value for key, value in run["project_output"].items() if key not in ("folder", "slot")}
    (project / "codex" / OUTPUT_MARKER).write_text(
        json.dumps({key: value for key, value in legacy.items() if key != "path"}, indent=2) + "\n")
    del run["slot"]
    worker.store.put("run", {**run, "project_output": legacy})
    output = _publish(worker, run, "# codex\n")
    assert (output["status"], output["path"]) == ("published", str(project / "codex"))
    assert (project / "codex" / "main.py").read_text() == "# codex\n"
    assert _history(project, "codex") == {(run["id"], "pending"): None}
    assert worker.service.report(comparison["id"])["runs"][0]["project_output"]["status"] == "published"


@pytest.mark.parametrize("name,fields,owned", [
    ("codex", {}, True),                                   # written before comparison slots
    ("renamed", {}, True),                                 # which named no folder
    ("codex", {"folder": "codex", "slot": 1}, True),
    ("codex-2", {"folder": "codex-2", "slot": 2}, True),
    ("codex-3", {"folder": "codex-3", "slot": 3}, True),
    ("codex-2", {"folder": "codex", "slot": 1}, True),     # copied from codex/: still output, as on main
    ("renamed", {"folder": "codex-2", "slot": 2}, True),   # renamed by the user: still output, as on main
    ("codex-4", {"folder": "codex-4", "slot": 4}, False),  # a comparison has at most three slots
    ("kiro-2", {"folder": "kiro-2", "slot": 2}, False),    # another harness's folder
    ("gemini", {"harness": "gemini"}, False),              # not a harness of this application
])
def test_which_markers_mark_generated_output(tmp_path, name, fields, owned):
    directory = tmp_path / name
    directory.mkdir()
    (directory / OUTPUT_MARKER).write_text(json.dumps(
        {"owner": "Multi Coding-Harness Compare", "version": 1, "harness": "codex", **fields}))
    assert (output_marker(directory) is not None) is owned


def test_the_tested_code_replaces_the_developed_code_and_keeps_it_in_history(worker, project):
    """Fix turns change the implementation after it is first published; the folder gets that code."""
    comparison = worker.service.create("Build a CLI", repository=str(project), participants=SLOTS[:1])
    run = _slots(worker, comparison)[0]
    _publish(worker, run, "# developed\n")
    developed = worker.store.get("run", run["id"])["artifacts"]
    tested = worker.run_root(run) / "artifacts" / uid()
    tested.mkdir(parents=True)
    (tested / "main.py").write_text("# fixed in the test stage\n")
    worker.store.update("run", run["id"], artifacts={**developed, "test_snapshot": str(tested),
                                                     "test_snapshot_sha256": tree_hash(tested)})
    output = worker.service.publish_run_output(run["id"])
    assert (project / "codex" / "main.py").read_text() == "# fixed in the test stage\n"
    assert (output["status"], output["tested"], output["snapshot"]) == ("published", True, str(tested))
    assert output_marker(project / "codex")["tested"] is True
    assert _history(project, "codex")[run["id"], "published"] == "# developed\n"
    assert _statuses(worker, comparison) == ["published"]
    # Publishing the same tested code again keeps the folder, and any edits made to it.
    (project / "codex" / "main.py").write_text("# edited by the user\n")
    worker.service.publish_run_output(run["id"])
    assert (project / "codex" / "main.py").read_text() == "# edited by the user\n"
