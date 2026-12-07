# harness_image — standalone AgentCore bundle builder and deployer

This package builds and deploys the Amazon Bedrock AgentCore runtime bundles for the
four coding harnesses (claude, codex, kiro, copilot). It is the **image component** of
multi-coding-harness-compare and runs without the UI application (`arena/`) installed.

## What it does

- Takes each harness version from `deploy.properties` (`pinned`, the default), the CLI
  currently on PATH (`installed`), or the newest release (`latest`), and derives what the
  bundle installs from it: for Claude Code, the `claude-agent-sdk` release that bundles that
  Claude Code; for Codex, its linux-arm64 npm package; for Kiro, its CDN zip; for GitHub
  Copilot CLI, the `@github/copilot-linux-arm64` npm package (verified against the registry's
  published sha512), of which the bundle keeps the `copilot` binary.
- Builds per-harness `deployment_package.zip` bundles containing the harness CLI,
  Python wheels, and the in-VM supervisor (`arena/agentcore_agent.py`).
- Creates or refreshes the IAM execution role and its inline policy.
- Creates or updates the four AgentCore runtime resources and waits for `READY` status.
- Writes runtime ARNs to `DATA_DIR/agentcore-runtimes.json` (shared with the UI app).

## Quick start

No `arena/` install needed; only `uv` and Python 3.12 must be present.

```bash
bash deploy/agentcore-deploy.sh plan                 # show what would be deployed
bash deploy/agentcore-deploy.sh deploy               # deploy all four harnesses
bash deploy/agentcore-deploy.sh deploy --approve TOKEN  # non-pinned versions need approval
bash deploy/agentcore-deploy.sh status               # list deployed runtimes
bash deploy/agentcore-deploy.sh policy --kind execution   # print execution role policy
```

Or use `python -m harness_image` directly from the virtualenv:

```bash
python -m harness_image plan
python -m harness_image deploy --harness claude --no-rebuild
python -m harness_image policy --kind deployer
```

## Configuration

All inputs come from `deploy.properties` (same file as the UI app). Relevant keys:

| Key | Default | Purpose |
|---|---|---|
| `AWS_PROFILE` | ambient chain | AWS credentials for IAM and AgentCore API calls |
| `AWS_REGION` | `us-east-1` | Region for AgentCore runtimes |
| `AGENTCORE_TRANSFER_S3_URI` | required | `s3://bucket/prefix/` for deployment bundles |
| `AGENTCORE_EXECUTION_ROLE_NAME` | `MchcBedrockAgentCoreRuntimeRole` | IAM role name |
| `AGENTCORE_TRANSFER_KMS_KEY_ARN` | unset | KMS key ARN for SSE-KMS on the transfer bucket |
| `USER_NAMESPACE` | unset | Suffix for per-user isolation (`AGENTCORE_ISOLATION=per-user`) |
| `CLAUDE_HARNESS_SOURCE` | `pinned` | `pinned` / `installed` / `latest` |
| `CLAUDE_HARNESS_VERSION` | `deploy.properties.example` | Claude Code version (not the SDK version); wins over the source |
| `CODEX_HARNESS_SOURCE` | `pinned` | same |
| `CODEX_HARNESS_VERSION` | `deploy.properties.example` | Codex CLI version |
| `KIRO_HARNESS_SOURCE` | `pinned` | same |
| `KIRO_HARNESS_VERSION` | `deploy.properties.example` | Kiro CLI version |
| `COPILOT_HARNESS_SOURCE` | `pinned` | same |
| `COPILOT_HARNESS_VERSION` | `deploy.properties.example` | GitHub Copilot CLI version (`@github/copilot-linux-arm64@<version>`) |
| `HARNESS_TRUSTED_SOURCES` | registry.npmjs.org,pypi.org,files.pythonhosted.org,desktop-release.q.us-east-1.amazonaws.com | Comma-separated allowed download hostnames |
| `KIRO_DOWNLOAD_URL` | CDN template | Override Kiro CDN URL |
| `COPILOT_DOWNLOAD_URL` | npm registry tarball | Override the GitHub Copilot package URL (`{version}`); pinned by sha256 at approval |
| `HARNESS_IMAGE_WORKSTATION_CONFIG` | `false` | Bake workstation config snapshot into bundle |

## Version sources

| Source | How version is resolved | Approval token required |
|---|---|---|
| `pinned` | `<HARNESS>_HARNESS_VERSION` in `deploy.properties` (default: `deploy.properties.example`) | No |
| `installed` | `claude --version` / `codex --version` / `kiro-cli --version` / `copilot --version` | Yes (plan first) |
| `latest` | npm registry (Codex, GitHub Copilot) / PyPI / CDN | Yes (plan first) |

No version is written in code. The bundles' shared Python packages (boto3, mcp) use the
versions pinned in `requirements.lock`. To find the `claude-agent-sdk` release for a Claude
Code version, the deploy reads `claude_agent_sdk/_cli_version.py` from the sdists on PyPI,
newest first, and caches the answers in `DATA_DIR/claude-sdk-cli-versions.json`.

**Upgrading a harness in place:** change its version in `deploy.properties` and redeploy
(`./bootstrap.sh --deploy`). The runtimes keep their names and ARNs. Each runtime record in
`agentcore-runtimes.json` keeps the version it runs, so preflight's `agentcore-drift` check
(bootstrap exit 41) reports a version that was changed but not deployed yet.

`installed` and `latest` apply only to a harness whose version key is not set.
When the source is `installed` or `latest`, a lock file at
`DATA_DIR/harness-versions.lock.json` must contain the approved version, URI, and digest
for each harness. Run `plan` to see the token; pass `--approve TOKEN` to `deploy` once the
output has been reviewed.

## IAM policies

The three policy kinds can be printed as JSON for manual review or use in CloudFormation:

```bash
python -m harness_image policy --kind execution    # runtime execution role
python -m harness_image policy --kind deployer     # workstation profile for --deploy
python -m harness_image policy --kind workstation  # workstation profile for API/worker
```

Stored reference documents are in `docs/iam/`; they are regenerated by
`tests/test_docs_policies.py` and any drift fails that test.

## Interface with the UI application

| Artifact | Produced by | Consumed by |
|---|---|---|
| `DATA_DIR/agentcore-runtimes.json` | `harness_image` deploy | `arena/` probe and session |
| `DATA_DIR/harness-versions.lock.json` | `harness_image` plan/deploy | `harness_image` deploy, preflight |
| `deploy.properties` | operator / bootstrap.sh | both components |

`harness_image` does not import `arena`; it is importable and deployable with `arena` absent.
The `arena` package imports `harness_image` through a thin re-export shim
(`arena/agentcore_provision.py`) so existing callers keep working.
