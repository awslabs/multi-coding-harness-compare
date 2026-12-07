# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Plugins a comparison adds to every harness, fetched from git when the comparison is created.

A person lists plugins the way they would add them in a coding CLI, one per line (or separated
by ";"):

  owner/repo                                    GitHub shorthand: every plugin the repository offers
  https://github.com/owner/repo[.git]           any https git URL; ssh (git@host:path, ssh://) too
  https://github.com/owner/repo/tree/REF/PATH   a branch, tag or commit, and a folder in it
  SOURCE#REF                                    a branch, tag or full commit of any source above
  NAME@SOURCE                                   only the plugin NAME from that source
  NAME@MARKETPLACE                              a marketplace named by a line above, or one this
                                                Mac's Claude Code knows; fetched fresh from its git
  /plugin marketplace add SOURCE                the CLI commands themselves, pasted as typed
  /plugin install NAME@MARKETPLACE              (also "claude|codex|copilot plugin ...")

As in the CLI, a marketplace that install lines name gives only the plugins they name; any other
source gives every plugin it offers, for the harnesses to pick from. Nothing is packaged or cached
between comparisons: every comparison fetches what its sources point at now, and records the
commit it got, so all of its slots, and every later turn, see the same files. A repository may
use any common layout: a Claude Code marketplace or plugin, a Codex or GitHub Copilot plugin, or a
plain folder of Agent Skills (SKILL.md). Each plugin is copied, without its git history, into the
comparison's plugin store as a Claude Code plugin directory with its components in the default
places (skills/, commands/, agents/, .mcp.json, .claude-plugin/plugin.json), so what Claude Code
loads from it is what the manifest gives the other harnesses:

  {"name": "openai-developers",                       # unique in the comparison, [a-z0-9][a-z0-9._-]*
   "description": "Build with OpenAI APIs ...",       # "" when the source gives none
   "version": "1.0.0" | None,
   "source": {"text": <the line as typed>, "url": <git URL fetched>, "ref": <requested ref> | None,
              "commit": <40-hex commit fetched>, "path": <folder in the repository> | "",
              "marketplace": <marketplace name> | None},
   "skills": [{"name": "openai-docs", "description": "...", "path": "skills/openai-docs"}],
   "mcp_servers": {"openaiDeveloperDocs": {"type": "http", "url": "https://..."}},
   "commands": ["commands/x.md"], "agents": ["agents/y.md"], "hooks": False,
   "size_bytes": 12345}

Paths are relative to the stored plugin directory, ``<store>/<name>/``. ``mcp_servers`` holds the
plugin's servers in Claude Code's ``.mcp.json`` form, unexpanded (``${CLAUDE_PLUGIN_ROOT}``,
``${VAR}``); each harness adapter translates them. A cloned repository is untrusted: every symlink
that leaves it, dangles or names a folder is removed before anything in it is read, and every path
its manifests name must stay inside it. A plugin's files are never executed here: its MCP servers
and hooks run only inside the harness's own sandbox, with the harness's permissions.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

MAX_SOURCES = 20                     # lines per comparison
MAX_PLUGINS = 100                    # plugins per comparison, after expanding marketplaces
MAX_PLUGIN_BYTES = 50 * 1024 * 1024  # one stored plugin
MAX_PLUGIN_FILES = 10_000            # one stored plugin
MAX_TOTAL_BYTES = 200 * 1024 * 1024  # every stored plugin of a comparison
MAX_REPOSITORIES = 30                # distinct repositories fetched for one comparison
FETCH_SECONDS = 120                  # one git command
# Protocols git may use, for every fetch (GIT_ALLOW_PROTOCOL). Tests add "file".
ALLOWED_PROTOCOLS = "https:ssh"

_MARKETPLACES = (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json",
                 ".github/plugin/marketplace.json")
_MANIFESTS = (".claude-plugin/plugin.json", "plugin.json", ".codex-plugin/plugin.json",
              ".github/plugin/plugin.json", ".github/plugin.json")
