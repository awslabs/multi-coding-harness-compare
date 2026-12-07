# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Version-source resolution for harness bundles.

Three strategies are supported per harness via H_HARNESS_SOURCE:

  pinned    Use the version set in deploy.properties (or the default from
            deploy.properties.example when the key is absent).  The default
            source; reproducible across machines.

  installed Detect the CLI version currently installed on this workstation
            by running it with --version (or equivalent), then fetch the
            matching linux-arm64 artefact from the trusted registry.

  latest    Resolve the latest published version from the trusted registry
            (npm dist-tags for Codex and GitHub Copilot, PyPI JSON for
            claude-agent-sdk, the Kiro vendor manifest if available).  Requires --approve TOKEN
            at deploy time: `plan` prints the resolved plan and a token;
            `deploy` refuses unless the token matches the current plan.

Approved plans are persisted to DATA_DIR/harness-versions.lock.json.
Each locked entry stores: version, uri, sha256 (or sha512 for npm).

Claude Code version mapping
---------------------------
CLAUDE_HARNESS_VERSION is the Claude Code CLI version (e.g. "2.1.259"),
not the claude-agent-sdk version.  The claude-agent-sdk PyPI package
bundles the CLI binary; this module discovers which SDK release ships the
requested CLI version and records it as ResolvedVersion.package.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import subprocess
import tarfile
import urllib.request
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from . import versions as _v

log = logging.getLogger(__name__)

HARNESS_SOURCES = ("pinned", "installed", "latest")

# Trusted vendor hosts; custom HARNESS_TRUSTED_SOURCES overrides per-deploy.
_DEFAULT_TRUSTED_HOSTS = frozenset([
    "registry.npmjs.org",
    "pypi.org",
    "files.pythonhosted.org",
    "desktop-release.q.us-east-1.amazonaws.com",
])

_HTTPS_RE = re.compile(r"^https://")

# A final release: digits only, no a/b/rc suffix.
_NUMERIC_VERSION = re.compile(r"^\d+\.\d+\.\d+$")


class ResolvedVersion(NamedTuple):
    harness: str
    version: str    # CLI version (Claude Code / Codex / Kiro / GitHub Copilot)
    uri: str        # exact download URI
    integrity: str  # sha256:HEX or sha512:HEX (npm dist.integrity)
    source: str     # "pinned" | "installed" | "latest"
    package: str = ""  # what the bundle installs; e.g. "claude-agent-sdk==0.2.152"


# ── trust enforcement ─────────────────────────────────────────────────────────

