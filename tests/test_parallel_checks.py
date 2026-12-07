# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Checks are graded several at a time, each in its own copy with its own ports, as if alone."""
import asyncio
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from arena import loopback
from arena.config import Config
from arena.evaluation import CandidateTestRunner, Check, Criterion, Plan
from arena.loopback import listening_ports


def plan(commands):
    checks = [Check(id=name, group="acceptance", command=command) for name, command in commands]
    return Plan(criteria=[Criterion(id="all", requirement="Works", check_ids=[c.id for c in checks])],
                checks=checks, acceptance_files={},
                excluded_groups={g: "none" for g in ("candidate", "project", "regression")})


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    """The runner's parallel grading, with the sandbox replaced by a fake."""

    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "snapshot").mkdir()
        (self.root / "snapshot" / "app.py").write_text("print('app')\n")
        self.enterContext(patch.object(loopback, "LOCK", self.root / "lock"))
        self.enterContext(patch.object(loopback, "POLL_SECONDS", .01))
        self.running = self.most = 0
        self.calls = []

    async def run_plan(self, commands, parallelism):
        async def execute(name, execution, acceptance, regression, command, cancellation=None, *, lane=None, root=None, uv_python=None, browser=None):
            if name.startswith("arena-prepare-"):
                return 0, "tools ready", ""
            self.running += 1
            self.most = max(self.most, self.running)
            try:
                await asyncio.sleep(.05)
                self.calls.append((command, lane.exclusive))
                if "flaky" in command and not lane.exclusive:
                    return 1, "OSError: [Errno 48] Address already in use", ""
                if "slow" in command and not lane.exclusive:
                    raise TimeoutError()
                if "broken" in command:
                    return 1, "AssertionError: assert 3 == 4", ""
                return 0, "ok", ""
            finally:
                self.running -= 1
        config = Config(data_dir=str(self.root / "state"), artifact_s3_uri=None, check_parallelism=parallelism)
        with patch("arena.native_sandbox.Native.check", new=AsyncMock(return_value={})), \
                patch("arena.native_sandbox.Native.execute_check", side_effect=execute), \
                patch("arena.check_python.prepare_check_python", new=AsyncMock(return_value={})):
            result = await CandidateTestRunner(config).run(self.root / "snapshot", plan(commands), self.root / "evidence")
        self.assertFalse((self.root / "evidence" / "lanes").exists())
        return result["checks"]

    async def test_checks_run_up_to_the_cap_at_once_and_report_in_plan_order(self):
        commands = [(f"c{n}", f"echo ok {n}") for n in range(7)]
        checks = await self.run_plan(commands, 3)
        self.assertEqual(self.most, 3)
        self.assertEqual([c["id"] for c in checks], [name for name, _ in commands])
        self.assertTrue(all(c["status"] == "passed" and "parallel_attempt" not in c for c in checks))

    async def test_what_fails_beside_others_counts_only_after_running_alone(self):
        checks = {c["id"]: c for c in await self.run_plan(
            [("ok", "echo ok"), ("flaky", "echo flaky"), ("slow", "echo slow"), ("broken", "echo broken")], 5)}
        self.assertNotIn("parallel_attempt", checks["ok"])
        # Passed alone: the failure was the company it kept, so the run alone is its result.
        self.assertEqual((checks["flaky"]["status"], checks["flaky"]["parallel_attempt"]["status"]),
                         ("passed", "failed"))
        self.assertEqual(checks["slow"]["status"], "passed")
        self.assertIn("time limit", checks["slow"]["parallel_attempt"]["log_tail"])
        # Failed alone too: a real failure, reported from the run alone.
        self.assertEqual((checks["broken"]["status"], checks["broken"]["parallel_attempt"]["status"]),
                         ("failed", "failed"))
        alone = [command for command, exclusive in self.calls if exclusive]
        self.assertEqual(sorted(alone), ["echo broken", "echo flaky", "echo slow"])

    async def test_each_copy_makes_its_environment_once_and_every_check_starts_fresh(self):
        project = self.root / "snapshot" / "proj"
        project.mkdir()
        (project / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
        (project / "uv.lock").write_text("version = 1\n")
        made = []

        async def install(name, root, tree, project, command, seconds, cancellation=None, online=True, private=None, uv_python=None):
            made.append((tree.parent.name, online))
            if not online:  # an environment that knows where it was made, as a real .venv does
                (project / ".venv").mkdir(parents=True, exist_ok=True)
                (project / ".venv" / "made-at").write_text(str(tree))
            return 0, "Installed 1 package", ""

        async def execute(name, execution, acceptance, regression, command, cancellation=None, **_):
            if name.startswith("arena-prepare-"):
                return 0, "tools ready", ""
            own = (execution / "proj/.venv/made-at").read_text() == str(execution)
            leftover = (execution / "left-by-a-check.txt").exists()
            (execution / "left-by-a-check.txt").write_text("x")
            return (0 if own and not leftover else 1), f"own={own} leftover={leftover}", ""
        config = Config(data_dir=str(self.root / "state"), artifact_s3_uri=None, check_parallelism=2)
        with patch("arena.native_sandbox.Native.check", new=AsyncMock(return_value={})), \
                patch("arena.native_sandbox.Native.execute_check", side_effect=execute), \
                patch("arena.native_sandbox.Native.prepare_project", new=AsyncMock(side_effect=install)), \
                patch("arena.check_packages.shutil.which", return_value="/usr/bin/true"), \
                patch("arena.developer_python.discover", return_value={"status": "unavailable", "reason": "mocked"}), \
                patch("arena.check_python.prepare_check_python", new=AsyncMock(return_value={})):
            result = await CandidateTestRunner(config).run(
                self.root / "snapshot", plan([(f"c{n}", "echo") for n in range(6)]), self.root / "evidence")
        self.assertTrue(all(c["status"] == "passed" for c in result["checks"]), [c["log"] for c in result["checks"]])
        # Scratch online, the template offline, then one environment per copy, not per check.
        self.assertEqual([where for where, _ in made if where.startswith("copy-")], ["copy-0", "copy-1"])
        self.assertFalse((self.root / "evidence" / "lanes").exists())

    async def test_a_cache_a_test_run_rewrites_is_not_a_changed_input(self):
        # Codex left .pytest_cache behind; pytest rewrote lastfailed when its tests passed.
        cache = self.root / "snapshot" / ".pytest_cache" / "v" / "cache"
        cache.mkdir(parents=True)
        (cache / "lastfailed").write_text('{"tests/test_x.py::test_y": true}')

        async def rewrite_cache(name, execution, acceptance, regression, command, cancellation=None, **_):
            if name.startswith("arena-prepare-"):
                return 0, "tools ready", ""
            (execution / ".pytest_cache/v/cache/lastfailed").write_text("{}")
            if "edits code" in command:
                (execution / "app.py").write_text("print('changed')\n")
            return 0, "1 passed in 0.1s", ""
        config = Config(data_dir=str(self.root / "state"), artifact_s3_uri=None)
        with patch("arena.native_sandbox.Native.check", new=AsyncMock(return_value={})), \
                patch("arena.native_sandbox.Native.execute_check", side_effect=rewrite_cache), \
                patch("arena.check_python.prepare_check_python", new=AsyncMock(return_value={})):
            result = await CandidateTestRunner(config).run(
                self.root / "snapshot", plan([("cache", "echo ok"), ("code", "echo edits code")]), self.root / "evidence")
        checks = {c["id"]: c for c in result["checks"]}
        self.assertEqual(checks["cache"]["status"], "passed")
        # Changing the candidate's own files still invalidates the check.
        self.assertEqual(checks["code"]["modified_snapshot_inputs"], ["app.py"])

    def test_a_copy_leaves_out_what_it_makes_again_and_keeps_everything_else(self):
        from arena.evaluation import _apfs_clone
        source = self.root / "template"
        (source / "proj" / ".venv" / "bin").mkdir(parents=True)
        (source / "proj" / ".venv" / "bin" / "python").write_text("venv")
        (source / "node_modules" / "dep").mkdir(parents=True)
        (source / "node_modules" / "dep" / "index.js").write_text("js")
        (source / "proj" / "app.py").write_text("app")
        (source / "link").symlink_to("proj/app.py")
        _apfs_clone(source, self.root / "copy", [source / "proj" / ".venv"])
        copy = self.root / "copy"
        self.assertFalse((copy / "proj" / ".venv").exists())
        self.assertEqual((copy / "node_modules" / "dep" / "index.js").read_text(), "js")
        self.assertEqual((copy / "proj" / "app.py").read_text(), "app")
        self.assertTrue((copy / "link").is_symlink())

    async def test_one_at_a_time_runs_every_check_alone_once(self):
        checks = await self.run_plan([("ok", "echo ok"), ("broken", "echo broken")], 1)
        self.assertEqual(self.most, 1)
        self.assertTrue(all(exclusive for _, exclusive in self.calls))
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all("parallel_attempt" not in c for c in checks))


