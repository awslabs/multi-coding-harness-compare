# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import asyncio
import json
import os
import re
import signal
import sys
from contextlib import suppress
from pathlib import Path


class HarnessTurnError(RuntimeError):
    """A turn failed for a reason the raiser can classify.

    Message wording is a poor terminal/transient signal: a bridge that dropped
    its socket and a bridge that needs a login both read as "unavailable". Set
    `terminal` where the cause is known so a retryable failure is not recorded
    as one that needs a human.
    """

    def __init__(self, message: str, *, terminal: bool):
        super().__init__(message)
        self.terminal = terminal


def emit(type: str, data: dict):
    print(json.dumps({"type": type, "data": data}, default=str), flush=True)


# A string this long made only of base64 characters, without even a line break, is a file
# (an image, a PDF), not text: command output such as `seq` or hashes comes in lines.
_INLINE_FILE_MIN = 64 * 1024
_BASE64 = re.compile(r"[A-Za-z0-9+/=]+")


def without_inline_files(value):
    """value with each inline file replaced by a note of its size.

    A file a harness reads arrives in its native messages as base64, sometimes twice. The
    host reads events one line of at most 8 MiB at a time (native_sandbox, agentcore_sandbox),
    and the transcript has no use for bytes the workspace already holds.
    """
    if isinstance(value, str):
        if len(value) >= _INLINE_FILE_MIN and _BASE64.fullmatch(value):
            return f"<{len(value)} characters of base64 omitted>"
        return value
    if isinstance(value, list):
        return [without_inline_files(item) for item in value]
    if isinstance(value, dict):
        return {key: without_inline_files(item) for key, item in value.items()}
    return value


def session_missing(exc: Exception) -> bool:
    """Does the CLI have no record of the session we asked it to resume?

    A turn killed before it uploads its result never returns HOME, so the session it
    created survives only in a microVM that is gone — while the host still holds the id
    and offers it to the next attempt. There is no context left to preserve, so the
    honest response is to start a new session rather than fail the run forever.
    """
    text = str(exc).lower()
    return any(phrase in text for phrase in
               ("session not found", "thread not found", "no such session", "unknown thread",
                "no rollout found"))


def codex_command(*arguments, executable=None):
    command = [executable or os.environ.get("MCHC_CODEX_CLI", "codex")]
    region = os.environ.get("MCHC_CODEX_REGION")
    if region:
        # The override must name the provider the HOME configuration actually selects, or it
        # silently applies to nothing. Codex ships two: amazon-bedrock (mantle endpoint) and
        # amazon-bedrock-runtime (bedrock-runtime endpoint).
        provider = os.environ.get("MCHC_CODEX_PROVIDER", "amazon-bedrock")
        command += ["-c", f"model_providers.{provider}.aws.region=" + json.dumps(region)]
    return [*command, *arguments]