_CLAUDE_MANIFEST = ".claude-plugin/plugin.json"
# What a manifest that is not Claude Code's may say about itself in the stored plugin.json.
_METADATA = ("description", "version", "author", "homepage", "repository", "license", "keywords")
# Claude Code fields a marketplace entry may define for a plugin without its own manifest.
_ENTRY_FIELDS = ("hooks", "lspServers", "outputStyles", "userConfig", "channels")


class PluginError(ValueError):
    """A plugin line that cannot be used, with a message for the person who typed it."""


def plugin_store(root: Path, comparison_id: str) -> Path:
    """Where a comparison's plugins are stored: <data root>/comparisons/<id>/plugins."""
    return Path(root) / "comparisons" / comparison_id / "plugins"


def _github_url(owner: str, repo: str) -> str:
    """The clone URL of a GitHub repository (tests point it at local repositories)."""
    return f"https://github.com/{owner}/{repo}.git"


# ── Lines ─────────────────────────────────────────────────────────────────────────────

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SHA = re.compile(r"[0-9a-f]{40}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
_TYPED_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_OWNER_REPO = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)")
# user@host:path, git's scp-like ssh form. No part may start with "-" (an option to ssh or git).
_SCP = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)@([A-Za-z0-9][A-Za-z0-9.-]*):(?![/-])(.+)")
_GITHUB_HOSTS = ("github.com", "www.github.com")
_CLI = re.compile(r"(?:/|(?:claude|codex|kiro|copilot)\s+)plugins?\s+(?:marketplace\s+)?(?:add|install)\s+",
                  re.IGNORECASE)
_VALUE_FLAGS = ("--scope", "-s", "--workspace", "--marketplace", "--ref", "--sparse")
_PLAIN_FLAGS = ("-y", "--yes")


def parse_sources(text: str | list[str]) -> list[dict]:
    """Check plugin lines without fetching anything; raise PluginError for the first bad one.

    Accepts the whole text (newline- or ";"-separated) or a list of lines; blank lines and lines
    starting with "#" are ignored. Returns one entry per line, in order:
      {"line": <as typed>, "kind": "source", "url": ..., "ref": ... | None, "path": "...",
       "plugin": <NAME of NAME@SOURCE> | None}
      {"line": <as typed>, "kind": "install", "plugin": NAME, "marketplace": MARKETPLACE}
    """
    raw = re.split(r"[;\n]", text) if isinstance(text, str) else list(text)
    lines = [line for item in raw if (line := str(item).strip()) and not line.startswith("#")]
    if len(lines) > MAX_SOURCES:
        raise PluginError(f"{len(lines)} plugin lines; at most {MAX_SOURCES} are allowed")
    return [_parse_line(line) for line in lines]


def _parse_line(line: str) -> dict:
    if _CONTROL.search(line):
        raise PluginError(f"Line {line!r}: contains control characters")
    command = _CLI.match(line)
    tokens = (line[command.end():] if command else line).split()
    options, positional = {}, []
    while tokens:
        token = tokens.pop(0)
        if token in _VALUE_FLAGS:
            if not tokens:
                raise PluginError(f"Line {line!r}: {token} needs a value")
            options[token] = tokens.pop(0)
        elif token in _PLAIN_FLAGS:
            continue
        elif token.startswith("-"):
            raise PluginError(f"Line {line!r}: unknown option {token}")
        else:
            positional.append(token)
    if len(positional) != 1:
        raise PluginError(f"Line {line!r}: give one plugin source or NAME@MARKETPLACE per line")
    argument = positional[0]
    if "--marketplace" in options:  # claude plugin install NAME --marketplace SOURCE
        argument = f"{argument}@{options['--marketplace']}"
    if "--ref" in options and "#" not in argument:
        argument = f"{argument}#{options['--ref']}"
    if not _SCP.fullmatch(argument.partition("#")[0]) and "://" not in argument.partition("@")[0] \
            and "@" in argument:
        name, _, rest = argument.partition("@")
        if not _TYPED_NAME.fullmatch(name):
            raise PluginError(f"Line {line!r}: {name!r} is not a plugin name")
        if "/" in rest or ":" in rest:
            url, ref, path = _parse_source(rest, line)
            return {"line": line, "kind": "source", "url": url, "ref": ref, "path": path, "plugin": name}
        if not _TYPED_NAME.fullmatch(rest):
            raise PluginError(f"Line {line!r}: {rest!r} is not a marketplace name")
        return {"line": line, "kind": "install", "plugin": name, "marketplace": rest}
    url, ref, path = _parse_source(argument, line)
    return {"line": line, "kind": "source", "url": url, "ref": ref, "path": path, "plugin": None}