def _assert_trusted(uri: str, trusted_hosts: frozenset[str]) -> None:
    """Raise ValueError when *uri* is not https or its host is not in *trusted_hosts*."""
    if not _HTTPS_RE.match(uri):
        raise ValueError(f"Download URI must use https, got: {uri!r}")
    host = urlsplit(uri).netloc.split(":")[0].lower()
    if host not in trusted_hosts:
        raise ValueError(
            f"Host {host!r} is not in the trusted sources allowlist: "
            + ", ".join(sorted(trusted_hosts)))


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that validates each redirect destination against the allowlist.

    Prevents a compromised trusted host from redirecting downloads to an untrusted
    domain: only hosts in HARNESS_TRUSTED_SOURCES are permitted; redirects off the
    allowlist are refused.
    """

    def __init__(self, trusted_hosts: frozenset[str]) -> None:
        super().__init__()
        self._trusted_hosts = trusted_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        _assert_trusted(newurl, self._trusted_hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _trusted_opener(trusted_hosts: frozenset[str]) -> urllib.request.OpenerDirector:
    """Return an OpenerDirector that refuses redirects to untrusted hosts."""
    return urllib.request.build_opener(_TrustedRedirectHandler(trusted_hosts))


def _fetch_json(uri: str, trusted_hosts: frozenset[str]) -> dict:
    _assert_trusted(uri, trusted_hosts)
    opener = _trusted_opener(trusted_hosts)
    req = urllib.request.Request(uri, headers={"User-Agent": "harness-image/1.0"})
    with opener.open(req, timeout=30) as resp:  # noqa: S310 — https-only, redirect-validated
        return json.loads(resp.read())


# ── installed detection ───────────────────────────────────────────────────────

def _detect_installed(harness: str, cli_path: str | None = None) -> str | None:
    """Return the installed CLI version string, or None when not found/parseable."""
    if harness == "claude":
        candidates = [cli_path or "claude"]
        version_flag = "--version"
        # Output: "Claude Code 1.2.3" or just "1.2.3"
        pattern = re.compile(r"(\d+\.\d+\.\d+)")
    elif harness == "codex":
        candidates = [cli_path or "codex"]
        version_flag = "--version"
        pattern = re.compile(r"(\d+\.\d+\.\d+)")
    elif harness == "kiro":
        candidates = [cli_path or "kiro-cli", "kiro"]
        version_flag = "--version"
        pattern = re.compile(r"(\d+\.\d+\.\d+)")
    elif harness == "copilot":
        # Output: "GitHub Copilot CLI 1.0.114."
        candidates = [cli_path or "copilot"]
        version_flag = "--version"
        pattern = re.compile(r"(\d+\.\d+\.\d+)")
    else:
        return None

    for candidate in candidates:
        try:
            result = subprocess.run(
                [candidate, version_flag],
                capture_output=True, text=True, timeout=10,
            )
            combined = (result.stdout + result.stderr).strip()
            m = pattern.search(combined)
            if m:
                log.info("[%s] detected installed version: %s", harness, m.group(1))
                return m.group(1)
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
            continue
    log.warning("[%s] installed CLI not found on PATH", harness)
    return None


# ── Claude Code -> claude-agent-sdk ───────────────────────────────────────────

_PYPI_CLAUDE_SDK = "https://pypi.org/pypi/claude-agent-sdk/json"
_CLI_CACHE_FILE = "claude-sdk-cli-versions.json"


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _bundled_cli_version(files: list, trusted_hosts: frozenset[str]) -> str | None:
    """The Claude Code version a claude-agent-sdk release bundles (None: it bundles none).

    Read from claude_agent_sdk/_cli_version.py in the release's sdist, a small download.
    """
    sdist = next(f for f in files if f.get("packagetype") == "sdist")
    _assert_trusted(sdist["url"], trusted_hosts)
    request = urllib.request.Request(sdist["url"], headers={"User-Agent": "harness-image/1.0"})
    with _trusted_opener(trusted_hosts).open(request, timeout=120) as resp:  # noqa: S310 — https-only, redirect-validated
        data = resp.read()
    verify_integrity("claude", data, f"sha256:{sdist['digests']['sha256']}")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        member = next((m for m in tar.getmembers()
                       if m.name.endswith("/claude_agent_sdk/_cli_version.py")), None)
        text = tar.extractfile(member).read().decode() if member else ""
    found = re.search(r"__cli_version__\s*=\s*[\"']([^\"']+)", text)
    return found[1] if found else None


def _find_sdk_for_cli(cli_version: str | None, trusted_hosts: frozenset[str],
                      cache_dir: Path | None = None) -> tuple[str, str, str, str]:
    """Return (Claude Code version, claude-agent-sdk version, wheel URI, integrity).

    claude-agent-sdk wheels bundle the Claude Code CLI, so the bundle installs the newest
    SDK release that bundles *cli_version* and has an aarch64 wheel (with None: the newest
    release that bundles any). Releases are read newest first; the search stops at the
    first that bundles an older Claude Code. What a release bundles never changes, so the
    answers are cached in cache_dir (DATA_DIR) and later plans skip the downloads.
    """
    releases = _fetch_json(_PYPI_CLAUDE_SDK, trusted_hosts)["releases"]
    if cli_version is not None and (not _NUMERIC_VERSION.match(cli_version)
                                    or _version_key(cli_version) < (2, 0, 0)):
        hint = f"; {cli_version} is a claude-agent-sdk version" if cli_version in releases else ""
        raise ValueError("CLAUDE_HARNESS_VERSION is the Claude Code version (2.0.0 or later, "
                         f"for example 2.1.327), got {cli_version!r}{hint}")
    cache_file = cache_dir / _CLI_CACHE_FILE if cache_dir else None
    try:
        cache = json.loads(cache_file.read_text()) if cache_file and cache_file.is_file() else {}
    except (OSError, ValueError):
        cache = {}
    nearest: list[str] = []
    for sdk in sorted((v for v in releases if _NUMERIC_VERSION.match(v)), key=_version_key, reverse=True):
        files = [f for f in releases[sdk] if not f.get("yanked")]
        if not any(f.get("packagetype") == "sdist" for f in files):
            continue  # nothing to read the bundled version from
        if sdk not in cache:
            cache[sdk] = _bundled_cli_version(files, trusted_hosts)
            if cache_file:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps(cache, indent=1, sort_keys=True))
        bundled = cache[sdk]
        if bundled is None:
            break  # releases from before the SDK bundled the CLI
        if cli_version is None or bundled == cli_version:
            wheel = next((f for f in files if f["filename"].endswith("manylinux_2_17_aarch64.whl")), None)
            if wheel:
                return bundled, sdk, wheel["url"], f"sha256:{wheel['digests']['sha256']}"
            continue  # no aarch64 wheel here; an older release may bundle the same Claude Code
        nearest = nearest[-1:] + [bundled]
        if _version_key(bundled) < _version_key(cli_version):
            break
    seen = f" (nearest bundled: {' and '.join(nearest)})" if nearest else ""
    raise ValueError(f"No claude-agent-sdk release bundles Claude Code {cli_version or '(any)'}{seen}")


# ── latest resolution ─────────────────────────────────────────────────────────

def _resolve_codex_latest(trusted_hosts: frozenset[str]) -> tuple[str, str, str]:
    """Return (version, uri, sha512-integrity) for the latest Codex linux-arm64 package."""
    meta = _fetch_json(
        "https://registry.npmjs.org/@openai/codex", trusted_hosts)
    latest = meta["dist-tags"]["latest"]
    # Find the linux-arm64 variant
    version_meta = meta["versions"].get(f"{latest}-linux-arm64") or meta["versions"].get(latest)
    if version_meta is None:
        raise RuntimeError(
            f"Codex version {latest} not found in npm registry metadata")
    dist = version_meta["dist"]
    uri = dist["tarball"]
    integrity = dist.get("integrity", "")
    return latest, uri, integrity


def _resolve_kiro_latest(version: str | None, trusted_hosts: frozenset[str],
                         url_template: str) -> tuple[str, str, str]:
    """Return (version, uri, sha256) for the Kiro CDN download.

    Kiro has no machine-readable version manifest; the version must be provided
    via H_KIRO_HARNESS_VERSION when source=latest.  Integrity uses trust-on-first-use
    (TOFU): the sha256 is downloaded and recorded at plan/approval time so subsequent
    deploys can verify the artifact matches what was approved.
    """
    if not version:
        raise ValueError(
            "KIRO_HARNESS_SOURCE=latest requires KIRO_HARNESS_VERSION to be set "
            "(Kiro has no machine-readable latest-version manifest)")
    uri = url_template.format(version=version, arch=_v.KIRO_CDN_ARCH)
    _assert_trusted(uri, trusted_hosts)
    # TOFU: download the zip now to compute sha256; recorded in the lock file so
    # bundle.py can verify the artifact has not changed between plan and deploy.
    log.info("kiro TOFU: downloading %s to compute sha256 ...", uri)
    opener = _trusted_opener(trusted_hosts)
    with opener.open(uri, timeout=300) as resp:  # noqa: S310 — validated above, redirect-checked
        data = resp.read()
    integrity = "sha256:" + hashlib.sha256(data).hexdigest()
    return version, uri, integrity


def _npm_sri(integrity: str) -> str:
    """npm's "sha512-<base64>" as the "sha512:<base64>" verify_integrity reads."""
    algo, _, digest = integrity.partition("-")
    return f"{algo}:{digest}" if algo in ("sha256", "sha512") and digest else integrity