class RPC:
    """Bidirectional newline JSON RPC; requests never block the reader."""
    def __init__(self, command: list[str], request, notification):
        self.command = command
        self.on_request = request
        self.on_notification = notification
        self.pending = {}
        self.sequence = 0
        self.handlers = set()

    async def start(self):
        self.process = await asyncio.create_subprocess_exec(
            *self.command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=8 * 1024 * 1024, start_new_session=True)
        self.reader = asyncio.create_task(self.read())
        self.stderr = asyncio.create_task(self.read_stderr())
        return self

    async def send(self, value):
        self.process.stdin.write((json.dumps(value) + "\n").encode())
        await self.process.stdin.drain()

    async def call(self, method, params, timeout=None):
        self.sequence += 1
        id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[id] = future
        await self.send({"jsonrpc": "2.0", "id": id, "method": method, "params": params})
        started = asyncio.get_running_loop().time()
        try:
            return await asyncio.wait_for(future, timeout)
        except TimeoutError as exc:
            # asyncio.wait_for raises TimeoutError with no message, so an escaping
            # one reaches the operator as the single word "TimeoutError" — the method
            # that stalled, the ceiling it hit, and whether the CLI is still alive all
            # have to be named here or they are lost.
            # A CLI that died is reported by read()'s EOF handler instead, so state
            # the liveness rather than leaving the reader to guess which happened.
            elapsed = asyncio.get_running_loop().time() - started
            alive = self.process.returncode is None
            raise HarnessTurnError(
                f"Native {method} did not answer within {timeout}s (waited {elapsed:.1f}s); "
                + ("the CLI is still running, so it is slow to start rather than broken"
                   if alive else f"the CLI had exited {self.process.returncode}"),
                terminal=False) from exc
        finally:
            self.pending.pop(id, None)

    async def notify(self, method, params=None):
        await self.send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def reply(self, msg):
        try:
            result = await self.on_request(msg["method"], msg.get("params", {}))
            await self.send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        except Exception as exc:
            await self.send({"jsonrpc": "2.0", "id": msg["id"],
                             "error": {"code": -32601, "message": str(exc)}})

    async def read(self):
        try:
            while line := await self.process.stdout.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    emit("diagnostic", {"text": line.decode(errors="replace")})
                    continue
                if "method" in msg:
                    if "id" in msg:
                        task = asyncio.create_task(self.reply(msg))
                        self.handlers.add(task)
                        task.add_done_callback(self.handlers.discard)
                    else:
                        await self.on_notification(msg["method"], msg.get("params", {}))
                elif msg.get("id") in self.pending:
                    future = self.pending[msg["id"]]
                    if not future.done():
                        if "error" in msg:
                            future.set_exception(RuntimeError(json.dumps(msg["error"])))
                        else:
                            future.set_result(msg.get("result", {}))
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("Native protocol stream closed"))

    async def read_stderr(self):
        while line := await self.process.stderr.readline():
            emit("diagnostic", {"text": line.decode(errors="replace").rstrip()})

    async def close(self):
        for task in self.handlers:
            task.cancel()
        # MCP/tool subprocesses can inherit protocol pipes after the native CLI
        # exits. Terminate this private process group, then bound pipe draining.
        with suppress(ProcessLookupError):
            os.killpg(self.process.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(self.process.wait(), 3)
        except TimeoutError:
            with suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)
            with suppress(TimeoutError):
                await asyncio.wait_for(self.process.wait(), 3)
        self.reader.cancel()
        self.stderr.cancel()
        await asyncio.gather(self.reader, self.stderr, return_exceptions=True)


async def version(*command, timeout=None):
    p = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except TimeoutError as exc:
        # Paging a few hundred megabytes of CLI off a cold overlay is measured in
        # seconds, so this can be slow; unbounded it would hold the turn until the
        # remote command ceiling fired with nothing to show for it.
        with suppress(ProcessLookupError):
            p.kill()
        raise HarnessTurnError(
            f"{command[0]} did not report its version within {timeout}s", terminal=False) from exc
    if p.returncode:
        raise RuntimeError((err or out).decode(errors="replace"))
    return out.decode(errors="replace").strip()


def _bridge_environment():
    # Codex intentionally filters inherited MCP environment keys, so anything the bridge
    # needs must be named explicitly. Locally `mcp` sits in the interpreter's own
    # site-packages, but on AgentCore it is vendored on PYTHONPATH; without it the server
    # dies on import and the harness sees "connection closed: initialize response".
    env = {"ARENA_BRIDGE": os.environ.get("ARENA_BRIDGE", "/bridge"), "PYTHONUNBUFFERED": "1"}
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONNOUSERSITE"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


BRIDGE_SERVER = {"command": sys.executable,
                 "args": [str(Path(__file__).resolve().parent.parent / "bridge.py")],
                 "env": _bridge_environment()}


# ── Plugin MCP server translation ─────────────────────────────────────────────
# Claude Code loads a plugin's .mcp.json itself; for the other harnesses the adapter
# translates it. Variables expand from this sandbox's environment, except the run's
# forwarded credentials (Copilot hides them from its MCP servers too) and AWS's.