def _check_ref(ref: str | None, line: str) -> str | None:
    if ref is not None and (not _REF.fullmatch(ref) or ".." in ref):
        raise PluginError(f"Line {line!r}: {ref!r} is not a branch, tag or commit")
    return ref


def _check_path(path: str, line: str) -> str:
    parts = PurePosixPath(path).parts
    if path.startswith("/") or ".." in parts:
        raise PluginError(f"Line {line!r}: the folder {path!r} must be inside the repository")
    return "/".join(part for part in parts if part != ".")


def _parse_source(source: str, line: str) -> tuple[str, str | None, str]:
    """(git URL, ref, folder) of one source; the rules hold for marketplace entries' sources too."""
    source, hash_mark, ref = source.strip().partition("#")
    ref = _check_ref(ref.strip() or None, line) if hash_mark else None
    scp = _SCP.fullmatch(source)
    if scp:
        return source, ref, ""
    if source.startswith(("/", "./", "../", "~")) or source in (".", ".."):
        raise PluginError(f"Line {line!r}: local folders are not plugin sources; give its git link")
    if "://" not in source:
        shorthand = _OWNER_REPO.fullmatch(source)
        if not shorthand:
            raise PluginError(f"Line {line!r}: not a git URL, owner/repo, or NAME@MARKETPLACE")
        return _github_url(*shorthand.groups()), ref, ""
    scheme = source.split("://", 1)[0].lower()
    if scheme in ("http", "git"):
        raise PluginError(f"Line {line!r}: {scheme}:// is not encrypted; use https://")
    if scheme not in ("https", "ssh"):
        raise PluginError(f"Line {line!r}: {scheme}:// is not allowed; use https:// or ssh://")
    parsed = urlparse(source)
    host = parsed.hostname or ""
    if parsed.password or (scheme == "https" and parsed.username):
        raise PluginError(f"Line {line!r}: links carry no credentials; git uses this Mac's "
                          "credential helper or ssh agent")
    if not host or host.startswith("-") or (parsed.username or "").startswith("-"):
        raise PluginError(f"Line {line!r}: {source!r} has no usable host")
    if host.lower() not in _GITHUB_HOSTS:
        return source, ref, ""
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 4 and parts[2] == "tree":  # /owner/repo/tree/REF[/PATH]
        tree_ref = _check_ref(parts[3], line)
        return (_github_url(parts[0], parts[1].removesuffix(".git")), ref or tree_ref,
                _check_path("/".join(parts[4:]), line))
    if len(parts) != 2:
        raise PluginError(f"Line {line!r}: link a repository, or a folder as .../tree/REF/PATH")
    return _github_url(parts[0], parts[1].removesuffix(".git")), ref, ""


# ── Fetching ──────────────────────────────────────────────────────────────────────────

def _git(args: list[str], cwd: Path, seconds: float, line: str) -> str:
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": ALLOWED_PROTOCOLS,
                   "GIT_LFS_SKIP_SMUDGE": "1"}
    command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "submodule.recurse=false",
               "-c", "advice.detachedHead=false", *args]
    try:
        result = subprocess.run(command, cwd=cwd, env=environment, capture_output=True, text=True,
                                timeout=seconds)
    except subprocess.TimeoutExpired:
        raise PluginError(f"Line {line!r}: git timed out after {seconds:g}s") from None
    if result.returncode:
        tail = "\n".join(result.stderr.strip().splitlines()[-5:])
        raise PluginError(f"Line {line!r}: git could not fetch it:\n{tail}")
    return result.stdout.strip()


