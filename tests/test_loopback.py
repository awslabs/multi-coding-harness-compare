# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Sandboxed servers get the loopback a developer's Mac gives them, inside loopback_ports."""
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from arena import loopback
from arena.config import Config
from arena.loopback import check_environment, check_lane, free_ports, listening_ports, write_hooks, Lane
from arena.prompts import local_services, mandatory_test

NETSTAT = """Active Internet connections (including servers)
Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)      rxbytes
tcp4       0      0  127.0.0.1.8877         *.*                    LISTEN       0
tcp46      0      0  *.8001                 *.*                    LISTEN       0
tcp6       0      0  ::1.5432               *.*                    LISTEN       0
tcp4       0      0  127.0.0.1.52000        127.0.0.1.8877         ESTABLISHED  10
"""


class HelperTests(unittest.TestCase):
    def test_every_listener_on_this_mac_is_found_whoever_owns_it(self):
        with patch("arena.loopback.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=NETSTAT)):
            self.assertEqual(listening_ports(), {8877, 8001, 5432})

    def test_lsof_is_the_fallback_and_no_listing_starts_no_check(self):
        def lsof_only(command, **kwargs):
            if "netstat" in command[0]:
                raise OSError("no netstat")
            return SimpleNamespace(returncode=0, stdout="p1\nn127.0.0.1:8877\np2\nn[::1]:8005\n")
        with patch("arena.loopback.subprocess.run", side_effect=lsof_only):
            self.assertEqual(listening_ports(), {8877, 8005})
        with patch("arena.loopback.subprocess.run", side_effect=OSError("nothing")):
            with self.assertRaisesRegex(RuntimeError, "no check was started"):
                listening_ports()
            self.assertEqual(listening_ports(strict=False), set())

    def test_free_ports_come_from_the_range_and_avoid_what_is_used(self):
        # check_parallelism=1: all 21 ports go to lane 0, satisfying the >=16 per-lane minimum.
        config = Config(loopback_ports="8000-8020", check_parallelism=1)
        ports = free_ports(config, busy={8000, 8001}, taken={8002})
        self.assertEqual(len(ports), 8)
        self.assertTrue(all(8003 <= p <= 8020 for p in ports))
        with self.assertRaisesRegex(RuntimeError, "Fewer than 8 ports from 8000 to 8020"):
            free_ports(config, busy=set(range(8000, 8015)))

    def test_port_is_only_for_a_check_that_asks_for_it(self):
        hooks = Path("/h")
        plain = check_environment(Config(), {8877, 7000}, [8100, 8101], "pytest -q", hooks)
        self.assertNotIn("PORT", plain)
        self.assertEqual((plain["ARENA_PORTS"], plain["MCHC_LOOPBACK_PORTS"], plain["MCHC_BUSY_PORTS"]),
                         ("8100,8101", "8000-9000", "8877"))
        self.assertEqual(plain["NODE_OPTIONS"], "--require /h/loopback.js")
        for command in ("curl localhost:$PORT/health", "app --port ${PORT}"):
            self.assertEqual(check_environment(Config(), set(), [8100], command, hooks)["PORT"], "8100")

    def test_harnesses_are_told_the_comparisons_range(self):
        text = local_services({"limits": {"loopback_ports": "8100-8200"}})
        self.assertIn("127.0.0.1, never on every interface, on a port from 8100 to 8200", text)
        self.assertNotIn("{local_services}", mandatory_test({}))
        self.assertIn("port from 8000 to 9000", mandatory_test({}))


class LaneSchedulerTests(unittest.IsolatedAsyncioTestCase):
    """check_lane: at most check_parallelism checks at once on this Mac, in order, never sharing ports."""

    def setUp(self):
        self.enterContext(patch.object(loopback, "LOCK", Path(self.enterContext(tempfile.TemporaryDirectory())) / "lock"))
        self.enterContext(patch.object(loopback, "POLL_SECONDS", .02))

    async def hold(self, config, log, name, seconds=.15, exclusive=False):
        async with check_lane(config, exclusive=exclusive) as lane:
            log.append(("start", name, lane, time.monotonic()))
            await asyncio.sleep(seconds)
            log.append(("end", name, lane, time.monotonic()))

    @staticmethod
    def most_at_once(log):
        running = most = 0
        for kind, *_ in sorted(log, key=lambda e: (e[3], e[0] == "start")):
            running += 1 if kind == "start" else -1
            most = max(most, running)
        return most

    async def test_never_more_than_the_cap_and_never_shared_ports(self):
        config = Config(loopback_ports="8000-8159", check_parallelism=3)
        log = []
        await asyncio.gather(*(self.hold(config, log, n) for n in range(7)))
        self.assertEqual(self.most_at_once(log), 3)
        blocks = {(lane.low, lane.high) for kind, _, lane, _ in log}
        self.assertTrue(all(high - low + 1 == 53 and 8000 <= low and high <= 8159 for low, high in blocks), blocks)
        starts = {name: (lane, at) for kind, name, lane, at in log if kind == "start"}
        ends = {name: at for kind, name, _, at in log if kind == "end"}
        for a, (lane_a, start_a) in starts.items():
            for b, (lane_b, start_b) in starts.items():
                if a < b and start_a < ends[b] and start_b < ends[a]:  # ran at the same time
                    self.assertTrue(lane_a.high < lane_b.low or lane_b.high < lane_a.low, (lane_a, lane_b))

    async def test_checks_are_served_in_the_order_they_asked(self):
        config = Config(loopback_ports="8000-9000", check_parallelism=1)
        log = []
        tasks = []
        for n in range(4):
            tasks.append(asyncio.create_task(self.hold(config, log, n, seconds=.05)))
            await asyncio.sleep(.01)  # ask in this order
        await asyncio.gather(*tasks)
        self.assertEqual([name for kind, name, *_ in log if kind == "start"], [0, 1, 2, 3])

    async def test_a_check_alone_gets_the_whole_range_once_the_others_finish_and_holds_later_ones(self):
        config = Config(loopback_ports="8000-9000", check_parallelism=4)
        log = []
        first = [asyncio.create_task(self.hold(config, log, f"p{n}", seconds=.2)) for n in range(2)]
        await asyncio.sleep(.05)
        alone = asyncio.create_task(self.hold(config, log, "alone", seconds=.1, exclusive=True))
        await asyncio.sleep(.02)
        later = asyncio.create_task(self.hold(config, log, "later", seconds=.05))
        await asyncio.gather(*first, alone, later)
        at = {(kind, name): when for kind, name, _, when in log}
        lane = next(lane for kind, name, lane, _ in log if name == "alone")
        self.assertEqual((lane.low, lane.high, lane.exclusive), (8000, 9000, True))
        self.assertGreaterEqual(at[("start", "alone")], max(at[("end", "p0")], at[("end", "p1")]))
        self.assertGreaterEqual(at[("start", "later")], at[("end", "alone")])

    async def test_installations_with_other_ranges_or_caps_never_overlap(self):
        five, ten = Config(loopback_ports="8000-9000", check_parallelism=5), Config(loopback_ports="8000-9000", check_parallelism=10)
        log = []
        await asyncio.gather(*(self.hold(five if n % 2 else ten, log, n, seconds=.1) for n in range(10)))
        starts = {name: (lane, at) for kind, name, lane, at in log if kind == "start"}
        ends = {name: at for kind, name, _, at in log if kind == "end"}
        for a, (lane_a, start_a) in starts.items():
            for b, (lane_b, start_b) in starts.items():
                if a < b and start_a < ends[b] and start_b < ends[a]:
                    self.assertTrue(lane_a.high < lane_b.low or lane_b.high < lane_a.low, (lane_a, lane_b))

    async def test_a_cancelled_comparison_stops_waiting_and_leaves_no_ticket(self):
        config = Config(check_parallelism=1)
        async with check_lane(config):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                async with check_lane(config, cancellation=lambda: True):
                    pass
        self.assertEqual(json.loads(loopback.LOCK.read_text()), {"queue": [], "running": []})

    async def test_a_dead_workers_lane_is_given_back(self):
        loopback.LOCK.write_text(json.dumps({"queue": [], "running": [
            {"id": "gone", "pid": 2 ** 22 + 12345, "exclusive": True, "low": 8000, "high": 9000}]}))
        async with check_lane(Config(), exclusive=True) as lane:
            self.assertEqual((lane.low, lane.high), (8000, 9000))

    def test_the_registry_is_never_followed_through_a_link(self):
        target = loopback.LOCK.parent / "elsewhere"
        target.write_text("keep")
        loopback.LOCK.symlink_to(target)
        with self.assertRaises(OSError):
            loopback._registry(lambda state: None)
        self.assertEqual(target.read_text(), "keep")


class NativeRunPortTests(unittest.TestCase):
    def test_a_coding_run_keeps_its_eight_ports_and_gives_them_back_when_gone(self):
        from arena.native_sandbox import Native
        with tempfile.TemporaryDirectory() as td:
            native = Native(Config(data_dir=str(Path(td) / "data"), loopback_ports="8000-8031",
                                    check_parallelism=1))
            native.config.root.mkdir(parents=True, exist_ok=True)
            first, second = Path(td) / "run-1", Path(td) / "run-2"
            first.mkdir(); second.mkdir()
            ports = native._ports(first, busy={8000})
            self.assertEqual((len(ports), ports), (8, native._ports(first)))
            self.assertTrue(all(8001 <= p <= 8031 for p in ports))
            self.assertFalse(set(native._ports(second)) & set(ports))
            # An entry from the old 20000+ scheme moves into the range.
            registry = native.config.root / "native-ports.json"
            registry.write_text(json.dumps({str(first.resolve()): list(range(20000, 20008))}))
            self.assertTrue(all(8000 <= p <= 8031 for p in native._ports(first)))
            shutil.rmtree(first)
            native._ports(second)
            self.assertNotIn(str(first.resolve()), json.loads(registry.read_text()))


class HookTests(unittest.TestCase):
    """The hooks a check's processes load, run outside the sandbox."""

    def setUp(self):
        self.hooks = write_hooks(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.env = {**os.environ, "MCHC_LOOPBACK_PORTS": "8000-9000", "MCHC_BUSY_PORTS": "8877",
                    "PYTHONPATH": str(self.hooks)}

    def python(self, code):
        result = subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.split()

    def test_python_port_zero_gets_a_loopback_port_from_the_range(self):
        host, port = self.python("import socket\ns = socket.socket(); s.bind(('127.0.0.1', 0))\n"
                                 "print(*s.getsockname())")
        self.assertEqual(host, "127.0.0.1")
        self.assertTrue(8000 <= int(port) <= 9000 and int(port) != 8877)

    def test_python_every_interface_becomes_loopback(self):
        out = self.python("import socket\n"
                          "a = socket.socket(); a.bind(('', 0)); print(a.getsockname()[0])\n"
                          "b = socket.socket(socket.AF_INET6); b.bind(('::', 0)); print(b.getsockname()[0])\n"
                          "u = socket.socket(type=socket.SOCK_DGRAM); u.bind(('127.0.0.1', 0)); print(u.getsockname()[1] > 9000)")
        self.assertEqual(out, ["127.0.0.1", "::1", "True"])  # UDP is left alone

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_node_port_zero_and_every_interface_become_loopback_in_the_range(self):
        env = {**self.env, "NODE_OPTIONS": f"--require {self.hooks / 'loopback.js'}"}
        script = ("const net = require('net'); const out = [];\n"
                  "const a = net.createServer().listen(0, () => { out.push(a.address());\n"
                  "  const b = net.createServer().listen({ port: 0 }, () => { out.push(b.address());\n"
                  "    console.log(JSON.stringify(out)); a.close(); b.close(); }); });\n")
        result = subprocess.run(["node", "-e", script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        for address in json.loads(result.stdout):
            self.assertEqual(address["address"], "127.0.0.1")
            self.assertTrue(8000 <= address["port"] <= 9000)


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "needs macOS Seatbelt")
class SandboxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from arena.native_sandbox import Native
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.evidence = self.base / "evidence"
        for name in ("checkout", "acceptance", "regression", "wheels"):
            (self.evidence / name).mkdir(parents=True)
        (self.evidence / "verification-context.json").write_text("{}")
        self.native = Native(Config(data_dir=str(self.base / "state")))

    async def check(self, command):
        e = self.evidence
        return await self.native.execute_check("arena-loopback-test", e / "checkout", e / "acceptance",
                                               e / "regression", command)

    async def test_servers_work_as_on_a_developers_mac_and_this_macs_services_stay_out_of_reach(self):
        # Something on this Mac already listens on a port in the range.
        host_service = socket.socket()
        host_service.bind(("127.0.0.1", 0))
        taken = next(p for p in free_ports(self.native.config, listening_ports()) if p != 8877)
        host_service.close()
        host_service = socket.socket()
        host_service.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        host_service.bind(("127.0.0.1", taken))
        host_service.listen()
        self.addCleanup(host_service.close)
        fixed = next(p for p in free_ports(self.native.config, listening_ports()) if p != taken)
        probe = (
            "import socket, http.server, threading, urllib.request\n"
            "def serve(address):\n"
            "    server = http.server.HTTPServer(address, http.server.SimpleHTTPRequestHandler)\n"
            "    threading.Thread(target=server.serve_forever, daemon=True).start()\n"
            "    host, port = server.server_address[:2]\n"
            "    urllib.request.urlopen(f'http://127.0.0.1:{port}/', timeout=5).read()\n"
            "    return port\n"
            "def denied(action):\n"
            "    try: action(); return 'open'\n"
            "    except OSError as exc: return 'denied'\n"
            f"print('free', serve(('127.0.0.1', 0)))\n"
            f"print('fixed', serve(('0.0.0.0', {fixed})))\n"
            f"print('taken', denied(lambda: socket.create_connection(('127.0.0.1', {taken}), 2)))\n"
            "print('outside', denied(lambda: socket.socket().bind(('127.0.0.1', 7999))))\n"
            "import os; print('PORT=' + os.environ.get('PORT', 'unset'))\n")
        (self.evidence / "checkout" / "probe.py").write_text(probe)
        code, out, err = await self.check("python3 probe.py")
        self.assertEqual(code, 0, out + err)
        lines = dict(line.split(" ", 1) if " " in line else line.split("=", 1) for line in out.split("\n") if line)
        self.assertTrue(8000 <= int(lines["free"]) <= 9000, out)
        self.assertEqual(int(lines["fixed"]), fixed)
        self.assertEqual((lines["taken"], lines["outside"]), ("denied", "denied"))
        self.assertEqual(lines["PORT"], "unset")  # not set: the command does not use $PORT

    @unittest.skipUnless(shutil.which("node"), "needs node")
    async def test_a_node_server_on_port_zero_answers_inside_the_check(self):
        script = ("const http = require('http');\n"
                  "const server = http.createServer((q, r) => r.end('node ok')).listen(0, () => {\n"
                  "  http.get('http://127.0.0.1:' + server.address().port, (r) => { let b = '';\n"
                  "    r.on('data', (c) => b += c); r.on('end', () => { console.log(b, server.address().port); server.close(); });\n"
                  "  }); });\n")
        (self.evidence / "checkout" / "probe.js").write_text(script)
        code, out, err = await self.check("node probe.js")
        self.assertEqual(code, 0, out + err)
        first, second, port = out.split()
        self.assertEqual((first, second), ("node", "ok"))
        self.assertTrue(8000 <= int(port) <= 9000, port)


if __name__ == "__main__":
    unittest.main()
