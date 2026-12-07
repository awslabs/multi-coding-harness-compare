# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import json

from .browser import instructions as browser_instructions
from .participants import addressed_to

TEMPLATE_VERSION = "mandatory-2"
MANDATORY = """BEGIN MANDATORY EXECUTION INSTRUCTIONS

Complete the user's development task autonomously within your assigned workspace and configured permissions.

Before coding, inspect the relevant repository context. Ask the user through the provided clarification channel when missing information materially affects correctness or scope. Otherwise state reasonable assumptions and proceed.

Use your available native capabilities where useful, including MCP servers, tools, skills, repository instructions, subagents, builds, debugging, and validation.

Implement the smallest, simplest maintainable solution that satisfies the task. Reuse existing patterns and dependencies. Avoid unrelated changes, speculative features, unnecessary abstractions, and broad refactoring.

Create or update meaningful tests for the requested task when feasible. Cover requested behavior and relevant edge cases. For bug fixes, add a regression test when practical.

Run relevant tests and checks. Investigate failures and fix problems introduced by your changes.

Do not weaken or delete tests merely to obtain a passing result. Do not claim that checks passed unless they actually ran successfully.

If automated testing is impractical, explain why and document the alternative validation performed.

Continue through implementation and verification. Do not stop after proposing a plan or producing code snippets.

Respect configured execution boundaries and use the provided channel for necessary permissions or essential missing information.

At completion, report:
- What changed.
- Acceptance criteria satisfied.
- Files changed.
- Tests and checks executed, with actual outcomes.
- Remaining limitations or blockers.
- Locations of the implementation and diff.

Do not invent token counts, timing measurements, test results, or evaluation scores. The application collects and verifies these independently.

END MANDATORY EXECUTION INSTRUCTIONS"""


READINESS_REMINDER = (
    "\n\nREADINESS WAS NOT RECORDED. Your previous clarification turn finished without "
    "calling the arena ready tool, so development cannot start. Do not ask further "
    "questions and do not modify project files. Call arena ready now with your "
    "assumptions as its only argument, then finish this turn."
)

# ── Test-stage MANDATORY block (write / repair / fix turns) ──────────────────

MANDATORY_TEST = """BEGIN MANDATORY TEST INSTRUCTIONS

Write, run, and fix tests for the approved specification in your assigned workspace.

Derive every expected value from the specification's expected_result and test_data fields.
Never derive expected values from what the implementation currently returns.

Write tests for EVERY approved scenario using this project's own test suite and conventions.
Write the manifest .mchc-tests.json at the workspace root (see schema below).
Run the tests. When a test fails, fix the IMPLEMENTATION — not the test.
Only change a test file if the test cannot run or genuinely does not match the specification.
Never weaken, skip, or delete tests merely to get them to pass.

When this turn ends, the application locks the test files listed in the manifest, re-runs
them in its own isolated sandbox, and sends back any failures for you to fix in the
implementation.

That re-run uses a fresh copy of your workspace on the user's Mac, with no network and no
credentials. Before it, each uv project (uv.lock or pyproject.toml) and npm project
(package-lock.json or package.json) is installed once with its own uv sync or npm ci — using
the Python interpreter uv would select for the project on the user's Mac (same version and
architecture), not the one in your environment, so pin what the project needs (.python-version
or requires-python) for the documented start command to work from a fresh clone. A check
command may use uv run, uv sync, uvx, npm ci, npm test or npx; requirements.txt packages
install with pip. Do not rely on other tools from your own machine, on network services or on
credentials in a check. {local_services} In Python and Node, a server bound to port 0 gets a
free port from that range in the re-run.

END-TO-END SCENARIOS: for every scenario marked end_to_end, follow these rules in its check.
- Copy the workspace to a temporary directory, excluding .venv, node_modules, build output,
  caches, and generated state. Start the program there as a separate OS process
  (start_new_session=True) with exactly the command the specification names (e.g.
  uv run python main.py). Never add --python or set VIRTUAL_ENV or UV_PYTHON yourself (the
  re-run already selects the user's interpreter); never put the workspace on PYTHONPATH, reuse
  the workspace .venv or import application modules into the test process. uv run / npm ci
  install offline from the caches in the re-run.
- Give the child only what the scenario needs: a port from ARENA_PORTS or the allowed range
  (via PORT if the program reads it), synthetic credential/config files in a temp dir, and the
  address of any external-service fake.
- Wait for readiness through the real interface (up to 120 s; fail immediately if the process
  exits first; include the tail of stdout/stderr in the failure message).
- Drive and assert only through the public interface; check final observable outcomes. For
  web pages follow BROWSER CHECKS above: with no browser provided, load each page over HTTP,
  check its visible text, and perform each control's action by requesting what that control
  requests (its form action, or the endpoint its script calls, read from the served page).
  Substitute only external services at their network boundary: a loopback fake on an allowed
  port the program is pointed at through its own configuration, or a sitecustomize module on
  the CHILD's PYTHONPATH only.
- Always terminate the whole process group in a finally block (os.killpg). A startup failure
  must FAIL the check — never skip or xfail.

Manifest schema (.mchc-tests.json at workspace root):
{
  "version": 1,
  "checks": [
    {"id": "S1-basic", "scenario_id": "S1",
     "command": "python -m pytest tests/test_slug.py::test_basic -q",
     "junit": null}
  ],
  "test_files": ["tests/test_slug.py", "tests/conftest.py"],
  "python_requirements": [],
  "notes": "optional free text"
}

Rules for the manifest:
- Every approved scenario_id must appear in at least one check.
- scenario_id values must exactly match approved scenario IDs in the specification.
- commands run with the workspace as the working directory; use relative paths.
- test_files lists every file that makes up the tests (modules, fixtures, conftest, data).
  These files will be locked after this turn; do not list implementation files here.
- paths in test_files must be relative, inside the workspace, with no ".." components.

Do not invent token counts, timing measurements, test results, or evaluation scores.
The application re-runs the tests independently and verifies the results.

END MANDATORY TEST INSTRUCTIONS"""