def _hidden(name: str, hidden) -> bool:
    return name in hidden or name.startswith("AWS_")


def _expand_plugin_vars_str(s: str, path: str, data: str, hidden=()) -> tuple[str, str | None]:
    """Expand ${CLAUDE_PLUGIN_ROOT}, ${CLAUDE_PLUGIN_DATA}, ${VAR} and ${VAR:-default} in *s*.

    Returns (expanded, None), or ("", why) for a variable that is unset without a default or
    that plugins are not given.
    """
    parts: list[str] = []
    pos = 0
    for m in re.finditer(r'\$\{([^}]+)\}', s):
        parts.append(s[pos:m.start()])
        expr = m.group(1)
        var, _, default = expr.partition(":-")
        if expr == 'CLAUDE_PLUGIN_ROOT':
            parts.append(path)
        elif expr == 'CLAUDE_PLUGIN_DATA':
            parts.append(data)
        elif _hidden(var, hidden):
            return '', f"{var} is a credential plugins are not given"
        elif ':-' in expr:
            parts.append(os.environ.get(var, default))
        else:
            val = os.environ.get(expr)
            if val is None:
                return '', f"{expr} is not set"
            parts.append(val)
        pos = m.end()
    parts.append(s[pos:])
    return ''.join(parts), None


def expand_plugin_vars(value, path: str, data: str, hidden=()) -> tuple[object, str | None]:
    """Expand plugin variables throughout *value* (str, list or dict; other scalars as they are).

    Returns (expanded, None), or (None, why) when any variable cannot be expanded.
    """
    if isinstance(value, str):
        result, miss = _expand_plugin_vars_str(value, path, data, hidden)
        return (result, None) if miss is None else (None, miss)
    if isinstance(value, list):
        out = []
        for item in value:
            expanded, miss = expand_plugin_vars(item, path, data, hidden)
            if miss is not None:
                return None, miss
            out.append(expanded)
        return out, None
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            expanded, miss = expand_plugin_vars(v, path, data, hidden)
            if miss is not None:
                return None, miss
            out[k] = expanded
        return out, None
    return value, None


def _server_kind(server: dict) -> str:
    """Classify a Claude-form MCP server entry: 'stdio', 'http', 'sse', or 'unknown'."""
    if server.get("command"):
        return "stdio"
    t = server.get("type", "")
    if t in ("http", "streamable-http"):
        return "http"
    if t == "sse":
        return "sse"
    return "unknown"


def plugin_mcp_to_codex(server: dict, path: str, data: str, hidden=()
                        ) -> tuple[dict | None, str | None]:
    """Translate one Claude-form MCP server entry to Codex form.

    Returns ``(translated, None)`` on success or ``(None, reason)`` on failure.
    Codex stdio: ``{command, args?, env?, cwd?}`` (no ``type`` key).
    Codex HTTP: ``{url, http_headers?}`` (no ``type`` key).
    SSE is not supported by Codex.
    """
    expanded, miss = expand_plugin_vars(server, path, data, hidden)
    if miss is not None:
        return None, miss
    if not isinstance(expanded, dict):
        return None, "server is not a dict after expansion"
    kind = _server_kind(expanded)
    if kind == "stdio":
        result: dict = {"command": expanded["command"]}
        if "args" in expanded:
            result["args"] = expanded["args"]
        if "env" in expanded:
            result["env"] = expanded["env"]
        if "cwd" in expanded:
            result["cwd"] = expanded["cwd"]
        return result, None
    if kind == "http":
        result = {"url": expanded["url"]}
        headers = expanded.get("http_headers") or expanded.get("headers")
        if headers:
            result["http_headers"] = headers
        return result, None
    if kind == "sse":
        return None, "SSE servers are not supported by Codex"
    return None, f"unsupported server type for Codex: {expanded.get('type')!r}"


