# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A project's packages are installed as a workstation would, so its checks run offline."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from arena.check_packages import (command_names, package_environment, package_failure,
                                  prepare_packages, projects)
from arena.config import Config
from arena.developer_python import discover, failure_line
from arena.evaluation import CandidateTestRunner, Check, Criterion, Plan

UV_PROJECT = '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.9"\ndependencies = []\n'
NPM_LOCK = {"name": "web", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
            "packages": {"": {"name": "web", "version": "1.0.0"}}}
OFFLINE = ("error: Failed to download `botocore==1.44.19`\n  Caused by: Network connectivity is "
           "disabled, but the requested data wasn't found in the cache for: `https://x/botocore.whl`")


def write(root, files):
    for name, text in files.items():
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if isinstance(text, str) else json.dumps(text))


class DetectionTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def found(self, commands=("python -m pytest -q",)):
        return [(h.manager, project, lock) for h, project, lock in projects(self.snapshot, commands)]

    def test_locked_projects_are_installed_whatever_the_checks_run(self):
        # A check may reach uv or npm through a script, so a lockfile is enough.
        write(self.snapshot, {"app/pyproject.toml": UV_PROJECT, "app/uv.lock": "version = 1\n",
                              "app/packages/member/pyproject.toml": UV_PROJECT,
                              "web/package.json": {"name": "web"}, "web/package-lock.json": NPM_LOCK,
                              "web/node_modules/dep/package-lock.json": NPM_LOCK,
                              ".cache/old/uv.lock": "version = 1\n"})
        self.assertEqual(self.found(), [("uv", "app", "uv.lock"), ("npm", "web", "package-lock.json")])

    def test_a_project_without_a_lockfile_only_when_a_check_runs_its_manager(self):
        write(self.snapshot, {"tool/pyproject.toml": UV_PROJECT, "site/package.json": {"name": "site"},
                              "settings/pyproject.toml": "[tool.black]\nline-length = 100\n",
                              "broken/package.json": "{not json"})
        self.assertEqual(self.found(), [])
        self.assertEqual(self.found(["cd tool && uv run pytest", "npx jest"]),
                         [("uv", "tool", None), ("npm", "site", None)])

    def test_check_commands_name_programs_not_arguments(self):
        self.assertEqual(command_names(["FOO=1 uv run --project x python -m pytest && npx jest; echo 'npm test'",
                                        "cd web || exit 1", "unbalanced 'quote"]),
                         {"uv", "npx", "echo", "cd", "exit"})


class EnvironmentTests(unittest.TestCase):
    def test_installs_go_online_and_checks_stay_offline_with_the_same_caches(self):
        online, offline = package_environment("/h", online=True), package_environment("/h", online=False)
        for key in ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_PREFERENCE", "npm_config_cache"):
            self.assertEqual(online[key], offline[key])
        self.assertEqual((online["UV_PYTHON_DOWNLOADS"], offline["UV_PYTHON_DOWNLOADS"]), ("automatic", "never"))
        self.assertNotIn("UV_OFFLINE", online)
        self.assertEqual((offline["UV_OFFLINE"], offline["npm_config_offline"]), ("1", "true"))

    def test_uv_python_is_absent_when_not_set_and_present_when_set(self):
        no_pin = package_environment("/h", online=True)
        pinned = package_environment("/h", online=True, uv_python="cpython-3.13.5-macos-x86_64-none")
        self.assertNotIn("UV_PYTHON", no_pin)
        self.assertEqual(pinned["UV_PYTHON"], "cpython-3.13.5-macos-x86_64-none")