SERVE = """import http.server, socket, sys, threading, urllib.request
port = int(sys.argv[1])
server = http.server.HTTPServer(("127.0.0.1", port), http.server.SimpleHTTPRequestHandler)
threading.Thread(target=server.serve_forever, daemon=True).start()
urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/", timeout=5).read()
print("served", server.server_address[1])
"""
SERVER = """import http.server, os, pathlib, threading, time
port = int(os.environ["ARENA_PORTS"].split(",")[0])
server = http.server.HTTPServer(("127.0.0.1", port), http.server.SimpleHTTPRequestHandler)
threading.Thread(target=server.serve_forever, daemon=True).start()
pathlib.Path(os.environ["HOME"], "peer-port").write_text(str(port))
time.sleep(8)
print("server done")
"""
CLIENT = """import os, pathlib, socket, sys, time
peer = pathlib.Path(os.environ["HOME"], "peer-port")
for _ in range(100):
    if peer.exists():
        break
    time.sleep(.1)
else:
    print("no-peer"); sys.exit(0)
try:
    socket.create_connection(("127.0.0.1", int(peer.read_text())), 2).close()
except OSError:
    print("denied"); sys.exit(0)
print("reached"); sys.exit(1)
"""


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec") and shutil.which("uv"),
                     "needs macOS Seatbelt and uv")
