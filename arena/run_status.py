# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run status snapshot and AI-generated explanation.

snapshot() reads from the store without any writes; it is safe to call
concurrently with the worker.  explain() calls the judge model for a brief
plain-language answer about the run's current state.
"""
import json
import time as _time


_HARNESS_LABELS = {"claude": "Claude Code", "codex": "Codex", "kiro": "Kiro", "copilot": "GitHub Copilot"}


def _fmt_elapsed(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        m, sec = divmod(s, 60)
        return f"{m}m {sec}s"
    h, rem = divmod(s, 3600)
    return f"{h}h {rem // 60}m"


_FILE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def _short(text, limit: int = 140) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _relative(path) -> str:
    # Show workspace paths as the harness sees them, without the run's root.
    path = str(path or "")
    return path.split("/workspace/", 1)[1] if "/workspace/" in path else path


def _progress_text(d: dict) -> str:
    step = d.get("step")
    if step == "turn":
        return f"round {d.get('round')}: {d.get('kind')} turn started"
    if step == "verify":
        return f"round {d.get('round')}: verifying {d.get('total')} checks"
    if step == "check":
        return (f"check {d.get('index')}/{d.get('total')} {d.get('status')}: "
                f"{d.get('check_id')} ({float(d.get('seconds') or 0):.1f}s)")
    if step == "verified":
        return (f"round {d.get('round')} verified: {d.get('passed')} passed, "
                f"{d.get('failed')} failed, {d.get('errors')} errors")
    if step == "stopped":
        return f"test stage stopped: {d.get('message') or d.get('code')}"
    return str(step)


def _activity(e: dict) -> list:
    """(kind, text) items for one stored event, in the panel's terms; [] to skip it.

    Claude's tool calls arrive inside AssistantMessage blocks, Codex's as app-server
    item notifications, and Kiro's as ACP tool_call updates.
    """
    t, d = e.get("type"), e.get("data") or {}
    if t == "text":
        return [("text", d.get("text") or "")]
    if t == "error":
        return [("error", _short(d.get("message") or d.get("text")))]
    if t == "status":
        return [("status", _short(d.get("status")))] if d.get("status") else []
    if t == "test_progress":
        return [("test", _progress_text(d))]
    if t != "native":
        return []
    items = []
    for block in d.get("content") or []:
        if not isinstance(block, dict) or not block.get("name"):
            continue
        name, args = block["name"], block.get("input") or {}
        if name == "Bash":
            items.append(("command", _short(args.get("command"))))
        elif name in _FILE_TOOLS:
            items.append(("file", f"{name} {_relative(args.get('file_path') or args.get('notebook_path'))}"))
        else:
            detail = next((args[k] for k in ("file_path", "path", "pattern", "url", "description")
                           if args.get(k)), "")
            items.append(("tool", _short(f"{name} {_relative(detail)}".strip())))
    if items:
        return items
    method, params = d.get("method") or "", d.get("params") or {}
    item = params.get("item") or {}
    if method == "item/started" and item.get("type") == "commandExecution":
        return [("command", _short(item.get("command")))]
    if method == "item/completed" and item.get("type") == "fileChange":
        paths = ", ".join(_relative(c.get("path")) for c in item.get("changes") or [])
        return [("file", _short(paths))]
    if method == "item/commandExecution/requestApproval":
        return [("command", _short(params.get("command")))]
    update = params.get("update") or {}
    if update.get("sessionUpdate") == "tool_call":
        kind = {"execute": "command", "edit": "file", "delete": "file", "move": "file"}.get(
            update.get("kind"), "tool")
        where = ", ".join(_relative(loc.get("path")) for loc in update.get("locations") or [])
        return [(kind, _short(" ".join(x for x in (update.get("title"), where) if x)))]
    return []


def _recent(events: list, limit: int = 12) -> list:
    """Newest-last activity items, with streamed text chunks joined as the panel does."""
    items = []
    for e in events:
        for kind, text in _activity(e):
            if kind == "text" and items and items[-1]["kind"] == "text":
                items[-1]["text"] += text
                items[-1]["at"] = e["at"]
            else:
                items.append({"at": e["at"], "kind": kind, "text": text})
    for item in items:
        if item["kind"] == "text":
            # The newest words matter most in a status; keep the end of long text.
            text = " ".join(item["text"].split())
            item["text"] = text if len(text) <= 200 else "…" + text[-199:]
    return [i for i in items if i["text"]][-limit:]


def _recent_run_events(store, comparison_id: str, run_id: str, limit: int = 50) -> list:
    """Return the most recent events for this run, oldest-first, up to limit.

    Fetches 4× limit from the DB so there is enough to fill per-kind quotas
    after filtering, without loading thousands of events from large comparisons.
    Filters on comparison_id too, so SQLite uses the (comparison_id, seq) index.
    """
    fetch = limit * 4
    with store.connect() as db:
        rows = db.execute(
            "SELECT seq, at, type, data FROM events WHERE comparison_id=? AND run_id=? "
            "ORDER BY seq DESC LIMIT ?", (comparison_id, run_id, fetch)).fetchall()
    events = [{"seq": r["seq"], "at": r["at"], "type": r["type"],
               "data": json.loads(r["data"])} for r in rows]
    events.reverse()  # oldest first so callers can slice [-N:]
    return events


def _build_stage(se: dict, store, run: dict, t: float) -> dict:
    """Build the stage snapshot from a test_stages entry and stored test_progress events."""
    # A live step means something only while the stage and the run are still testing;
    # a stage that crashed or was interrupted can keep its last one.
    running = se.get("status") == "testing" and run.get("status") == "testing"
    current = (se.get("current") or {}) if running else {}
    stage_started = se.get("started_at")
    stage_elapsed = round(t - stage_started, 1) if stage_started and running else None

    # Accumulate per-round check counts from test_progress events (the worker emits these).
    rounds_checks: dict = {}
    with store.connect() as db:
        rows = db.execute(
            "SELECT data FROM events WHERE comparison_id=? AND run_id=? AND type='test_progress' "
            "ORDER BY seq", (run["comparison_id"], run["id"])).fetchall()
    for row in rows:
        d = json.loads(row["data"])
        rn = d.get("round", 0)
        step = d.get("step")
        if step == "verify":
            rounds_checks.setdefault(rn, {
                "total": d.get("total", 0), "done": 0,
                "passed": 0, "failed": 0, "errors": 0,
            })
        elif step == "check":
            entry = rounds_checks.setdefault(rn, {
                "total": d.get("total", 0), "done": 0,
                "passed": 0, "failed": 0, "errors": 0,
            })
            entry["done"] += 1
            st = d.get("status", "")
            if st == "passed":
                entry["passed"] += 1
            elif st == "failed":
                entry["failed"] += 1
            elif st:  # infrastructure_error, not_run, not_applicable
                entry["errors"] += 1

    s_round = current.get("round")
    # "kind" is present in a "turn" step; for verify/check steps look it up from rounds.
    s_kind = current.get("kind")
    if s_kind is None and s_round is not None:
        for r in se.get("rounds") or []:
            if r.get("number") == s_round:
                s_kind = r.get("kind")
                break
    s_step = current.get("step")

    checks = rounds_checks.get(s_round) if s_round is not None else None
    current_check = None
    if s_step == "check":
        current_check = {
            "index": current.get("index"),
            "total": current.get("total"),
            "check_id": current.get("check_id"),
            "status": current.get("status"),
        }

    return {
        "spec_version": se.get("spec_version"),
        "status": se.get("status"),
        "round": s_round,
        "kind": s_kind,
        "step": s_step,
        "checks": checks,
        "current_check": current_check,
        "started_at": stage_started,
        "elapsed_seconds": stage_elapsed,
        "used_seconds": se.get("used_seconds"),
    }


def _build_headline(run: dict, turn, stage, recent: list, t: float) -> str:
    harness = _HARNESS_LABELS.get(run.get("harness") or "", run.get("harness") or "harness")
    status = run.get("status") or "unknown"

    # Verification-side steps: headline describes the app's check progress.
    if stage and stage.get("step") in ("check", "verify", "verified"):
        rnum = stage.get("round", 0)
        step = stage.get("step")
        checks = stage.get("checks") or {}
        if step == "check" and checks:
            done = checks.get("done", 0)
            total = checks.get("total", 0)
            passed = checks.get("passed", 0)
            failed = checks.get("failed", 0)
            return (f"Testing, round {rnum}: the app is verifying check {done} of {total} "
                    f"({passed} passed, {failed} failed)")
        if step == "verified" and checks:
            return (f"Testing, round {rnum}: the app verified {checks.get('done', 0)} checks "
                    f"({checks.get('passed', 0)} passed, {checks.get('failed', 0)} failed)")
        total = checks.get("total", 0)
        return f"Testing, round {rnum}: the app is verifying {total} checks"

    # Harness-side turns: headline describes what the harness is doing.
    if turn:
        elapsed = _fmt_elapsed(turn.get("elapsed_seconds") or 0)
        phase = turn.get("phase") or "develop"
        actions = [i for i in recent if i["kind"] in ("command", "file", "tool")] or [
            i for i in recent if i["kind"] == "text"]
        last_text = _short(actions[-1]["text"], 80) if actions else ""
        suffix = f"; last action: {last_text}" if last_text else ""
        if stage and stage.get("round") is not None:
            rnum = stage.get("round", 0)
            kind_map = {"write": "write turn", "repair": "repair turn", "fix": "fix turn"}
            kind_label = kind_map.get(stage.get("kind") or "", f"{phase} turn")
            return (f"Testing, round {rnum} ({kind_label}): {harness} has been working "
                    f"for {elapsed}{suffix}")
        return f"Working ({phase}): {harness} has been active for {elapsed}{suffix}"

    if status in ("verified_complete", "evaluated_failed", "evaluated_incomplete"):
        return f"Finished: {status.replace('_', ' ')}"
    if status == "testing":
        return "Testing: waiting for the next turn"
    return f"Status: {status.replace('_', ' ')}"


def snapshot(store, run_id: str, now: float | None = None) -> dict:
    """Build a read-only status snapshot for a run.

    Raises KeyError when run_id is not found (the API converts this to 404).
    """
    run = store.get("run", run_id)  # raises KeyError if absent
    t = now or _time.time()

    # -- open attempt: the last attempt whose ended_at has not been set --
    turn = None
    attempts = run.get("attempts") or []
    if attempts:
        last = attempts[-1]
        if last.get("ended_at") is None:
            started = last.get("started_at") or t
            turn = {
                "phase": last.get("phase"),
                "started_at": started,
                "elapsed_seconds": round(t - started, 1),
                "active_seconds_so_far": last.get("active_seconds", 0),
            }

    # -- test stage: from test_stages[-1] when present --
    stage = None
    test_stages = run.get("test_stages") or []
    if test_stages:
        stage = _build_stage(test_stages[-1], store, {**run, "id": run_id}, t)

    # -- recent activity: mirror the app.js activity() filter --
    recent = _recent(_recent_run_events(store, run["comparison_id"], run_id, limit=60))
    last_activity_at = recent[-1]["at"] if recent else None

    headline = _build_headline(run, turn, stage, recent, t)

    return {
        "run_id": run_id,
        "comparison_id": run["comparison_id"],
        "slot": run.get("slot"),
        "harness": run.get("harness"),
        "model": run.get("model"),
        "status": run.get("status"),
        "note": run.get("note"),
        "error": run.get("error"),
        "headline": headline,
        "turn": turn,
        "stage": stage,
        "recent": recent,
        "last_activity_at": last_activity_at,
    }


async def explain(config, snap: dict) -> str:
    """Call the judge model for a 2-4 sentence plain-language status summary.

    Raises on model failure so the caller can record 'explanation_error'.
    Never sends secrets; the prompt instructs the model to answer only from
    the supplied activity.
    """
    from strands import Agent
    from .evaluation import judge_model
    from .bedrock_retry import retry_strategy as _retry_strategy

    model = judge_model(config)
    agent = Agent(model=model, tools=[], callback_handler=None, retry_strategy=_retry_strategy(config))

    recent_lines = "\n".join(
        f"[{item['kind']}] {item['text']}" for item in snap.get("recent") or []
    ) or "(no recent activity)"

    prompt = (
        "You are summarising the live status of a coding harness run for a developer.\n"
        "Answer ONLY from the information provided below. Do not add context not shown here.\n"
        "Write 2-4 plain sentences; no bullet points, headers, or markdown.\n\n"
        f"Harness: {snap.get('harness')}\n"
        f"Status: {snap.get('status')}\n"
        f"Headline: {snap.get('headline')}\n"
        f"Recent activity (newest last):\n{recent_lines}\n"
    )

    result = await agent.invoke_async(prompt)
    return str(result)
