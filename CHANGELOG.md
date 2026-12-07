# Changelog

## v1.6.0 — 2026-12-07

For full details see [docs/releases/v1.6.0.md](docs/releases/v1.6.0.md).

### Added

- **End-to-end first, in both test coverage modes.** Every test proposal starts with end-to-end scenarios
  (`end_to_end` on a scenario, an **End-to-end** badge in Review tests): a clean start of a fresh copy of the
  delivered files with its documented install and start command, as its user runs it on this Mac, and the
  primary user journeys through the running program's public interface, substituting only external services
  at their network boundary. A planner proposal needs at least one; an in-process test is never end-to-end.
- **Browser checks, only with consent.** An **Allow browser checks** box beside Approve in Review tests
  downloads Playwright's Chromium headless shell (about 200 MB) once to `.arena/browser/`, never into the
  repository (`arena/browser.py`); the consent is recorded with that approval. End-to-end checks of web pages
  then click through them with Playwright in that browser, inside the check's sandbox with one added
  allowance (Chromium's own rendezvous service); test-stage turns on this Mac get the same browser. Without
  consent, checks drive web pages over HTTP, and the prompts say which way. Recorded as `browser` in each
  check's environment.

### Changed

- **End-to-end scenarios weigh at least as much as all other acceptance scenarios together**, in Accuracy and
  in the acceptance test group (`max(1, N/E)`), so an app that does not start as delivered cannot score close
  to one that does.
- **Harness test-stage instructions for end-to-end checks** (`MANDATORY_TEST`): copy the workspace without its
  prepared environment, start the program as a separate process with the documented command, wait for it
  through its real interface, fail rather than skip when it does not start, and tear down its process group.
  A fix turn for a failing end-to-end check asks for the program or project setup to be fixed, not the test.
- **The test agent review rates an end-to-end scenario 1 only** when its test starts the delivered program that
  way; an in-process test, a prepared environment or another start command rate at most 0.5.
- **Installs and checks use the Python this Mac would use.** Each uv project is installed and checked with a
  uv-managed interpreter of the implementation, version and architecture that this Mac's `uv python find`
  picks for it from the shell that ran `start` (`arena/developer_python.py`, `UV_PYTHON`). A project that does
  not pin a Python and cannot install with, for example, an active conda environment's x86_64 Python now fails
  as it does on this Mac, with a line naming that Python. Recorded as `developer_python` in
  `package_preparation`. `EVALUATOR_VERSION` 12, `private_environment_version` 8.
- **A browser the check sandbox would not start is an environment gap, not scored** (for example a test that
  launches the Mac's own Chrome), instead of a scored failure that stopped every fix round.

### Fixed

- **The project folder now gets the code that was evaluated.** After the test stage, `publish_output` copied
  the development snapshot again, so fixes made in fix turns (for example dependency pins that made an app
  start on this Mac) never reached `claude/`, `codex/` or `copilot/`, which kept code that failed as the first
  round did. It now publishes the tested snapshot and keeps the replaced copy in `.mchc/history/`; the marker
  and the UI say when the copy is the tested code.
- **The test agent review received none of the tests a harness wrote in its test stage**: it read the
  manifest's test files from the development snapshot, which predates them, so every scenario rated 0.5 or 0
  whatever the tests did, and comparisons scored nearly alike. It now reads them from the tested snapshot and
  marks a listed file that is missing.

## v1.5.0 — 2026-12-07

For full details see [docs/releases/v1.5.0.md](docs/releases/v1.5.0.md).

### Added

- **GitHub Copilot CLI as a fourth harness.** Any of the three slots can run GitHub Copilot, on `native` or
  `agentcore`, over the Agent Client Protocol (`copilot --acp`), in autopilot mode by default
  (`COPILOT_MODE`); a new comparison still starts with Claude Code, Codex and Kiro. GitHub Copilot is designed
  to work with Amazon Bedrock inference through an Amazon Bedrock API key, a prerequisite for its slots;
  other inference providers are not in scope. Claude Code, Codex and Kiro need no Bedrock API key.
- **Every Bedrock model GitHub Copilot can speak to**: Claude through the Bedrock runtime's Anthropic
  Messages API, OpenAI GPT-5 and later through the Responses API, and every other such model through Chat
  Completions. Models served only through InvokeModel and Converse are left out, and preflight's
  `copilot-endpoint` check fails a `COPILOT_MODEL` among them. `COPILOT_MODEL` defaults to
  `us.anthropic.claude-sonnet-5-5`.
- **Amazon Bedrock API key at start.** `start` asks for it with hidden input in a boxed ACTION NEEDED block,
  or takes `COPILOT_PROVIDER_API_KEY` from its shell, and gives it to the worker only. It is never written to
  `deploy.properties` or any file; AgentCore turns receive it in the encrypted per-turn secrets object.
- `COPILOT_*` keys in `deploy.properties` for the model, mode, endpoint, CLI path, HOME template,
  configuration overlays, environment passthrough, runtime ARN and image version.
- **Plugins from git links.** A comparison lists plugins as in a coding CLI (`owner/repo`, git URLs,
  `/tree/REF/PATH`, `NAME@SOURCE`, `NAME@MARKETPLACE`, pasted `/plugin ...` commands); `PLUGINS` in
  `deploy.properties` sets the default list. They are fetched fresh when the comparison is created, pinned to
  that commit for every slot, and given to every harness: Claude Code loads each whole plugin, and Codex,
  Kiro and GitHub Copilot get its skills and MCP servers.
- **Parallel grading.** `check_parallelism` (5) grades that many checks at once on this Mac, each in its own
  copy of the checkout and block of loopback ports; a check that fails beside others runs again alone.
- **Bedrock retries.** The app's Bedrock calls retry transient errors with exponential backoff and full
  jitter (`bedrock_retry_attempts`, `bedrock_retry_base_seconds`, `bedrock_retry_max_seconds`).

### Changed

- **Checks run as on a developer's Mac.** Each uv or npm project installs its packages once before checks
  (online in a scratch copy, then offline into the checkout), and uv, uvx and npx are on the checks' `PATH`.
  A check may use any free port in `loopback_ports` (`8000-9000`, replacing `native_port_start`), port 0
  gets a free one, and `PORT` is set only for a check that uses it.
- `test_fix_rounds` is 5 by default and at most 5, and the test stage stops as soon as another turn cannot
  change the result or a round repeats the last one's failures.
- The relevance judge sees lockfiles, caches and binary files by path only, and its input shrinks until it
  fits the model's context window.
- `agentcore-deploy` manages four runtimes; a deployment made before this release gains `<prefix>_copilot`
  on its next deploy (preflight exit 41 until then). `AGENTCORE_RUNTIME_NAME_PREFIX` may be at most 40
  characters.
- `deploy.properties.example` is arranged into mandatory, nice-to-have and advanced sections; keys and
  values are unchanged.
- `EVALUATOR_VERSION` 11.

### Fixed

- Claude Code: reading a screenshot ended the turn on the Agent SDK's 1 MiB message limit.
- AgentCore: a turn that ran uv could not come back to the Mac (case-only links in uv's Linux Python), and
  a comparison that could never be saved blocked every new comparison with `storage_failed`.
- Codex: a command that printed nothing failed the evaluation (`aggregatedOutput: null`).
- A passing check that rewrote a tool cache such as `.pytest_cache` was voided.
- `--set HARNESS_CONFIG_DEFAULT_CHOICE` wrote over an explanation line instead of the key.

### Upgrading

- Stop the services and pull. On `agentcore`, authorize and run `./bootstrap.sh --deploy --start` in
  Terminal.app (it adds the GitHub Copilot runtime); on `native`, run `./bootstrap.sh --start` in Terminal.app.
  Enter GitHub Copilot's Amazon Bedrock API key at the prompt, or press Enter to skip it.
- Optionally set `PLUGINS`, set `test_fix_rounds = 5`, and delete `native_port_start` from `config.toml`.

## v1.4.0 — 2026-11-23

For full details see [docs/releases/v1.4.0.md](docs/releases/v1.4.0.md).

### Added

- **Status on demand.** Each slot panel has a **Status** button that says what the harness is doing: the
  current turn or test round and how long it has run, the check being verified, and the latest commands, file
  edits and tools. **Summarize** asks the judge model for a few sentences. The app never messages the harness.
  API: `GET /api/runs/{run_id}/status`, and `POST` for the summary.
- **Test-stage progress.** The panel shows each test-stage step live: the round and turn, the app's
  verification check by check, the totals and the stop reason (`test_progress` events).

### Changed

- **No time limits on coding or testing.** `active_seconds` and `test_active_seconds` are removed with
  `limit_exhausted`, `test_budget_exhausted` and the `budget_exhausted*` stop reasons; fix-turn prompts no
  longer state a remaining budget. A `config.toml` that still sets them loads, and the values are ignored. On
  AgentCore each turn's command timeout is the AWS maximum, 3600 s, unless `command_timeout` lowers it.

### Fixed

- AgentCore: a harness that created a `.venv` in the workspace lost all of its work. The microVM leaves
  rebuildable folders and links to absolute paths out of the workspace it returns, the Mac skips links it would
  refuse instead of failing the copy, and a failed transfer now blocks the turn with "Workspace transfer from
  the AgentCore microVM failed…" instead of being logged and ignored.
- 1.3.0 charged test-stage turns to the 30-minute development budget, so a follow-up could stop a slot with
  "Cumulative active-time budget exhausted".
- Kiro 3.x: the new-comparison form's Kiro model list was empty, because model discovery ran Kiro's V3 engine.

### Upgrading

- Stop the services, pull, and run `./bootstrap.sh --start`. No AgentCore redeploy is needed.
- Optionally delete `active_seconds` and `test_active_seconds` from `config.toml`.

## v1.3.0 — 2026-11-20

For full details see [docs/releases/v1.3.0.md](docs/releases/v1.3.0.md).

### Added

- **Comparison slots.** A comparison has up to three slots, each a coding harness with a model ID, plus an optional
  effort and configuration choice. A harness may fill several slots, in any mix with the others. Each slot has an
  ON/OFF switch in the new-comparison form, follow-ups and clarification answers are routed per slot, and a
  harness's later slots publish to `<harness>-2/` and `<harness>-3/`.
- **In-place harness upgrades.** `CLAUDE_HARNESS_VERSION` (the Claude Code version), `CODEX_HARNESS_VERSION` and
  `KIRO_HARNESS_VERSION` in `deploy.properties` are the only source of the AgentCore runtimes' versions; the deploy
  derives every package from them (for Claude, the claude-agent-sdk release on PyPI that bundles that Claude Code).
  Change a version and redeploy; preflight reports an undeployed version change with exit 41.
  `deploy.properties.example` lists the latest releases on 2026-11-20, commented out.
- **Faster restarts.** The tests stage is skipped while nothing it depends on has changed since the last passing
  run, a passing probe is reused for up to four hours while the runtimes are unchanged, and doctor checks the
  runtimes once.

### Fixed

- `deploy` ignored `*_HARNESS_VERSION` unless `--approve` was passed, and the Claude bundle always installed
  claude-agent-sdk 0.2.152. Explicit versions now deploy without a token.
- Kiro 3.x: the app starts Kiro 2.36 and later with `--agent-engine v2`, so Kiro 3.x no longer times out waiting for
  a notification only its V2 engine sends.
- Five naming tests no longer call AWS and wait out retries when the network is blocked.
- Comparison archives no longer include check environments, wheel downloads and pip caches, which every check
  rebuilds. In a test install, a comparison's archives went from 4.0 GiB to about 131 MiB, so follow-ups on archived
  comparisons, which download the whole archive, start much sooner.

### Upgrading

- Stop the services, pull, and run `./bootstrap.sh --start`, which restarts the API and the worker that slots need.
- No AgentCore redeploy is needed: the default versions in `deploy.properties.example` are the ones 1.2.1 deployed.
- Archives written before 1.3.0 keep their size until the comparison's next operation archives it again.
  `CLAUDE_HARNESS_VERSION` now means the Claude Code version, and a `*_HARNESS_VERSION` already set in
  `deploy.properties` is installed by the next `--deploy`.
- The setup runbook adds a human review of `deploy.properties` before any deploy (Step 3), and prefers that the human
  runs `./bootstrap.sh --deploy --start` themselves.

## v1.2.1 — 2026-11-13

For full details see [docs/releases/v1.2.1.md](docs/releases/v1.2.1.md).

### Security

- `mcp` 1.26.0 → 1.30.0, the latest 1.x release. It fixes seven advisories in the MCP Python SDK (three high,
  four moderate): GHSA-hvrp-rf83-w775, GHSA-jpw9-pfvf-9f58, GHSA-vj7q-gjh5-988w, GHSA-5h93-6whr-6q8j,
  GHSA-84m7-p3x7-pcfv, GHSA-rwrf-2pqf-9j8j and GHSA-w4fh-qvv9-3v23. No other dependency changes.

### Upgrading

- Re-run `./bootstrap.sh` after pulling, so the workstation reinstalls from `requirements.lock`.
- AgentCore runtimes keep the `mcp` version they were deployed with until you redeploy them with
  `./bootstrap.sh --deploy`.

## v1.2.0 — 2026-11-13

For full details see [docs/releases/v1.2.0.md](docs/releases/v1.2.0.md).

### New flow: harness-written tests

Each harness now writes its own test code after the specification is approved, instead of the test agent generating a shared executable test plan. Supplied validation plans, legacy comparisons (frozen shared plan), and no-planner comparisons are unchanged.

**Flow:**
1. Test agent proposes a plain-language specification — unchanged.
2. Human approves — unchanged.
3. Each harness enters a **test stage**: writes test code for every approved scenario, records `.mchc-tests.json`, and runs the tests in a resumed session against its saved implementation. When a test fails, the harness must fix the **implementation**, not the tests. Up to `test_fix_rounds = 2` implementation-fix turns follow the initial write turn. `test_active_seconds = 3600` is the harness's own active time budget; it does **not** include the test agent review, the app's sandbox verification runs, or waiting.
4. When the test stage stops early (budget exhausted, rounds exhausted, harness failed, manifest missing or invalid), a structured `stop_reason` with a human-readable message is stored and shown in the UI as the failure reason on the harness panel. If no manifest was ever accepted, Accuracy and Tests are 0.
5. The test agent reviews each harness's tests and the app's verified results, rates every scenario (1 / 0.5 / 0), and those ratings drive the Accuracy and Tests scores. A review failure makes Accuracy and Tests incomplete (`evaluated_incomplete`), never 0.

**Configuration** (new keys in `config.example.toml`, frozen into the comparison's `limits` at creation):
- `test_active_seconds = 3600` — harness's own active time across all test-stage turns; excludes test agent review, sandbox runs, and waiting.
- `test_fix_rounds = 2` — app-driven follow-up turns (repair or fix) after the write turn.

**Scoring change:** Accuracy criterion met only when checks pass and scenario rating is 1. Tests group scores use per-check rating multipliers. Formula unchanged: `0.45 × accuracy + 0.20 × relevance + 0.35 × tests`. Evaluator version 10, rubric version `harness-tests-rubric-1` for new-flow plans; legacy comparisons keep their existing evaluator and rubric versions. When no manifest was ever accepted, the overall score is numeric (relevance counted as 0 when the judge is unavailable) and the run status is a failed evaluation, not incomplete.

**Automatic locks and flags:** At lock time the app also locks every `conftest.py` at any depth, `pytest.ini`, and `tox.ini`, even when not listed in the manifest's `test_files` (a validation warning is emitted in that case). After each fix turn, any newly created `conftest.py`, `pytest.ini`, `tox.ini`, `sitecustomize.py`, `usercustomize.py`, or `*.pth` files are deleted and flagged as `created` violations. Changes to the test-configuration sections of `pyproject.toml` (`[tool.pytest.ini_options]`, `[tool.coverage.*]`) or `setup.cfg` (`[tool:pytest]`, `[coverage:*]`) are flagged as `test_config_changed` violations without restoring those files (implementation settings in those files remain editable).

**Manifest limits:** The `.mchc-tests.json` manifest is capped at 400 checks in total, 10 checks per `scenario_id`, and a `notes` field of at most 2000 bytes UTF-8. Exceeding any limit is a validation error that triggers a repair turn.

**Command confinement (stricter):** A check command that invokes a workspace file not listed in `test_files` is a validation error. This covers path-prefixed arguments (relative paths with separators, `./x`, `/workspace/x`), bare-name interpreter invocations (`python main.py`, `python3 main.py`, `bash run.sh`, `sh run.sh`, `node x.js`) where the named file exists in the workspace, and `python -m module` / `python3 -m module` where the module resolves to a workspace file or package (a `.py` file or a directory with `__main__.py`). Known test runners (pytest, unittest, nose2, doctest, coverage running a runner) are always allowed. Build tools (make, npm/pnpm/yarn run or test, tox, nox) are allowed only when their defining file (Makefile, package.json, tox.ini, noxfile.py) is listed in `test_files`; otherwise a validation error names the file.

**Test agent input (implementation diff):** The test agent review now also receives a unified diff of non-locked (implementation) files between the implementation snapshot and the final test snapshot. The agent records a concern when implementation changes appear to special-case the specification's test data rather than solving the task generally.

**Infrastructure errors after the lock (§14):** An infrastructure failure during a fix turn after the lock exists scores the last completed round with rated scores (not `evaluated_incomplete`); the stop reason code is `infrastructure_error` to identify the honest cause. The `evaluated_incomplete` outcome applies when no round has been verified — this includes both the case where the manifest was never accepted and the case where the lock was just created but round-0 sandbox verification crashed before any round completed. "The evaluation is incomplete" is never shown next to rated scores.

### Upgrade notes

- **AgentCore: no redeploy needed.** `arena/*.py` — including the new test-stage phases — ships with every turn's job tarball and reaches already-deployed runtimes automatically. A redeploy would only be needed if deploy-time runtime settings (environment variables, bundled Python dependencies, or harness CLI versions) changed; none did in this release.
- Run `./bootstrap.sh` to install the updated code.
- Comparisons approved but without a frozen shared plan before this upgrade automatically continue with the new flow.
- Corrected the v1.1.0 AgentCore upgrade note: only harnesses with staged tools (Kiro) need the redeploy; control messages were never affected.

## v1.1.0 — 2026-11-12

CodeCouncil is now **Multi Coding-Harness Compare**, with the short name **mchc**. This is a breaking change: nothing in this version reads the old names. Before using it with an existing installation, follow [Upgrading from an earlier version](#upgrading-from-an-earlier-version).

### Changed

| | Before 1.1.0 | 1.1.0 |
|---|---|---|
| Product name | CodeCouncil | Multi Coding-Harness Compare |
| Short command and module | `codecouncil`, `python -m codecouncil` | `mchc`, `python -m mchc` |
| Environment variables | `CODECOUNCIL_*` | `MCHC_*` with the same suffix, for example `MCHC_CONFIG`, `MCHC_PROPERTIES`, `MCHC_CODEX_PROVIDER`, `MCHC_CLAUDE_CLI` |
| Project output folders | `.codecouncil-output.json` marker, `.codecouncil/` metadata folder | `.mchc-output.json` marker (owner `Multi Coding-Harness Compare`), `.mchc/` metadata folder |
| AgentCore runtime protocol and paths | `__codecouncil` control messages, `codecouncil-` session IDs, `/var/tmp/codecouncil`, `codecouncil-cache` | `__mchc`, `mchc-`, `/var/tmp/mchc`, `mchc-cache` |
| Acceptance-test helper | `_codecouncil_observe.py` | `_mchc_observe.py` |
| Default runtime name prefix | `codecouncil` | `mchc` (`mchc_claude`, `mchc_codex`, `mchc_kiro`) |
| Default IAM role and inline policy | `CodeCouncilBedrockAgentCoreRuntimeRole`, `CodeCouncilAgentCoreRuntime` | `MchcBedrockAgentCoreRuntimeRole`, `MchcAgentCoreRuntime` |
| Default artifact location | `s3://${S3_BUCKET}/output/codecouncil/` | `s3://${S3_BUCKET}/output/mchc/` |
| Default `Application` tag | `CodeCouncil` | `Multi Coding-Harness Compare` |
| Version | 0.1.0 | 1.1.0 |

Unchanged: the `multi-coding-harness-compare` and `arena` commands, the `.arena` data directory, the `arena_session` cookie and `ARENA_CONFIG`. Existing comparison history and browser sessions carry over.

### Added

- The Apache-2.0 copyright and `SPDX-License-Identifier` header on the five Python files that lacked it. Every Python file in the repository now carries it.

### Upgrading from an earlier version

1. **Stop the services with the old code.** Let running comparisons finish, then run `multi-coding-harness-compare stop` before you update: this version's `stop` does not recognize services started as `python -m codecouncil`.
2. **Update and reinstall.** Pull, then re-run `./bootstrap.sh`. Its install stage adds the `mchc` command and removes `codecouncil`.
3. **Rename environment variables** in shell profiles and scripts from `CODECOUNCIL_*` to `MCHC_*`, and replace `python -m codecouncil` with `python -m mchc`.
4. **Migrate project output folders.** This version does not recognize output folders written by earlier versions: it refuses to save into them, shows earlier runs' outputs as superseded, and no longer leaves them out when it copies a project for a harness. Run this from each repository root:

   ```bash
   find . -name .codecouncil-output.json -execdir sh -c 'sed "s/\"CodeCouncil\"/\"Multi Coding-Harness Compare\"/" .codecouncil-output.json > .mchc-output.json && rm .codecouncil-output.json' \;
   find . -type d -name .codecouncil -prune -execdir mv .codecouncil .mchc \;
   ```

5. **AgentCore: redeploy the runtimes before Kiro runs there again** with `./bootstrap.sh --deploy`. Each runtime records where its separately staged harness tools live in an environment variable set at deploy time, and runtimes deployed by an earlier version use the old variable name (`CODECOUNCIL_TOOLS_URI`), so this version cannot find the CLI of a harness whose tools are staged — Kiro at the pinned versions. Claude Code and Codex keep working without a redeploy: the agent code that runs inside the runtime ships with every run. Bootstrap's drift check does not detect this.
   - **Keeping your AWS names:** a `deploy.properties` that sets the old runtime prefix, role, policy and S3 prefix, and `AGENTCORE_APPLICATION_TAG = CodeCouncil` (as the earlier `deploy.properties.example` did), keeps using the existing role and runtimes; redeploying refreshes them.
   - **Moving to the new defaults:** deploy creates a new role and new runtimes and leaves the old ones in place. Re-apply the deployer and workstation IAM policies from `docs/iam/`, which now cover `runtime/mchc*`. Remove the old resources with `deploy/agentcore-cleanup.sh` while `deploy.properties` still names them and their tag. Comparisons archived under `output/codecouncil/` stay there unless you copy them to the new location.
