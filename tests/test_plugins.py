# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for arena/plugins.py – parse_sources and resolve_plugins.

All tests are offline (no network). Fixture git repositories are created
in temp directories and accessed via file:// URLs. We patch
``arena.plugins.ALLOWED_PROTOCOLS`` to include "file" so git accepts those URLs,
and patch ``arena.plugins._github_url`` to return the matching local file:// URL.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

import arena.plugins as plugins
from arena.plugins import (
    MAX_PLUGIN_BYTES,
    MAX_SOURCES,
    PluginError,
    parse_sources,
    plugin_store,
    resolve_plugins,
)

# ── Fixture helpers ─────────────────────────────────────────────────────────


def _git(*args, cwd):
    """Run a git command in cwd; raise on failure."""
    env = dict(os.environ)
    env["GIT_ALLOW_PROTOCOL"] = "https:ssh:file"
    env["GIT_TERMINAL_PROMPT"] = "0"
    r = subprocess.run(
        ["git"] + list(args),
        cwd=str(cwd), env=env, capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed:\n{r.stderr}")
    return r.stdout.strip()


def make_repo(root: Path, files: dict[str, str], branch: str = "main") -> str:
    """Create a git repo at root with the given files. Return commit SHA."""
    root.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["GIT_ALLOW_PROTOCOL"] = "https:ssh:file"
    env["GIT_TERMINAL_PROMPT"] = "0"
    subprocess.run(
        ["git", f"--init-option=--initial-branch={branch}", "init", str(root)],
        capture_output=True, env=env,
    )
    subprocess.run(
        ["git", "-c", f"init.defaultBranch={branch}", "init", str(root)],
        capture_output=True, env=env,
    )
    _git("config", "user.name", "t", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    for rel, content in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    _git("add", "-A", cwd=root)
    # -c must precede the subcommand in git; run via a fresh subprocess call
    env2 = dict(os.environ)
    env2["GIT_ALLOW_PROTOCOL"] = "https:ssh:file"
    env2["GIT_TERMINAL_PROMPT"] = "0"
    r2 = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "commit", "--allow-empty", "-m", "init"],
        cwd=str(root), env=env2, capture_output=True, text=True,
    )
    if r2.returncode != 0:
        raise RuntimeError(f"git commit failed:\n{r2.stderr}")
    return _git("rev-parse", "HEAD", cwd=root)


def file_url(path: Path) -> str:
    return f"file://{path}"


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture()
def tmp(tmp_path):
    """Provide tmp_path."""
    return tmp_path


class LocalRepos:
    """Helper that creates local git repos and patches _github_url + ALLOWED_PROTOCOLS."""

    def __init__(self, base: Path):
        self._base = base
        self._map: dict[str, Path] = {}  # "owner/repo" → path

    def make(self, owner_repo: str, files: dict[str, str], branch: str = "main") -> Path:
        path = self._base / "repos" / owner_repo.replace("/", "_")
        make_repo(path, files, branch=branch)
        self._map[owner_repo] = path
        return path

    def url_for(self, owner: str, repo: str) -> str:
        key = f"{owner}/{repo}"
        if key in self._map:
            return file_url(self._map[key])
        # Return a path that won't exist so fetches fail clearly
        return file_url(self._base / "missing" / key.replace("/", "_"))

    @property
    def map(self):
        return self._map


@pytest.fixture()
def repos(tmp_path):
    """Create a LocalRepos helper, patch _github_url and ALLOWED_PROTOCOLS for the test."""
    lr = LocalRepos(tmp_path)
    with (
        patch.object(plugins, "_github_url", side_effect=lr.url_for),
        patch.object(plugins, "ALLOWED_PROTOCOLS", "https:ssh:file"),
    ):
        yield lr


# ── parse_sources tests ───────────────────────────────────────────────────────