def follow_ups(task: dict) -> list[dict]:
    """The user's follow-ups for a comparison, oldest first, as {"id", "text"} and their recipients.

    Read from the shared answers, so the raw store record and the API report agree.
    Records from before follow-ups were marked are recognised by their question.
    """
    return [{"id": a["question_id"], "text": a["answer"],
             **{key: a[key] for key in ("harnesses", "participant_ids") if key in a}}
            for a in task.get("answers", [])
            if a.get("kind") == "follow_up" or a.get("question") == "User specification revision"]


def for_participant(task: dict, run: dict) -> dict:
    """Keep routing attached to history so skipped instructions cannot leak on retry."""
    return {**task, "answers": [a for a in task.get("answers", []) if addressed_to(a, run)]}


def mandatory_test(task: dict) -> str:
    """MANDATORY_TEST with this comparison's port rules."""
    return MANDATORY_TEST.replace("{local_services}", local_services(task))


def local_services(task: dict) -> str:
    """The port rules every sandbox applies (arena/loopback.py), as a harness must follow them."""
    low, _, high = task.get("limits", {}).get("loopback_ports", "8000-9000").partition("-")
    return (f"A local service listens on 127.0.0.1, never on every interface, on a port from {low} "
            f"to {high}; when ARENA_PORTS is set, use a port it lists. Ports already in use on the "
            "user's Mac cannot be reached.")


def _plugin_block(task: dict) -> str:
    """A short paragraph listing plugins available for this task, or '' if none.

    Appended to prompts so the harness knows which tools are pre-installed.
    With no plugins the return value is '' so existing prompt bytes are unchanged.
    """
    plugins = task.get("plugins") or []
    if not plugins:
        return ""
    lines = ["PLUGINS INSTALLED FOR THIS TASK: the following plugins are available in your environment. Use whichever fit the task; none is required."]
    for p in plugins:
        name = p.get("name", "")
        # One line each: a description is the repository's text, kept short and flat.
        desc = " ".join((p.get("description") or "").split())[:200]
        skills = [s["name"] for s in (p.get("skills") or [])]
        mcp_names = list((p.get("mcp_servers") or {}).keys())
        detail_parts = []
        if skills:
            detail_parts.append("skills: " + ", ".join(skills))
        if mcp_names:
            detail_parts.append("MCP servers: " + ", ".join(mcp_names))
        detail = " (" + "; ".join(detail_parts) + ")" if detail_parts else ""
        lines.append(f"  {name} — {desc}{detail}")
    return "\n" + "\n".join(lines)