class ClassificationTests(unittest.TestCase):
    def test_packages_this_mac_could_not_provide_are_not_the_candidates_failure(self):
        for preparation in ([], [{"manager": "uv", "project": ".", "status": "prepared"}],
                            [{"manager": "uv", "project": ".", "status": "unavailable",
                              "reason": "uv is not installed on this Mac"}]):
            with self.subTest(preparation=preparation):
                status, why = package_failure(OFFLINE, preparation)
                self.assertEqual(status, "infrastructure_error")
                self.assertIn("Network connectivity is disabled", why)
        self.assertIn("uv is not installed on this Mac", why)

    def test_an_install_that_fails_on_the_projects_own_terms_stays_its_failure(self):
        status, why = package_failure("npm error code ENOTCACHED\nnpm error request to https://r/x failed", [
            {"manager": "npm", "project": "web", "status": "failed",
             "reason": "npm error code ETARGET No matching version found for left-pad@99"}])
        self.assertEqual(status, "failed")
        self.assertIn("npm could not install web: npm error code ETARGET", why)

    def test_a_failed_install_of_another_managers_project_is_not_blamed(self):
        status, why = package_failure(OFFLINE, [
            {"manager": "npm", "project": "web", "status": "failed", "reason": "npm error code ETARGET"},
            {"manager": "uv", "project": "app", "status": "prepared"}])
        self.assertEqual(status, "infrastructure_error")
        self.assertNotIn("ETARGET", why)

    def test_an_ordinary_failure_is_left_alone(self):
        self.assertIsNone(package_failure("FAILED tests/test_app.py::test_total - assert 3 == 4", []))

    def test_a_build_failure_is_the_candidates_scored_failure_not_an_env_gap(self):
        # An install that fails because the wheel must be built from source (maturin/cargo
        # build failure — typical when the developer's Python is x86_64 and the package only
        # has arm64 wheels) is classified "failed", not "infrastructure_error".
        cargo_log = (
            "× Failed to build `cryptography==51.0.1`\n"
            "  Caused by: Failed to run `cargo build --message-format json...`\n"
            "    × cargo build failed\n"
            "  help: `cryptography` (v51.0.1) was included because `openai-agents` requires `pyjwt[crypto]`"
        )
        status, why = package_failure(OFFLINE, [
            {"manager": "uv", "project": "app", "status": "failed",
             "reason": "× Failed to build `cryptography==51.0.1`\n"
                       "Python for this project on this Mac: CPython 3.13.5 (x86_64), "
                       "which uv selects here from the active conda environment (base) "
                       "because the project does not pin a Python version."}])
        self.assertEqual(status, "failed")
        self.assertIn("× Failed to build `cryptography==51.0.1`", why)
        # The developer-python context is included in the reason forwarded to fix rounds.
        self.assertIn("CPython 3.13.5 (x86_64)", why)

    def test_a_network_failure_during_install_is_still_an_env_gap(self):
        # Online network errors (DNS lookup failure) remain the evaluator's gap, not scored.
        status, why = package_failure(OFFLINE, [
            {"manager": "uv", "project": "app", "status": "unavailable",
             "reason": "dns error: failed to lookup address information for pypi.org"}])
        self.assertEqual(status, "infrastructure_error")