def _resolve_copilot(version: str | None, trusted_hosts: frozenset[str],
                     url_template: str | None) -> tuple[str, str, str]:
    """Return (version, uri, integrity) for the GitHub Copilot CLI linux-arm64 package.

    The version and its integrity come from the npm registry's published metadata
    (dist.tarball, dist.integrity). A COPILOT_DOWNLOAD_URL template replaces the tarball
    location; its bytes are then pinned trust-on-first-use, as Kiro's are.
    """
    package = f"{_v.COPILOT_NPM_REGISTRY}/{_v.COPILOT_NPM_PACKAGE}"
    if not version:
        version = _fetch_json(package, trusted_hosts)["dist-tags"]["latest"]
    if url_template:
        uri = url_template.format(version=version)
        _assert_trusted(uri, trusted_hosts)
        log.info("copilot TOFU: downloading %s to compute sha256 ...", uri)
        with _trusted_opener(trusted_hosts).open(uri, timeout=300) as resp:  # noqa: S310 — validated above, redirect-checked
            data = resp.read()
        return version, uri, "sha256:" + hashlib.sha256(data).hexdigest()
    dist = _fetch_json(f"{package}/{version}", trusted_hosts).get("dist", {})
    uri = dist.get("tarball", "")
    if not uri:
        raise ValueError(f"{_v.COPILOT_NPM_PACKAGE}@{version} is not published on the npm registry; "
                         "check COPILOT_HARNESS_VERSION")
    _assert_trusted(uri, trusted_hosts)
    return version, uri, _npm_sri(dist.get("integrity", ""))


# ── plan construction ─────────────────────────────────────────────────────────

