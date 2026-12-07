# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the plugins feature: Submission validation, /api/system default,
service.create() with manifests, and store cleanup on failure."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from arena.api import create_app
from arena.auth import access_token
from arena.config import Config
from arena.plugins import MAX_SOURCES, PluginError, plugin_store
from arena.service import Service


# ── helpers ───────────────────────────────────────────────────────────────────

def _client_and_service(tmp_path):
    """Return a (TestClient, Service) pair that share one Config."""
    from fastapi.testclient import TestClient
    config = Config(data_dir=str(tmp_path / "data"), artifact_s3_uri=None)
    with patch("arena.api.load_config", return_value=config):
        app = create_app()
    token = access_token(config.root)
    client = TestClient(app, base_url="http://127.0.0.1",
                        headers={"Authorization": "Bearer " + token})
    client.__enter__()
    return client, Service(config)


def _stub_manifest(name="test-plugin"):
    return {"name": name,
            "description": f"{name} description",
            "version": None,
            "source": {"text": f"owner/{name}", "url": f"https://github.com/owner/{name}",
                       "ref": None, "commit": "a" * 40, "path": "", "marketplace": None},
            "skills": [], "mcp_servers": {}, "commands": [], "agents": [],
            "hooks": False, "size_bytes": 100}


# ── 1: /api/system exposes configured default plugins ─────────────────────────

class SystemPluginsDefaultTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_system_plugins_empty_by_default(self):
        from fastapi.testclient import TestClient
        tmp = Path(self._tmp.name)
        config = Config(data_dir=str(tmp / "data"), artifact_s3_uri=None)
        with patch("arena.api.load_config", return_value=config):
            app = create_app()
        with TestClient(app, base_url="http://127.0.0.1",
                        headers={"Authorization": "Bearer " + access_token(config.root)}) as c:
            resp = c.get("/api/system")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("plugins", data)
        self.assertEqual(data["plugins"], [])

    def test_system_plugins_reflects_config(self):
        from fastapi.testclient import TestClient
        tmp = Path(self._tmp.name)
        config = Config(data_dir=str(tmp / "data"), artifact_s3_uri=None,
                        plugins=["owner/repo", "https://github.com/x/y"])
        with patch("arena.api.load_config", return_value=config):
            app = create_app()
        with TestClient(app, base_url="http://127.0.0.1",
                        headers={"Authorization": "Bearer " + access_token(config.root)}) as c:
            resp = c.get("/api/system")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["plugins"], ["owner/repo", "https://github.com/x/y"])


# ── 2: Submission.plugins field validation ────────────────────────────────────