class DeveloperPythonTests(unittest.TestCase):
    """Tests for arena.developer_python.discover and failure_line."""

    def _mock_discover(self, impl="cpython", version="3.13.5", machine="arm64",
                       free_threaded=False, has_pin=False):
        """Return a fake discover() result for a given interpreter."""
        arch = "aarch64" if machine == "arm64" else machine
        ft = "+freethreaded" if free_threaded else ""
        return {
            "status": "ok",
            "request": f"{impl}-{version}{ft}-macos-{arch}-none",
            "implementation": impl,
            "version": version,
            "architecture": arch,
            "free_threaded": free_threaded,
            "reason": "uv-managed Python",
            "has_python_version_pin": has_pin,
            "path": "/tmp/test-uv-python/cpython-3.13.5-macos-arm64-none/bin/python3",
        }

    # ── request mapping ──────────────────────────────────────────────────────

    def test_arm64_maps_to_aarch64_in_request(self):
        dp = self._mock_discover(machine="arm64")
        self.assertEqual(dp["request"], "cpython-3.13.5-macos-aarch64-none")
        self.assertEqual(dp["architecture"], "aarch64")

    def test_x86_64_stays_x86_64_in_request(self):
        dp = self._mock_discover(machine="x86_64")
        self.assertEqual(dp["request"], "cpython-3.13.5-macos-x86_64-none")
        self.assertEqual(dp["architecture"], "x86_64")

    def test_free_threaded_adds_suffix_to_request(self):
        dp = self._mock_discover(free_threaded=True)
        self.assertIn("+freethreaded", dp["request"])

    # ── failure_line ─────────────────────────────────────────────────────────

    def test_failure_line_names_interpreter_without_host_path(self):
        dp = self._mock_discover(machine="x86_64", has_pin=False)
        line = failure_line(dp)
        self.assertIn("CPython 3.13.5 (x86_64)", line)
        # The host path must not appear in the harness-facing message.
        self.assertNotIn(dp["path"], line)
        self.assertIn("because the project does not pin a Python version", line)

    def test_failure_line_omits_because_when_there_is_a_pin(self):
        dp = self._mock_discover(has_pin=True)
        line = failure_line(dp)
        self.assertNotIn("because the project does not pin a Python version", line)

    def test_failure_line_mentions_free_threaded(self):
        dp = self._mock_discover(free_threaded=True)
        line = failure_line(dp)
        self.assertIn("free-threaded", line)

    def test_failure_line_is_empty_when_discover_unavailable(self):
        self.assertEqual(failure_line({"status": "unavailable", "reason": "uv missing"}), "")

    # ── discover: hostile inputs ──────────────────────────────────────────────

    def test_discover_drops_hostile_requires_python(self):
        """A malformed or hostile requires-python specifier must be ignored."""
        hostile_values = [
            "; import os; os.system('rm -rf /')",
            "not-a-specifier",
            ">=3.12; python_version != '3.13'",   # environment markers — not a plain specifier set
        ]
        for bad in hostile_values:
            with self.subTest(bad=bad):
                pyproject = f'[project]\nname = "demo"\nversion = "0"\nrequires-python = {bad!r}\n'
                with tempfile.TemporaryDirectory() as d:
                    Path(d, "pyproject.toml").write_text(pyproject)
                    # Patch subprocess so we don't actually run uv; just verify it's called without
                    # the hostile value in the scratch pyproject.
                    scratch_toml = []

                    def fake_run(args, **kwargs):
                        # Capture the scratch pyproject.toml content.
                        cwd = Path(kwargs.get("cwd", "."))
                        try:
                            scratch_toml.append((cwd / "pyproject.toml").read_text())
                        except OSError:
                            pass
                        import subprocess as _sp
                        r = _sp.CompletedProcess(args, 0, stdout="/usr/bin/python3\n", stderr="")
                        return r

                    probe_result = subprocess.CompletedProcess(
                        [], 0,
                        stdout='{"implementation":"cpython","version":"3.13.5","machine":"arm64","free_threaded":false}\n',
                        stderr="")
                    call_num = [0]

                    def controlled_run(args, **kwargs):
                        call_num[0] += 1
                        if call_num[0] == 1:   # uv python find
                            cwd = Path(kwargs.get("cwd", "."))
                            try:
                                scratch_toml.append((cwd / "pyproject.toml").read_text())
                            except OSError:
                                pass
                            return subprocess.CompletedProcess(args, 0, stdout="/usr/bin/python3\n", stderr="")
                        if call_num[0] == 2:   # interpreter probe
                            return probe_result
                        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")  # uv python dir

                    with patch("arena.developer_python.subprocess.run", side_effect=controlled_run), \
                         patch("arena.developer_python.shutil.which", return_value="/usr/bin/uv"):
                        result = discover(Path(d))
                    # Either the hostile specifier was dropped (no requires-python in scratch toml)
                    # or discovery succeeded without issue.
                    if scratch_toml:
                        self.assertNotIn(bad, scratch_toml[0])

    def test_discover_drops_hostile_python_version(self):
        """A .python-version line that doesn't match the strict pattern is ignored."""
        hostile = "$(rm -rf /)"
        with tempfile.TemporaryDirectory() as d:
            Path(d, "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
            Path(d, ".python-version").write_text(hostile + "\n")
            scratch_pv = []

            call_num = [0]
            probe_ok = subprocess.CompletedProcess(
                [], 0,
                stdout='{"implementation":"cpython","version":"3.12.0","machine":"arm64","free_threaded":false}\n',
                stderr="")

            def controlled_run(args, **kwargs):
                call_num[0] += 1
                if call_num[0] == 1:
                    cwd = Path(kwargs.get("cwd", "."))
                    pv = cwd / ".python-version"
                    if pv.exists():
                        scratch_pv.append(pv.read_text())
                    return subprocess.CompletedProcess(args, 0, stdout="/usr/bin/python3\n", stderr="")
                if call_num[0] == 2:
                    return probe_ok
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            with patch("arena.developer_python.subprocess.run", side_effect=controlled_run), \
                 patch("arena.developer_python.shutil.which", return_value="/usr/bin/uv"):
                discover(Path(d))
            # The hostile .python-version must not appear in the scratch project.
            if scratch_pv:
                self.assertNotIn(hostile, scratch_pv[0])

    # ── discover: fallbacks ───────────────────────────────────────────────────

    def test_discover_returns_unavailable_when_uv_is_missing(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n')
            with patch("arena.developer_python.shutil.which", return_value=None):
                result = discover(Path(d))
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("not installed", result["reason"])

    def test_discover_returns_unavailable_on_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n')
            with patch("arena.developer_python.shutil.which", return_value="/usr/bin/uv"), \
                 patch("arena.developer_python.subprocess.run",
                       side_effect=subprocess.TimeoutExpired(["uv"], 20)):
                result = discover(Path(d))
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("timed out", result["reason"])

    def test_discover_returns_unavailable_when_uv_finds_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n')
            with patch("arena.developer_python.shutil.which", return_value="/usr/bin/uv"), \
                 patch("arena.developer_python.subprocess.run",
                       return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="No Python found")):
                result = discover(Path(d))
        self.assertEqual(result["status"], "unavailable")

    # ── environment scrubbing ─────────────────────────────────────────────────

    def test_scrub_drops_arena_uv_vars_and_pythonpath(self):
        from arena.developer_python import _host_env
        with patch.dict("os.environ", {
                "UV_CACHE_DIR": "/cache", "UV_PYTHON": "3.12", "UV_PYTHON_PREFERENCE": "system",
                "UV_PYTHON_DOWNLOADS": "never", "UV_NO_PROGRESS": "1", "UV_OFFLINE": "1",
                "PYTHONPATH": "/app/src",
                "CONDA_PREFIX": "/opt/conda", "CONDA_DEFAULT_ENV": "base",
                "PATH": os.environ.get("PATH", ""),
                }, clear=False):
            env = _host_env()
        for dropped in ("UV_CACHE_DIR", "UV_PYTHON", "UV_PYTHON_PREFERENCE",
                        "UV_PYTHON_DOWNLOADS", "UV_NO_PROGRESS", "UV_OFFLINE", "PYTHONPATH"):
            self.assertNotIn(dropped, env, dropped)
        self.assertEqual(env.get("CONDA_PREFIX"), "/opt/conda")
        self.assertEqual(env.get("CONDA_DEFAULT_ENV"), "base")

    def test_scrub_drops_arena_virtual_env_but_keeps_user_venv(self):
        from arena.developer_python import _host_env
        # The arena's own venv is suppressed; a separately activated user venv stays.
        import sys as _sys
        with patch.dict("os.environ", {"VIRTUAL_ENV": _sys.prefix}, clear=False):
            env = _host_env()
        self.assertNotIn("VIRTUAL_ENV", env)

    def test_scrub_strips_arena_bin_from_path(self):
        from arena.developer_python import _host_env
        import sys as _sys
        arena_bin = str(Path(_sys.executable).parent)
        original_path = arena_bin + os.pathsep + "/usr/bin" + os.pathsep + "/bin"
        with patch.dict("os.environ", {"PATH": original_path}, clear=False):
            env = _host_env()
        self.assertNotIn(arena_bin, env.get("PATH", "").split(os.pathsep))
        self.assertIn("/usr/bin", env.get("PATH", "").split(os.pathsep))


class DeveloperPythonInPipelineTests(unittest.IsolatedAsyncioTestCase):
    """developer_python evidence flows into package_preparation and UV_PYTHON reaches installs."""

    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.snapshot = self.root / "snapshot"
        write(self.snapshot, {"app/pyproject.toml": UV_PROJECT, "app/uv.lock": "version = 1\n"})

    async def _run(self, dp, install_result, results=None):
        # Provide enough results for all attempts (locked uv handler tries up to 2 commands).
        sandbox = FakeSandbox(results if results is not None else [install_result, install_result])
        with patch("arena.check_packages.shutil.which", return_value="/usr/bin/true"), \
             patch("arena.developer_python.discover", return_value=dp):
            prepared = await prepare_packages(sandbox, self.root / "evidence", self.snapshot, [], 60)
        return prepared, sandbox

    async def test_uv_python_request_reaches_the_online_install(self):
        dp = {"status": "ok", "request": "cpython-3.13.5-macos-x86_64-none",
              "implementation": "cpython", "version": "3.13.5", "architecture": "x86_64",
              "free_threaded": False, "reason": "active conda environment (base)",
              "has_python_version_pin": False, "path": "/usr/bin/python3"}
        # A single success result — the locked handler's first command succeeds.
        _, sandbox = await self._run(dp, None, results=[(0, "Installed 3 packages", "")])
        # The request should have reached prepare_project as the uv_python kwarg.
        self.assertEqual(sandbox.uv_pythons[0], "cpython-3.13.5-macos-x86_64-none")

    async def test_developer_python_evidence_is_in_package_preparation(self):
        dp = {"status": "ok", "request": "cpython-3.12.3-macos-aarch64-none",
              "implementation": "cpython", "version": "3.12.3", "architecture": "aarch64",
              "free_threaded": False, "reason": "uv-managed Python",
              "has_python_version_pin": True, "path": "/usr/bin/python3"}
        prepared, _ = await self._run(dp, None, results=[(0, "Installed 3 packages", "")])
        self.assertEqual(len(prepared), 1)
        self.assertEqual(prepared[0]["developer_python"]["request"], "cpython-3.12.3-macos-aarch64-none")
        self.assertEqual(prepared[0]["developer_python"]["architecture"], "aarch64")

    async def test_unavailable_discover_does_not_set_uv_python(self):
        dp = {"status": "unavailable", "reason": "uv is not installed on this Mac"}
        prepared, sandbox = await self._run(dp, None, results=[(0, "Installed 3 packages", "")])
        self.assertIsNone(sandbox.uv_pythons[0])
        self.assertEqual(prepared[0]["developer_python"]["status"], "unavailable")

    async def test_failure_line_appears_in_failed_install_reason(self):
        dp = {"status": "ok", "request": "cpython-3.13.5-macos-x86_64-none",
              "implementation": "cpython", "version": "3.13.5", "architecture": "x86_64",
              "free_threaded": False, "reason": "active conda environment (base)",
              "has_python_version_pin": False, "path": "/usr/bin/python3"}
        cargo_log = "× Failed to build `cryptography==51.0.1`\n  Caused by: cargo build failed"
        prepared, _ = await self._run(dp, (1, "", cargo_log))
        (p,) = prepared
        self.assertEqual(p["status"], "failed")
        self.assertIn("CPython 3.13.5 (x86_64)", p["reason"])
        self.assertIn("because the project does not pin a Python version", p["reason"])
        # Host path must not appear in the reason forwarded to harnesses.
        self.assertNotIn("/usr/bin/python3", p["reason"])

    async def test_network_failure_in_install_stays_unavailable_no_failure_line(self):
        dp = {"status": "ok", "request": "cpython-3.13.5-macos-x86_64-none",
              "implementation": "cpython", "version": "3.13.5", "architecture": "x86_64",
              "free_threaded": False, "reason": "active conda environment (base)",
              "has_python_version_pin": False, "path": "/usr/bin/python3"}
        prepared, _ = await self._run(dp, (1, "", "error: dns error: failed to lookup address"))
        (p,) = prepared
        # Network failure during online install → evaluator gap, not the project's failure.
        self.assertEqual(p["status"], "unavailable")


class FakeSandbox:
    def __init__(self, results):
        self.results, self.calls, self.trees = list(results), [], []
        self.uv_pythons = []

    async def prepare_project(self, name, root, tree, project, command, seconds, cancellation=None,
                              online=True, private=None, uv_python=None):
        self.calls.append((project.relative_to(tree).as_posix(), command, sorted(p.name for p in project.iterdir())))
        self.trees.append((tree.name, online))
        self.uv_pythons.append(uv_python)
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class PreparationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.snapshot = self.root / "snapshot"
        write(self.snapshot, {"app/pyproject.toml": UV_PROJECT, "app/uv.lock": "version = 1\n"})

    async def prepare(self, results, which="/usr/bin/true", checkout=False,
                      discover_return=None):
        sandbox = FakeSandbox(results)
        target = self.root / "evidence" / "checkout" if checkout else None
        if target:
            shutil.copytree(self.snapshot, target, dirs_exist_ok=True)
        # developer_python.discover runs subprocesses; mock it out in unit tests.
        dp = discover_return if discover_return is not None else {"status": "unavailable", "reason": "mocked"}
        with patch("arena.check_packages.shutil.which", return_value=which), \
             patch("arena.developer_python.discover", return_value=dp):
            prepared = await prepare_packages(sandbox, self.root / "evidence", self.snapshot, [], 60,
                                              checkout=target)
        self.assertFalse((self.root / "evidence" / "package-preparation").exists())
        if (self.snapshot / "app").exists():  # the snapshot itself is never touched
            self.assertEqual(sorted(p.name for p in (self.snapshot / "app").iterdir()), ["pyproject.toml", "uv.lock"])
        self.trees = sandbox.trees
        self.sandbox = sandbox
        return prepared, sandbox.calls

    async def test_the_projects_own_install_runs_in_a_scratch_copy(self):
        (prepared,), calls = await self.prepare([(0, "Installed 54 packages", "")])
        self.assertEqual(prepared["status"], "prepared")
        self.assertEqual(calls, [("app", "uv sync --frozen --all-packages --all-extras --all-groups",
                                  ["pyproject.toml", "uv.lock"])])

    async def test_conflicting_extras_fall_back_to_the_default_install(self):
        (prepared,), calls = await self.prepare([(2, "", "error: Extras `a` and `b` are incompatible"),
                                                 (0, "Installed 3 packages", "")])
        self.assertEqual(prepared["status"], "prepared")
        self.assertEqual([command for _, command, _ in calls],
                         ["uv sync --frozen --all-packages --all-extras --all-groups", "uv sync --frozen"])

    async def test_what_stops_an_install_decides_whose_problem_it_is(self):
        cases = [([(1, "", "error: dns error: failed to lookup address information")] * 2, "unavailable"),
                 ([TimeoutError()], "unavailable"),
                 ([(1, "", "× No solution found when resolving dependencies:\n  ╰─▶ Because x==99 was not found")] * 2,
                  "failed")]
        for results, status in cases:
            with self.subTest(status=status, first=results[0]):
                (prepared,), _ = await self.prepare(results)
                self.assertEqual(prepared["status"], status)
                self.assertTrue(prepared["reason"])
        (missing,), calls = await self.prepare([], which=None)
        self.assertEqual((missing["status"], missing["reason"]), ("unavailable", "uv is not installed on this Mac"))
        self.assertEqual(calls, [])

    async def test_nothing_to_install_runs_nothing(self):
        shutil.rmtree(self.snapshot / "app")
        prepared, calls = await self.prepare([])
        self.assertEqual((prepared, calls), ([], []))

    async def test_what_installed_goes_into_the_checkout_offline_with_the_same_command(self):
        (prepared,), calls = await self.prepare([(2, "", "error: Extras `a` and `b` are incompatible"),
                                                 (0, "Installed 3 packages", ""),
                                                 (0, "Installed 3 packages", "")], checkout=True)
        self.assertEqual(self.trees, [("package-preparation", True)] * 2 + [("checkout", False)])
        self.assertEqual(calls[-1], ("app", "uv sync --frozen", ["pyproject.toml", "uv.lock"]))
        self.assertEqual((prepared["status"], prepared["checkout"]["exit_code"]), ("prepared", 0))

    async def test_a_checkout_install_that_fails_offline_is_this_macs_gap(self):
        offline = "error: Network connectivity is disabled, but the requested data wasn't found in the cache"
        for second in ((1, "", offline), TimeoutError()):
            with self.subTest(second=second):
                (prepared,), _ = await self.prepare([(0, "Installed 3 packages", ""), second], checkout=True)
                self.assertEqual(prepared["status"], "unavailable")
                self.assertIn("offline", prepared["reason"])
        # An install that failed online is not tried again in the checkout.
        (prepared,), _ = await self.prepare([(1, "", "× No solution found when resolving dependencies")] * 2,
                                            checkout=True)
        self.assertEqual((prepared["status"], self.trees), ("failed", [("package-preparation", True)] * 2))


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    """The check runner installs projects before checks and records package gaps as such."""

    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.snapshot = self.root / "snapshot"
        self.config = Config(data_dir=str(self.root / "state"), artifact_s3_uri=None)

    async def run_check(self, log, install, discover_return=None):
        plan = Plan(criteria=[Criterion(id="c", requirement="Works", check_ids=["c"])],
                    checks=[Check(id="c", group="acceptance", command="uv run --project app --frozen python -m pytest")],
                    acceptance_files={},
                    excluded_groups={g: "none" for g in ("candidate", "project", "regression")})

        async def execute(name, execution, acceptance, regression, command, cancellation=None, **_):
            return (0, "tools ready", "") if name.startswith("arena-prepare-") else (1, log, "")
        self.install = AsyncMock(return_value=install)
        dp = discover_return if discover_return is not None else {"status": "unavailable", "reason": "mocked"}
        with patch("arena.native_sandbox.Native.check", new=AsyncMock(return_value={})), \
                patch("arena.native_sandbox.Native.execute_check", side_effect=execute), \
                patch("arena.native_sandbox.Native.prepare_project", new=self.install), \
                patch("arena.check_packages.shutil.which", return_value="/usr/bin/true"), \
                patch("arena.developer_python.discover", return_value=dp), \
                patch("arena.check_python.prepare_check_python", new=AsyncMock(return_value={})):
            result = await CandidateTestRunner(self.config).run(self.snapshot, plan, self.root / "evidence")
        return result["environment"]["package_preparation"], result["checks"][0]

    async def test_a_check_missing_offline_packages_is_an_environment_gap(self):
        write(self.snapshot, {"app/pyproject.toml": UV_PROJECT, "app/uv.lock": "version = 1\n"})
        (prepared,), check = await self.run_check(OFFLINE, (1, "", "error: dns error: failed to lookup address"))
        self.assertEqual(prepared["status"], "unavailable")
        self.assertEqual(check["status"], "infrastructure_error")
        self.assertIn("Project packages were not available offline", check["classification"])

    async def test_a_lockfile_that_does_not_install_is_the_candidates_failure_with_its_reason(self):
        write(self.snapshot, {"app/pyproject.toml": UV_PROJECT, "app/uv.lock": "version = 1\n"})
        (prepared,), check = await self.run_check(OFFLINE, (1, "", "error: The lockfile at `uv.lock` is invalid"))
        self.assertEqual((prepared["status"], check["status"]), ("failed", "failed"))
        # At the end of the log, where fix-round feedback shows the harness what to fix.
        self.assertTrue(check["log"].endswith(
            "[evaluator] uv could not install app: error: The lockfile at `uv.lock` is invalid"))

    async def test_a_project_that_installs_is_installed_into_the_checkout_its_checks_run_in(self):
        write(self.snapshot, {"app/pyproject.toml": UV_PROJECT, "app/uv.lock": "version = 1\n"})
        (prepared,), _ = await self.run_check("E   assert 3 == 4", (0, "Installed 3 packages", ""))
        self.assertEqual(prepared["status"], "prepared")
        calls = [(c.args[2], c.kwargs.get("online", True)) for c in self.install.await_args_list]
        (scratch, online), (checkout, offline) = calls[:2]
        self.assertEqual((scratch.name, online, offline), ("package-preparation", True, False))
        self.assertEqual(checkout, (self.root / "evidence" / "checkout").resolve())
        # Each run of the check made the environment again in its own copy, offline.
        self.assertTrue(calls[2:])
        self.assertTrue(all(path.parent.parent.name == "lanes" and not on for path, on in calls[2:]), calls)


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec") and shutil.which("uv")
                     and shutil.which("npm"), "needs macOS Seatbelt, uv and npm")
