# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests: AgentCore InvokeAgentRuntimeCommand timeout is always the AWS maximum
(3600 s) unless command_timeout is explicitly set, regardless of phase.

Covers:
  - Default timeout is 3600 s (AWS max) for develop, clarify, test, repair, fix phases
  - Explicit command_timeout is clamped to 1..3600
  - No phase distinction: test-stage phases and development phases use the same timeout
  - start() limits dict reports command_timeout = 3600 by default
  - launch() passes 3600 to the relay thread by default
"""
import asyncio
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from arena.agentcore_sandbox import (
    AgentCore, _effective_command_timeout, _relay_thread,
)
from arena.bridge import atomic_json
from arena.config import AgentCoreConfig, Config


# ── helpers ──────────────────────────────────────────────────────────────────

def _agentcore_config(**kwargs):
    defaults = dict(transfer_s3_uri="s3://test-bucket/code/")
    defaults.update(kwargs)
    return AgentCoreConfig(**defaults)


def _config(**ac_kwargs):
    ac = _agentcore_config(**ac_kwargs)
    return Config(runtime="agentcore", agentcore=ac)


def _make_root(base: Path, run_id: str) -> Path:
    root = base / run_id
    for d in ("workspace", "bridge/requests", "bridge/answers", "control", "home"):
        (root / d).mkdir(parents=True, exist_ok=True)
    atomic_json(root / "control" / "state.json", {"seq": 0, "signal": None})
    return root


def _make_agentcore(base: Path, **ac_kwargs) -> AgentCore:
    cfg = _config(data_dir=str(base / "data"), **ac_kwargs)
    ac = AgentCore(cfg)
    # Stub out all network clients so no real AWS calls happen.
    s3 = Mock()
    s3.put_object = Mock()
    s3.list_object_versions.return_value = {"Versions": [], "DeleteMarkers": []}
    ac._data_client = lambda: Mock()
    ac._control_client = lambda: Mock()
    ac._s3_client = lambda: s3
    # Pre-populate the boto3 session for check() / STS calls.
    sess = Mock()
    sess.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
    ac._boto_session = sess
    return ac


def _inject_job(ac: AgentCore, run_id: str, phase: str) -> str:
    """Inject a pre-built job dict into ac._jobs and return the container name."""
    name = "arena-" + run_id
    root = Path(ac.config.root) / "runs" / run_id
    for d in ("workspace", "bridge/requests", "bridge/answers", "control", "home"):
        (root / d).mkdir(parents=True, exist_ok=True)
    atomic_json(root / "bridge" / "turn.json", {"turn_key": "turn-001", "phase": phase})
    atomic_json(root / "control" / "state.json", {"seq": 0, "signal": None})
    job = {
        "run": {"id": run_id, "harness": "claude"},
        "root": root,
        "phase": phase,
        "harness": "claude",
        "session_id": "sid-abc",
        "arn": "arn:aws:bedrock-agentcore:us-east-1:123:agent-runtime/x",
        "qualifier": "DEFAULT",
        "jobdir": "/var/tmp/mchc/" + run_id,
        "home_remote": "/var/tmp/mchc/" + run_id + "/home",
        "tools_uri": None,
    }
    ac._jobs[name] = job
    return name


# ── _effective_command_timeout helper ────────────────────────────────────────

class EffectiveCommandTimeoutTests(unittest.TestCase):
    """_effective_command_timeout(cfg) returns the right value for all cases."""

    def test_default_is_3600(self):
        """With no command_timeout set, effective timeout is 3600 (AWS max)."""
        cfg = _agentcore_config()
        self.assertEqual(_effective_command_timeout(cfg), 3600)

    def test_command_timeout_respected(self):
        """command_timeout in config is used directly (within 1..3600)."""
        cfg = _agentcore_config(command_timeout=2000)
        self.assertEqual(_effective_command_timeout(cfg), 2000)

    def test_command_timeout_clamped_to_max(self):
        """command_timeout above 3600 is clamped to 3600."""
        cfg = _agentcore_config(command_timeout=100_000)
        self.assertEqual(_effective_command_timeout(cfg), 3600)

    def test_command_timeout_clamped_to_min(self):
        """command_timeout of 0 is clamped to 1."""
        cfg = _agentcore_config(command_timeout=0)
        self.assertEqual(_effective_command_timeout(cfg), 1)

    def test_command_timeout_negative_clamped_to_min(self):
        """Negative command_timeout is clamped to 1."""
        cfg = _agentcore_config(command_timeout=-100)
        self.assertEqual(_effective_command_timeout(cfg), 1)


# ── start() limits dict ───────────────────────────────────────────────────────

class StartLimitsDictTests(unittest.IsolatedAsyncioTestCase):
    """start() must report command_timeout = 3600 by default for all phases."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def _fake_resolve(self):
        async def _inner(harness):
            return (
                "arn:aws:bedrock-agentcore:us-east-1:123:agent-runtime/x",
                "DEFAULT",
                {"status": "READY", "agentRuntimeArtifact": {},
                 "agentRuntimeVersion": "1",
                 "environmentVariables": {}},
            )
        return _inner

    async def _do_start(self, phase, **ac_kwargs):
        ac = _make_agentcore(self.base, **ac_kwargs)
        ac._resolve_runtime = self._fake_resolve()
        run = {"id": "run-s1", "harness": "claude"}
        root = _make_root(self.base, "run-s1")
        return await ac.start(run, root, phase)

    async def test_develop_phase_default_timeout_3600(self):
        info = await self._do_start("develop")
        self.assertEqual(info["limits"]["command_timeout"], 3600)

    async def test_clarify_phase_default_timeout_3600(self):
        info = await self._do_start("clarify")
        self.assertEqual(info["limits"]["command_timeout"], 3600)

    async def test_test_phase_default_timeout_3600(self):
        info = await self._do_start("test")
        self.assertEqual(info["limits"]["command_timeout"], 3600)

    async def test_repair_phase_default_timeout_3600(self):
        info = await self._do_start("repair")
        self.assertEqual(info["limits"]["command_timeout"], 3600)

    async def test_fix_phase_default_timeout_3600(self):
        info = await self._do_start("fix")
        self.assertEqual(info["limits"]["command_timeout"], 3600)

    async def test_command_timeout_set_respects_all_phases(self):
        """When command_timeout is set, it applies equally to all phases."""
        for phase in ("develop", "clarify", "test", "repair", "fix"):
            with self.subTest(phase=phase):
                info = await self._do_start(phase, command_timeout=2000)
                self.assertEqual(info["limits"]["command_timeout"], 2000,
                                 f"Phase '{phase}' must use command_timeout=2000")

    async def test_no_phase_distinction_between_test_and_dev(self):
        """Test-stage phases must get the same timeout as development phases."""
        dev_info = await self._do_start("develop")
        test_info = await self._do_start("test")
        self.assertEqual(dev_info["limits"]["command_timeout"],
                         test_info["limits"]["command_timeout"],
                         "develop and test phases must have the same command_timeout")