class SubmissionPluginsValidationTests(unittest.TestCase):
    """parse_sources is called in the validator; PluginError → 422."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._client, self._service = _client_and_service(Path(self._tmp.name))

    def tearDown(self):
        self._client.__exit__(None, None, None)

    def _post(self, plugins):
        body = {"prompt": "Build something", "participants": [{"harness": "codex"}],
                "plugins": plugins}
        with patch("arena.service.resolve_plugins",
                   return_value=[_stub_manifest()]), \
             patch("arena.plugins.parse_sources", return_value=[]):
            return self._client.post("/api/comparisons", json=body)

    def test_none_is_accepted_uses_config_default(self):
        body = {"prompt": "Build something", "participants": [{"harness": "codex"}]}
        with patch("arena.service.resolve_plugins", return_value=[_stub_manifest()]):
            resp = self._client.post("/api/comparisons", json=body)
        # plugins=None in the body → uses config default (empty list); submission succeeds.
        self.assertIn(resp.status_code, (200, 201))

    def test_empty_list_accepted(self):
        resp = self._post([])
        self.assertIn(resp.status_code, (200, 201))

    def test_valid_lines_accepted(self):
        resp = self._post(["owner/repo"])
        self.assertIn(resp.status_code, (200, 201))

    def test_too_many_lines_rejected_422(self):
        lines = [f"owner/repo{i}" for i in range(MAX_SOURCES + 1)]
        # parse_sources raises NotImplementedError for now; too-many check is before parse_sources
        with patch("arena.service.resolve_plugins", return_value=[]):
            resp = self._client.post("/api/comparisons",
                                     json={"prompt": "x",
                                           "participants": [{"harness": "codex"}],
                                           "plugins": lines})
        self.assertEqual(resp.status_code, 422)

    def test_plugin_error_from_parse_sources_gives_422(self):
        with patch("arena.plugins.parse_sources",
                   side_effect=PluginError("bad source")), \
             patch("arena.service.resolve_plugins", return_value=[]):
            resp = self._client.post("/api/comparisons",
                                     json={"prompt": "x",
                                           "participants": [{"harness": "codex"}],
                                           "plugins": ["not-a-valid-source!!"]})
        self.assertEqual(resp.status_code, 422)

    def test_line_too_long_rejected_422(self):
        long_line = "a" * 2049
        with patch("arena.service.resolve_plugins", return_value=[]):
            resp = self._client.post("/api/comparisons",
                                     json={"prompt": "x",
                                           "participants": [{"harness": "codex"}],
                                           "plugins": [long_line]})
        self.assertEqual(resp.status_code, 422)

    def test_non_string_line_rejected_422(self):
        with patch("arena.service.resolve_plugins", return_value=[]):
            resp = self._client.post("/api/comparisons",
                                     json={"prompt": "x",
                                           "participants": [{"harness": "codex"}],
                                           "plugins": [123]})
        self.assertEqual(resp.status_code, 422)


# ── 3: service.create() stores manifests on comparison and runs ───────────────

class ServicePluginsStorageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = Config(data_dir=str(Path(self._tmp.name) / "data"),
                             artifact_s3_uri=None)
        self.service = Service(self.config)

    def test_manifests_stored_on_comparison_and_runs(self):
        manifests = [_stub_manifest("plugin-a"), _stub_manifest("plugin-b")]
        with patch("arena.service.resolve_plugins", return_value=manifests):
            comparison = self.service.create("Build a tool",
                                             harnesses=["codex"],
                                             plugins=["owner/plugin-a", "owner/plugin-b"])
        self.assertEqual(comparison["plugins"], manifests)
        # Every run record also carries the manifests.
        for run in comparison["runs"]:
            self.assertEqual(run["plugins"], manifests)

    def test_no_plugins_stores_empty_list(self):
        with patch("arena.service.resolve_plugins", return_value=[]):
            comparison = self.service.create("Build a tool",
                                             harnesses=["codex"],
                                             plugins=[])
        self.assertEqual(comparison["plugins"], [])
        for run in comparison["runs"]:
            self.assertEqual(run["plugins"], [])

    def test_plugins_none_uses_config_default(self):
        config = Config(data_dir=str(Path(self._tmp.name) / "data2"),
                        artifact_s3_uri=None,
                        plugins=["owner/default-plugin"])
        service = Service(config)
        manifests = [_stub_manifest("default-plugin")]
        with patch("arena.service.resolve_plugins", return_value=manifests) as mock_resolve:
            comparison = service.create("Build a tool", harnesses=["codex"], plugins=None)
        # resolve_plugins was called with the config default lines.
        mock_resolve.assert_called_once()
        called_lines = mock_resolve.call_args[0][0]
        self.assertEqual(called_lines, ["owner/default-plugin"])
        self.assertEqual(comparison["plugins"], manifests)

    def test_submitted_event_includes_plugin_names_and_commits(self):
        manifests = [_stub_manifest("plugin-x")]
        with patch("arena.service.resolve_plugins", return_value=manifests):
            comparison = self.service.create("Build a tool",
                                             harnesses=["codex"],
                                             plugins=["owner/plugin-x"])
        events = self.service.store.events(comparison["id"])
        submitted = next(e for e in events if e["type"] == "submitted")
        self.assertIn("plugins", submitted["data"])
        plugin_entries = submitted["data"]["plugins"]
        self.assertEqual(len(plugin_entries), 1)
        self.assertEqual(plugin_entries[0]["name"], "plugin-x")
        self.assertEqual(plugin_entries[0]["commit"], "a" * 40)


# ── 4: store cleanup when resolve_plugins fails ───────────────────────────────

class PluginStoreCleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = Config(data_dir=str(Path(self._tmp.name) / "data"),
                             artifact_s3_uri=None)
        self.service = Service(self.config)

    def test_plugin_error_raises_value_error_with_message(self):
        with patch("arena.service.resolve_plugins",
                   side_effect=PluginError("bad git URL: network")):
            with pytest.raises(ValueError, match="bad git URL: network"):
                self.service.create("Build a tool", harnesses=["codex"],
                                    plugins=["badurl"])

    def test_plugin_store_dir_removed_on_resolve_failure(self):
        """resolve_plugins leaves nothing in the plugin store on failure."""
        captured_store = []

        def _failing_resolve(lines, store, **_kwargs):
            # Simulate partial write.
            store.mkdir(parents=True, exist_ok=True)
            (store / "partial-plugin").mkdir()
            captured_store.append(store)
            raise PluginError("simulated failure")

        with patch("arena.service.resolve_plugins", side_effect=_failing_resolve):
            with pytest.raises(ValueError):
                self.service.create("Build a tool", harnesses=["codex"],
                                    plugins=["owner/x"])

        # The partially-written store, and the new comparison's folder, were cleaned up.
        self.assertEqual(len(captured_store), 1)
        self.assertFalse(captured_store[0].parent.exists())

    def test_plugins_fetched_for_a_comparison_that_was_not_created_are_removed(self):
        stores = []

        def resolve(lines, store, **_):
            (store / "test-plugin").mkdir(parents=True)
            stores.append(store)
            return [_stub_manifest()]
        with patch("arena.service.resolve_plugins", side_effect=resolve), \
                patch.object(Service, "_create_comparison", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                self.service.create("Build a tool", harnesses=["codex"], plugins=["owner/x"])
        self.assertFalse(stores[0].exists())


if __name__ == "__main__":
    unittest.main()