def effective_prompt(task: dict, phase: str, plan: dict | None = None,
                     readiness_reminder: bool = False, follow_ups: list | None = None,
                     approved_review: dict | None = None) -> str:
    """Generate the prompt for a harness turn.

    Handles clarify, develop, and write_tests phases.  Repair and fix turns use
    repair_tests_prompt() / fix_tests_prompt() instead.
    """
    if phase == "write_tests":
        return _write_tests_prompt(task, approved_review)
    intro = (
        "INITIAL CLARIFICATION ONLY. Inspect the read-only repository. Do not modify code. "
        "Use the arena MCP ask_user tool for material questions. Then call arena ready "
        "exactly once with your assumptions and finish this turn. The ready call is required "
        "to end this phase even when you have no questions at all. "
        "Implementation and verification in the mandatory instructions occur in the next phase."
        if phase == "clarify" else
        "DEVELOPMENT. Implement and verify the frozen specification below. "
        "Continue independently through implementation, tests, fixes, and the final report. "
        "Choose reasonable defaults for ordinary implementation decisions and document assumptions. "
        "Do not wait for another harness, an evaluation plan, or a separate instruction to proceed. "
        "Use arena ask_user only for a genuinely blocking requirement or a required permission. "
        "A requirement answer creates a shared specification revision; finish only against "
        "the current revision. Tools execute inside your assigned OS sandbox. "
        "Use the current working directory as the project root. " + local_services(task)
    )
    follow_up_block = ""
    if phase != "clarify" and follow_ups:
        items = "\n".join(f"{i + 1}. {fu['text']}" for i, fu in enumerate(follow_ups))
        follow_up_block = (
            "\n\nFOLLOW-UP INSTRUCTIONS FROM THE USER — selected for this harness; "
            "act on all of them (later ones win where they conflict):\n" + items
        )
    specification = {
        "original_task": task["prompt"],
        "shared_answers": task.get("answers", []),
        "specification_version": task.get("spec_version", 1),
        "acceptance_criteria": (plan or {}).get("criteria", []),
    }
    phase_reminder = (
        "\n\nCURRENT PHASE: clarification only. Do not write project files in this turn. "
        "Call arena ready before finishing, whether or not you asked anything; a "
        "clarification turn that ends without it cannot start development. "
        "The application automatically starts your development turn next."
        if phase == "clarify" else ""
    )
    if phase == "clarify" and readiness_reminder:
        phase_reminder += READINESS_REMINDER
    return intro + follow_up_block + _plugin_block(task) + "\n\n" + json.dumps(specification, ensure_ascii=False, indent=2) + "\n\n" + MANDATORY + phase_reminder


def _write_tests_prompt(task: dict, approved_review: dict | None) -> str:
    """Generate the write-tests turn prompt carrying the full approved specification."""
    proposal = (approved_review or {}).get("proposal") or {}
    test_cases = proposal.get("test_cases", [])
    # Build a compact scenario list for the prompt; include every field the harness needs.
    scenarios = [
        {
            "id": case["id"],
            "title": case["title"],
            "group": case.get("group", "acceptance"),
            "end_to_end": bool(case.get("end_to_end")),
            "steps": case.get("steps", []),
            "expected_result": case.get("expected_result", ""),
            "test_data": case.get("test_data", ""),
        }
        for case in test_cases
    ]
    test_specification = {
        "original_task": task["prompt"],
        "shared_answers": task.get("answers", []),
        "specification_version": task.get("spec_version", 1),
        "test_specification": {
            "summary": proposal.get("summary", ""),
            "assumptions": proposal.get("assumptions", []),
            "limitations": proposal.get("limitations", []),
            "scenarios": scenarios,
            "approved_scenario_ids": [case["id"] for case in test_cases],
        },
    }
    intro = (
        "TEST STAGE. Write executable tests for every approved scenario in this specification. "
        "Your implementation is already saved. Resume it, inspect it, then write tests that "
        "verify it against the specification — not against what it currently does. "
        "Fix the implementation to pass the tests; never weaken or delete a test to pass. "
        "Write the .mchc-tests.json manifest at the workspace root when done."
    )
    return (
        intro
        + _plugin_block(task)
        + "\n\n"
        + browser_instructions((approved_review or {}).get("browser"))
        + "\n\n"
        + json.dumps(test_specification, ensure_ascii=False, indent=2)
        + "\n\n"
        + mandatory_test(task)
    )