# ── launch() timeout ─────────────────────────────────────────────────────────

class LaunchTimeoutTests(unittest.IsolatedAsyncioTestCase):
    """launch() must pass the correct timeout to the relay thread for all phases."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def _captured_timeout(self, ac, name) -> int:
        """Run launch() with mocked Thread/task and return the captured timeout."""
        captured = []

        class _FakeThread:
            def __init__(self_th, target=None, args=(), daemon=False, name=None):
                # Relay thread: (arn, qualifier, session_id, command, TIMEOUT, loop, remote, client)
                if target is _relay_thread:
                    captured.append(args[4])  # timeout is arg 4

            def start(self_th):
                pass

            def join(self_th, timeout=None):
                pass

        async def _noop_mirror(*args, **kwargs):
            return

        ac._mirror_loop = _noop_mirror

        loop = asyncio.get_event_loop()

        async def _run():
            with patch("arena.agentcore_sandbox.threading.Thread", _FakeThread):
                with patch("asyncio.to_thread", new=AsyncMock(return_value=None)):
                    await ac.launch(name)

        loop.run_until_complete(_run())
        self.assertEqual(len(captured), 1, "Expected exactly one relay Thread call")
        return captured[0]

    def _launch_timeout(self, phase, **ac_kwargs):
        ac = _make_agentcore(self.base, **ac_kwargs)
        name = _inject_job(ac, f"run-{phase}", phase)
        return self._captured_timeout(ac, name)

    def test_develop_phase_uses_3600_by_default(self):
        self.assertEqual(self._launch_timeout("develop"), 3600)

    def test_clarify_phase_uses_3600_by_default(self):
        self.assertEqual(self._launch_timeout("clarify"), 3600)

    def test_test_phase_uses_3600_by_default(self):
        self.assertEqual(self._launch_timeout("test"), 3600)

    def test_repair_phase_uses_3600_by_default(self):
        self.assertEqual(self._launch_timeout("repair"), 3600)

    def test_fix_phase_uses_3600_by_default(self):
        self.assertEqual(self._launch_timeout("fix"), 3600)

    def test_command_timeout_applied_uniformly(self):
        """command_timeout=2000 applies to every phase."""
        for phase in ("develop", "clarify", "test", "repair", "fix"):
            with self.subTest(phase=phase):
                t = self._launch_timeout(phase, command_timeout=2000)
                self.assertEqual(t, 2000,
                                 f"Phase '{phase}' must use command_timeout=2000")

    def test_no_phase_distinction_between_test_and_dev_phases(self):
        """Test-stage phases must get the exact same relay-thread timeout as develop."""
        for phase in ("test", "repair", "fix"):
            with self.subTest(phase=phase):
                dev_t = self._launch_timeout("develop")
                test_t = self._launch_timeout(phase)
                self.assertEqual(dev_t, test_t,
                                 f"develop and {phase} must receive the same timeout")