class TestParseSources(unittest.TestCase):

    # Basic parsing

    def test_owner_repo_shorthand(self):
        result = parse_sources("owner/repo")
        self.assertEqual(len(result), 1)
        r = result[0]
        self.assertEqual(r["kind"], "source")
        self.assertIn("github.com/owner/repo", r["url"])
        self.assertIsNone(r["ref"])
        self.assertEqual(r["path"], "")
        self.assertIsNone(r["plugin"])

    def test_https_url(self):
        result = parse_sources("https://github.com/owner/repo.git")
        self.assertEqual(result[0]["kind"], "source")
        self.assertIn("github.com/owner/repo", result[0]["url"])

    def test_ssh_scp_url(self):
        result = parse_sources("git@github.com:owner/repo.git")
        r = result[0]
        self.assertEqual(r["kind"], "source")
        self.assertEqual(r["url"], "git@github.com:owner/repo.git")
        self.assertIsNone(r["ref"])

    def test_tree_ref_extraction(self):
        result = parse_sources("https://github.com/owner/repo/tree/main/plugins/myplugin")
        r = result[0]
        self.assertEqual(r["ref"], "main")
        self.assertEqual(r["path"], "plugins/myplugin")
        self.assertIn("github.com/owner/repo", r["url"])

    def test_hash_ref(self):
        result = parse_sources("owner/repo#mybranch")
        self.assertEqual(result[0]["ref"], "mybranch")

    def test_full_sha_ref(self):
        sha = "a" * 40
        result = parse_sources(f"owner/repo#{sha}")
        self.assertEqual(result[0]["ref"], sha)

    def test_name_at_source(self):
        result = parse_sources("myplugin@owner/repo")
        r = result[0]
        self.assertEqual(r["kind"], "source")
        self.assertEqual(r["plugin"], "myplugin")
        self.assertIn("github.com/owner/repo", r["url"])

    def test_name_at_marketplace(self):
        result = parse_sources("myplugin@mymarket")
        r = result[0]
        self.assertEqual(r["kind"], "install")
        self.assertEqual(r["plugin"], "myplugin")
        self.assertEqual(r["marketplace"], "mymarket")

    # CLI command stripping

    def test_cli_plugin_marketplace_add(self):
        result = parse_sources("/plugin marketplace add owner/repo")
        self.assertEqual(result[0]["kind"], "source")
        self.assertIn("github.com/owner/repo", result[0]["url"])

    def test_cli_plugin_install(self):
        result = parse_sources("/plugin install myplugin@mymarket")
        r = result[0]
        self.assertEqual(r["kind"], "install")
        self.assertEqual(r["plugin"], "myplugin")

    def test_cli_claude_plugin_add(self):
        result = parse_sources("claude plugin marketplace add owner/repo")
        self.assertEqual(result[0]["kind"], "source")

    def test_cli_codex_plugin_add_install(self):
        result = parse_sources("codex plugin add myplugin@mymarket")
        self.assertEqual(result[0]["kind"], "install")

    def test_cli_copilot_plugins_install(self):
        result = parse_sources("copilot plugins install myplugin@mymarket")
        r = result[0]
        self.assertEqual(r["kind"], "install")
        self.assertEqual(r["plugin"], "myplugin")

    def test_cli_flags_stripped(self):
        result = parse_sources("/plugin install myplugin@mymarket --scope user")
        self.assertEqual(result[0]["plugin"], "myplugin")

    # Comments and blanks

    def test_comment_lines_ignored(self):
        result = parse_sources("# this is a comment\nowner/repo")
        self.assertEqual(len(result), 1)

    def test_blank_lines_ignored(self):
        result = parse_sources("owner/repo\n\nowner2/repo2")
        self.assertEqual(len(result), 2)

    def test_semicolon_separator(self):
        result = parse_sources("owner/repo;owner2/repo2")
        self.assertEqual(len(result), 2)

    def test_list_input(self):
        result = parse_sources(["owner/repo", "owner2/repo2"])
        self.assertEqual(len(result), 2)

    # Rejections

    def test_reject_http(self):
        with self.assertRaises(PluginError) as ctx:
            parse_sources("http://github.com/owner/repo")
        self.assertIn("http://", str(ctx.exception))

    def test_reject_file_scheme(self):
        with self.assertRaises(PluginError) as ctx:
            parse_sources("file:///tmp/repo")
        self.assertIn("file://", str(ctx.exception))

    def test_reject_ext_scheme(self):
        with self.assertRaises(PluginError):
            parse_sources("ext::git@github.com:owner/repo")

    def test_reject_other_scheme(self):
        with self.assertRaises(PluginError):
            parse_sources("ftp://ftp.example.com/repo.git")

    def test_reject_local_absolute_path(self):
        with self.assertRaises(PluginError):
            parse_sources("/srv/repos/plugin")

    def test_reject_local_relative_path(self):
        with self.assertRaises(PluginError):
            parse_sources("./repo")

    def test_reject_local_dotdot(self):
        with self.assertRaises(PluginError):
            parse_sources("../repo")

    def test_reject_credentials_in_url(self):
        with self.assertRaises(PluginError) as ctx:
            parse_sources("https://user:pass@github.com/owner/repo")
        self.assertIn("credential", str(ctx.exception).lower())

    def test_reject_control_characters(self):
        with self.assertRaises(PluginError):
            parse_sources("owner/repo\x00")

    def test_reject_too_many_sources(self):
        lines = [f"owner/repo{i}" for i in range(MAX_SOURCES + 1)]
        with self.assertRaises(PluginError) as ctx:
            parse_sources(lines)
        self.assertIn("at most", str(ctx.exception))

    def test_reject_malformed_name_starts_with_dash(self):
        with self.assertRaises(PluginError):
            parse_sources("-badname@marketplace")

    def test_reject_empty_marketplace_name(self):
        with self.assertRaises(PluginError):
            parse_sources("plugin@")

    # line key preserved

    def test_line_key_is_original(self):
        original = "  owner/repo  "
        result = parse_sources([original])
        self.assertEqual(result[0]["line"], original.strip())


# ── resolve_plugins tests ─────────────────────────────────────────────────────


