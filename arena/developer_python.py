# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Discover which Python interpreter uv would choose for a project on the developer's Mac.

A uv project whose pyproject.toml has `requires-python = ">=3.12"` and no
.python-version may resolve to whatever Python is first on the user's PATH —
including an x86_64 build from an active conda environment — rather than to
the arm64 uv-managed interpreter the project was likely developed with. This
matters because wheels for packages like cryptography are architecture-specific:
an x86_64 interpreter with no matching wheel triggers a Rust/maturin build that
fails. Pinning UV_PYTHON to match what this Mac would actually use means the
sandboxed install reproduces what the developer's workstation does, and an
install that fails does so for the right reason (the project's lockfile cannot
install with that Python), not an evaluator gap.

Discovery runs on the host (outside the sandbox): only `uv python find` and the
found interpreter itself are executed, with a scrubbed environment that keeps
the developer's conda/PATH context visible to uv while removing the arena's own
venv so it does not suppress conda's Python.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

# Accepts: "3.12", "cpython-3.12.3", "pypy-3.10.1", "3.13t", "3.12+freethreaded"
_PYTHON_VERSION_LINE = re.compile(
    r"^(cpython-|pypy-)?\d+(\.\d+){0,2}(t|\+freethreaded)?$"
)
# One PEP 440 version specifier, e.g. ">=3.12" or "==3.12.*". A requires-python value
# is copied into the scratch pyproject.toml only when every comma-separated part is one,
# so no quote, newline or other TOML can travel with it.
_SPECIFIER = re.compile(r"\s*(===|~=|==|!=|<=|>=|<|>)\s*\d[0-9A-Za-z.*+!-]*\s*")

# Script run with -I to interrogate the found interpreter; outputs a single JSON line.
_PROBE = (
    "import json,platform,sys,sysconfig;"
    "print(json.dumps({"
    "'implementation':sys.implementation.name,"
    "'version':'.'.join(str(v) for v in sys.version_info[:3]),"
    "'machine':platform.machine(),"
    "'free_threaded':bool(sysconfig.get_config_var('Py_GIL_DISABLED')),"
    "}))"
)

# UV_* vars the arena itself injects during package installs; drop them from the
# discovery environment so uv behaves as it would in the developer's terminal.
_ARENA_UV_VARS = frozenset({
    "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_PREFERENCE",
    "UV_PYTHON_DOWNLOADS", "UV_NO_PROGRESS", "UV_OFFLINE", "UV_PYTHON",
})


def _host_env():
    """Environment for host-side uv invocations during discovery.

    Removes the arena's own venv (VIRTUAL_ENV, its bin on PATH, UV_* it sets,
    PYTHONPATH) so uv sees the developer's terminal context — including any
    active conda environment — not the arena's sandbox environment.  CONDA_*
    vars and the rest of PATH are kept intact.
    """
    arena_bin = str(Path(sys.executable).parent)
    env = {}
    for key, value in os.environ.items():
        if key in _ARENA_UV_VARS:
            continue
        if key == "PYTHONPATH":
            continue
        if key == "VIRTUAL_ENV" and (value == sys.prefix or value == sys.base_prefix):
            # Only suppress the arena's own venv, not any user-activated one.
            continue
        if key == "PATH":
            parts = [p for p in value.split(os.pathsep) if p != arena_bin]
            value = os.pathsep.join(parts)
        env[key] = value
    return env


def _reason(interpreter_path, uv_python_dir):
    """Human label for how uv chose this interpreter."""
    p = str(interpreter_path)
    conda_prefix = os.environ.get("CONDA_PREFIX", "")
    if conda_prefix and p.startswith(conda_prefix):
        env_name = os.environ.get("CONDA_DEFAULT_ENV", "conda")
        return f"active conda environment ({env_name})"
    venv = os.environ.get("VIRTUAL_ENV", "")
    if venv and venv not in (sys.prefix, sys.base_prefix) and p.startswith(venv):
        return "active virtual environment"
    if uv_python_dir and p.startswith(uv_python_dir):
        return "uv-managed Python"
    return "PATH"


