# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Install each project's packages the way a workstation would, before its checks run offline.

Checks have no network (native_sandbox.execute_check), so a project that installs with uv or
npm could not install there. Before the checks, each project's own install command runs
unchanged in a scratch copy of the snapshot, inside the same Seatbelt sandbox but with network:
no credentials, none of this Mac's files and no acceptance tests, so nothing it fetches can
change the candidate's files. What it leaves in the check's private HOME (package caches, a
Python the project asks for, browsers or build headers that install scripts fetch) is then
installed into the checkout itself by the same command, offline like a check. The checkout so
has the .venv or node_modules of a workstation that installed the project once: a check may use
`uv run --no-sync`, `.venv/bin/pytest`, `npm test` or `npx` as well as `uv run`, `uv sync` or
`npm ci`.

A package manager is one entry in HANDLERS. One whose tool is not installed on this Mac is
reported, and a check that fails for want of its packages is an evaluation environment gap,
not the candidate's failure.
"""
import asyncio
import hashlib
import json
import os
import re
import shlex
import shutil
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .isolation import EXCLUDED, copy_tree, make_writable, remove_tree
from . import developer_python


@dataclass(frozen=True)
class Handler:
    manager: str
    tool: str               # the executable its install needs; native_sandbox puts it on PATH
    lockfiles: tuple        # any of these marks a project that installs from a lock
    manifest: str           # marks a project that resolves without one
    triggers: frozenset     # commands that mean a check uses this manager
    locked: tuple           # install commands, tried in order until one succeeds
    unlocked: tuple


HANDLERS = (
    Handler("uv", "uv", ("uv.lock",), "pyproject.toml", frozenset({"uv", "uvx"}),
            # Every locked package, for any extra or group a check might select; the defaults
            # alone when the project declares extras or groups that conflict.
            ("uv sync --frozen --all-packages --all-extras --all-groups", "uv sync --frozen"),
            ("uv sync --all-extras --all-groups", "uv sync")),
    Handler("npm", "npm", ("package-lock.json", "npm-shrinkwrap.json"), "package.json",
            frozenset({"npm", "npx"}),
            ("npm ci",), ("npm install",)),
)

SCRATCH = "package-preparation"


def package_environment(home, online, uv_python=None):
    """Where uv and npm keep what a project's install downloads, shared by its install and checks.

    uv_python, when provided, is a uv Python request string such as
    "cpython-3.13.5-macos-x86_64-none" that pins the exact interpreter to match
    what `uv python find` would choose on the developer's Mac. UV_PYTHON_PREFERENCE
    stays "system" so that an already-downloaded interpreter is used without
    re-downloading; with an explicit request the preference only matters when two
    interpreters tie on version and arch (rare).
    """
    home = Path(home)
    env = {"UV_CACHE_DIR": str(home / ".cache/uv"),
           "UV_PYTHON_INSTALL_DIR": str(home / ".local/share/uv/python"),
           # The sandbox's Python when the project accepts it, so installs and checks pick the
           # same one; otherwise the version the install downloaded for the project.
           "UV_PYTHON_PREFERENCE": "system",
           "UV_PYTHON_DOWNLOADS": "automatic" if online else "never",
           "UV_NO_PROGRESS": "1",
           "npm_config_cache": str(home / ".npm"),
           "npm_config_update_notifier": "false", "npm_config_fund": "false",
           "npm_config_audit": "false"}
    if uv_python:
        # Pin the interpreter uv would select on this Mac for this project.
        env["UV_PYTHON"] = uv_python
    if not online:
        # Fail at once with the package manager's own offline message, not after retries.
        env.update(UV_OFFLINE="1", npm_config_offline="true")
    return env


def command_names(commands):
    """Programs the checks start, never words inside their arguments or quoted scripts."""
    names = set()
    for command in commands:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            continue
        start = True
        for token in tokens:
            if token in (";", "&", "&&", "|", "||"):
                start = True
            elif start and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
                continue
            elif start:
                names.add(Path(token).name)
                start = False
    return names


def _project(handler, directory):
    """A manifest worth installing: uv needs a project or workspace table, npm a JSON object."""
    path = Path(directory) / handler.manifest
    try:
        if handler.manager == "uv":
            data = tomllib.loads(path.read_text())
            return "project" in data or "workspace" in data.get("tool", {}).get("uv", {})
        return isinstance(json.loads(path.read_text()), dict)
    except (OSError, ValueError, UnicodeDecodeError):
        return False


def projects(snapshot, commands):
    """(handler, project directory relative to the snapshot, lockfile or None) to install.

    A project with a lockfile is always installed: a check may reach its package manager
    through a script. One without a lockfile only when a check runs that manager itself.
    Folders under a locked project are its workspace members, installed with it.
    """
    snapshot, used, found = Path(snapshot), command_names(commands), []
    for handler in HANDLERS:
        locked, unlocked = [], []
        for directory, dirs, files in os.walk(snapshot):
            dirs[:] = sorted(d for d in dirs if d not in EXCLUDED and not d.startswith("."))
            here = Path(directory)
            lock = next((name for name in handler.lockfiles if name in files), None)
            if lock:
                locked.append((here, lock))
            elif handler.manifest in files and used & handler.triggers and _project(handler, here):
                unlocked.append(here)
        roots = [here for here, _ in locked]
        found += [(handler, here.relative_to(snapshot).as_posix(), lock) for here, lock in locked]
        found += [(handler, here.relative_to(snapshot).as_posix(), None) for here in unlocked
                  if not any(here.is_relative_to(root) for root in roots)]
    return found


_NETWORK = re.compile(r"dns error|failed to lookup address|error sending request|Request failed after"
                      r"|Could not connect|Connection refused|operation timed out"
                      r"|\b(?:ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ETIMEDOUT)\b", re.I)
_OFFLINE = re.compile(
    r"Network connectivity is disabled, but the requested data wasn't found in the cache"
    r"|No interpreter found for Python|Failed to fetch: `https?://|failed to lookup address"
    r"|npm (?:ERR!|error) code (?:ENOTCACHED|ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ETIMEDOUT)"
    r"|npm (?:ERR!|error) .*request to https?://\S+ failed")


def _first_error(log):
    lines = [line.strip() for line in log.splitlines() if line.strip()]
    for line in lines:
        if line.startswith(("error:", "×", "npm ERR!", "npm error")):
            return line[:300]
    return (lines[-1] if lines else "no output")[:300]


async def _install(native, name, root, scratch, handler, relative, lock, seconds, cancellation):
    entry = {"manager": handler.manager, "project": relative or ".", "lockfile": lock, "attempts": []}
    if not shutil.which(handler.tool):
        return {**entry, "status": "unavailable", "reason": f"{handler.tool} is not installed on this Mac"}

    # Discover which Python the developer's Mac would use for this project so the
    # sandboxed install reproduces the same interpreter choice (uv project only).
    uv_python = None
    if handler.manager == "uv":
        dp = await asyncio.to_thread(developer_python.discover, scratch / relative)
        entry["developer_python"] = dp
        if dp.get("status") == "ok":
            uv_python = dp["request"]

    log = ""
    for command in handler.locked if lock else handler.unlocked:
        started = time.monotonic()
        try:
            code, out, err = await native.prepare_project(name, root, scratch, scratch / relative,
                                                          command, seconds, cancellation,
                                                          uv_python=uv_python)
        except TimeoutError:
            entry["attempts"].append({"command": command, "exit_code": None, "seconds": seconds,
                                      "log": f"did not finish within {seconds} s"})
            return {**entry, "status": "unavailable",
                    "reason": f"`{command}` did not finish within {seconds} s (setup_seconds)"}
        log = (out + "\n" + err).strip()
        entry["attempts"].append({"command": command, "exit_code": code,
                                  "seconds": round(time.monotonic() - started, 1), "log": log[-4000:]})
        if code == 0:
            return {**entry, "status": "prepared"}
    # No network while installing is this Mac's gap; an install that fails online is the project's.
    reason = _first_error(log)
    dp = entry.get("developer_python", {})
    fl = developer_python.failure_line(dp) if dp.get("status") == "ok" else ""
    if fl:
        reason = reason + "\n" + fl
    return {**entry, "status": "unavailable" if _NETWORK.search(log) else "failed",
            "reason": reason}


async def _install_into(native, name, root, checkout, entry, seconds, cancellation):
    """Install a prepared project into the checkout, offline, with the command that installed it."""
    command = entry["attempts"][-1]["command"]
    uv_python = (entry.get("developer_python") or {}).get("request") if entry.get("manager") == "uv" else None
    started = time.monotonic()
    try:
        code, out, err = await native.prepare_project(name, root, checkout, checkout / entry["project"],
                                                      command, seconds, cancellation, online=False,
                                                      uv_python=uv_python)
    except TimeoutError:
        entry["checkout"] = {"command": command, "exit_code": None, "seconds": seconds,
                             "log": f"did not finish within {seconds} s"}
        entry.update(status="unavailable",
                     reason=f"`{command}` did not finish offline in the checkout within {seconds} s (setup_seconds)")
        return
    log = (out + "\n" + err).strip()
    entry["checkout"] = {"command": command, "exit_code": code,
                         "seconds": round(time.monotonic() - started, 1), "log": log[-4000:]}
    if code:
        # The project installed online moments ago, so what is missing offline is this Mac's gap.
        entry.update(status="unavailable",
                     reason="installed online, but not offline into the checkout: " + _first_error(log))


async def prepare_packages(native, root, snapshot, commands, seconds, cancellation=None, checkout=None):
    """Install every project in the snapshot once, online and sandboxed; return what happened.

    With *checkout*, each project that installed is then installed there too, offline.
    """
    found = projects(snapshot, commands)
    if not found:
        return []
    root = Path(root)
    scratch = root / SCRATCH
    if scratch.exists():
        make_writable(scratch)
        remove_tree(scratch)
    await asyncio.to_thread(copy_tree, Path(snapshot), scratch)
    make_writable(scratch)
    name = "arena-packages-" + hashlib.sha256(str(root).encode()).hexdigest()[:20]
    try:
        prepared = [await _install(native, name, root, scratch, handler, relative, lock, seconds, cancellation)
                    for handler, relative, lock in found]
    finally:
        make_writable(scratch)
        remove_tree(scratch)
    if checkout is not None:
        for entry in prepared:
            if entry["status"] == "prepared":
                await _install_into(native, name, root, Path(checkout), entry, seconds, cancellation)
    return prepared


async def install_into_copy(native, name, root, copy, preparation, seconds, cancellation=None):
    """Make each prepared uv project's environment again in a check's own copy of the checkout.

    A copied .venv still points at the original's absolute paths (console-script shebangs,
    editable installs), so it is removed and the command that installed it runs again, offline
    from the round's HOME. npm's node_modules are used as copied. Returns why an install
    failed, or None.
    """
    for entry in preparation or []:
        if entry.get("manager") != "uv" or entry.get("status") != "prepared" or not entry.get("checkout"):
            continue
        project = Path(copy) / entry["project"]
        venv = project / ".venv"
        if venv.is_dir() and not venv.is_symlink():
            make_writable(venv)
            remove_tree(venv)
        command = entry["checkout"]["command"]
        uv_python = (entry.get("developer_python") or {}).get("request")
        try:
            code, out, err = await native.prepare_project(name, root, Path(copy), project, command, seconds,
                                                          cancellation, online=False, private=Path(copy).parent,
                                                          uv_python=uv_python)
        except TimeoutError:
            return f"`{command}` did not finish offline in this check's copy within {seconds} s (setup_seconds)"
        if code:
            return f"`{command}` failed offline in this check's copy: " + _first_error(out + "\n" + err)
    return None


def package_failure(log, preparation):
    """(status, classification) for a check that failed for want of project packages, else None.

    Packages this Mac could not provide (a tool it lacks, no network while installing, an
    install that ran out of time) are an evaluation environment gap and are not scored. An
    install that failed on the project's own terms (a lockfile that does not resolve, a package
    that does not build) stays the candidate's failure, with the install's reason to fix.
    """
    match = _OFFLINE.search(log)
    if not match:
        return None
    line = next((l.strip() for l in log.splitlines() if match.group(0) in l), match.group(0))[:300]
    manager = "npm" if match.group(0).startswith("npm") else "uv"
    preparation = [p for p in preparation if p.get("manager") == manager]
    broken = [p for p in preparation if p.get("status") == "failed"]
    if broken:
        return "failed", "; ".join(f"{p['manager']} could not install {p['project']}: {p['reason']}"
                                   for p in broken)
    gaps = [f"{p['manager']} ({p['project']}): {p['reason']}" for p in preparation
            if p.get("status") == "unavailable"]
    return "infrastructure_error", ("Project packages were not available offline: " + line
                                    + ("; " + "; ".join(gaps) if gaps else ""))