def plugin_mcp_to_kiro(server: dict, path: str, data: str, hidden=()
                       ) -> tuple[dict | None, str | None]:
    """Translate one Claude-form MCP server entry to Kiro ACP form.

    Returns ``(translated, None)`` on success or ``(None, reason)`` on failure.
    Kiro stdio: ``{command, args, env:[{name,value}]}`` (name supplied by caller).
    Kiro HTTP/SSE: ``{type, url, headers:[{name,value}]}`` (name supplied by caller).
    """
    expanded, miss = expand_plugin_vars(server, path, data, hidden)
    if miss is not None:
        return None, miss
    if not isinstance(expanded, dict):
        return None, "server is not a dict after expansion"
    kind = _server_kind(expanded)
    if kind == "stdio":
        env_dict = expanded.get("env") or {}
        env_list = [{"name": k, "value": v} for k, v in env_dict.items()]
        # ACP requires both arrays, empty or not.
        return {"command": expanded["command"], "args": expanded.get("args") or [], "env": env_list}, None
    if kind in ("http", "sse"):
        url = expanded.get("url", "")
        headers_raw = expanded.get("headers") or expanded.get("http_headers") or {}
        headers_list = [{"name": k, "value": v} for k, v in headers_raw.items()]
        t = "sse" if kind == "sse" else "http"
        return {"type": t, "url": url, "headers": headers_list}, None
    return None, f"unsupported server type for Kiro: {expanded.get('type')!r}"


def plugin_mcp_to_copilot(server: dict, path: str, data: str, hidden=()
                          ) -> tuple[dict | None, str | None]:
    """Translate one Claude-form MCP server entry to Copilot ACP form.

    Returns ``(translated, None)`` on success or ``(None, reason)`` on failure.
    Copilot stdio: ``{type:"local", command, args, env, tools:["*"]}``.
    Copilot HTTP/SSE: ``{type, url, headers, tools:["*"]}``.
    """
    expanded, miss = expand_plugin_vars(server, path, data, hidden)
    if miss is not None:
        return None, miss
    if not isinstance(expanded, dict):
        return None, "server is not a dict after expansion"
    kind = _server_kind(expanded)
    if kind == "stdio":
        result: dict = {"type": "local", "command": expanded["command"], "tools": ["*"]}
        if "args" in expanded:
            result["args"] = expanded["args"]
        if "env" in expanded:
            result["env"] = expanded["env"]
        return result, None
    if kind in ("http", "sse"):
        url = expanded.get("url", "")
        headers = expanded.get("headers") or expanded.get("http_headers") or {}
        t = "sse" if kind == "sse" else "http"
        return {"type": t, "url": url, "headers": headers, "tools": ["*"]}, None
    return None, f"unsupported server type for Copilot: {expanded.get('type')!r}"


def resolve_plugin_server_name(server_name: str, plugin_name: str, taken: set[str]) -> str:
    """The plugin server's own name, or "<plugin>-<server>" when *taken* has it; recorded in *taken*."""
    name, number = server_name, 1
    while name in taken:
        number += 1
        name = f"{plugin_name}-{server_name}" + (f"-{number}" if number > 2 else "")
    taken.add(name)
    return name


def plugin_mcp_servers(plugins: list[dict], translate, taken: set[str], harness: str,
                       hidden=()) -> dict:
    """Every turn plugin's MCP servers in one harness's form, named clear of *taken*.

    *translate* is one of the plugin_mcp_to_* functions; *hidden* names the run's forwarded
    credentials. A server it cannot express is left out, with a diagnostic naming the plugin,
    the server and why.
    """
    servers = {}
    for plugin in plugins or []:
        for name, server in (plugin.get("mcp_servers") or {}).items():
            translated, error = translate(server, plugin["path"], plugin["data"], hidden)
            if error:
                emit("diagnostic", {"text": f"Plugin {plugin['name']!r} MCP server {name!r} is not "
                                            f"available to {harness}: {error}"})
                continue
            servers[resolve_plugin_server_name(name, plugin["name"], taken)] = translated
    return servers