def resolve(harness: str, source: str | None, explicit_version: str | None,
            trusted_hosts: frozenset[str] | None = None,
            url_template: str | None = None,
            cli_path: str | None = None,
            cache_dir: Path | None = None,
            copilot_url_template: str | None = None) -> ResolvedVersion:
    """Resolve the version, download URI and installed package for one harness.

    explicit_version is the harness version from deploy.properties (for the pinned
    source, the example's default when unset; see versions.harness_version) and always
    wins. Without it, installed uses the CLI on this workstation and latest the newest
    release. cache_dir holds the Claude Code -> claude-agent-sdk answers. url_template
    is KIRO_DOWNLOAD_URL and copilot_url_template COPILOT_DOWNLOAD_URL.
    """
    source = (source or "pinned").lower()
    if source not in HARNESS_SOURCES:
        raise ValueError(
            f"harness_source must be one of {HARNESS_SOURCES}, got {source!r}")
    trusted = trusted_hosts if trusted_hosts is not None else _DEFAULT_TRUSTED_HOSTS
    key = f"{harness.upper()}_HARNESS_VERSION"
    version = explicit_version
    if not version and source == "installed":
        version = _detect_installed(harness, cli_path)
        if not version:
            raise ValueError(f"{harness}: no installed CLI found on this workstation; "
                             f"set {key} in deploy.properties")
    if not version and source == "pinned":
        raise ValueError(f"{key} is not set in deploy.properties (or deploy.properties.example)")

    if harness == "claude":
        version, sdk, uri, integrity = _find_sdk_for_cli(version, trusted, cache_dir)
        return ResolvedVersion(harness, version, uri, integrity, source, f"claude-agent-sdk=={sdk}")
    if harness == "codex":
        if version:
            dist = _fetch_json(
                f"https://registry.npmjs.org/@openai/codex/{version}-linux-arm64", trusted).get("dist", {})
            uri, integrity = dist.get("tarball", ""), dist.get("integrity", "")
        else:
            version, uri, integrity = _resolve_codex_latest(trusted)
        return ResolvedVersion(harness, version, uri, integrity, source,
                               f"@openai/codex@{version}-linux-arm64")
    if harness == "kiro":
        template = url_template or _v.KIRO_CDN_URL_TEMPLATE
        if source == "latest":
            version, uri, integrity = _resolve_kiro_latest(version, trusted, template)
            return ResolvedVersion(harness, version, uri, integrity, source)
        uri = template.format(version=version, arch=_v.KIRO_CDN_ARCH)
        _assert_trusted(uri, trusted)
        return ResolvedVersion(harness, version, uri, "", source)
    if harness == "copilot":
        version, uri, integrity = _resolve_copilot(version, trusted, copilot_url_template)
        return ResolvedVersion(harness, version, uri, integrity, source,
                               f"{_v.COPILOT_NPM_PACKAGE}@{version}")
    raise ValueError(f"Unknown harness: {harness!r}")


# ── approval token ────────────────────────────────────────────────────────────

def plan_token(resolved_versions: list[ResolvedVersion]) -> str:
    """SHA-256 digest of the sorted (harness, version, uri) tuples.

    `plan` prints this token; `deploy` requires --approve TOKEN to match.
    """
    canonical = json.dumps(
        sorted([(r.harness, r.version, r.uri) for r in resolved_versions]),
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


# ── lock file ─────────────────────────────────────────────────────────────────

LOCK_FILE = "harness-versions.lock.json"


def read_lock(data_dir: Path) -> dict:
    p = data_dir / LOCK_FILE
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            return {}
    return {}


def write_lock(data_dir: Path, entries: list[ResolvedVersion], token: str) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    existing = read_lock(data_dir)
    for r in entries:
        existing[r.harness] = {
            "version": r.version,
            "uri": r.uri,
            "integrity": r.integrity,
            "source": r.source,
            "package": r.package,
            "token": token,
        }
    (data_dir / LOCK_FILE).write_text(json.dumps(existing, indent=2))


def verify_integrity(harness: str, data: bytes, expected_integrity: str) -> None:
    """Verify download integrity; raise RuntimeError on mismatch.

    Supported prefixes: sha256: and sha512: (npm dist.integrity).
    Empty expected_integrity skips the check (Kiro TOFU first-use).
    """
    if not expected_integrity:
        return
    if expected_integrity.startswith("sha256:"):
        algo, expected_hex = "sha256", expected_integrity[7:]
        actual = hashlib.sha256(data).hexdigest()
    elif expected_integrity.startswith("sha512:"):
        # npm encodes sha512 as base64; normalise to hex for comparison
        import base64
        algo = "sha512"
        expected_bytes = base64.b64decode(expected_integrity[7:])
        expected_hex = expected_bytes.hex()
        actual = hashlib.sha512(data).hexdigest()
    else:
        raise ValueError(f"Unknown integrity format: {expected_integrity!r}")
    if actual != expected_hex:
        raise RuntimeError(
            f"{harness} integrity check failed ({algo}): "
            f"expected {expected_hex[:16]}... got {actual[:16]}...")
