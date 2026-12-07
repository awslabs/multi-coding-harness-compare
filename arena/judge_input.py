# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What the relevance judge reads: the candidate's own work, within the judge model's context window.

A candidate's diff can be mostly lockfiles, screenshots and caches. In one comparison it was
1.15 million characters, 90% of them uv.lock and four PNG screenshots, which exceeded the judge's
context window: no run got a relevance score, so none got an overall score. Those parts carry no
evidence of whether the implementation addresses the task. The judge sees them listed by path,
reason and size (so it knows they were delivered), never their content.

What remains can still be larger than a judge model takes, and models do not report their window.
When the model refuses the input as too long, the largest remaining parts are left out the same way
until the view is half its size, then again, down to MINIMUM_VIEW characters.
"""
import json
import re
from pathlib import PurePosixPath

CACHES = {".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", ".hypothesis", ".tox", ".nox",
          ".venv", ".pydeps", "node_modules", ".cache", ".ipynb_checkpoints", ".next", ".turbo",
          ".parcel-cache", "htmlcov"}
LOCKFILES = {"uv.lock", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
             "poetry.lock", "Pipfile.lock", "Cargo.lock", "Gemfile.lock", "composer.lock", "go.sum",
             "bun.lock", "bun.lockb", "packages.lock.json", "flake.lock", "mix.lock", "pubspec.lock",
             "Podfile.lock"}
DATA = {
    # Data sets
    ".csv", ".tsv", ".parquet", ".feather", ".arrow", ".xlsx", ".xls", ".ods", ".sqlite", ".sqlite3",
    ".db", ".npy", ".npz", ".pkl", ".pickle", ".h5", ".hdf5", ".jsonl", ".ndjson",
    # Images, media and fonts
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".pdf", ".mp3", ".mp4", ".mov",
    ".wav", ".webm", ".woff", ".woff2", ".ttf", ".otf", ".eot",
    # Archives and compiled files
    ".zip", ".gz", ".tgz", ".tar", ".bz2", ".xz", ".7z", ".whl", ".jar", ".so", ".dylib", ".dll",
    ".exe", ".bin", ".o", ".a", ".class", ".pyc",
}
MINIMUM_VIEW = 40_000
_SECTION = re.compile(r"(?m)^(?=diff --git )")
_SECTION_PATH = re.compile(r'^diff --git "?a/(.+?)"? "?b/')
_BINARY = re.compile(r"^(?:GIT binary patch|Binary files .* differ)$", re.M)
_OVERFLOW = re.compile(r"context window|context length|context limit|input is too long|prompt is too long"
                       r"|too many total text bytes|too many (?:input )?tokens", re.I)


def left_out(path):
    """Why a file is not evidence of the work for the judge, or None when it is."""
    path = PurePosixPath(path)
    if any(part in CACHES for part in path.parts):
        return "cache"
    if path.name in LOCKFILES:
        return "lockfile"
    if path.suffix.lower() in DATA:
        return "data, media or binary file"
    return None


def _sections(diff):
    sections = []
    for text in _SECTION.split(diff):
        if not text:
            continue
        match = _SECTION_PATH.match(text)
        sections.append([match.group(1) if match else None, text])
    return sections


_LEFT_OUT = "# Left out of the judge's view: "


def _marker(path, reason, size):
    return f"diff --git a/{path} b/{path}\n{_LEFT_OUT}{reason} ({size:,} characters).\n"


def _is_marker(text):
    return text.partition("\n")[2].startswith(_LEFT_OUT)


def judge_view(diff, files):
    """(diff, files, left out) the judge reads: the work itself, the rest listed by path and reason."""
    omitted, sections = [], []
    for path, text in _sections(diff):
        reason = path and (left_out(path) or ("binary file" if _BINARY.search(text) else None))
        if reason:
            omitted.append({"path": path, "reason": reason, "characters": len(text)})
            text = _marker(path, reason, len(text))
        sections.append(text)
    kept = []
    for file in files:
        reason = left_out(file["path"])
        if reason and "content" in file:
            omitted.append({"path": file["path"], "reason": reason, "characters": len(file["content"])})
            file = {"path": file["path"], "omitted": reason}
        kept.append(file)
    return "".join(sections), kept, omitted


def size(view):
    return len(json.dumps(view))


def shrink(view, budget):
    """view with its largest diff sections and file contents left out until it fits budget, else None."""
    sections = _sections(view["diff"])
    files = [dict(file) for file in view["files"]]
    omitted = list(view.get("left_out_of_this_view", []))
    parts = [(len(text), "diff", index) for index, (path, text) in enumerate(sections)
             if path and not _is_marker(text)]
    parts += [(len(file["content"]), "file", index) for index, file in enumerate(files) if "content" in file]
    total = size(view)
    for length, kind, index in sorted(parts, reverse=True):
        if total <= budget:
            break
        reason = "over the judge's input budget"
        if kind == "diff":
            path = sections[index][0]
            replacement = _marker(path, reason, length)
            total -= length - len(replacement)
            sections[index][1] = replacement
        else:
            path = files[index]["path"]
            files[index] = {"path": path, "omitted": reason}
            total -= length
        omitted.append({"path": path, "reason": reason, "characters": length})
    smaller = {**view, "diff": "".join(text for _, text in sections), "files": files,
               "left_out_of_this_view": omitted}
    return smaller if size(smaller) <= budget else None


def overflow(exc):
    """Did the judge model refuse the input as longer than its context window?"""
    from strands.types.exceptions import ContextWindowOverflowException
    return isinstance(exc, ContextWindowOverflowException) or bool(_OVERFLOW.search(str(exc)))