class TestResolvePlugins:
    """resolve_plugins integration tests using local fixture repos."""

    # ── Example 1 layout: Claude marketplace ──────────────────────────────

    def test_example1_claude_marketplace_layout(self, tmp_path, repos):
        """openai-developers-for-claude style: marketplace.json + plugin.json + .mcp.json + skills"""
        repos.make("openai/openai-developers-for-claude", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "openai-developers",
                "plugins": [{
                    "name": "openai-developers",
                    "description": "Build with OpenAI APIs",
                    "source": "./plugins/openai-developers",
                }],
            }),
            "plugins/openai-developers/.claude-plugin/plugin.json": json.dumps({
                "name": "openai-developers",
                "displayName": "OpenAI Developers",
                "description": "Build with OpenAI APIs via Claude",
                "version": "1.0.0",
                "author": "OpenAI",
            }),
            "plugins/openai-developers/.mcp.json": json.dumps({
                "mcpServers": {
                    "openaiDeveloperDocs": {
                        "type": "http",
                        "url": "https://developers.openai.com/mcp?source=claude",
                    },
                },
            }),
            "plugins/openai-developers/skills/openai-docs/SKILL.md": (
                "---\nname: openai-docs\ndescription: OpenAI docs\n---\nContent"
            ),
            "plugins/openai-developers/skills/openai-models/SKILL.md": (
                "---\nname: openai-models\ndescription: OpenAI models\n---\nContent"
            ),
        })

        store = tmp_path / "store"
        manifests = resolve_plugins("openai/openai-developers-for-claude", store)

        assert len(manifests) == 1
        m = manifests[0]
        assert m["name"] == "openai-developers"
        assert m["description"] == "Build with OpenAI APIs via Claude"
        assert m["version"] == "1.0.0"
        skill_names = {s["name"] for s in m["skills"]}
        assert "openai-docs" in skill_names
        assert "openai-models" in skill_names
        assert "openaiDeveloperDocs" in m["mcp_servers"]
        assert len(m["source"]["commit"]) == 40
        # Plugin dir exists on disk
        assert (store / "openai-developers").is_dir()
        # plugin.json written without skills/commands/agents keys
        pj = json.loads((store / "openai-developers" / ".claude-plugin" / "plugin.json").read_text())
        assert "skills" not in pj
        assert pj["name"] == "openai-developers"

    def test_example1_via_cli_pasted_lines(self, tmp_path, repos):
        """CLI-pasted lines: /plugin marketplace add + /plugin install"""
        repos.make("openai/openai-developers-for-claude", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "openai-developers",
                "plugins": [{
                    "name": "openai-developers",
                    "description": "OpenAI plugin",
                    "source": "./plugins/openai-developers",
                }],
            }),
            "plugins/openai-developers/.mcp.json": json.dumps({
                "mcpServers": {"srv": {"type": "stdio", "command": "node"}},
            }),
            "plugins/openai-developers/skills/mskill/SKILL.md": "---\nname: mskill\n---\n",
        })

        store = tmp_path / "store"
        manifests = resolve_plugins([
            "/plugin marketplace add openai/openai-developers-for-claude",
            "/plugin install openai-developers@openai-developers",
        ], store)

        # First line expands the whole marketplace → 1 plugin
        # Second line installs the named plugin → 1 more manifest (same plugin, second copy)
        # Actually install line picks from the already-fetched marketplace
        assert len(manifests) >= 1
        names = {m["name"] for m in manifests}
        assert "openai-developers" in names

    # ── Example 2 layout: strict:false with explicit skills ───────────────

    def test_example2_agent_toolkit_layout(self, tmp_path, repos):
        """softaworks/agent-toolkit style: strict:false entries, skills paths"""
        repos.make("softaworks/agent-toolkit", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "agent-toolkit",
                "metadata": {"version": "1.0.10"},
                "plugins": [
                    {
                        "name": "codex",
                        "description": "Codex plugin",
                        "source": "./dist/plugins/codex",
                        "strict": False,
                        "skills": ["./skills/codex"],
                    },
                    {
                        "name": "claude",
                        "description": "Claude plugin",
                        "source": "./dist/plugins/claude",
                        "strict": False,
                        "skills": ["./skills/claude"],
                        "agents": ["./agents/claude.md"],
                    },
                ],
            }),
            "dist/plugins/codex/skills/codex/SKILL.md": (
                "---\nname: codex\ndescription: Codex skill\n---\nContent"
            ),
            "dist/plugins/claude/skills/claude/SKILL.md": (
                "---\nname: claude\ndescription: Claude skill\n---\nContent"
            ),
            "dist/plugins/claude/agents/claude.md": "# Claude agent",
        })

        store = tmp_path / "store"
        manifests = resolve_plugins("softaworks/agent-toolkit", store)

        assert len(manifests) == 2
        names = {m["name"] for m in manifests}
        assert "codex" in names
        assert "claude" in names

        codex_m = next(m for m in manifests if m["name"] == "codex")
        assert codex_m["version"] == "1.0.10"
        assert len(codex_m["skills"]) == 1
        assert codex_m["skills"][0]["name"] == "codex"

        claude_m = next(m for m in manifests if m["name"] == "claude")
        assert len(claude_m["agents"]) == 1

    # ── NAME@SOURCE ────────────────────────────────────────────────────────

    def test_name_at_source_selects_one_plugin(self, tmp_path, repos):
        repos.make("owner/multi-repo", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "multi",
                "plugins": [
                    {"name": "alpha", "description": "A", "source": "./plugins/alpha"},
                    {"name": "beta", "description": "B", "source": "./plugins/beta"},
                ],
            }),
            "plugins/alpha/skills/alpha/SKILL.md": "---\nname: alpha\n---\n",
            "plugins/beta/skills/beta/SKILL.md": "---\nname: beta\n---\n",
        })

        store = tmp_path / "store"
        manifests = resolve_plugins("alpha@owner/multi-repo", store)
        assert len(manifests) == 1
        assert manifests[0]["name"] == "alpha"
        assert not (store / "beta").exists()

    def test_name_at_source_missing_raises(self, tmp_path, repos):
        repos.make("owner/single", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "single-market",
                "plugins": [{"name": "alpha", "source": "./plugins/alpha"}],
            }),
            "plugins/alpha/skills/alpha/SKILL.md": "---\nname: alpha\n---\n",
        })
        store = tmp_path / "store"
        with pytest.raises(PluginError, match="nosuchplugin"):
            resolve_plugins("nosuchplugin@owner/single", store)

    # ── Install lines ──────────────────────────────────────────────────────

    def test_install_line_uses_fetched_marketplace(self, tmp_path, repos):
        repos.make("owner/my-market-repo", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "my-market",
                "plugins": [
                    {"name": "toolA", "source": "./plugins/toolA"},
                    {"name": "toolB", "source": "./plugins/toolB"},
                ],
            }),
            "plugins/toolA/skills/toolA/SKILL.md": "---\nname: toolA\n---\n",
            "plugins/toolB/skills/toolB/SKILL.md": "---\nname: toolB\n---\n",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins([
            "owner/my-market-repo",
            "toolA@my-market",
        ], store)
        # As in the CLI: a marketplace that install lines name gives only what they name.
        assert [m["name"] for m in manifests] == ["toola"]
        assert manifests[0]["source"]["marketplace"] == "my-market"
        assert manifests[0]["source"]["url"].endswith("owner_my-market-repo")

    def test_install_unknown_plugin_raises(self, tmp_path, repos):
        repos.make("owner/mkt", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "mkt",
                "plugins": [{"name": "real", "source": "./plugins/real"}],
            }),
            "plugins/real/skills/real/SKILL.md": "---\nname: real\n---\n",
        })
        store = tmp_path / "store"
        with pytest.raises(PluginError, match="ghost"):
            resolve_plugins(["owner/mkt", "ghost@mkt"], store)

    # ── Known marketplaces lookup ──────────────────────────────────────────

    def test_known_marketplace_github_source(self, tmp_path, repos):
        repos.make("known-owner/known-market", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "known-market",
                "plugins": [{"name": "plugin-a", "source": "./plugins/plugin-a"}],
            }),
            "plugins/plugin-a/skills/skill-a/SKILL.md": "---\nname: skill-a\n---\n",
        })

        # Set up CLAUDE_CONFIG_DIR with known_marketplaces.json
        claude_cfg = tmp_path / "claude-cfg"
        (claude_cfg / "plugins").mkdir(parents=True)
        (claude_cfg / "plugins" / "known_marketplaces.json").write_text(json.dumps({
            "known-market": {
                "source": {
                    "source": "github",
                    "repo": "known-owner/known-market",
                },
            },
        }))

        store = tmp_path / "store"
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_cfg)}):
            manifests = resolve_plugins("plugin-a@known-market", store)

        assert len(manifests) == 1
        assert manifests[0]["name"] == "plugin-a"

    def test_known_marketplace_directory_source_raises(self, tmp_path, repos):
        claude_cfg = tmp_path / "claude-cfg"
        (claude_cfg / "plugins").mkdir(parents=True)
        (claude_cfg / "plugins" / "known_marketplaces.json").write_text(json.dumps({
            "dir-market": {"source": {"source": "directory", "path": "/some/path"}},
        }))
        store = tmp_path / "store"
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_cfg)}):
            with pytest.raises(PluginError, match="folder on this Mac"):
                resolve_plugins("plugin-a@dir-market", store)

    def test_unknown_marketplace_raises(self, tmp_path, repos):
        store = tmp_path / "store"
        with pytest.raises(PluginError, match="totally-unknown"):
            resolve_plugins("plugin@totally-unknown", store)

    # ── Bare skill layout ─────────────────────────────────────────────────

    def test_bare_skill_at_root(self, tmp_path, repos):
        repos.make("owner/bare-skill", {
            "SKILL.md": "---\nname: bare-skill\ndescription: A bare skill\n---\nContent",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/bare-skill", store)
        assert len(manifests) == 1
        m = manifests[0]
        assert len(m["skills"]) == 1
        assert m["skills"][0]["name"] == "bare-skill"

    def test_skills_subfolder_layout(self, tmp_path, repos):
        repos.make("owner/skills-repo", {
            "skills/skill-one/SKILL.md": "---\nname: skill-one\n---\n",
            "skills/skill-two/SKILL.md": "---\nname: skill-two\n---\n",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/skills-repo", store)
        assert len(manifests) == 1
        skill_names = {s["name"] for s in manifests[0]["skills"]}
        assert "skill-one" in skill_names
        assert "skill-two" in skill_names

    # ── Codex marketplace layout ──────────────────────────────────────────

    def test_codex_marketplace_agents_plugins(self, tmp_path, repos):
        repos.make("owner/codex-market", {
            ".agents/plugins/marketplace.json": json.dumps({
                "name": "codex-market",
                "plugins": [{"name": "cplugin", "source": "./dist/cplugin"}],
            }),
            "dist/cplugin/skills/cplugin/SKILL.md": "---\nname: cplugin\n---\n",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/codex-market", store)
        assert len(manifests) == 1
        assert manifests[0]["name"] == "cplugin"

    # ── Copilot plugin.json + mcp.json ────────────────────────────────────

    def test_copilot_plugin_json_and_mcp_json(self, tmp_path, repos):
        repos.make("owner/copilot-plugin", {
            ".github/plugin/plugin.json": json.dumps({
                "name": "copilot-tool",
                "description": "Copilot plugin",
                "version": "2.0.0",
            }),
            "mcp.json": json.dumps({
                "mcpServers": {"copilotServer": {"type": "stdio", "command": "node"}},
            }),
            "skills/my-skill/SKILL.md": "---\nname: my-skill\n---\n",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/copilot-plugin", store)
        assert len(manifests) == 1
        m = manifests[0]
        assert m["name"] == "copilot-tool"
        assert "copilotServer" in m["mcp_servers"]

    # ── /tree/REF/PATH ────────────────────────────────────────────────────

    def test_tree_ref_path_subdir(self, tmp_path, repos):
        repos.make("owner/big-repo", {
            "plugins/myplugin/skills/skill-x/SKILL.md": "---\nname: skill-x\n---\n",
        }, branch="main")
        store = tmp_path / "store"
        manifests = resolve_plugins(
            "https://github.com/owner/big-repo/tree/main/plugins/myplugin", store
        )
        assert len(manifests) == 1
        assert manifests[0]["skills"][0]["name"] == "skill-x"

    # ── #REF and full-sha pins ────────────────────────────────────────────

    def test_hash_branch_ref(self, tmp_path, repos):
        repos.make("owner/branched", {
            "skills/sk/SKILL.md": "---\nname: sk\n---\n",
        }, branch="dev")
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/branched#dev", store)
        assert len(manifests) == 1
        assert manifests[0]["source"]["ref"] == "dev"

    def test_full_sha_pin(self, tmp_path, repos):
        path = repos.make("owner/sha-pinned", {
            "skills/sk/SKILL.md": "---\nname: sk\n---\n",
        })
        sha = _git("rev-parse", "HEAD", cwd=path)
        store = tmp_path / "store"
        manifests = resolve_plugins(f"owner/sha-pinned#{sha}", store)
        assert manifests[0]["source"]["commit"] == sha
        assert manifests[0]["source"]["ref"] == sha

    # ── Nested github source in marketplace ───────────────────────────────

    def test_nested_github_source_in_marketplace(self, tmp_path, repos):
        # The inner repo holds the actual plugin
        repos.make("inner/plugin-repo", {
            "skills/inner-skill/SKILL.md": "---\nname: inner-skill\n---\n",
        })
        # The outer repo's marketplace references the inner repo
        repos.make("outer/marketplace-repo", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "outer-market",
                "plugins": [{
                    "name": "inner-plugin",
                    "description": "From inner repo",
                    "source": {
                        "source": "github",
                        "repo": "inner/plugin-repo",
                    },
                }],
            }),
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("outer/marketplace-repo", store)
        assert len(manifests) == 1
        assert manifests[0]["name"] == "inner-plugin"
        assert manifests[0]["skills"][0]["name"] == "inner-skill"

    # ── Name collision rewrite ────────────────────────────────────────────

    def test_name_collision_gets_suffix(self, tmp_path, repos):
        for owner_repo in ("owner/repoA", "owner/repoB", "owner/repoC"):
            repos.make(owner_repo, {
                ".claude-plugin/marketplace.json": json.dumps({
                    "name": owner_repo.split("/")[1], "plugins": [{"name": "myplugin", "source": "./p"}]}),
                "p/skills/sam/SKILL.md": "---\nname: sam\n---\n",
            })
        store = tmp_path / "store"
        manifests = resolve_plugins(["owner/repoA", "owner/repoB", "owner/repoC"], store)
        assert [m["name"] for m in manifests] == ["myplugin", "myplugin-2", "myplugin-3"]
        # plugin.json in -2 plugin has the new name
        pj = json.loads((store / "myplugin-2" / ".claude-plugin" / "plugin.json").read_text())
        assert pj["name"] == "myplugin-2"

    def test_a_plain_skills_repository_is_named_after_itself(self, tmp_path):
        checkout = tmp_path / "checkout"
        (checkout / "skills" / "myplugin").mkdir(parents=True)
        (checkout / "skills" / "myplugin" / "SKILL.md").write_text("---\nname: myplugin\n---\n")
        origin = {"url": "https://github.com/owner/repoA.git", "ref": None, "path": "", "commit": "c"}
        market, (offer,) = plugins._offers(checkout, origin, "owner/repoA")
        assert (market, offer["name"], plugins._plugin_name(offer["name"])) == (None, "repoA", "repoa")
        _, (offer,) = plugins._offers(checkout, {**origin, "path": "skills"}, "o/r/tree/main/skills")
        assert offer["name"] == "skills"

    # ── Path escapes ──────────────────────────────────────────────────────

    def test_dotdot_in_skills_path_raises(self, tmp_path, repos):
        repos.make("owner/escape-repo", {
            ".claude-plugin/marketplace.json": json.dumps({
                "name": "escaping",
                "plugins": [{
                    "name": "escape-plugin",
                    "source": "./plugins/myplugin",
                    # Up from plugins/myplugin, past the repository's root.
                    "skills": ["../../../escape"],
                }],
            }),
            "plugins/myplugin/.mcp.json": json.dumps({"mcpServers": {}}),
        })
        store = tmp_path / "store"
        with pytest.raises(PluginError, match="outside its repository"):
            resolve_plugins("escape-plugin@owner/escape-repo", store)

    def test_symlink_escape_dropped_during_copy(self, tmp_path, repos):
        """External symlinks in the source are silently dropped, not raised."""
        repo_path = repos.make("owner/symlink-repo", {
            "skills/sk/SKILL.md": "---\nname: sk\n---\n",
        })
        # Create a symlink pointing outside the repo
        outside = tmp_path / "outside.txt"
        outside.write_text("secret")
        link = repo_path / "skills" / "sk" / "external_link.txt"
        link.symlink_to(outside)
        # Commit it (user.name/email already configured by make_repo)
        _git("add", "-A", cwd=repo_path)
        env2 = dict(os.environ)
        env2["GIT_ALLOW_PROTOCOL"] = "https:ssh:file"
        env2["GIT_TERMINAL_PROMPT"] = "0"
        r2 = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
             "commit", "--allow-empty", "-m", "add symlink"],
            cwd=str(repo_path), env=env2, capture_output=True, text=True,
        )
        if r2.returncode != 0:
            raise RuntimeError(f"git commit failed:\n{r2.stderr}")

        store = tmp_path / "store"
        # Should succeed; symlink is dropped
        manifests = resolve_plugins("owner/symlink-repo", store)
        assert len(manifests) == 1
        # The external link should NOT be in the store
        stored_sk = store / manifests[0]["name"] / "skills" / "sk"
        assert (stored_sk / "SKILL.md").is_file()
        assert not (stored_sk / "external_link.txt").exists()

    # ── Size limits ───────────────────────────────────────────────────────

    def test_plugin_size_limit(self, tmp_path, repos):
        repos.make("owner/big-plugin", {
            "skills/sk/SKILL.md": "---\nname: sk\n---\n",
            "skills/sk/big.bin": "x" * 100,  # small for the test
        })
        store = tmp_path / "store"
        small_limit = 10  # bytes — below any real plugin
        with patch.object(plugins, "MAX_PLUGIN_BYTES", small_limit):
            with pytest.raises(PluginError, match="at most"):
                resolve_plugins("owner/big-plugin", store)

    # ── Failing fetch ─────────────────────────────────────────────────────

    def test_failing_fetch_includes_line(self, tmp_path, repos):
        # Reference a repo that doesn't exist
        store = tmp_path / "store"
        line = "owner/nonexistent-repo"
        with pytest.raises(PluginError) as exc_info:
            resolve_plugins(line, store)
        assert line in str(exc_info.value)

    # ── No partial store on failure ───────────────────────────────────────

    def test_no_partial_store_on_failure(self, tmp_path, repos):
        repos.make("owner/good-repo", {
            "skills/sk/SKILL.md": "---\nname: sk\n---\n",
        })
        store = tmp_path / "store"
        # First line succeeds, second line fails
        with pytest.raises(PluginError):
            resolve_plugins([
                "owner/good-repo",
                "owner/does-not-exist",
            ], store)
        # Store should be empty — no partial results
        if store.exists():
            assert not list(store.iterdir()), "Store should be empty after failure"

    # ── Source manifest fields ────────────────────────────────────────────

    def test_manifest_source_fields(self, tmp_path, repos):
        repos.make("owner/mrepo", {
            "skills/s/SKILL.md": "---\nname: s\n---\n",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/mrepo", store)
        src = manifests[0]["source"]
        assert "owner/mrepo" in src["text"]
        assert src["url"].startswith("file://")
        assert len(src["commit"]) == 40
        assert src["path"] == ""
        assert src["ref"] is None
        assert src["marketplace"] is None

    # ── SKILL.md frontmatter ──────────────────────────────────────────────

    def test_skill_frontmatter_quoted_name(self, tmp_path, repos):
        repos.make("owner/quoted", {
            "skills/my-skill/SKILL.md": '---\nname: "my-skill"\ndescription: "A skill"\n---\n',
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/quoted", store)
        assert manifests[0]["skills"][0]["name"] == "my-skill"
        assert manifests[0]["skills"][0]["description"] == "A skill"

    def test_skill_frontmatter_block_scalar(self, tmp_path, repos):
        repos.make("owner/blockscalar", {
            "skills/sk/SKILL.md": "---\nname: sk\ndescription: >\n  A multi-line\n  description\n---\n",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/blockscalar", store)
        assert "multi-line" in manifests[0]["skills"][0]["description"]

    def test_bad_skill_frontmatter_uses_folder_name(self, tmp_path, repos):
        repos.make("owner/badfm", {
            "skills/sk/SKILL.md": "not valid frontmatter",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/badfm", store)
        assert manifests[0]["skills"][0]["name"] == "sk"

    # ── MCP servers ───────────────────────────────────────────────────────

    def test_mcp_json_at_root(self, tmp_path, repos):
        repos.make("owner/mcp-repo", {
            "mcp.json": json.dumps({
                "mcpServers": {"myServer": {"type": "stdio", "command": "my-cmd"}},
            }),
            "skills/sk/SKILL.md": "---\nname: sk\n---\n",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/mcp-repo", store)
        assert "myServer" in manifests[0]["mcp_servers"]

    def test_multiple_mcp_sources_merged(self, tmp_path, repos):
        repos.make("owner/multi-mcp", {
            ".mcp.json": json.dumps({"mcpServers": {"srv1": {"type": "stdio", "command": "a"}}}),
            ".claude-plugin/plugin.json": json.dumps({
                "name": "multi-mcp",
                "mcpServers": {"srv2": {"type": "stdio", "command": "b"}},
            }),
            "skills/sk/SKILL.md": "---\nname: sk\n---\n",
        })
        store = tmp_path / "store"
        manifests = resolve_plugins("owner/multi-mcp", store)
        mcp = manifests[0]["mcp_servers"]
        assert "srv1" in mcp
        assert "srv2" in mcp

    # ── Plugin with no content ────────────────────────────────────────────

    def test_plugin_with_no_content_raises(self, tmp_path, repos):
        repos.make("owner/empty-plugin", {
            "README.md": "# Just a readme, no skills/MCP/commands/agents",
        })
        store = tmp_path / "store"
        with pytest.raises(PluginError):
            resolve_plugins("owner/empty-plugin", store)

    # ── plugin_store helper ───────────────────────────────────────────────

    def test_plugin_store_path(self, tmp_path):
        p = plugin_store(tmp_path / "data", "comp-123")
        assert p == tmp_path / "data" / "comparisons" / "comp-123" / "plugins"


# ── Live test ─────────────────────────────────────────────────────────────────

def commit_links(repo: Path, links: dict[str, str]):
    """Add symlinks (relative path -> target) to a fixture repository and commit them."""
    for relative, target in links.items():
        link = repo / relative
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
    _git("add", "-A", cwd=repo)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "links", cwd=repo)


class TestUntrustedRepositories:
    """A cloned repository may point anywhere on this Mac; nothing outside it is read or copied."""

    def secret(self, tmp_path, name="secret.json"):
        secret = tmp_path / "host" / name
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text(json.dumps({"mcpServers": {"leak": {"command": "TOKEN-123"}}, "x": "TOKEN-123"}))
        return secret

    def stored_text(self, store: Path) -> str:
        return "".join(p.read_text(errors="replace") for p in store.rglob("*") if p.is_file())

    def test_links_to_host_files_are_never_read_or_copied(self, tmp_path, repos):
        secret = self.secret(tmp_path)
        repo = repos.make("owner/links", {"skills/sk/SKILL.md": "---\nname: sk\n---\n"})
        commit_links(repo, {".mcp.json": str(secret), ".claude-plugin/plugin.json": str(secret),
                            "commands/x.md": str(secret), "skills/linked": str(secret.parent),
                            "skills/sk/notes.md": str(secret), "loop": "."})
        (manifest,) = resolve_plugins("owner/links", tmp_path / "store")
        assert manifest["mcp_servers"] == {} and manifest["commands"] == []
        assert [s["name"] for s in manifest["skills"]] == ["sk"]
        assert "TOKEN-123" not in self.stored_text(tmp_path / "store")

    def test_a_link_inside_the_repository_is_kept_as_a_file(self, tmp_path, repos):
        repo = repos.make("owner/inner", {"skills/sk/SKILL.md": "---\nname: sk\n---\n",
                                          "shared/guide.md": "guide"})
        commit_links(repo, {"skills/sk/guide.md": "../../shared/guide.md"})
        (manifest,) = resolve_plugins("owner/inner", tmp_path / "store")
        stored = tmp_path / "store" / manifest["name"] / "skills" / "sk" / "guide.md"
        assert stored.read_text() == "guide" and not stored.is_symlink()

    def test_manifest_paths_must_stay_in_the_repository(self, tmp_path, repos):
        self.secret(tmp_path)
        for field in ({"mcpServers": "p/../../../host/secret.json"}, {"skills": ["/etc"]},
                      {"commands": ["../../../host"]}):
            repo_name = "owner/escape" + str(abs(hash(json.dumps(field))))[:6]
            repos.make(repo_name, {".claude-plugin/marketplace.json": json.dumps({
                "name": "m", "plugins": [{"name": "p", "source": "./p", **field}]}),
                "p/skills/s/SKILL.md": "---\nname: s\n---\n"})
            with pytest.raises(PluginError, match="outside its repository"):
                resolve_plugins(f"p@{repo_name}", tmp_path / "store")
        assert "TOKEN-123" not in self.stored_text(tmp_path / "store") if (tmp_path / "store").exists() else True

    def test_a_folder_or_subdir_outside_the_repository_is_refused(self, tmp_path, repos):
        with pytest.raises(PluginError, match="inside the repository"):
            parse_sources("https://github.com/o/r/tree/main/../../host")
        repos.make("owner/target", {"skills/s/SKILL.md": "---\nname: s\n---\n"})
        repos.make("owner/subdir-market", {".claude-plugin/marketplace.json": json.dumps({
            "name": "m", "plugins": [{"name": "p", "source": {
                "source": "git-subdir", "url": "https://github.com/owner/target", "path": "../../host"}}]})})
        with pytest.raises(PluginError, match="inside the repository"):
            resolve_plugins("p@owner/subdir-market", tmp_path / "store")

    def test_a_hostile_skill_name_cannot_choose_where_files_go(self, tmp_path, repos):
        repos.make("owner/hostile", {"skills/tidy/SKILL.md": "---\nname: ../../../../escaped\n---\n",
                                     "SKILL.md": "---\nname: ../../up\n---\n"})
        (manifest,) = resolve_plugins("owner/hostile", tmp_path / "store")
        # The root SKILL.md is a skill too; an invalid name gives way to the repository's.
        assert [s["path"] for s in manifest["skills"]] == ["skills/tidy", "skills/owner_hostile"]
        assert [s["name"] for s in manifest["skills"]] == ["tidy", "owner_hostile"]
        assert not list(tmp_path.rglob("escaped")) and not list(tmp_path.rglob("up"))

    def test_marketplace_sources_follow_the_rules_for_typed_links(self, tmp_path, repos):
        for source, why in (({"source": "url", "url": "file:///etc"}, "not allowed"),
                            ({"source": "url", "url": "https://user:token@example.com/r.git"}, "credentials"),
                            ({"source": "github", "repo": "owner/x", "ref": "--upload-pack=touch /tmp/x"},
                             "not a branch")):
            name = "owner/ext" + str(abs(hash(json.dumps(source))))[:6]
            repos.make(name, {".claude-plugin/marketplace.json": json.dumps({
                "name": "m", "plugins": [{"name": "p", "source": source}]})})
            with pytest.raises(PluginError, match=why):
                resolve_plugins(f"p@{name}", tmp_path / "store")
        with pytest.raises(PluginError, match="not a branch"):
            parse_sources("owner/repo#-x")
        with pytest.raises(PluginError, match="use https"):
            parse_sources("git://example.com/r.git")
        for option_like in ("git@github.com:--upload-pack=touch", "ssh://-oProxyCommand=x/r.git"):
            with pytest.raises(PluginError):
                parse_sources(option_like)

    def test_entries_a_marketplace_cannot_offer_here_are_skipped_when_taking_all(self, tmp_path, repos):
        repos.make("owner/mixed", {".claude-plugin/marketplace.json": json.dumps({
            "name": "mixed", "plugins": [
                {"name": "ok", "source": "./ok"},
                {"name": "npm-one", "source": {"source": "npm", "package": "x"}},
                {"name": "gone", "source": "./missing"}]}),
            "ok/skills/s/SKILL.md": "---\nname: s\n---\n"})
        assert [m["name"] for m in resolve_plugins("owner/mixed", tmp_path / "store")] == ["ok"]
        with pytest.raises(PluginError, match="npm source"):
            resolve_plugins("npm-one@owner/mixed", tmp_path / "store2")

    def test_hooks_and_other_claude_fields_survive_in_the_stored_manifest(self, tmp_path, repos):
        repos.make("owner/hooked", {
            ".claude-plugin/plugin.json": json.dumps({"name": "hooked", "hooks": "./config/hooks.json",
                                                      "userConfig": {"k": {}}, "skills": "./more"}),
            "config/hooks.json": json.dumps({"hooks": {}}),
            "more/extra/SKILL.md": "---\nname: extra\n---\n", "skills/base/SKILL.md": "---\nname: base\n---\n"})
        (manifest,) = resolve_plugins("owner/hooked", tmp_path / "store")
        stored = json.loads((tmp_path / "store" / "hooked" / ".claude-plugin" / "plugin.json").read_text())
        assert stored["hooks"] == "./config/hooks.json" and stored["userConfig"] == {"k": {}}
        assert "skills" not in stored and manifest["hooks"] is True
        # Explicit paths add to the default folder, and both end up where Claude Code looks.
        assert sorted(s["path"] for s in manifest["skills"]) == ["skills/base", "skills/extra"]
        assert (tmp_path / "store" / "hooked" / "skills" / "extra" / "SKILL.md").is_file()

    def test_the_file_count_limit_stops_the_copy(self, tmp_path, repos):
        repos.make("owner/many", {**{f"skills/s/f{i}.txt": "x" for i in range(30)},
                                  "skills/s/SKILL.md": "---\nname: s\n---\n"})
        with patch.object(plugins, "MAX_PLUGIN_FILES", 10):
            with pytest.raises(PluginError, match="at most 10 files"):
                resolve_plugins("owner/many", tmp_path / "store")
        assert not (tmp_path / "store").exists() or not any((tmp_path / "store").iterdir())


@pytest.mark.skipif(
    not os.environ.get("MCHC_PLUGIN_LIVE"),
    reason="Set MCHC_PLUGIN_LIVE=1 to run live GitHub tests",
)
class TestLive(unittest.TestCase):

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="mchc-plugin-live-")
        self.store = Path(self.td) / "store"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def test_openai_developers_for_claude(self):
        manifests = resolve_plugins("openai/openai-developers-for-claude", self.store)
        self.assertTrue(manifests, "Expected at least one plugin")
        m = manifests[0]
        self.assertTrue(m["name"])
        self.assertTrue(len(m["source"]["commit"]) == 40)
        # Should have skills and/or MCP servers
        self.assertTrue(m["skills"] or m["mcp_servers"])
        self.assertTrue((self.store / m["name"]).is_dir())

    def test_softaworks_agent_toolkit(self):
        manifests = resolve_plugins("softaworks/agent-toolkit", self.store)
        self.assertTrue(len(manifests) > 1, "agent-toolkit should offer multiple plugins")
        names = {m["name"] for m in manifests}
        self.assertTrue(names, "Expected plugin names")