def _fetch(url: str, ref: str | None, checkout: Path, seconds: float, line: str) -> str:
    """Shallow-fetch url at ref into checkout, make it safe to read, and return its commit."""
    if ref and _SHA.fullmatch(ref):
        checkout.mkdir(parents=True)
        _git(["init", "-q"], checkout, seconds, line)
        _git(["fetch", "--depth", "1", "--no-tags", "--", url, ref], checkout, seconds, line)
        _git(["checkout", "-q", "--detach", "FETCH_HEAD"], checkout, seconds, line)
    else:
        _git(["clone", "-q", "--depth", "1", "--no-tags", "--single-branch",
              *(["--branch", ref] if ref else []), "--", url, str(checkout)], checkout.parent, seconds, line)
    commit = _git(["rev-parse", "HEAD"], checkout, seconds, line)
    _sanitize(checkout)
    return commit


def _sanitize(checkout: Path):
    """Remove every symlink that dangles, loops, leaves the checkout, or names a folder.

    git checks symlinks out as the repository says, so a link may point at any file on this
    Mac. With these gone, nothing read or copied from the checkout is outside it, and no copy
    can loop.
    """
    root = checkout.resolve()
    for folder, folders, files in os.walk(checkout):
        if ".git" in folders:
            folders.remove(".git")
        for name in folders + files:
            path = Path(folder) / name
            if not path.is_symlink():
                continue
            try:
                target = path.resolve(strict=True)
            except (OSError, RuntimeError):
                target = None
            if target is None or target.is_dir() or not target.is_relative_to(root) \
                    or (root / ".git") in (target, *target.parents):
                path.unlink()


# ── Reading a checkout ────────────────────────────────────────────────────────────────

def _inside(base: Path, relative: str, checkout: Path, line: str, what: str) -> Path:
    """base/relative, which must stay inside the checkout."""
    relative = str(relative)
    while relative.startswith("./"):
        relative = relative[2:]
    path = (base / relative).resolve() if relative not in ("", ".") else base.resolve()
    if relative.startswith("/") or not path.is_relative_to(checkout.resolve()):
        raise PluginError(f"Line {line!r}: {what} {relative!r} is outside its repository")
    return path


def _json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        return None


def _frontmatter(skill: Path) -> tuple[str, str]:
    """(name, description) from a SKILL.md's YAML frontmatter; ("", "") when it has none."""
    try:
        lines = (skill / "SKILL.md").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "", ""
    if not lines or lines[0].strip() != "---":
        return "", ""
    values, index = {}, 1
    while index < len(lines) and lines[index].strip() != "---":
        match = re.match(r"([A-Za-z_][\w-]*)\s*:\s*(.*)$", lines[index])
        index += 1
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if value[:1] in (">", "|") and value[1:] in ("", "-", "+"):
            block = []
            while index < len(lines) and lines[index].strip() != "---" and \
                    (not lines[index].strip() or lines[index][:1] in (" ", "\t")):
                block.append(lines[index].strip())
                index += 1
            value = (" " if value[0] == ">" else "\n").join(part for part in block if part)
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values.get("name", ""), values.get("description", "")


def _skill_folders(folder: Path) -> list[Path]:
    """The skill folders (each holding SKILL.md) directly inside folder."""
    if not folder.is_dir():
        return []
    return [child for child in sorted(folder.iterdir())
            if child.is_dir() and not child.name.startswith(".") and (child / "SKILL.md").is_file()]


def _plugin_name(name: str) -> str:
    name = re.sub(r"[^a-z0-9._-]+", "-", str(name).lower()).strip("-._")
    return name if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name) else "plugin"


def _skill_name(name: str) -> str | None:
    """A frontmatter name the Agent Skills format allows, else None."""
    return name if len(name) <= 64 and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) else None


