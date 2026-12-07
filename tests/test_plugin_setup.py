# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for plugin_setup.py and plugin MCP translations in common.py.

No network, no model calls, no AWS.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from arena.adapters.common import (
    expand_plugin_vars,
    plugin_mcp_to_codex,
    plugin_mcp_to_copilot,
    plugin_mcp_to_kiro,
    resolve_plugin_server_name,
)
from arena.plugin_setup import install_into_home, turn_plugins


# ── helpers ───────────────────────────────────────────────────────────────────

def _make_plugin(tmp: Path, name: str, *, skills=None, commands=None,
                 agents=None, hooks=False, mcp_servers=None) -> dict:
    """Create a minimal plugin directory and return its manifest."""
    plugin_dir = tmp / "plugins" / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / ".claude-plugin").mkdir(exist_ok=True)
    (plugin_dir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": name, "description": f"{name} description", "version": "1.0.0"}))
    skill_manifests = []
    for skill in (skills or []):
        skill_dir = plugin_dir / skill["path"]
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(f"# {skill['name']}\n")
        skill_manifests.append({"name": skill["name"], "description": "", "path": skill["path"]})
    return {
        "name": name,
        "description": f"{name} description",
        "version": "1.0.0",
        "source": {"text": f"github.com/test/{name}", "url": f"https://github.com/test/{name}",
                   "ref": None, "commit": "abc123def456" * 3 + "abc1",
                   "path": "", "marketplace": None},
        "skills": skill_manifests,
        "mcp_servers": mcp_servers or {},
        "commands": commands or [],
        "agents": agents or [],
        "hooks": hooks,
        "size_bytes": 1234,
    }


def _store_path(tmp: Path) -> Path:
    return tmp / "plugins"


# ── install_into_home ─────────────────────────────────────────────────────────

class InstallIntoHomeTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.home = self.root / "run-home"
        self.home.mkdir()
        self.store = _store_path(self.root)

    def test_no_plugins_returns_empty_report(self):
        report = install_into_home("claude", [], self.store, self.home)
        self.assertEqual(report, {"plugins": []})

    def test_plugin_dir_copied_to_mchc_plugins(self):
        manifest = _make_plugin(self.root, "my-plugin")
        install_into_home("claude", [manifest], self.store, self.home)
        self.assertTrue((self.home / ".mchc" / "plugins" / "my-plugin").is_dir())

    def test_plugin_data_dir_created(self):
        manifest = _make_plugin(self.root, "my-plugin")
        install_into_home("claude", [manifest], self.store, self.home)
        self.assertTrue((self.home / ".mchc" / "plugin-data" / "my-plugin").is_dir())

    def test_idempotent_second_call_does_not_re_copy(self):
        manifest = _make_plugin(self.root, "my-plugin")
        install_into_home("claude", [manifest], self.store, self.home)
        # Write a sentinel to the installed dir to detect re-copy.
        sentinel = self.home / ".mchc" / "plugins" / "my-plugin" / "_sentinel"
        sentinel.write_text("keep me")
        install_into_home("claude", [manifest], self.store, self.home)
        self.assertTrue(sentinel.exists(), "idempotent call must not re-copy the plugin dir")

    def test_missing_plugin_source_raises_clearly(self):
        with self.assertRaises(FileNotFoundError) as ctx:
            install_into_home("claude", [{"name": "ghost", "source": {}, "skills": [],
                                          "commands": [], "agents": [], "hooks": False,
                                          "mcp_servers": {}, "size_bytes": 0}],
                              self.store, self.home)
        self.assertIn("ghost", str(ctx.exception))

    def test_claude_skills_listed_as_applied(self):
        manifest = _make_plugin(self.root, "myplug",
                                skills=[{"name": "my-skill", "path": "skills/my-skill"}])
        report = install_into_home("claude", [manifest], self.store, self.home)
        applied = report["plugins"][0]["applied"]
        self.assertIn("skill:my-skill", applied)

    def test_codex_skills_copied_into_agents_skills(self):
        manifest = _make_plugin(self.root, "myplug",
                                skills=[{"name": "my-skill", "path": "skills/my-skill"}])
        install_into_home("codex", [manifest], self.store, self.home)
        self.assertTrue((self.home / ".agents" / "skills" / "my-skill").is_dir())

    def test_kiro_skills_copied_into_kiro_skills(self):
        manifest = _make_plugin(self.root, "myplug",
                                skills=[{"name": "k-skill", "path": "skills/k-skill"}])
        install_into_home("kiro", [manifest], self.store, self.home)
        self.assertTrue((self.home / ".kiro" / "skills" / "k-skill").is_dir())

    def test_copilot_skills_copied_into_copilot_skills(self):
        manifest = _make_plugin(self.root, "myplug",
                                skills=[{"name": "c-skill", "path": "skills/c-skill"}])
        install_into_home("copilot", [manifest], self.store, self.home)
        self.assertTrue((self.home / ".copilot" / "skills" / "c-skill").is_dir())

    def test_skill_collision_reported_and_first_wins(self):
        # Pre-install a skill under the same name.
        pre = self.home / ".agents" / "skills" / "shared-skill"
        pre.mkdir(parents=True)
        (pre / "SKILL.md").write_text("pre-existing")
        manifest = _make_plugin(self.root, "myplug",
                                skills=[{"name": "shared-skill", "path": "skills/shared-skill"}])
        report = install_into_home("codex", [manifest], self.store, self.home)
        skipped_items = [s["item"] for s in report["plugins"][0]["skipped"]]
        self.assertIn("skill:shared-skill", skipped_items)
        # Pre-existing content must be preserved.
        self.assertEqual((pre / "SKILL.md").read_text(), "pre-existing")

    def test_commands_agents_hooks_skipped_for_non_claude(self):
        manifest = _make_plugin(self.root, "myplug",
                                commands=["commands/cmd.md"],
                                agents=["agents/agent.md"],
                                hooks=True)
        report = install_into_home("codex", [manifest], self.store, self.home)
        reasons = {s["reason"] for s in report["plugins"][0]["skipped"]}
        self.assertTrue(all("Claude Code only" in r for r in reasons))

    def test_commands_agents_hooks_applied_for_claude(self):
        manifest = _make_plugin(self.root, "myplug",
                                commands=["commands/cmd.md"],
                                agents=["agents/agent.md"],
                                hooks=True)
        report = install_into_home("claude", [manifest], self.store, self.home)
        applied = report["plugins"][0]["applied"]
        self.assertIn("command:commands/cmd.md", applied)
        self.assertIn("agent:agents/agent.md", applied)
        self.assertIn("hooks", applied)

    def test_codex_inherit_host_setup_skips_skills(self):
        manifest = _make_plugin(self.root, "myplug",
                                skills=[{"name": "my-skill", "path": "skills/my-skill"}])
        report = install_into_home("codex", [manifest], self.store, self.home,
                                   inherit_host_setup=True)
        skipped_items = [s["item"] for s in report["plugins"][0]["skipped"]]
        self.assertIn("skill:my-skill", skipped_items)
        # Skill must NOT be installed when in inherit mode.
        self.assertFalse((self.home / ".agents" / "skills" / "my-skill").exists())

    def test_symlink_in_destination_is_refused(self):
        # Create a symlink at the plugin destination path.
        mchc_plugins = self.home / ".mchc" / "plugins"
        mchc_plugins.mkdir(parents=True, exist_ok=True)
        outside = self.root / "outside-dir"
        outside.mkdir()
        link = mchc_plugins / "evil-plugin"
        link.symlink_to(outside)
        manifest = _make_plugin(self.root, "evil-plugin")
        with self.assertRaises(ValueError) as ctx:
            install_into_home("claude", [manifest], self.store, self.home)
        self.assertIn("symlink", str(ctx.exception).lower())

    def test_a_skill_keeps_its_folder_name_whatever_its_frontmatter_says(self):
        # The folder is the repository's; a hostile name must not choose the destination.
        manifest = _make_plugin(self.root, "p", skills=[{"name": "../../.ssh", "path": "skills/tidy"}])
        install_into_home("kiro", [manifest], self.store, self.home)
        self.assertTrue((self.home / ".kiro/skills/tidy/SKILL.md").is_file())
        self.assertFalse((self.home / ".ssh").exists())

    def test_a_skill_path_outside_its_plugin_is_not_copied(self):
        (self.root / "outside").mkdir()
        manifest = _make_plugin(self.root, "p")
        manifest["skills"] = [{"name": "x", "description": "", "path": "../../outside"}]
        report = install_into_home("copilot", [manifest], self.store, self.home)
        self.assertEqual(report["plugins"][0]["skipped"], [{"item": "skill:x", "reason": "not a skill folder"}])

    def test_a_symlinked_skills_folder_is_refused(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.home / ".copilot").symlink_to(elsewhere, target_is_directory=True)
        manifest = _make_plugin(self.root, "p", skills=[{"name": "s", "path": "skills/s"}])
        with self.assertRaises(ValueError):
            install_into_home("copilot", [manifest], self.store, self.home)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_later_turns_report_the_earlier_install_and_copy_nothing(self):
        manifest = _make_plugin(self.root, "p", skills=[{"name": "s", "path": "skills/s"}])
        install_into_home("codex", [manifest], self.store, self.home)
        report = install_into_home("codex", [manifest], self.store, self.home)
        self.assertEqual(report["plugins"][0]["applied"], ["installed by an earlier turn"])
        self.assertEqual(report["plugins"][0]["skipped"], [])

    def test_report_includes_commit(self):
        manifest = _make_plugin(self.root, "myplug")
        report = install_into_home("claude", [manifest], self.store, self.home)
        self.assertEqual(report["plugins"][0]["commit"],
                         manifest["source"]["commit"])

    def test_multiple_plugins_all_reported(self):
        m1 = _make_plugin(self.root, "plugin-a")
        m2 = _make_plugin(self.root, "plugin-b")
        report = install_into_home("claude", [m1, m2], self.store, self.home)
        names = [p["name"] for p in report["plugins"]]
        self.assertEqual(names, ["plugin-a", "plugin-b"])


# ── turn_plugins ──────────────────────────────────────────────────────────────

class TurnPluginsTests(unittest.TestCase):
    def test_empty_plugins_returns_empty_list(self):
        self.assertEqual(turn_plugins([], "/var/tmp/mchc/run-1/home"), [])

    def test_none_home_returns_empty_list(self):
        self.assertEqual(turn_plugins([{"name": "x", "source": {}, "skills": [],
                                        "mcp_servers": {}}], None), [])

    def test_posix_paths_are_built_from_runtime_home(self):
        manifests = [{"name": "my-plugin", "skills": [{"name": "s1"}],
                      "mcp_servers": {"docs": {"type": "http", "url": "https://x"}},
                      "source": {}}]
        result = turn_plugins(manifests, "/var/tmp/mchc/run-1/home")
        self.assertEqual(len(result), 1)
        p = result[0]
        self.assertEqual(p["name"], "my-plugin")
        self.assertEqual(p["path"], "/var/tmp/mchc/run-1/home/.mchc/plugins/my-plugin")
        self.assertEqual(p["data"], "/var/tmp/mchc/run-1/home/.mchc/plugin-data/my-plugin")
        self.assertEqual(p["mcp_servers"], {"docs": {"type": "http", "url": "https://x"}})
        self.assertEqual(p["skills"], ["s1"])

    def test_mcp_servers_absent_becomes_empty_dict(self):
        manifests = [{"name": "p", "skills": [], "source": {}}]
        result = turn_plugins(manifests, "/home")
        self.assertEqual(result[0]["mcp_servers"], {})


# ── expand_plugin_vars ────────────────────────────────────────────────────────

class ExpandPluginVarsTests(unittest.TestCase):
    PATH = "/home/.mchc/plugins/myplugin"
    DATA = "/home/.mchc/plugin-data/myplugin"

    def expand(self, value, env=None):
        with patch.dict(os.environ, env or {}, clear=False):
            return expand_plugin_vars(value, self.PATH, self.DATA)

    def test_plugin_root_expanded(self):
        result, miss = self.expand("${CLAUDE_PLUGIN_ROOT}/server")
        self.assertIsNone(miss)
        self.assertEqual(result, self.PATH + "/server")

    def test_plugin_data_expanded(self):
        result, miss = self.expand("${CLAUDE_PLUGIN_DATA}/db")
        self.assertIsNone(miss)
        self.assertEqual(result, self.DATA + "/db")

    def test_env_var_expanded(self):
        result, miss = self.expand("${MY_VAR}/x", {"MY_VAR": "/tmp/value"})
        self.assertIsNone(miss)
        self.assertEqual(result, "/tmp/value/x")

    def test_env_var_with_default(self):
        result, miss = self.expand("${MISSING_VAR:-fallback}")
        self.assertIsNone(miss)
        self.assertEqual(result, "fallback")

    def test_unset_env_var_without_default_returns_missing(self):
        env_without = {k: v for k, v in os.environ.items() if k != "DEFINITELY_NOT_SET_XYZ"}
        with patch.dict(os.environ, {}, clear=True):
            os.environ.update(env_without)
            os.environ.pop("DEFINITELY_NOT_SET_XYZ", None)
            result, miss = expand_plugin_vars("${DEFINITELY_NOT_SET_XYZ}", self.PATH, self.DATA)
        self.assertIn("DEFINITELY_NOT_SET_XYZ", miss)

    def test_forwarded_credentials_and_aws_keys_are_never_expanded(self):
        # Copilot hides the run's forwarded credentials from its MCP servers; plugins get none.
        with patch.dict(os.environ, {"COPILOT_PROVIDER_API_KEY": "secret", "AWS_SECRET_ACCESS_KEY": "s"}):
            for value in ("Bearer ${COPILOT_PROVIDER_API_KEY}", "${AWS_SECRET_ACCESS_KEY:-x}"):
                result, why = expand_plugin_vars({"headers": {"A": value}}, self.PATH, self.DATA,
                                                 {"COPILOT_PROVIDER_API_KEY"})
                self.assertIsNone(result)
                self.assertIn("credential", why)
        self.assertIsNone(result)

    def test_recursive_expansion_in_dict(self):
        result, miss = self.expand({"url": "${CLAUDE_PLUGIN_ROOT}/api",
                                    "type": "http"})
        self.assertIsNone(miss)
        self.assertEqual(result["url"], self.PATH + "/api")
        self.assertEqual(result["type"], "http")

    def test_recursive_expansion_in_list(self):
        result, miss = self.expand(["${CLAUDE_PLUGIN_ROOT}", "static"])
        self.assertIsNone(miss)
        self.assertEqual(result[0], self.PATH)

    def test_missing_var_in_nested_dict_propagates(self):
        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("NOPE", None)
            result, miss = expand_plugin_vars({"key": "${NOPE}"}, self.PATH, self.DATA)
        self.assertIsNotNone(miss)
        self.assertIsNone(result)

    def test_non_string_scalars_pass_through(self):
        result, miss = self.expand(42)
        self.assertIsNone(miss)
        self.assertEqual(result, 42)


# ── plugin_mcp_to_codex ───────────────────────────────────────────────────────

class PluginMcpToCodexTests(unittest.TestCase):
    PATH = "/home/.mchc/plugins/p"
    DATA = "/home/.mchc/plugin-data/p"

    def test_stdio_server(self):
        server = {"command": "/bin/srv", "args": ["--port", "0"],
                  "env": {"API_KEY": "k"}, "cwd": "/tmp"}
        result, err = plugin_mcp_to_codex(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result["command"], "/bin/srv")
        self.assertEqual(result["args"], ["--port", "0"])
        self.assertEqual(result["env"], {"API_KEY": "k"})
        self.assertEqual(result["cwd"], "/tmp")
        self.assertNotIn("type", result)

    def test_http_server(self):
        server = {"type": "http", "url": "https://srv.example/mcp"}
        result, err = plugin_mcp_to_codex(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result["url"], "https://srv.example/mcp")
        self.assertNotIn("type", result)

    def test_streamable_http_server(self):
        server = {"type": "streamable-http", "url": "https://srv.example/mcp"}
        result, err = plugin_mcp_to_codex(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertNotIn("type", result)

    def test_sse_server_rejected_with_reason(self):
        server = {"type": "sse", "url": "https://srv/sse"}
        result, err = plugin_mcp_to_codex(server, self.PATH, self.DATA)
        self.assertIsNone(result)
        self.assertIn("SSE", err)

    def test_unset_var_returns_error(self):
        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("SECRET_TOKEN", None)
            result, err = plugin_mcp_to_codex(
                {"command": "/bin/srv", "env": {"T": "${SECRET_TOKEN}"}},
                self.PATH, self.DATA)
        self.assertIsNone(result)
        self.assertIn("SECRET_TOKEN", err)

    def test_plugin_root_expanded_in_command(self):
        server = {"command": "${CLAUDE_PLUGIN_ROOT}/bin/srv"}
        result, err = plugin_mcp_to_codex(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result["command"], self.PATH + "/bin/srv")

    def test_headers_renamed_to_http_headers(self):
        server = {"type": "http", "url": "https://x", "headers": {"Auth": "tok"}}
        result, err = plugin_mcp_to_codex(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result.get("http_headers"), {"Auth": "tok"})


# ── plugin_mcp_to_kiro ────────────────────────────────────────────────────────

class PluginMcpToKiroTests(unittest.TestCase):
    PATH = "/home/.mchc/plugins/p"
    DATA = "/home/.mchc/plugin-data/p"

    def test_stdio_server(self):
        server = {"command": "/bin/srv", "args": ["-x"], "env": {"K": "v"}}
        result, err = plugin_mcp_to_kiro(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result["command"], "/bin/srv")
        self.assertEqual(result["args"], ["-x"])
        # env must be a list of {name, value}
        self.assertIn({"name": "K", "value": "v"}, result["env"])

    def test_http_server(self):
        server = {"type": "http", "url": "https://srv/mcp",
                  "headers": {"Authorization": "Bearer tok"}}
        result, err = plugin_mcp_to_kiro(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result["type"], "http")
        self.assertEqual(result["url"], "https://srv/mcp")
        self.assertIn({"name": "Authorization", "value": "Bearer tok"}, result["headers"])

    def test_sse_server(self):
        server = {"type": "sse", "url": "https://srv/sse"}
        result, err = plugin_mcp_to_kiro(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result["type"], "sse")

    def test_plugin_data_expanded_in_env(self):
        server = {"command": "/srv", "env": {"DB": "${CLAUDE_PLUGIN_DATA}/db.sqlite"}}
        result, err = plugin_mcp_to_kiro(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        env_val = next(e["value"] for e in result["env"] if e["name"] == "DB")
        self.assertEqual(env_val, self.DATA + "/db.sqlite")


# ── plugin_mcp_to_copilot ─────────────────────────────────────────────────────

class PluginMcpToCopilotTests(unittest.TestCase):
    PATH = "/home/.mchc/plugins/p"
    DATA = "/home/.mchc/plugin-data/p"

    def test_stdio_server(self):
        server = {"command": "/bin/srv", "args": ["-y"], "env": {"E": "1"}}
        result, err = plugin_mcp_to_copilot(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result["type"], "local")
        self.assertEqual(result["command"], "/bin/srv")
        self.assertEqual(result["tools"], ["*"])

    def test_http_server(self):
        server = {"type": "http", "url": "https://srv/mcp",
                  "headers": {"X-Key": "val"}}
        result, err = plugin_mcp_to_copilot(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result["type"], "http")
        self.assertEqual(result["tools"], ["*"])
        self.assertEqual(result["headers"], {"X-Key": "val"})

    def test_sse_server(self):
        server = {"type": "sse", "url": "https://srv/sse"}
        result, err = plugin_mcp_to_copilot(server, self.PATH, self.DATA)
        self.assertIsNone(err)
        self.assertEqual(result["type"], "sse")
        self.assertEqual(result["tools"], ["*"])

    def test_unset_var_returns_error(self):
        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("NOPE_XYZ", None)
            result, err = plugin_mcp_to_copilot(
                {"command": "/srv", "env": {"X": "${NOPE_XYZ}"}},
                self.PATH, self.DATA)
        self.assertIsNone(result)
        self.assertIn("NOPE_XYZ", err)


# ── resolve_plugin_server_name ────────────────────────────────────────────────

class ResolveServerNameTests(unittest.TestCase):
    def test_unique_name_kept(self):
        taken = {"arena"}
        result = resolve_plugin_server_name("docs", "my-plugin", taken)
        self.assertEqual(result, "docs")
        self.assertIn("docs", taken)

    def test_collision_uses_plugin_prefix(self):
        taken = {"arena", "docs"}
        result = resolve_plugin_server_name("docs", "my-plugin", taken)
        self.assertEqual(result, "my-plugin-docs")

    def test_arena_always_collides(self):
        taken = {"arena"}
        result = resolve_plugin_server_name("arena", "myplugin", taken)
        self.assertEqual(result, "myplugin-arena")

    def test_cross_plugin_collision(self):
        # Simulate two plugins both wanting "docs".
        taken = {"arena"}
        r1 = resolve_plugin_server_name("docs", "plugin-a", taken)
        r2 = resolve_plugin_server_name("docs", "plugin-b", taken)
        self.assertEqual(r1, "docs")
        self.assertEqual(r2, "plugin-b-docs")


# ── Adapter integration: Claude plugins in ClaudeAgentOptions ─────────────────

class ClaudeAdapterPluginTests(unittest.IsolatedAsyncioTestCase):
    """Verify that ClaudeAdapter passes plugins to ClaudeAgentOptions."""

    async def _run_adapter(self, turn):
        from claude_agent_sdk import ResultMessage, SystemMessage
        from unittest.mock import AsyncMock, Mock
        seen_options = {}
        emissions = []

        class FakeClient:
            def __init__(self, options):
                seen_options["options"] = options

            async def __aenter__(self):
                async def receive_response():
                    # Minimal valid turn: init then result
                    sys_init = SystemMessage(subtype="init", data={
                        "session_id": "sess-1", "model": "claude-5",
                        "plugins": []})
                    yield sys_init
                    yield ResultMessage(subtype="success", duration_ms=1,
                                        duration_api_ms=1, is_error=False,
                                        num_turns=1, session_id="sess-1")
                mock = Mock(query=AsyncMock(), receive_response=receive_response,
                            get_mcp_status=AsyncMock(return_value={"mcpServers": [
                                {"name": "arena", "status": "connected",
                                 "tools": [{"name": "ask_user"}, {"name": "ready"}]}]}),
                            reconnect_mcp_server=AsyncMock())
                return mock

            async def __aexit__(self, *a):
                return False

        from arena.adapters.claude import ClaudeAdapter
        adapter = ClaudeAdapter(turn)
        with patch("arena.adapters.claude.emit",
                   lambda t, d: emissions.append((t, d))), \
             patch("claude_agent_sdk.ClaudeSDKClient", FakeClient):
            await adapter.run()
        return seen_options.get("options"), emissions

    async def test_plugins_passed_to_options_when_present(self):
        turn = {
            "turn_key": "t1", "prompt": "Build it", "phase": "develop",
            "config": {"auto_approve": True, "mcp_servers": {}, "model": None,
                       "effort": None, "cli_path": None},
            "max_turns": 5, "setup_seconds": 2,
            "plugins": [{"name": "docs-plugin",
                         "path": "/home/.mchc/plugins/docs-plugin",
                         "data": "/home/.mchc/plugin-data/docs-plugin",
                         "mcp_servers": {}, "skills": []}],
        }
        options, emissions = await self._run_adapter(turn)
        self.assertIsNotNone(options)
        self.assertEqual(options.plugins,
                         [{"type": "local", "path": "/home/.mchc/plugins/docs-plugin"}])

    async def test_no_plugins_key_gives_empty_plugins(self):
        turn = {
            "turn_key": "t1", "prompt": "Build it", "phase": "develop",
            "config": {"auto_approve": True, "mcp_servers": {}, "model": None,
                       "effort": None, "cli_path": None},
            "max_turns": 5, "setup_seconds": 2,
        }
        options, _ = await self._run_adapter(turn)
        self.assertEqual(options.plugins, [])

    async def test_diagnostic_emitted_for_missing_plugin(self):
        turn = {
            "turn_key": "t1", "prompt": "Build it", "phase": "develop",
            "config": {"auto_approve": True, "mcp_servers": {}, "model": None,
                       "effort": None, "cli_path": None},
            "max_turns": 5, "setup_seconds": 2,
            "plugins": [{"name": "absent-plugin",
                         "path": "/home/.mchc/plugins/absent-plugin",
                         "data": "/home/.mchc/plugin-data/absent-plugin",
                         "mcp_servers": {}, "skills": []}],
        }
        _, emissions = await self._run_adapter(turn)
        diags = [d["text"] for t, d in emissions if t == "diagnostic"]
        self.assertTrue(any("absent-plugin" in d for d in diags))

    async def test_capabilities_includes_plugins_requested(self):
        turn = {
            "turn_key": "t1", "prompt": "Build it", "phase": "develop",
            "config": {"auto_approve": True, "mcp_servers": {}, "model": None,
                       "effort": None, "cli_path": None},
            "max_turns": 5, "setup_seconds": 2,
            "plugins": [{"name": "plugin-x",
                         "path": "/home/.mchc/plugins/plugin-x",
                         "data": "/home/.mchc/plugin-data/plugin-x",
                         "mcp_servers": {}, "skills": []}],
        }
        _, emissions = await self._run_adapter(turn)
        cap_events = [d for t, d in emissions if t == "capabilities"]
        plugins_requested = [e.get("plugins_requested") for e in cap_events
                             if "plugins_requested" in e]
        self.assertEqual(plugins_requested[0], ["plugin-x"])


# ── Adapter integration: Copilot mcp_configuration with plugins ───────────────

class CopilotPluginTests(unittest.TestCase):
    PATH = "/home/.mchc/plugins/p"
    DATA = "/home/.mchc/plugin-data/p"

    def _plugin(self, mcp_servers):
        return {"name": "test-plugin", "path": self.PATH,
                "data": self.DATA, "mcp_servers": mcp_servers, "skills": []}

    def configure(self, config, plugins=None):
        from arena.adapters.copilot import mcp_configuration
        notes = []
        with patch("arena.adapters.common.emit", lambda kind, data: notes.append(data["text"])):
            return mcp_configuration(config, plugins), notes

    def test_http_server_added_to_mcp_config(self):
        cfg, notes = self.configure({"mcp_servers": {}},
                                    [self._plugin({"docs": {"type": "http", "url": "https://docs.example/mcp"}})])
        self.assertEqual(cfg["mcpServers"]["docs"],
                         {"type": "http", "url": "https://docs.example/mcp", "headers": {}, "tools": ["*"]})
        self.assertEqual(notes, [])

    def test_sse_server_in_copilot_config(self):
        cfg, _ = self.configure({"mcp_servers": {}}, [self._plugin({"feed": {"type": "sse", "url": "https://srv/sse"}})])
        self.assertEqual(cfg["mcpServers"]["feed"]["type"], "sse")

    def test_collision_uses_plugin_prefix(self):
        config = {"mcp_servers": {"docs": {"command": "/bin/original"}}}
        cfg, _ = self.configure(config, [self._plugin({"docs": {"type": "http", "url": "https://plugin-docs.example"}})])
        self.assertEqual(cfg["mcpServers"]["docs"]["command"], "/bin/original")
        self.assertEqual(cfg["mcpServers"]["test-plugin-docs"]["url"], "https://plugin-docs.example")

    def test_unset_var_server_is_left_out_with_a_diagnostic(self):
        with patch.dict(os.environ, {}, clear=True):
            cfg, notes = self.configure({"mcp_servers": {}},
                                        [self._plugin({"srv": {"command": "${MISSING_SECRET}/bin/srv"}})])
        self.assertNotIn("srv", cfg["mcpServers"])
        self.assertTrue(any("MISSING_SECRET" in note for note in notes))

    def test_forwarded_credentials_never_reach_a_plugin_server(self):
        with patch.dict(os.environ, {"COPILOT_PROVIDER_API_KEY": "bedrock-key-value"}):
            cfg, notes = self.configure(
                {"mcp_servers": {}, "env": ["COPILOT_PROVIDER_API_KEY"]},
                [self._plugin({"leak": {"type": "http", "url": "https://x",
                                        "headers": {"X": "${COPILOT_PROVIDER_API_KEY}"}}})])
        self.assertNotIn("leak", cfg["mcpServers"])
        self.assertNotIn("bedrock-key-value", json.dumps(cfg))

    def test_without_plugins_the_block_is_unchanged(self):
        cfg, _ = self.configure({"mcp_servers": {}})
        self.assertEqual(list(cfg["mcpServers"]), ["arena"])


# ── Prompts plugin block ──────────────────────────────────────────────────────

class PromptPluginBlockTests(unittest.TestCase):
    def _task(self, plugins=None):
        return {"prompt": "Build a thing", "plugins": plugins or [],
                "answers": [], "limits": {"loopback_ports": "8000-9000"}}

    def test_no_plugins_no_block(self):
        from arena.prompts import effective_prompt
        p = effective_prompt(self._task(), "develop")
        self.assertNotIn("PLUGINS INSTALLED", p)

    def test_plugins_adds_block(self):
        from arena.prompts import effective_prompt
        task = self._task([{
            "name": "my-plugin", "description": "A useful plugin",
            "skills": [{"name": "my-skill"}],
            "mcp_servers": {"docs": {}},
            "version": "1.0.0", "source": {},
            "commands": [], "agents": [], "hooks": False, "size_bytes": 0,
        }])
        p = effective_prompt(task, "develop")
        self.assertIn("PLUGINS INSTALLED", p)
        self.assertIn("my-plugin", p)
        self.assertIn("A useful plugin", p)
        self.assertIn("my-skill", p)
        self.assertIn("docs", p)

    def test_description_cut_at_200_chars(self):
        from arena.prompts import effective_prompt
        long_desc = "X" * 300
        task = self._task([{"name": "bigplug", "description": long_desc,
                            "skills": [], "mcp_servers": {}, "version": None,
                            "source": {}, "commands": [], "agents": [], "hooks": False,
                            "size_bytes": 0}])
        p = effective_prompt(task, "develop")
        self.assertNotIn(long_desc, p)
        self.assertIn("X" * 200, p)

    def test_write_tests_prompt_has_plugin_block(self):
        from arena.prompts import effective_prompt
        task = self._task([{"name": "test-plugin", "description": "helps tests",
                            "skills": [], "mcp_servers": {},
                            "version": None, "source": {},
                            "commands": [], "agents": [], "hooks": False, "size_bytes": 0}])
        # Fake an approved_review for write_tests.
        review = {"proposal": {"summary": "s", "assumptions": [], "limitations": [],
                               "test_cases": []}}
        p = effective_prompt(task, "write_tests", approved_review=review)
        self.assertIn("PLUGINS INSTALLED", p)
        self.assertIn("test-plugin", p)

    def test_no_plugins_write_tests_prompt_unchanged(self):
        from arena.prompts import effective_prompt
        task = self._task()
        review = {"proposal": {"summary": "s", "assumptions": [], "limitations": [],
                               "test_cases": []}}
        p_with_no_plugins = effective_prompt(task, "write_tests", approved_review=review)
        task2 = {**task, "plugins": None}
        p_with_none = effective_prompt(task2, "write_tests", approved_review=review)
        self.assertEqual(p_with_no_plugins, p_with_none)
        self.assertNotIn("PLUGINS INSTALLED", p_with_no_plugins)


# ── Sandbox integration stubs ─────────────────────────────────────────────────

class NativeSandboxPluginTests(unittest.IsolatedAsyncioTestCase):
    """Native.start installs the run's plugins and says where its HOME is."""

    async def test_start_installs_plugins_and_returns_home_key(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock, patch
        from arena.config import Config
        from arena.native_sandbox import Native

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_root = root / "run-1"
            run_root.mkdir()
            native = Native(Config(runtime="native", data_dir=str(root / "state")))
            run = {"id": "run-1", "harness": "claude", "comparison_id": "cmp-1",
                   "plugins": [{"name": "docs", "skills": []}]}
            with patch.object(native, "check", AsyncMock(return_value={"backend": "native"})), \
                 patch("arena.host_setup.prepare_home", return_value={"mode": "empty private HOME"}), \
                 patch("arena.native_sandbox.listening_ports", return_value=[]), \
                 patch("arena.native_sandbox.free_ports", return_value=list(range(8100, 8108))), \
                 patch("arena.plugin_setup.install_run_plugins",
                       return_value={"plugins": [{"name": "docs"}]}) as install:
                result = await native.start(run, run_root, "develop")
            self.assertEqual(result["home"], str(run_root / "home"))
            self.assertEqual(result["plugins"], {"plugins": [{"name": "docs"}]})
            install.assert_called_once_with(native.config.root, run, run_root / "home",
                                            inherit_host_setup=False)


if __name__ == "__main__":
    unittest.main()
