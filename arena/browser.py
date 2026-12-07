# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A headless browser for end-to-end checks of web pages, installed only with the user's consent.

Nothing ships with the app or its images. When a human approves a comparison's tests with
browser checks allowed (Review tests), the worker installs Playwright from PyPI into its own
environment under the data directory and has it download its Chromium headless shell beside
it, once; later comparisons reuse them. Without that consent no browser exists for checks, and
they drive web pages over HTTP.

Checks launch the browser inside their own sandbox. It needs two rules more than a check has:
registering and looking up Chromium's own per-process Mach rendezvous service. Everything else
it reaches for (the network beyond loopback, this Mac's preferences, the GPU and window server)
stays denied, and it runs without its own sandbox (--no-sandbox), confined by the check's.
"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

# The rendezvous service a Chromium browser process registers and its child processes look up.
SANDBOX_RULES = """
(allow mach-register (global-name-regex #"^org\\.chromium\\.Chromium\\.MachPortRendezvousServer\\.[0-9]+$"))
(allow mach-lookup (global-name-regex #"^org\\.chromium\\.Chromium\\.MachPortRendezvousServer\\.[0-9]+$"))
"""
INSTALL_SECONDS = 900
RECORD = "browser.json"


def root(config) -> Path:
    """Where the browser lives: the data directory, never the repository."""
    return Path(config.root) / "browser"


def installed(config) -> dict | None:
    """The installed browser's record, or None when there is none that can run."""
    try:
        info = json.loads((root(config) / RECORD).read_text())
    except (OSError, ValueError):
        return None
    executable = Path(info.get("executable") or "")
    if info.get("status") != "available" or not executable.is_file() or not os.access(executable, os.X_OK):
        return None
    return info


def ensure(config, seconds: int = INSTALL_SECONDS) -> dict:
    """Install the browser once, serialized across processes, and return its record.

    Blocking: call through asyncio.to_thread. Returns {"status": "available", ...} or
    {"status": "unavailable", "reason": ...}; a failure is not recorded, so a later
    approval tries again.
    """
    base = root(config)
    base.mkdir(parents=True, exist_ok=True)
    with open(base / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        info = installed(config)
        if info:
            return info
        try:
            info = _install(base, seconds)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return {"status": "unavailable", "reason": _reason(exc)}
        (base / RECORD).write_text(json.dumps(info, indent=2) + "\n")
        return info


def _environment(**extra) -> dict:
    # The installer's own environment, not one a project or the arena's venv chose.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("UV_", "PLAYWRIGHT_")) and k not in ("VIRTUAL_ENV", "PYTHONPATH")}
    return {**env, **extra}


def _run(args, seconds, **extra):
    result = subprocess.run(args, capture_output=True, text=True, timeout=seconds, env=_environment(**extra))
    if result.returncode:
        raise ValueError(f"`{' '.join(map(str, args[:4]))} ...` exited {result.returncode}: "
                         + (result.stderr or result.stdout).strip()[-400:])
    return result.stdout


def _install(base: Path, seconds: int) -> dict:
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("uv is not installed on this Mac")
    deadline = time.monotonic() + seconds
    remaining = lambda: max(1, int(deadline - time.monotonic()))  # noqa: E731
    venv, browsers = base / "playwright", base / "ms-playwright"
    python = venv / "bin" / "python"
    if not python.exists():
        _run([uv, "venv", "--quiet", "--python", sys.executable, str(venv)], remaining())
    _run([uv, "pip", "install", "--quiet", "--python", str(python), "playwright"], remaining())
    _run([str(python), "-m", "playwright", "install", "--only-shell", "chromium"], remaining(),
         PLAYWRIGHT_BROWSERS_PATH=str(browsers))
    shells = sorted(browsers.glob("chromium_headless_shell-*/chrome-headless-shell-mac-*/chrome-headless-shell"))
    if not shells:
        raise ValueError("Playwright installed no Chromium headless shell for this Mac")
    version = _run([str(python), "-I", "-c",
                    "import importlib.metadata as m; print(m.version('playwright'))"], remaining()).strip()
    return {"status": "available", "browser": "Chromium headless shell", "playwright": version,
            "revision": shells[-1].parent.parent.name.rpartition("-")[2], "executable": str(shells[-1]),
            "browsers_path": str(browsers), "installed_at": time.time()}


def _reason(exc) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"the browser install did not finish within {int(exc.timeout)} s"
    return str(exc) or type(exc).__name__


def check_environment(info: dict) -> dict:
    """What a check (or a test-stage turn) needs to find the browser."""
    return {"MCHC_BROWSER_EXECUTABLE": info["executable"],
            "PLAYWRIGHT_BROWSERS_PATH": info["browsers_path"],
            "MCHC_BROWSER_PLAYWRIGHT_VERSION": info["playwright"]}


def summary(info: dict | None, approved: bool) -> dict:
    """The record without host paths, for evidence, events and harness prompts."""
    info = info or {}
    return {"approved": bool(approved), "status": info.get("status", "not_requested" if not approved else "unavailable"),
            **{key: info[key] for key in ("browser", "playwright", "revision", "reason") if key in info}}


def instructions(summary: dict | None) -> str:
    """What a harness's test-stage turns are told about browsers, from summary()."""
    summary = summary or {}
    if summary.get("status") == "available":
        version = summary.get("playwright", "")
        return ("BROWSER CHECKS: approved. The re-run provides a headless Chromium (the Chromium headless "
                f"shell of Playwright {version}). For web pages in end-to-end checks, use Playwright {version}: "
                f"add playwright=={version} (Python) or playwright@{version} (Node) to the project's test "
                "dependencies and never run `playwright install`. Launch it headless with the path in the "
                "MCHC_BROWSER_EXECUTABLE environment variable (Python executable_path=, Node executablePath:) "
                "and the argument --no-sandbox, then click through the pages as the user would. Never download "
                "or start another browser. Test-stage turns on this Mac have the same browser; where "
                "MCHC_BROWSER_EXECUTABLE is not set, fail the test with a clear message rather than skip it.")
    if summary.get("approved"):
        reason = f" ({summary['reason']})" if summary.get("reason") else ""
        return (f"BROWSER CHECKS: approved, but no browser could be installed{reason}. The re-run has no "
                "browser: drive web pages over HTTP as the end-to-end rules say; never launch a browser.")
    return ("BROWSER CHECKS: not approved for these tests. The re-run has no browser: drive web pages over "
            "HTTP as the end-to-end rules say; never launch a browser.")
