# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Bundle constants, and where versions come from.

No version is written in code. Harness versions come from deploy.properties
(CLAUDE_HARNESS_VERSION, CODEX_HARNESS_VERSION, KIRO_HARNESS_VERSION,
COPILOT_HARNESS_VERSION); with the pinned
source an unset key uses its default in deploy.properties.example. The Python packages
every bundle needs (boto3, mcp) use the versions in requirements.lock, the pins the app
is tested with.
"""
import re
from pathlib import Path

HARNESSES: tuple[str, ...] = ("claude", "codex", "kiro", "copilot")

# Kiro CDN URL template — placeholders {version} and {arch}
KIRO_CDN_URL_TEMPLATE: str = (
    "https://desktop-release.q.us-east-1.amazonaws.com"
    "/{version}/kirocli-{arch}-linux.zip"
)
KIRO_CDN_ARCH: str = "aarch64"  # AgentCore microVMs are arm64

# GitHub Copilot CLI publishes one native package per platform on the npm registry;
# AgentCore microVMs are arm64 Linux with glibc.
COPILOT_NPM_PACKAGE: str = "@github/copilot-linux-arm64"
COPILOT_NPM_REGISTRY: str = "https://registry.npmjs.org"

# Lambda-style bundle size limits (80% of hard AgentCore ceilings)
ZIP_CEILING: int = int(250 * 1024 * 1024 * 0.80)
UNZIP_CEILING: int = int(750 * 1024 * 1024 * 0.80)

_ROOT = Path(__file__).resolve().parent.parent


def harness_version(props: dict, harness: str) -> str | None:
    """The harness version to deploy: <HARNESS>_HARNESS_VERSION from deploy.properties.

    With the pinned source (the default) an unset key falls back to its default in
    deploy.properties.example; with installed or latest it stays unset, so the version
    is found on this workstation or in the registry instead.
    """
    props = props or {}
    prefix = harness.upper()
    value = props.get(f"{prefix}_HARNESS_VERSION")
    if value or (props.get(f"{prefix}_HARNESS_SOURCE") or "pinned").lower() != "pinned":
        return value or None
    try:
        example = (_ROOT / "deploy.properties.example").read_text(encoding="utf-8")
    except OSError:
        return None
    found = re.search(rf"^{prefix}_HARNESS_VERSION\s*=\s*(\S+)", example, re.MULTILINE)
    return found[1] if found else None


def python_dep_version(name: str) -> str:
    """The version requirements.lock pins for the Python package *name*."""
    text = (_ROOT / "requirements.lock").read_text(encoding="utf-8")
    found = re.search(rf"^{re.escape(name)}==([^\s\\]+)", text, re.MULTILINE | re.IGNORECASE)
    if not found:
        raise ValueError(f"requirements.lock pins no version of {name}")
    return found[1]
