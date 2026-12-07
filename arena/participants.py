# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Comparison slots. Each slot is one run: a coding harness with its own model."""
from .store import HARNESS_NAMES

MAX_SLOTS = 3
TOO_MANY = "A comparison supports at most 3 slots."
NAMES = {"claude": "Claude Code", "codex": "Codex", "kiro": "Kiro", "copilot": "GitHub Copilot"}


def participants_of(comparison: dict, runs: list[dict]) -> list[dict]:
    """The slots in order. Comparisons saved before slots derive theirs from their runs."""
    if "participants" in comparison:
        return comparison["participants"]
    order = list(comparison.get("harnesses") or HARNESS_NAMES)
    return [{"slot": slot, "run_id": run["id"], "harness": run["harness"],
             "model_id": run.get("requested_model"), "effort": run.get("requested_effort"),
             "configuration_choice": run.get("configuration_choice")}
            for slot, run in enumerate(sorted(runs, key=lambda r: order.index(r["harness"])), 1)]


def slot_label(info: dict) -> str:
    """'Slot 2 · Codex · <model>' for a participant."""
    return f"Slot {info['slot']} · {NAMES[info['harness']]} · {info['model_id'] or 'Default model'}"


def addressed_to(record: dict, run: dict) -> bool:
    """Whether an answer or question reaches this run: by run ID, else by legacy harness name,
    else (unscoped) every run."""
    if "participant_ids" in record:
        return run["id"] in record["participant_ids"]
    if "harnesses" in record:
        return run["harness"] in record["harnesses"]
    return True


def output_folder(comparison_runs: list[dict], run: dict) -> str:
    """The harness name for its first slot, then <harness>-2 and <harness>-3 in slot order."""
    same = sorted((r for r in comparison_runs if r["harness"] == run["harness"]),
                  key=lambda r: r.get("slot", 0))
    position = [r["id"] for r in same].index(run["id"])
    return run["harness"] if position == 0 else f"{run['harness']}-{position + 1}"
