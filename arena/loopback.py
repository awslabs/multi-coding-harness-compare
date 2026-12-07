# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Local ports in the sandboxes: what a project's servers may listen on and connect to.

A check gets the loopback a test run gets on a developer's Mac, inside one range of ports
(config loopback_ports, 8000-9000 by default): it may listen on and connect to any port there
on 127.0.0.1 or ::1, as a server on a spec's fixed port (8000, 8001, 8080) or one a test picks
does. Ports something on this Mac already listens on (this application, a local database) are
left out, so a check can neither take nor reach them. Up to check_parallelism checks run at once
on this Mac (check_lane), each limited to its own block of the range, so running checks never
collide or reach each other's servers; a check that needs the whole range (a spec's fixed port
outside its block) gets it alone, with nothing else running.

Asking the OS for a free port (port 0) gets one outside the range on macOS, and a server bound
to every interface would be reachable from the network. In Python and Node processes of a check
a small hook (written next to the check) gives port 0 a free port from the range, and binds
loopback where every interface was asked for. ARENA_PORTS lists eight free ports for a test
that wants the evaluator to choose; PORT is set only for a check command that uses it.

Native coding turns keep eight ports of their own from the same range (native_sandbox), so a
harness can never reach a competitor's servers while both are coding.
"""
import asyncio
import contextlib
import json
import os
import random
import re
import stat
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path


def loopback_range(config):
    low, high = (int(part) for part in config.loopback_ports.split("-"))
    return low, high


def listening_ports(strict=True):
    """TCP ports something on this Mac listens on now, whoever owns it.

    netstat lists every user's sockets; lsof is the fallback. With strict, a Mac whose ports
    cannot be listed starts no check: its local services could not be kept out of reach.
    """
    try:
        result = subprocess.run(["/usr/sbin/netstat", "-anv", "-p", "tcp"], capture_output=True,
                                text=True, timeout=15)
        if result.returncode == 0:
            ports = set()
            for line in result.stdout.splitlines():
                fields = line.split()
                if len(fields) > 5 and fields[0].startswith("tcp") and fields[5] == "LISTEN":
                    port = fields[3].rpartition(".")[2]
                    if port.isdigit():
                        ports.add(int(port))
            return ports
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        result = subprocess.run(["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fn"],
                                capture_output=True, text=True, timeout=15)
        if result.returncode in (0, 1):  # 1: nothing is listening
            return {int(port) for port in re.findall(r"^n.*:(\d+)$", result.stdout, re.M)}
    except (OSError, subprocess.SubprocessError):
        pass
    if strict:
        raise RuntimeError("Could not list the TCP ports this Mac listens on (netstat and lsof both "
                           "failed), so no check was started: its local services could not be kept out of reach.")
    return set()


def free_ports(config, busy, taken=(), count=8, lane=None):
    """Return `count` randomly-sampled free ports from the range.

    With a *lane*, restrict to that lane's sub-range instead of the full config range.
    """
    if lane is not None:
        low, high = lane.low, lane.high
    else:
        low, high = loopback_range(config)
    free = [port for port in range(low, high + 1) if port not in busy and port not in taken]
    if len(free) < count:
        raise RuntimeError(f"Fewer than {count} ports from {low} to {high} are free on this Mac; "
                           "widen loopback_ports in config.toml or stop what uses them.")
    return sorted(random.sample(free, count))


def open_ports(config, busy, lane=None):
    """Return every port in the range not currently listened on.

    With a *lane*, restrict to that lane's sub-range.
    """
    if lane is not None:
        low, high = lane.low, lane.high
    else:
        low, high = loopback_range(config)
    return [port for port in range(low, high + 1) if port not in busy]


# The Mac-wide check scheduler, shared by every installation of this application for this
# macOS user. Its state lives in the lock file itself, opened without following links.
LOCK = Path("/private/tmp") / f"mchc-checks-{os.getuid()}.lock"
POLL_SECONDS = 0.2


@dataclass(frozen=True)
class Lane:
    """The ports one running check may use, granted by check_lane."""
    id: str
    low: int
    high: int
    exclusive: bool


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _registry(change):
    """change(state) under the Mac-wide lock; the queue and running checks persist in LOCK."""
    import fcntl
    descriptor = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"{LOCK} is not this user's file, so no check was started.")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        raw = b""
        while chunk := os.read(descriptor, 1 << 16):
            raw += chunk
        try:
            state = json.loads(raw) if raw.strip() else {}
        except ValueError:
            state = {}
        # A worker that died holding a lane gives it back.
        state["queue"] = [t for t in state.get("queue", []) if _alive(t["pid"])]
        state["running"] = [r for r in state.get("running", []) if _alive(r["pid"])]
        result = change(state)
        _grant(state)
        data = json.dumps(state).encode()
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.ftruncate(descriptor, 0)
        os.write(descriptor, data)
        return result
    finally:
        os.close(descriptor)


def _fit(ticket, running):
    """The ports the ticket would get now, or None while it has to wait."""
    if ticket["exclusive"]:
        return None if running else (ticket["low"], ticket["high"])
    if len(running) >= ticket["cap"] or any(r["exclusive"] for r in running):
        return None
    size = (ticket["high"] - ticket["low"] + 1) // ticket["cap"]
    for k in range(ticket["cap"]):
        low = ticket["low"] + k * size
        high = low + size - 1
        # By port numbers, so installations with other ranges or caps never overlap.
        if not any(r["low"] <= high and low <= r["high"] for r in running):
            return low, high
    return None


def _grant(state):
    """First come, first served: grant the head of the queue for as long as it fits."""
    while state["queue"]:
        block = _fit(state["queue"][0], state["running"])
        if block is None:
            return
        ticket = state["queue"].pop(0)
        state["running"].append({"id": ticket["id"], "pid": ticket["pid"], "exclusive": ticket["exclusive"],
                                 "low": block[0], "high": block[1]})


def _lane(state, ticket_id):
    entry = next((r for r in state["running"] if r["id"] == ticket_id), None)
    return entry and Lane(entry["id"], entry["low"], entry["high"], entry["exclusive"])


@contextlib.asynccontextmanager
async def check_lane(config, cancellation=None, exclusive=False):
    """Hold ports for one check: a block of the range among up to check_parallelism running
    checks on this Mac, or, exclusive, the whole range with nothing else running.

    Waiting checks are served in order. A cancelled comparison stops waiting.
    """
    low, high = loopback_range(config)
    cap = config.check_parallelism
    ticket = {"id": uuid.uuid4().hex, "pid": os.getpid(), "exclusive": exclusive or cap == 1,
              "low": low, "high": high, "cap": cap}

    def enqueue(state):
        state["queue"].append(ticket)

    def leave(state):
        state["queue"] = [t for t in state["queue"] if t["id"] != ticket["id"]]
        state["running"] = [r for r in state["running"] if r["id"] != ticket["id"]]

    await asyncio.to_thread(_registry, enqueue)
    try:
        lane = await asyncio.to_thread(_registry, lambda state: _lane(state, ticket["id"]))
        while lane is None:
            if cancellation and cancellation():
                raise RuntimeError("Comparison cancelled")
            await asyncio.sleep(POLL_SECONDS * random.uniform(.8, 1.2))
            lane = await asyncio.to_thread(_registry, lambda state: _lane(state, ticket["id"]))
        yield lane
    finally:
        await asyncio.shield(asyncio.to_thread(_registry, leave))


def check_environment(config, busy, ports, command, hooks, lane=None):
    """What a check's processes are told about ports (native_sandbox.execute_check).

    With a *lane*, the MCHC_LOOPBACK_PORTS variable reports that lane's sub-range so
    the Python and Node hooks use only ports within the lane.
    """
    if lane is not None:
        low, high = lane.low, lane.high
    else:
        low, high = loopback_range(config)
    env = {"ARENA_PORTS": ",".join(map(str, ports)), "MCHC_LOOPBACK_PORTS": f"{low}-{high}",
           "MCHC_BUSY_PORTS": ",".join(map(str, sorted(p for p in busy if low <= p <= high))),
           "NODE_OPTIONS": f"--require {hooks / 'loopback.js'}"}
    # An app that reads PORT would otherwise move off the port its own tests expect.
    if re.search(r"\$\{?PORT\b", command):
        env["PORT"] = str(ports[0])
    return env


PYTHON_HOOK = '''# Written by the evaluator (arena/loopback.py) for this check's Python processes.
# Port 0 gets a free loopback port from the range the sandbox allows, as the OS would pick one
# on a developer's Mac; a server asked to listen on every interface listens on loopback.
import errno
import os
import random
import socket


def _install():
    span = os.environ.get("MCHC_LOOPBACK_PORTS", "")
    if "-" not in span:
        return
    low, high = (int(part) for part in span.split("-"))
    busy = {int(port) for port in os.environ.get("MCHC_BUSY_PORTS", "").split(",") if port}
    bind = socket.socket.bind

    def loopback_bind(self, address):
        if (self.family not in (socket.AF_INET, socket.AF_INET6) or self.type != socket.SOCK_STREAM
                or not isinstance(address, tuple) or len(address) < 2):
            return bind(self, address)
        host = address[0]
        if host in ("", "0.0.0.0", "::"):
            host = "::1" if self.family == socket.AF_INET6 else "127.0.0.1"
        if address[1] != 0:
            return bind(self, (host, *address[1:]))
        ports = [port for port in range(low, high + 1) if port not in busy]
        random.shuffle(ports)
        for port in ports:
            try:
                return bind(self, (host, port, *address[2:]))
            except OSError as exc:
                if exc.errno not in (errno.EADDRINUSE, errno.EADDRNOTAVAIL):
                    raise
        raise OSError(errno.EADDRINUSE, f"No free loopback port from {low} to {high}")

    socket.socket.bind = loopback_bind


_install()
'''

NODE_HOOK = r'''// Written by the evaluator (arena/loopback.py) for this check's Node processes.
// Port 0 gets a free loopback port from the range the sandbox allows, as the OS would pick one
// on a developer's Mac; a server asked to listen on every interface listens on loopback.
"use strict";
const span = process.env.MCHC_LOOPBACK_PORTS || "";
if (span.includes("-")) {
  const [low, high] = span.split("-").map(Number);
  const busy = new Set((process.env.MCHC_BUSY_PORTS || "").split(",").filter(Boolean).map(Number));
  const given = new Set();
  const pick = () => {
    const free = [];
    for (let port = low; port <= high; port++) if (!busy.has(port) && !given.has(port)) free.push(port);
    const port = free[Math.floor(Math.random() * free.length)];
    given.add(port);
    return port;
  };
  const everywhere = { "": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1" };
  const loopbackHost = (host) => (host === undefined || host === null) ? "127.0.0.1" : (everywhere[host] ?? host);
  const net = require("net");
  const listen = net.Server.prototype.listen;
  net.Server.prototype.listen = function (...args) {
    const first = args[0];
    if (first !== null && typeof first === "object" && !Array.isArray(first) && first.path === undefined
        && first.handle === undefined && first.fd === undefined) {
      const port = first.port === undefined || Number(first.port) === 0 ? pick() : first.port;
      args[0] = { ...first, port, host: loopbackHost(first.host) };
    } else if (first === undefined || typeof first === "function" || typeof first === "number"
               || (typeof first === "string" && /^\d+$/.test(first))) {
      const port = (first === undefined || typeof first === "function" || Number(first) === 0) ? pick() : Number(first);
      const rest = typeof first === "function" ? args : args.slice(1);
      const host = typeof rest[0] === "string" ? rest.shift() : undefined;
      args = [port, loopbackHost(host), ...rest];
    }
    return listen.apply(this, args);
  };
}
'''


def write_hooks(root):
    """The Python and Node hooks a check's processes load, in a folder of their own."""
    hooks = Path(root) / "loopback"
    hooks.mkdir(exist_ok=True)
    for name, text in (("sitecustomize.py", PYTHON_HOOK), ("loopback.js", NODE_HOOK)):
        path = hooks / name
        # Checks running at once load these: replace them whole, and only when they differ.
        if not path.is_file() or path.read_text() != text:
            staged = hooks / f".{name}.{os.getpid()}.{uuid.uuid4().hex}"
            staged.write_text(text)
            os.replace(staged, path)
    return hooks