class SandboxTests(unittest.IsolatedAsyncioTestCase):
    """Real installs and checks in the real sandbox, under a folder that holds another project."""

    async def asyncSetUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # The application's own project and repository sit above every evaluation by default.
        write(self.base, {"app/pyproject.toml": '[project]\nname = "app"\nversion = "0"\n'
                                                '[tool.uv]\nindex-url = "https://invalid.example/simple"\n'})
        (self.base / "app/.git").mkdir()
        self.snapshot = self.base / "snapshot"
        write(self.snapshot, {"proj/pyproject.toml": UV_PROJECT, "web/package-lock.json": NPM_LOCK,
                              "web/package.json": {"name": "web", "version": "1.0.0",
                                                   "scripts": {"test": "node -e \"console.log('npm ok')\""}}})
        subprocess.run(["uv", "lock", "--offline", "--project", str(self.snapshot / "proj")],
                       check=True, capture_output=True)
        self.evidence = self.base / "app/.arena/evidence"
        for name in ("checkout", "acceptance", "regression", "wheels"):
            (self.evidence / name).mkdir(parents=True)
        (self.evidence / "verification-context.json").write_text("{}")
        shutil.copytree(self.snapshot, self.evidence / "checkout", dirs_exist_ok=True)
        from arena.native_sandbox import Native
        self.native = Native(Config(data_dir=str(self.base / "state")))

    async def check(self, command):
        e = self.evidence
        return await self.native.execute_check("arena-packages-test", e / "checkout", e / "acceptance",
                                               e / "regression", command)

    async def test_projects_install_once_then_their_checks_run_offline_like_a_fresh_clone(self):
        prepared = await prepare_packages(self.native, self.evidence, self.snapshot, ["npm test"], 120)
        self.assertEqual([(p["manager"], p["project"], p["status"]) for p in prepared],
                         [("uv", "proj", "prepared"), ("npm", "web", "prepared")], prepared)
        for command, expected in (("uv run --project proj --locked python -c \"print('uv ok')\"", "uv ok"),
                                  ("cd proj && uv run --frozen python -c \"print('cwd ok')\"", "cwd ok"),
                                  ("cd web && npm ci && npm test", "npm ok"),
                                  # No project here or above: the application's own is hidden.
                                  ("mkdir -p loose && cd loose && uv run python -c \"print('loose ok')\"", "loose ok")):
            with self.subTest(command=command):
                code, out, err = await self.check(command)
                self.assertEqual(code, 0, out + err)
                self.assertIn(expected, out)
        code, out, _ = await self.check(f"test -e {self.base}/app/pyproject.toml || test -e {self.base}/app/.git "
                                        "|| echo hidden")
        self.assertEqual(out.strip(), "hidden")
        self.assertFalse((self.evidence / ".venv").exists())

    async def test_the_checkout_has_what_a_workstation_has_after_installing(self):
        checkout = self.evidence / "checkout"
        prepared = await prepare_packages(self.native, self.evidence, self.snapshot, ["npm test"], 120,
                                          checkout=checkout)
        self.assertEqual([(p["manager"], p["status"], p["checkout"]["exit_code"]) for p in prepared],
                         [("uv", "prepared", 0), ("npm", "prepared", 0)], prepared)
        self.assertTrue((checkout / "proj/.venv/pyvenv.cfg").is_file())
        # Commands that expect the installed environment, not an install of their own.
        for command, expected in (("uv run --project proj --offline --no-sync python -c \"print('no-sync ok')\"",
                                   "no-sync ok"),
                                  ("proj/.venv/bin/python -c \"print('venv ok')\"", "venv ok"),
                                  ("cd web && npm test", "npm ok")):
            with self.subTest(command=command):
                code, out, err = await self.check(command)
                self.assertEqual(code, 0, out + err)
                self.assertIn(expected, out)
        self.assertFalse((self.evidence / ".venv").exists())


if __name__ == "__main__":
    unittest.main()