class SandboxTests(unittest.IsolatedAsyncioTestCase):
    """Real checks in real sandboxes, five at a time."""

    async def test_checks_beside_each_other_are_as_isolated_as_checks_alone(self):
        if 9000 in listening_ports():
            self.skipTest("port 9000 is in use on this Mac")
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(loopback, "LOCK", base / "lock"))
        snapshot = base / "snapshot"
        (snapshot / "proj").mkdir(parents=True)
        (snapshot / "serve.py").write_text(SERVE)
        (snapshot / "server.py").write_text(SERVER)
        (snapshot / "client.py").write_text(CLIENT)
        (snapshot / "proj" / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.9"\ndependencies = []\n')
        subprocess.run(["uv", "lock", "--offline", "--project", str(snapshot / "proj")], check=True, capture_output=True)
        commands = [("port0", "python3 serve.py 0"), ("server", "python3 server.py"), ("client", "python3 client.py"),
                    ("uv-a", "cd proj && uv run --offline --no-sync python -c \"print('uv ok')\""),
                    ("uv-b", "cd proj && uv run --offline --no-sync python -c \"print('uv ok')\""),
                    # 9000 is in no block of five (200 ports each), only in the whole range.
                    ("fixed-9000", "python3 serve.py 9000")]
        config = Config(data_dir=str(base / "state"), artifact_s3_uri=None, check_parallelism=5)
        result = await CandidateTestRunner(config).run(snapshot, plan(commands), base / "evidence")
        checks = {c["id"]: c for c in result["checks"]}
        for name, check in checks.items():
            self.assertEqual(check["status"], "passed", (name, check.get("log"), check.get("parallel_attempt")))
        self.assertIn("denied", checks["client"]["log"])
        self.assertEqual(checks["fixed-9000"]["parallel_attempt"]["status"], "failed")
        self.assertNotIn("parallel_attempt", checks["port0"])
        self.assertIn("uv ok", checks["uv-a"]["log"])
        self.assertFalse((base / "evidence" / "lanes").exists())


if __name__ == "__main__":
    unittest.main()