def discover(project_dir, timeout=20):
    """Return developer-Python evidence for the uv project at *project_dir*.

    Runs synchronously (call via asyncio.to_thread from async code).  Returns
    a dict whose "status" key is "ok" on success or "unavailable" on any error:

      {"status": "ok", "request": "cpython-3.13.5-macos-x86_64-none",
       "implementation": "cpython", "version": "3.13.5", "architecture": "x86_64",
       "free_threaded": False, "reason": "active conda environment (base)",
       "has_python_version_pin": False, "path": "/…/python3"}

      {"status": "unavailable", "reason": "uv is not installed on this Mac"}

    "path" is a host path and must not appear in harness-facing messages.
    """
    project_dir = Path(project_dir)

    if not shutil.which("uv"):
        return {"status": "unavailable", "reason": "uv is not installed on this Mac"}

    # --- Parse requires-python; accept only a valid PEP 440 specifier set ---
    requires_python = None
    try:
        data = tomllib.loads((project_dir / "pyproject.toml").read_text())
        rp = data.get("project", {}).get("requires-python", "")
        # Hostile or malformed values are omitted rather than passed to uv.
        if isinstance(rp, str) and rp and all(_SPECIFIER.fullmatch(part) for part in rp.split(",")):
            requires_python = rp.strip()
    except (OSError, ValueError, UnicodeDecodeError, KeyError, AttributeError):
        pass

    # --- Parse .python-version first line; drop anything that looks hostile ---
    python_version_pin = None
    pv_file = project_dir / ".python-version"
    if pv_file.is_file():
        try:
            first_line = pv_file.read_text().splitlines()[0].strip()
            if _PYTHON_VERSION_LINE.fullmatch(first_line):
                python_version_pin = first_line
        except (OSError, IndexError):
            pass

    # --- Build a minimal scratch project so uv has a project context ---
    with tempfile.TemporaryDirectory(prefix="mchc-devpy-") as scratch_str:
        scratch = Path(scratch_str)
        lines = ['[project]', 'name = "probe"', 'version = "0"']
        if requires_python:
            lines.append(f'requires-python = "{requires_python}"')
        (scratch / "pyproject.toml").write_text("\n".join(lines) + "\n")
        if python_version_pin:
            (scratch / ".python-version").write_text(python_version_pin + "\n")

        env = _host_env()
        try:
            result = subprocess.run(
                ["uv", "python", "find", "--project", str(scratch)],
                cwd=str(scratch), env=env,
                capture_output=True, text=True, timeout=timeout,
            )
        except FileNotFoundError:
            return {"status": "unavailable", "reason": "uv is not installed on this Mac"}
        except subprocess.TimeoutExpired:
            return {"status": "unavailable",
                    "reason": f"uv python find timed out after {timeout} s"}

        if result.returncode != 0 or not result.stdout.strip():
            msg = (result.stderr.strip() or result.stdout.strip() or "no interpreter found")[:200]
            return {"status": "unavailable", "reason": f"uv python find: {msg}"}

        interpreter_path = result.stdout.strip()

    # --- Interrogate the interpreter with a fixed script ---
    try:
        probe = subprocess.run(
            [interpreter_path, "-I", "-c", _PROBE],
            capture_output=True, text=True, timeout=10,
        )
    except (FileNotFoundError, PermissionError) as exc:
        return {"status": "unavailable",
                "reason": f"interpreter probe failed: {exc}"}
    except subprocess.TimeoutExpired:
        return {"status": "unavailable",
                "reason": f"interpreter probe timed out for {interpreter_path!r}"}

    if probe.returncode != 0:
        return {"status": "unavailable",
                "reason": f"interpreter probe failed (exit {probe.returncode}): "
                           f"{probe.stderr.strip()[:200]}"}

    try:
        info = json.loads(probe.stdout)
        impl = info["implementation"]
        version = info["version"]
        machine = info["machine"]
        free_threaded = bool(info.get("free_threaded", False))
    except (ValueError, KeyError) as exc:
        return {"status": "unavailable",
                "reason": f"interpreter probe output malformed: {exc}"}

    # Normalise architecture: macOS arm64 is aarch64 in uv's Python distribution names.
    arch = "aarch64" if machine == "arm64" else machine

    ft_suffix = "+freethreaded" if free_threaded else ""
    request = f"{impl}-{version}{ft_suffix}-macos-{arch}-none"

    # --- Determine how uv found this interpreter ---
    uv_python_dir = ""
    try:
        dir_result = subprocess.run(
            ["uv", "python", "dir"],
            capture_output=True, text=True, timeout=5, env=env,
        )
        if dir_result.returncode == 0:
            uv_python_dir = dir_result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    return {
        "status": "ok",
        "request": request,
        "implementation": impl,
        "version": version,
        "architecture": arch,
        "free_threaded": free_threaded,
        "reason": _reason(interpreter_path, uv_python_dir),
        "has_python_version_pin": python_version_pin is not None,
        "path": interpreter_path,   # host path; kept in evidence, never in harness messages
    }


def failure_line(evidence):
    """A plain explanation line to append to an install's failure reason.

    Names the Python interpreter WITHOUT any host paths, so the fix-round
    output the harness receives is portable and informative:

      "Python for this project on this Mac: CPython 3.13.5 (x86_64),
       which uv selects here from the active conda environment (base)
       because the project does not pin a Python version."

    Returns "" if no interpreter was found (status != "ok").
    """
    if evidence.get("status") != "ok":
        return ""
    impl = evidence["implementation"]
    impl_display = "CPython" if impl == "cpython" else impl.capitalize()
    version = evidence["version"]
    arch = evidence["architecture"]
    reason = evidence["reason"]
    ft = " (free-threaded)" if evidence.get("free_threaded") else ""
    # Add "because..." only when the project has no Python pin and the interpreter
    # choice is therefore non-obvious to the fix-round reader.
    no_pin = not evidence.get("has_python_version_pin", False)
    because = " because the project does not pin a Python version" if no_pin else ""
    return (
        f"Python for this project on this Mac: "
        f"{impl_display} {version} ({arch}){ft}, "
        f"which uv selects here from the {reason}{because}."
    )