def repair_tests_prompt(task: dict, approved_review: dict | None,
                        validation_errors: list[str], round_k: int) -> str:
    """Generate a repair-tests turn prompt (manifest or test files had validation errors).

    The harness is allowed to change both tests and manifest because the lock does not
    exist yet — validation failed before the lock was established.
    """
    proposal = (approved_review or {}).get("proposal") or {}
    intro = (
        f"REPAIR TURN (round {round_k}). The manifest or test files you wrote have validation "
        "errors listed below. Fix your tests and manifest, re-run the tests, and re-write "
        "the manifest. The lock has not been set yet, so you may change any test file or "
        "the manifest freely. Fix the validation errors — do not weaken, skip, or delete "
        "tests merely to pass validation."
    )
    errors_block = "\n".join(f"  - {e}" for e in validation_errors)
    test_specification = {
        "original_task": task["prompt"],
        "specification_version": task.get("spec_version", 1),
        "approved_scenario_ids": [c["id"] for c in proposal.get("test_cases", [])],
    }
    return (
        intro
        + "\n\nVALIDATION ERRORS:\n"
        + errors_block
        + "\n\n"
        + json.dumps(test_specification, ensure_ascii=False, indent=2)
        + "\n\n"
        + mandatory_test(task)
    )


def fix_tests_prompt(task: dict, approved_review: dict | None,
                     failing_checks: list[dict], locked_paths: list[str],
                     round_k: int, total_rounds: int) -> str:
    """Generate a fix-implementation turn prompt (verified checks have failures).

    The test files are locked.  The harness must fix the IMPLEMENTATION only.
    If it changes a locked test file the application will restore it and record a violation.
    """
    proposal = (approved_review or {}).get("proposal") or {}
    # Build scenario lookup including end_to_end flag for each case.
    scenarios_by_id = {
        c["id"]: {"title": c["title"], "end_to_end": bool(c.get("end_to_end"))}
        for c in proposal.get("test_cases", [])
    }
    check_summaries = []
    has_e2e_failure = False
    for check in failing_checks:
        scenario_id = check.get("scenario_id", "")
        scenario_info = scenarios_by_id.get(scenario_id, {})
        scenario_title = scenario_info.get("title", scenario_id)
        end_to_end = scenario_info.get("end_to_end", False)
        if end_to_end:
            has_e2e_failure = True
        summary = {
            "check_id": check.get("id"),
            "scenario_id": scenario_id,
            "scenario_title": scenario_title,
            "end_to_end": end_to_end,
            "command": check.get("command"),
            "exit_code": check.get("exit_code"),
            "counts": check.get("counts"),
            "log_tail": check.get("log_tail", ""),
        }
        check_summaries.append(summary)
    intro = (
        f"FIX TURN (round {round_k} of {total_rounds}). "
        "The failing checks listed below are verified results from the application's "
        "isolated sandbox re-run. Fix the IMPLEMENTATION to make them pass. "
        "The test files are LOCKED — if you change or delete a locked file, the application "
        "will restore it from the lock and record a violation."
    )
    # When an end-to-end check fails, guide the harness toward fixing the program, not the test.
    e2e_note = (
        "\n\nEND-TO-END NOTE: one or more failing checks are end-to-end scenarios. The test "
        "verifies that the program starts and completes a user journey the way a user runs it. "
        "Fix the implementation or project setup (dependencies, interpreter pin, start command), "
        "not the test."
        if has_e2e_failure else ""
    )
    locked_block = "\n".join(f"  {p}" for p in sorted(locked_paths))
    test_specification = {
        "original_task": task["prompt"],
        "specification_version": task.get("spec_version", 1),
        "approved_scenario_ids": [c["id"] for c in proposal.get("test_cases", [])],
    }
    return (
        intro
        + e2e_note
        + "\n\nFAILING CHECKS:\n"
        + json.dumps(check_summaries, ensure_ascii=False, indent=2)
        + "\n\nLOCKED TEST FILES (do not change these):\n"
        + locked_block
        + "\n\n"
        + json.dumps(test_specification, ensure_ascii=False, indent=2)
        + "\n\n"
        + mandatory_test(task)
    )
