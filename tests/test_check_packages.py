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


class FakeSandbox:
    def __init__(self, results):
        self.results, self.calls, self.trees = list(results), [], []

    async def prepare_project(self, name, root, tree, project, command, seconds, cancellation=None, online=True):
        self.calls.append((project.relative_to(tree).as_posix(), command, sorted(p.name for p in project.iterdir())))
        self.trees.append((tree.name, online))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class PreparationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.snapshot = self.root / "snapshot"
        write(self.snapshot, {"app/pyproject.toml": UV_PROJECT, "app/uv.lock": "version = 1\n"})

    async def prepare(self, results, which="/usr/bin/true", checkout=False):
        sandbox = FakeSandbox(results)
        target = self.root / "evidence" / "checkout" if checkout else None
        if target:
            shutil.copytree(self.snapshot, target, dirs_exist_ok=True)
        with patch("arena.check_packages.shutil.which", return_value=which):
            prepared = await prepare_packages(sandbox, self.root / "evidence", self.snapshot, [], 60,
                                              checkout=target)
        self.assertFalse((self.root / "evidence" / "package-preparation").exists())
        if (self.snapshot / "app").exists():  # the snapshot itself is never touched
            self.assertEqual(sorted(p.name for p in (self.snapshot / "app").iterdir()), ["pyproject.toml", "uv.lock"])
        self.trees = sandbox.trees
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

    async def run_check(self, log, install):
        plan = Plan(criteria=[Criterion(id="c", requirement="Works", check_ids=["c"])],
                    checks=[Check(id="c", group="acceptance", command="uv run --project app --frozen python -m pytest")],
                    acceptance_files={},
                    excluded_groups={g: "none" for g in ("candidate", "project", "regression")})

        async def execute(name, execution, acceptance, regression, command, cancellation=None, **_):
            return (0, "tools ready", "") if name.startswith("arena-prepare-") else (1, log, "")
        self.install = AsyncMock(return_value=install)
        with patch("arena.native_sandbox.Native.check", new=AsyncMock(return_value={})), \
                patch("arena.native_sandbox.Native.execute_check", side_effect=execute), \
                patch("arena.native_sandbox.Native.prepare_project", new=self.install), \
                patch("arena.check_packages.shutil.which", return_value="/usr/bin/true"), \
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
