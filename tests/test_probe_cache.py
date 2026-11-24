# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for agentcore-probe result caching (--reuse-seconds)."""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


def _make_config(tmp_dir: str):
    """Minimal Config-like object pointing at a temp data directory."""
    from arena.config import AgentCoreConfig, Config
    ac = AgentCoreConfig(
        transfer_s3_uri="s3://test-bucket/prefix/",
        region="us-east-1",
    )
    return Config(runtime="agentcore", agentcore=ac, data_dir=tmp_dir)


def _ok_probe_result():
    return {
        "region": "us-east-1",
        "account": "123456789012",
        "configured": {"job_root": "/var/tmp/mchc", "cache_root": "/mnt/workspace/cache",
                       "workspace_mount": "/mnt/workspace"},
        "runtimes": {"claude": {"job_root_writable": True, "writable_paths": ["/var/tmp/mchc"]}},
        "ok": True,
    }


class ProbeCacheKeyTests(unittest.TestCase):
    """Unit tests for _probe_cache_key()."""

    def _make_ac(self, tmp_dir):
        from arena.agentcore_sandbox import AgentCore
        return AgentCore(_make_config(tmp_dir))

    def test_key_is_hex_string(self):
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            key = ac._probe_cache_key(None)
        self.assertRegex(key, r'^[0-9a-f]{64}$')

    def test_key_stable_when_nothing_changes(self):
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            self.assertEqual(ac._probe_cache_key(None), ac._probe_cache_key(None))

    def test_key_changes_when_runtimes_file_changes(self):
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            key1 = ac._probe_cache_key(None)
            (Path(d) / "agentcore-runtimes.json").write_text('{"claude": {"arn": "x"}}')
            key2 = ac._probe_cache_key(None)
        self.assertNotEqual(key1, key2)

    def test_key_changes_when_harness_list_changes(self):
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            key1 = ac._probe_cache_key(["claude", "codex"])
            key2 = ac._probe_cache_key(["claude", "codex", "kiro"])
        self.assertNotEqual(key1, key2)


class ProbeCacheLoadSaveTests(unittest.TestCase):
    """Unit tests for _load_probe_cache() and _save_probe_cache()."""

    def _make_ac(self, tmp_dir):
        from arena.agentcore_sandbox import AgentCore
        return AgentCore(_make_config(tmp_dir))

    def test_save_then_load_returns_result(self):
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            result = _ok_probe_result()
            ac._save_probe_cache(None, result)
            loaded = ac._load_probe_cache(None, 3600)
        self.assertEqual(loaded["result"], result)

    def test_load_returns_none_when_no_cache_file(self):
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            self.assertIsNone(ac._load_probe_cache(None, 3600))

    def test_load_returns_none_when_expired(self):
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            result = _ok_probe_result()
            # Write cache with a timestamp far in the past
            cache_file = Path(d) / "agentcore-probe.json"
            cache_file.write_text(json.dumps({
                "key": ac._probe_cache_key(None),
                "checked_at": time.time() - 7200,
                "result": result,
            }))
            loaded = ac._load_probe_cache(None, 3600)
        self.assertIsNone(loaded)

    def test_load_returns_none_when_key_changed(self):
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            result = _ok_probe_result()
            ac._save_probe_cache(None, result)
            # Now change the runtimes file so the key is different
            (Path(d) / "agentcore-runtimes.json").write_text('{"new": "data"}')
            loaded = ac._load_probe_cache(None, 3600)
        self.assertIsNone(loaded)

    def test_load_returns_none_on_corrupt_cache(self):
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            (Path(d) / "agentcore-probe.json").write_text("not json")
            self.assertIsNone(ac._load_probe_cache(None, 3600))