# ── Discovery ─────────────────────────────────────────────────────────────────────────

def _offers(checkout: Path, origin: dict, line: str) -> tuple[str | None, list[dict]]:
    """(marketplace name or None, the plugins a fetched source offers, not yet resolved)."""
    base = _inside(checkout, origin["path"], checkout, line, "folder")
    if not base.is_dir():
        raise PluginError(f"Line {line!r}: {origin['path']!r} is not a folder of the repository")
    for relative in _MARKETPLACES:
        data = _json(base / relative)
        if isinstance(data, dict) and isinstance(data.get("plugins"), list):
            market = str(data.get("name") or "") or None
            metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            return market, [{"name": entry["name"], "entry": entry, "base": base, "checkout": checkout,
                             "origin": origin, "marketplace": market,
                             "marketplace_version": metadata.get("version"),
                             "plugin_root": str(metadata.get("pluginRoot") or "")}
                            for entry in data["plugins"]
                            if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"]]
    manifest = _manifest(base)[0] or {}
    repository = PurePosixPath(urlparse(origin["url"]).path or origin["url"]).name.removesuffix(".git")
    name = str(manifest.get("name") or (PurePosixPath(origin["path"]).name if origin["path"] else repository))
    return None, [{"name": name, "entry": None, "root": base, "checkout": checkout, "origin": origin,
                   "marketplace": None, "marketplace_version": None}]


def _manifest(root: Path) -> tuple[dict | None, bool]:
    """A plugin folder's own manifest and whether it is Claude Code's."""
    for relative in _MANIFESTS:
        data = _json(root / relative)
        if isinstance(data, dict):
            return data, relative == _CLAUDE_MANIFEST
    return None, False


def _candidate(offer: dict, line: str, fetch) -> dict:
    """Locate an offered plugin's folder, fetching a marketplace entry's own repository."""
    entry, checkout, origin = offer["entry"], offer["checkout"], offer["origin"]
    if entry is None:
        root = offer["root"]
    else:
        source = entry.get("source")
        if isinstance(source, str):
            root = _inside(offer["base"], str(PurePosixPath(offer["plugin_root"] or ".") / source),
                           checkout, line, f"plugin {offer['name']!r}")
        elif isinstance(source, dict) and source.get("source") in ("github", "url", "git", "git-subdir"):
            kind, ref = source["source"], source.get("sha") or source.get("ref")
            text = str(source.get("repo") if kind == "github" else source.get("url") or "")
            url, _, _ = _parse_source(text, line)
            path = _check_path(str(source.get("path") or ""), line) if kind == "git-subdir" else ""
            origin = {"url": url, "ref": _check_ref(ref, line), "path": path}
            checkout, origin["commit"] = fetch(url, origin["ref"], line)
            root = _inside(checkout, path, checkout, line, f"plugin {offer['name']!r}")
        else:
            kind = source.get("source") if isinstance(source, dict) else type(source).__name__
            raise PluginError(f"Line {line!r}: plugin {offer['name']!r} comes from a {kind} source, "
                              "which only git sources can replace here")
    if not root.is_dir():
        raise PluginError(f"Line {line!r}: plugin {offer['name']!r} has no folder in its repository")
    manifest, claude = _manifest(root)
    return {**offer, "root": root, "checkout": checkout, "origin": origin, "manifest": manifest,
            "claude_manifest": claude, "plain": entry is None and manifest is None}


def _components(plugin: dict, line: str) -> dict:
    """What the plugin holds: Claude Code reads its default folders and adds any explicit paths."""
    root, checkout = plugin["root"], plugin["checkout"]
    specs: dict[str, list] = {}
    for source in (plugin["manifest"] or {}, plugin["entry"] or {}):
        for key in ("skills", "commands", "agents", "mcpServers", "hooks"):
            if key in source:
                specs.setdefault(key, []).extend(source[key] if isinstance(source[key], list) else [source[key]])

    def explicit(key):
        for value in specs.get(key, []):
            if isinstance(value, dict) and key == "commands":  # an object map: name -> {source}
                value = [item.get("source") for item in value.values() if isinstance(item, dict)]
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, str):
                    yield _inside(root, item, checkout, line, key)

    skills: dict[str, Path] = {}  # stored folder name -> source folder
    def add_skill(folder: Path):
        name = folder.name if folder != root else (
            _skill_name(_frontmatter(folder)[0]) or _plugin_name(plugin["name"]))
        skills.setdefault(name, folder)
    for folder in _skill_folders(root / "skills"):
        add_skill(folder)
    for path in explicit("skills"):
        for folder in [path] if (path / "SKILL.md").is_file() else _skill_folders(path):
            add_skill(folder)
    if plugin["plain"]:
        if (root / "SKILL.md").is_file():
            add_skill(root)
        elif not (root / "skills").is_dir():
            for folder in _skill_folders(root):
                add_skill(folder)

    def markdown(key):
        found = sorted(path for path in (root / key).rglob("*.md") if path.is_file()) \
            if (root / key).is_dir() else []
        for path in explicit(key):
            found.extend(sorted(p for p in path.rglob("*.md") if p.is_file()) if path.is_dir()
                         else [path] if path.is_file() and path.suffix == ".md" else [])
        return list(dict.fromkeys(found))

    servers: dict = {}
    for value in [root / ".mcp.json", root / "mcp.json", *specs.get("mcpServers", [])]:
        if isinstance(value, str):
            value = _inside(root, value, checkout, line, "mcpServers")
        data = _json(value) if isinstance(value, Path) else value
        if isinstance(data, dict):
            data = data.get("mcpServers", data)
            servers.update({k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {})
    hooks = bool(specs.get("hooks")) or (root / "hooks" / "hooks.json").is_file() or (root / "hooks.json").is_file()
    return {"skills": skills, "commands": markdown("commands"), "agents": markdown("agents"),
            "mcp_servers": servers, "hooks": hooks,
            "command_map": any(isinstance(value, dict) for value in specs.get("commands", []))}


class _Budget:
    def __init__(self, line: str):
        self.line, self.bytes, self.files = line, 0, 0

    def add(self, size: int):
        self.bytes, self.files = self.bytes + size, self.files + 1
        if self.bytes > MAX_PLUGIN_BYTES or self.files > MAX_PLUGIN_FILES:
            raise PluginError(f"Line {self.line!r}: a plugin may hold at most {MAX_PLUGIN_FILES} files "
                              f"and {MAX_PLUGIN_BYTES // 1024 // 1024} MB")


def _copy(source: Path, target: Path, budget: _Budget):
    """Copy a sanitized folder without .git; its remaining links are files inside the checkout."""
    for folder, folders, files in os.walk(source):
        folders[:] = [name for name in folders if name != ".git" and not (Path(folder) / name).is_symlink()]
        here = target / Path(folder).relative_to(source)
        here.mkdir(parents=True, exist_ok=True)
        for name in files:
            path = Path(folder) / name
            if path.is_file():
                budget.add(path.stat().st_size)
                shutil.copy2(path, here / name)


def _store_plugin(plugin: dict, name: str, target: Path, line: str) -> dict:
    """Write the plugin into target in Claude Code's default layout; return its manifest."""
    root = plugin["root"]
    found = _components(plugin, line)
    budget = _Budget(line)
    _copy(root, target, budget)
    skills = []
    for folder, source in found["skills"].items():
        stored = target / "skills" / folder
        if source != root / "skills" / folder and not stored.exists():
            _copy(source, stored, budget)
        title, description = _frontmatter(source)
        skills.append({"name": _skill_name(title) or folder, "description": description[:1024],
                       "path": f"skills/{folder}"})
    laid_out = {}
    for key in ("commands", "agents"):
        laid_out[key] = []
        for path in found[key]:
            if path.is_relative_to(root / key):
                laid_out[key].append(path.relative_to(root).as_posix())
            elif not (target / key / path.name).exists():
                (target / key).mkdir(parents=True, exist_ok=True)
                budget.add(path.stat().st_size)
                shutil.copy2(path, target / key / path.name)
                laid_out[key].append(f"{key}/{path.name}")
    (target / ".mcp.json").unlink(missing_ok=True)
    if found["mcp_servers"]:
        (target / ".mcp.json").write_text(json.dumps({"mcpServers": found["mcp_servers"]}, indent=2))
    manifest, entry = plugin["manifest"] or {}, plugin["entry"] or {}
    stored = (dict(manifest) if plugin["claude_manifest"]
              else {key: manifest[key] for key in _METADATA if key in manifest})
    if not plugin["claude_manifest"]:
        stored.update({key: entry[key] for key in _ENTRY_FIELDS if key in entry})
    # Now in the default places; an object map of commands is Claude Code's alone and stays.
    for key in ("skills", "agents", "mcpServers") + (() if found["command_map"] else ("commands",)):
        stored.pop(key, None)
    description = str(manifest.get("description") or entry.get("description") or "")[:1024]
    version = manifest.get("version") or entry.get("version") or plugin.get("marketplace_version")
    stored.update(name=name, description=description, **({"version": str(version)} if version else {}))
    (target / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (target / ".claude-plugin" / "plugin.json").write_text(json.dumps(stored, indent=2))
    return {"name": name, "description": description, "version": str(version) if version else None,
            "skills": skills, "mcp_servers": found["mcp_servers"],
            "commands": laid_out["commands"], "agents": laid_out["agents"], "hooks": found["hooks"],
            "size_bytes": budget.bytes}


# ── Known marketplaces ────────────────────────────────────────────────────────────────

def _known_marketplace(name: str, line: str) -> tuple[str, str | None]:
    """The git source of a marketplace this Mac's Claude Code has added."""
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    record = (_json(config / "plugins" / "known_marketplaces.json") or {}).get(name)
    if not isinstance(record, dict):
        raise PluginError(f"Line {line!r}: no marketplace named {name!r} is on a line above or known "
                          "to this Mac's Claude Code; add its git link on a line of its own")
    source = record.get("source") if isinstance(record.get("source"), dict) else {}
    if source.get("source") == "github":
        text = str(source.get("repo") or "")
    elif source.get("source") in ("git", "url"):
        text = str(source.get("url") or "")
    else:
        raise PluginError(f"Line {line!r}: marketplace {name!r} is a folder on this Mac, not a git "
                          "repository; give its git link instead")
    url, _, _ = _parse_source(text, line)
    return url, _check_ref(source.get("sha") or source.get("ref"), line)


# ── Resolving ─────────────────────────────────────────────────────────────────────────

def _named(offers: list[dict], name: str, line: str) -> dict:
    for offer in offers:
        if offer["name"] == name:
            return offer
    names = ", ".join(offer["name"] for offer in offers[:8])
    raise PluginError(f"Line {line!r}: no plugin named {name!r}; it offers {names or 'none'}")


def resolve_plugins(lines: str | list[str], store: Path, *, seconds: float = FETCH_SECONDS) -> list[dict]:
    """Fetch every source, find its plugins, and copy each into ``store/<name>/``.

    Returns the manifests (module docstring) in line order. Raises PluginError, naming the line,
    for a fetch that fails or times out, a source with no plugin, skill or MCP server, a named
    plugin a marketplace does not offer, a path that leaves its repository, or a limit; ``store``
    is then left without any of this call's plugins.
    """
    parsed = parse_sources(lines)
    store = Path(store)
    store.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".plugins-", dir=store.parent))
    checkouts: dict[tuple, tuple[Path, str]] = {}

    def fetch(url, ref, line):
        if (url, ref) not in checkouts:
            if len(checkouts) >= MAX_REPOSITORIES:
                raise PluginError(f"Line {line!r}: more than {MAX_REPOSITORIES} repositories to fetch")
            checkout = staging / "checkouts" / str(len(checkouts))
            checkout.parent.mkdir(exist_ok=True)
            checkouts[url, ref] = checkout, _fetch(url, ref, checkout, seconds, line)
        return checkouts[url, ref]

    try:
        markets: dict[str, list[dict]] = {}
        offered: dict[int, tuple[str | None, list[dict]]] = {}
        for index, item in enumerate(parsed):
            if item["kind"] == "source":
                checkout, commit = fetch(item["url"], item["ref"], item["line"])
                origin = {"url": item["url"], "ref": item["ref"], "path": item["path"], "commit": commit}
                offered[index] = market, offers = _offers(checkout, origin, item["line"])
                if market:
                    markets.setdefault(market, offers)
        named = {item["marketplace"] for item in parsed if item["kind"] == "install"}
        picks = []  # (line, offer, whether the person asked for this one)
        for index, item in enumerate(parsed):
            if item["kind"] == "install":
                if item["marketplace"] not in markets:
                    url, ref = _known_marketplace(item["marketplace"], item["line"])
                    checkout, commit = fetch(url, ref, item["line"])
                    origin = {"url": url, "ref": ref, "path": "", "commit": commit}
                    markets[item["marketplace"]] = _offers(checkout, origin, item["line"])[1]
                picks.append((item["line"], _named(markets[item["marketplace"]], item["plugin"], item["line"]), True))
                continue
            market, offers = offered[index]
            if item["plugin"]:
                picks.append((item["line"], _named(offers, item["plugin"], item["line"]), True))
            elif market is None:
                picks.append((item["line"], offers[0], True))
            elif market not in named:  # a marketplace install lines name gives only what they name
                picks += [(item["line"], offer, False) for offer in offers]

        plugins, seen = [], set()
        for line, offer, asked in picks:
            try:
                plugin = _candidate(offer, line, fetch)
            except PluginError:
                if asked:
                    raise
                continue  # one of a whole marketplace's entries this app cannot use
            if (plugin["root"], offer["name"]) not in seen:
                seen.add((plugin["root"], offer["name"]))
                plugins.append((line, plugin, asked))
        if len(plugins) > MAX_PLUGINS:
            raise PluginError(f"{len(plugins)} plugins; at most {MAX_PLUGINS} are allowed")

        manifests, used, total = [], set(), 0
        for line, plugin, asked in plugins:
            name = base = _plugin_name(plugin["name"])
            number = 1
            while name in used:
                number += 1
                name = f"{base}-{number}"
            target = staging / "plugins" / name
            manifest = _store_plugin(plugin, name, target, line)
            if not (manifest["skills"] or manifest["commands"] or manifest["agents"]
                    or manifest["mcp_servers"] or manifest["hooks"]):
                if asked:
                    raise PluginError(f"Line {line!r}: {plugin['name']!r} has no skills, commands, agents, "
                                      "hooks or MCP servers")
                shutil.rmtree(target)
                continue
            used.add(name)
            total += manifest["size_bytes"]
            if total > MAX_TOTAL_BYTES:
                raise PluginError(f"Line {line!r}: a comparison's plugins may hold at most "
                                  f"{MAX_TOTAL_BYTES // 1024 // 1024} MB")
            origin = plugin["origin"]
            manifests.append({**manifest, "source": {
                "text": line, "url": origin["url"], "ref": origin["ref"], "commit": origin["commit"],
                "path": origin["path"], "marketplace": plugin["marketplace"]}})
        if not manifests:
            raise PluginError("None of the plugin lines offers a plugin, skill or MCP server")
        store.mkdir(parents=True, exist_ok=True)
        moved = []
        try:
            for manifest in manifests:
                (staging / "plugins" / manifest["name"]).rename(store / manifest["name"])
                moved.append(store / manifest["name"])
        except OSError:
            for path in moved:
                shutil.rmtree(path, ignore_errors=True)
            raise
        return manifests
    finally:
        shutil.rmtree(staging, ignore_errors=True)
