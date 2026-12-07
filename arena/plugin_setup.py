# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Put a comparison's plugins into a run's private HOME before its first turn.

Every harness gets each stored plugin (arena/plugins.py) as HOME/.mchc/plugins/<name>/, with
HOME/.mchc/plugin-data/<name>/ for its state. Claude Code loads that folder as a plugin. Codex,
Kiro and GitHub Copilot do not load Claude Code plugins, so they also get its skills in their own
skills folder, and its MCP servers through their adapters (turn_plugins); commands, agents and
hooks are Claude Code's alone, and the report says so. HOME persists across a run's turns, so
this happens once; on AgentCore the HOME travels to the microVM with each job.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path, PurePosixPath

from .plugins import plugin_store

PLUGINS = ".mchc/plugins"
PLUGIN_DATA = ".mchc/plugin-data"
# The folders host_setup._apply_skills_dirs fills for the same harnesses.
SKILLS = {"codex": ".agents/skills", "kiro": ".kiro/skills", "copilot": ".copilot/skills"}
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")


def _inside(home: Path, relative: str) -> Path:
    """HOME/relative, refusing a symlink on the way: later turns' HOME came back from the harness."""
    path = home
    for part in PurePosixPath(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Plugins are not installed through the symlink {path}")
    return path


def _copy(source: Path, destination: Path):
    """Copy a stored folder whole or not at all; the store holds no symlinks, and none are taken."""
    partial = destination.with_name(destination.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    shutil.copytree(source, partial, symlinks=True,
                    ignore=lambda folder, names: [n for n in names if (Path(folder) / n).is_symlink()])
    partial.rename(destination)


def install_into_home(harness: str, plugins: list[dict], store: Path, home: Path, *,
                      inherit_host_setup: bool = False) -> dict:
    """Install each plugin in *home* on the run's first turn; report what each harness got.

    A plugin missing from the store is an error, so the turn fails clearly rather than running
    without it. Returns {"plugins": [{"name", "commit", "applied": [...],
    "skipped": [{"item", "reason"}]}]}; a plugin installed by an earlier turn is reported as such.
    """
    report = []
    for manifest in plugins:
        name = manifest["name"]
        if not _NAME.fullmatch(name):
            raise ValueError(f"Invalid plugin name {name!r}")
        source = Path(store) / name
        if not source.is_dir():
            raise FileNotFoundError(f"Plugin {name!r} is missing from this comparison's plugin store {source}")
        entry = {"name": name, "commit": (manifest.get("source") or {}).get("commit"),
                 "applied": [], "skipped": []}
        report.append(entry)
        target = _inside(home, f"{PLUGINS}/{name}")
        if target.exists():
            entry["applied"].append("installed by an earlier turn")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy(source, target)
        _inside(home, f"{PLUGIN_DATA}/{name}").mkdir(parents=True, exist_ok=True)
        entry["applied"].append("plugin folder")
        skills = manifest.get("skills") or []
        parts = ([f"command:{c}" for c in manifest.get("commands") or []]
                 + [f"agent:{a}" for a in manifest.get("agents") or []]
                 + (["hooks"] if manifest.get("hooks") else []))
        if harness == "claude":
            entry["applied"] += [f"skill:{s['name']}" for s in skills] + parts
            continue
        entry["skipped"] += [{"item": part, "reason": "Claude Code only"} for part in parts]
        if harness == "codex" and inherit_host_setup:
            entry["skipped"] += [{"item": f"skill:{s['name']}",
                                  "reason": "Codex reads skills from your own HOME when it inherits your setup"}
                                 for s in skills]
            continue
        for skill in skills:
            # A skill's folder is named as its frontmatter says, so it keeps that name.
            folder = PurePosixPath(skill["path"]).name
            origin = source / skill["path"]
            if folder in ("", ".", "..") or not origin.resolve().is_relative_to(source.resolve()) \
                    or not origin.is_dir():
                entry["skipped"].append({"item": f"skill:{skill['name']}", "reason": "not a skill folder"})
                continue
            destination = _inside(home, f"{SKILLS[harness]}/{folder}")
            if destination.exists():
                entry["skipped"].append({"item": f"skill:{skill['name']}",
                                         "reason": f"{SKILLS[harness]}/{folder} already exists"})
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            _copy(origin, destination)
            entry["applied"].append(f"skill:{skill['name']}")
    return {"plugins": report}


def install_run_plugins(root: Path, run: dict, home: Path, *, inherit_host_setup: bool = False) -> dict:
    """install_into_home for a run record, from its comparison's plugin store."""
    plugins = run.get("plugins") or []
    if not plugins:
        return {"plugins": []}
    return install_into_home(run["harness"], plugins, plugin_store(root, run["comparison_id"]), home,
                             inherit_host_setup=inherit_host_setup)


def turn_plugins(plugins: list[dict], runtime_home: str | None) -> list[dict]:
    """The turn.json "plugins" entries, with paths as the harness sees them where it runs.

    [{"name", "path": <HOME>/.mchc/plugins/<name>, "data": <HOME>/.mchc/plugin-data/<name>,
      "mcp_servers": <Claude Code .mcp.json form>, "skills": [names]}]
    """
    if not plugins or not runtime_home:
        return []
    return [{"name": p["name"], "path": f"{runtime_home}/{PLUGINS}/{p['name']}",
             "data": f"{runtime_home}/{PLUGIN_DATA}/{p['name']}",
             "mcp_servers": p.get("mcp_servers") or {},
             "skills": [s["name"] for s in p.get("skills") or []]} for p in plugins]