class ProbeReuseBehaviorTests(unittest.TestCase):
    """Integration tests for probe() with reuse_seconds."""

    def _make_ac(self, tmp_dir):
        from arena.agentcore_sandbox import AgentCore
        return AgentCore(_make_config(tmp_dir))

    def _run(self, coro):
        return asyncio.run(coro)

    def test_default_zero_never_reuses(self):
        """reuse_seconds=0 (default) always calls probe even if cache is fresh."""
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            # Seed a fresh cache
            result = _ok_probe_result()
            ac._save_probe_cache(None, result)
            # probe() with reuse_seconds=0 must call check(), not return cached value
            check_called = []
            async def _probe_it():
                with patch.object(ac, "check", new=AsyncMock(side_effect=RuntimeError("no runtimes"))):
                    return await ac.probe(reuse_seconds=0)
            out = self._run(_probe_it())
        # Should have tried check() and got the error, not the cached ok result
        self.assertFalse(out.get("ok"))

    def test_fresh_cache_reuses_result(self):
        """A fresh, key-matched cache is returned immediately without calling check()."""
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            cached = _ok_probe_result()
            ac._save_probe_cache(None, cached)
            check_calls = []
            async def _probe_it():
                with patch.object(ac, "check", new=AsyncMock(side_effect=AssertionError("check() must not be called"))):
                    return await ac.probe(reuse_seconds=3600)
            out = self._run(_probe_it())
        self.assertTrue(out.get("reused"))
        self.assertEqual(out.get("ok"), cached["ok"])

    def test_expired_cache_calls_check(self):
        """An expired cache is ignored and check() is called."""
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            result = _ok_probe_result()
            # Write an expired cache entry
            cache_file = Path(d) / "agentcore-probe.json"
            cache_file.write_text(json.dumps({
                "key": ac._probe_cache_key(None),
                "checked_at": time.time() - 7200,
                "result": result,
            }))
            async def _probe_it():
                with patch.object(ac, "check", new=AsyncMock(side_effect=RuntimeError("expired test"))):
                    return await ac.probe(reuse_seconds=3600)
            out = self._run(_probe_it())
        self.assertFalse(out.get("ok"))
        self.assertNotIn("reused", out)

    def test_changed_runtimes_file_invalidates_cache(self):
        """Rewriting agentcore-runtimes.json (as a deploy does) invalidates the cache."""
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            cached = _ok_probe_result()
            ac._save_probe_cache(None, cached)
            # Simulate a deploy rewriting the runtimes file
            (Path(d) / "agentcore-runtimes.json").write_text('{"claude": {"arn": "new-arn"}}')
            async def _probe_it():
                with patch.object(ac, "check", new=AsyncMock(side_effect=RuntimeError("after deploy"))):
                    return await ac.probe(reuse_seconds=3600)
            out = self._run(_probe_it())
        self.assertFalse(out.get("ok"))
        self.assertNotIn("reused", out)

    def test_failed_result_not_cached(self):
        """A probe result with ok=False must not be written to the cache."""
        fail_result = {**_ok_probe_result(), "ok": False}
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            # Patch probe internals so the result is a failure
            async def _probe_it():
                with patch.object(ac, "check", new=AsyncMock(side_effect=RuntimeError("fail"))):
                    return await ac.probe(reuse_seconds=3600)
            self._run(_probe_it())
            cache_file = Path(d) / "agentcore-probe.json"
        self.assertFalse(cache_file.exists(), "failed probe must not write a cache entry")

    def test_reused_output_reports_when_the_probe_ran(self):
        """Reused output carries reused=True and the time of the probe it reuses."""
        with tempfile.TemporaryDirectory() as d:
            ac = self._make_ac(d)
            ac._save_probe_cache(None, _ok_probe_result())
            cache_file = Path(d) / "agentcore-probe.json"
            saved = json.loads(cache_file.read_text())
            saved["checked_at"] = time.time() - 3000
            cache_file.write_text(json.dumps(saved))
            async def _probe_it():
                with patch.object(ac, "check", new=AsyncMock(side_effect=AssertionError("must not call"))):
                    return await ac.probe(reuse_seconds=3600)
            out = self._run(_probe_it())
        self.assertTrue(out.get("reused"))
        self.assertEqual(out["checked_at"], saved["checked_at"])


if __name__ == "__main__":
    unittest.main()
