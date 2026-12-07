# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GitHub Copilot CLI as a harness: ACP adapter, configuration, HOME setup, AgentCore
transport of its Amazon Bedrock API key, image resolution and bundling, usage and start.

No model calls, network or AWS: the CLI is a protocol peer and every AWS client is mocked.
"""
import asyncio
import base64
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from arena.adapters import copilot as adapter
from arena.adapters.common import HarnessTurnError
from arena.config import AgentCoreConfig, Config, HarnessConfig

AUTOPILOT = "https://agentclientprotocol.com/protocol/session-modes#autopilot"
AGENT = "https://agentclientprotocol.com/protocol/session-modes#agent"
KEY = "ABSK-test-bedrock-api-key-value"
MODEL = "us.anthropic.claude-sonnet-5-5"


def session_response(current_mode=AGENT, session_id="sess-1"):
    """What `copilot --acp` answers to session/new with a Bedrock provider configured."""
    return {
        "sessionId": session_id,
        "models": {"currentModelId": "claude-sonnet-5-5", "availableModels": [
            {"modelId": "auto", "name": "Auto"},
            {"modelId": "claude-sonnet-5-5", "name": MODEL}]},
        "modes": {"currentModeId": current_mode, "availableModes": [
            {"id": AGENT, "name": "Agent"},
            {"id": "https://agentclientprotocol.com/protocol/session-modes#plan", "name": "Plan"},
            {"id": AUTOPILOT, "name": "Autopilot"}]},
        "configOptions": [{"type": "select", "id": "reasoning_effort", "options": [
            {"value": v} for v in ("low", "medium", "high", "xhigh", "max")]}],
    }


class ProtocolPeer:
    """Stands in for `copilot --acp`; records every call."""

    def __init__(self):
        self.calls = []
        self.notifications = []
        self.load_error = None
        self.prompt_result = {"stopReason": "end_turn", "usage": {
            "inputTokens": 100, "outputTokens": 10, "totalTokens": 110, "thoughtTokens": 3,
            "cachedReadTokens": 60, "cachedWriteTokens": 40}}
        self.closed = False

    async def start(self):
        return self

    async def call(self, method, params, timeout=None):
        self.calls.append((method, params))
        if method == "initialize":
            return {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
        if method == "session/new":
            return session_response()
        if method == "session/load":
            if self.load_error:
                raise RuntimeError(self.load_error)
            return session_response(session_id=params["sessionId"])
        if method in ("session/set_mode", "session/set_config_option"):
            return {}
        if method == "session/prompt":
            return self.prompt_result
        raise AssertionError("Unexpected ACP request: " + method)

    async def notify(self, method, params=None):
        self.notifications.append((method, params))

    async def close(self):
        self.closed = True

    def methods(self):
        return [method for method, _ in self.calls]


def turn(**config):
    return {"turn_key": "t1", "prompt": "Build it", "workspace": "/w", "setup_seconds": 5,
            "config": {"model": MODEL, "effort": None, "auto_approve": False, "mode": None,
                       "env": ["COPILOT_PROVIDER_API_KEY"], "mcp_servers": {}, **config}}


class HelperTests(unittest.TestCase):
    def test_copilot_model_names(self):
        for bedrock, name in (("us.anthropic.claude-sonnet-4-6", "claude-sonnet-4-6"),
                              ("global.anthropic.claude-opus-5-5", "claude-opus-5-5"),
                              ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5-20250929"),
                              ("us.anthropic.claude-opus-4-6-v1", "claude-opus-4-6"),
                              ("claude-haiku-5-5", "claude-haiku-5-5"),
                              ("global.openai.gpt-5.6-sol", "gpt-5.6-sol"),
                              ("openai.gpt-oss-120b-1:0", "gpt-oss-120b"),
                              ("qwen.qwen3-coder-480b-a35b-v1:0", "qwen3-coder-480b-a35b"),
                              ("moonshotai.kimi-k2.5", "kimi-k2.5"),
                              ("us-gov.anthropic.claude-sonnet-5-5", "claude-sonnet-5-5"),
                              ("arn:aws:bedrock:us-east-1::foundation-model/zai.glm-5", "glm-5")):
            self.assertEqual(adapter.copilot_model(bedrock), name)

    def test_every_model_bedrock_serves_through_an_api_copilot_speaks_is_usable(self):
        # Bedrock's API table: Messages for Claude Haiku 4.5, Opus 4.7 and later; the
        # OpenAI-compatible APIs for the rest; InvokeModel and Converse only for the others.
        for model, api in (
                ("us.anthropic.claude-sonnet-5-5", "messages"), ("global.anthropic.claude-opus-5-5", "messages"),
                ("us.anthropic.claude-opus-4-7", "messages"), ("anthropic.claude-haiku-4-5-20251001-v1:0", "messages"),
                ("us.anthropic.claude-fable-5-2", "messages"),
                ("us.openai.gpt-5.6-sol", "responses"), ("global.openai.gpt-6-luna", "responses"),
                ("openai.gpt-oss-120b-1:0", "completions"), ("openai.gpt-oss-safeguard-20b", "completions"),
                ("qwen.qwen3-coder-480b-a35b-v1:0", "completions"), ("deepseek.v3.2", "completions"),
                ("mistral.devstral-2-123b", "completions"), ("mistral.mistral-large-3-675b-instruct", "completions"),
                ("moonshotai.kimi-k2.5", "completions"), ("zai.glm-5", "completions"),
                ("minimax.minimax-m2.5", "completions"), ("nvidia.nemotron-nano-9b-v2", "completions"),
                ("google.gemma-3-27b-it", "completions"), ("xai.grok-4-7", "completions"),
                ("writer.palmyra-vision-7b", "completions"),
                ("us.anthropic.claude-sonnet-4-6", None), ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", None),
                ("us.anthropic.claude-opus-4-6-v1", None), ("us.anthropic.claude-opus-4-1-20250805-v1:0", None),
                ("us.anthropic.claude-sonnet-4-20250514-v1:0", None), ("anthropic.claude-3-haiku-20240307-v1:0", None),
                ("us.amazon.nova-pro-v1:0", None), ("us.meta.llama3-3-70b-instruct-v1:0", None),
                ("cohere.command-r-plus-v1:0", None), ("us.deepseek.r1-v1:0", None),
                ("mistral.mistral-large-2407-v1:0", None), ("moonshot.kimi-k2-thinking", None),
                ("us.writer.palmyra-x5-v1:0", None)):
            self.assertEqual(adapter.bedrock_api(model), api, model)

    def test_the_model_picks_copilots_provider_type_wire_api_and_bedrock_path(self):
        for model, kind, wire, path in (
                (MODEL, "anthropic", None, "/anthropic"),
                ("us.openai.gpt-5.6-sol", "openai", "responses", "/openai/v1"),
                ("qwen.qwen3-coder-480b-a35b-v1:0", "openai", "completions", "/openai/v1")):
            env = adapter.provider_environment({"model": model}, "us-east-1")
            self.assertEqual((env["COPILOT_PROVIDER_TYPE"], env.get("COPILOT_PROVIDER_WIRE_API"),
                              env["COPILOT_PROVIDER_BASE_URL"], env["COPILOT_PROVIDER_WIRE_MODEL"]),
                             (kind, wire, "https://bedrock-runtime.us-east-1.amazonaws.com" + path, model))

    def test_provider_environment_is_copilots_own_variables_and_holds_no_key(self):
        env = adapter.provider_environment({"model": MODEL}, "eu-west-1")
        self.assertEqual(env["COPILOT_PROVIDER_TYPE"], "anthropic")
        self.assertNotIn("COPILOT_PROVIDER_WIRE_API", env)
        self.assertEqual(env["COPILOT_PROVIDER_BASE_URL"],
                         "https://bedrock-runtime.eu-west-1.amazonaws.com/anthropic")
        self.assertEqual((env["COPILOT_MODEL"], env["COPILOT_PROVIDER_MODEL_ID"],
                          env["COPILOT_PROVIDER_WIRE_MODEL"]), ("claude-sonnet-5-5", "claude-sonnet-5-5", MODEL))
        self.assertEqual(env["COPILOT_AUTO_UPDATE"], "false")
        self.assertNotIn("COPILOT_PROVIDER_API_KEY", env)

    def test_a_configured_endpoint_wins_over_the_region(self):
        env = adapter.provider_environment({"provider": "https://gw.example/anthropic"}, "us-east-1")
        self.assertEqual(env["COPILOT_PROVIDER_BASE_URL"], "https://gw.example/anthropic")
        self.assertNotIn("COPILOT_MODEL", env)
        # The endpoint replaces only the URL; the model still picks the provider type.
        env = adapter.provider_environment({"provider": "https://gw.example/v1",
                                            "model": "us.openai.gpt-5.6-sol"}, "us-east-1")
        self.assertEqual((env["COPILOT_PROVIDER_BASE_URL"], env["COPILOT_PROVIDER_TYPE"],
                          env["COPILOT_PROVIDER_WIRE_API"]), ("https://gw.example/v1", "openai", "responses"))

    def test_mcp_configuration_carries_the_bridge_and_configured_servers(self):
        servers = adapter.mcp_configuration({"mcp_servers": {
            "docs": {"url": "https://docs.example/mcp"}, "tool": {"command": "/bin/tool", "args": ["x"]},
            "arena": {"command": "/evil"}}})["mcpServers"]
        self.assertEqual(servers["arena"]["type"], "local")
        self.assertTrue(servers["arena"]["args"][0].endswith("bridge.py"))
        self.assertIn("ARENA_BRIDGE", servers["arena"]["env"])
        self.assertEqual((servers["docs"]["type"], servers["tool"]["type"]), ("http", "local"))
        self.assertEqual(servers["tool"]["tools"], ["*"])

    def test_acp_command(self):
        command = adapter.acp_command("/opt/copilot", {"env": ["COPILOT_PROVIDER_API_KEY", "OTHER"],
                                                       "agent": "reviewer", "mcp_servers": {}})
        self.assertEqual(command[:2], ["/opt/copilot", "--acp"])
        self.assertIn("arena", json.loads(command[command.index("--additional-mcp-config") + 1])["mcpServers"])
        self.assertIn("--allow-tool=arena", command)
        self.assertIn("--secret-env-vars=COPILOT_PROVIDER_API_KEY,OTHER", command)
        self.assertEqual(command[-2:], ["--agent", "reviewer"])


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.peer = ProtocolPeer()
        self.emissions = []
        self.commands = []

        def rpc(command, request, notification):
            self.commands.append(command)
            self.peer.request = request
            return self.peer

        env = patch.dict(os.environ, {"COPILOT_PROVIDER_API_KEY": KEY, "AWS_REGION": "us-west-2"})
        env.start()
        self.addCleanup(env.stop)
        for name in ("COPILOT_PROVIDER_BASE_URL", "MCHC_COPILOT_CLI"):
            os.environ.pop(name, None)
        for target, replacement in (
                ("arena.adapters.copilot.RPC", rpc),
                ("arena.adapters.copilot.version", AsyncMock(return_value="GitHub Copilot CLI 1.0.114.")),
                ("arena.adapters.copilot.emit", lambda kind, data: self.emissions.append((kind, data)))):
            patcher = patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def emitted(self, kind):
        return [data for k, data in self.emissions if k == kind]

    async def test_a_turn_runs_in_autopilot_with_copilots_provider_variables(self):
        await adapter.CopilotAdapter(turn()).run()
        self.assertEqual(self.peer.methods(), ["initialize", "session/new", "session/set_mode", "session/prompt"])
        self.assertEqual(self.peer.calls[2][1], {"sessionId": "sess-1", "modeId": AUTOPILOT})
        self.assertEqual(self.peer.calls[1][1]["mcpServers"], [])
        self.assertEqual(os.environ["COPILOT_PROVIDER_BASE_URL"],
                         "https://bedrock-runtime.us-west-2.amazonaws.com/anthropic")
        self.assertEqual(os.environ["COPILOT_PROVIDER_WIRE_MODEL"], MODEL)
        self.assertEqual(self.emitted("session")[0]["model"], MODEL)
        usage = self.emitted("usage")[0]
        self.assertEqual((usage["source"], usage["mode"], usage["raw"]["totalTokens"]),
                         ("copilot.ACP.session/prompt", "delta", 110))
        self.assertTrue(self.emitted("turn_complete"))
        self.assertTrue(self.peer.closed)
        self.assertNotIn(KEY, json.dumps(self.emissions) + json.dumps(self.commands))

    async def test_a_non_claude_model_turn_uses_the_openai_compatible_api(self):
        os.environ["COPILOT_PROVIDER_WIRE_API"] = "responses"
        await adapter.CopilotAdapter(turn(model="qwen.qwen3-coder-480b-a35b-v1:0")).run()
        self.assertEqual((os.environ["COPILOT_PROVIDER_TYPE"], os.environ["COPILOT_PROVIDER_WIRE_API"],
                          os.environ["COPILOT_PROVIDER_BASE_URL"], os.environ["COPILOT_PROVIDER_WIRE_MODEL"]),
                         ("openai", "completions", "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1",
                          "qwen.qwen3-coder-480b-a35b-v1:0"))
        self.assertEqual(self.emitted("capabilities")[0]["provider_api"], "OpenAI Chat Completions API")
        # A Claude turn after it sends no wire API: that variable is the OpenAI type's.
        await adapter.CopilotAdapter(turn()).run()
        self.assertEqual(os.environ["COPILOT_PROVIDER_TYPE"], "anthropic")
        self.assertNotIn("COPILOT_PROVIDER_WIRE_API", os.environ)

    async def test_a_model_without_an_api_copilot_speaks_stops_before_copilot_starts(self):
        with self.assertRaises(HarnessTurnError) as raised:
            await adapter.CopilotAdapter(turn(model="us.anthropic.claude-sonnet-4-6")).run()
        self.assertTrue(raised.exception.terminal)
        self.assertIn("InvokeModel and Converse", str(raised.exception))
        self.assertEqual(self.commands, [])
        # Behind a configured gateway, the gateway decides.
        await adapter.CopilotAdapter(turn(model="us.meta.llama3-3-70b-instruct-v1:0",
                                          provider="https://gw.example/v1")).run()
        self.assertEqual(os.environ["COPILOT_PROVIDER_BASE_URL"], "https://gw.example/v1")

    async def test_agent_mode_and_effort_are_set_through_acp(self):
        await adapter.CopilotAdapter(turn(mode="agent", effort="high")).run()
        self.assertNotIn("session/set_mode", self.peer.methods())  # already in agent mode
        self.assertIn(("session/set_config_option", {"sessionId": "sess-1", "configId": "reasoning_effort",
                                                     "value": "high"}), self.peer.calls)

    async def test_without_the_api_key_the_turn_stops_before_copilot_starts(self):
        os.environ.pop("COPILOT_PROVIDER_API_KEY")
        with self.assertRaises(HarnessTurnError) as raised:
            await adapter.CopilotAdapter(turn()).run()
        self.assertTrue(raised.exception.terminal)
        self.assertIn("Amazon Bedrock API key", str(raised.exception))
        self.assertEqual(self.commands, [])

    async def test_without_a_model_the_turn_stops_before_copilot_starts(self):
        with self.assertRaises(HarnessTurnError) as raised:
            await adapter.CopilotAdapter(turn(model=None)).run()
        self.assertTrue(raised.exception.terminal)
        self.assertIn("COPILOT_MODEL", str(raised.exception))

    async def test_a_missing_session_starts_a_new_one(self):
        self.peer.load_error = json.dumps({"code": -32002, "message": "Resource not found: Session x not found"})
        run = adapter.CopilotAdapter({**turn(), "session_id": "gone"})
        await run.run()
        self.assertEqual(self.peer.methods()[:3], ["initialize", "session/load", "session/new"])
        self.assertEqual(run.session_id, "sess-1")
        self.assertTrue(any("no record of session gone" in d["text"] for d in self.emitted("diagnostic")))

    async def test_an_existing_session_is_resumed(self):
        run = adapter.CopilotAdapter({**turn(), "session_id": "kept"})
        await run.run()
        self.assertNotIn("session/new", self.peer.methods())
        self.assertEqual(self.peer.calls[-1][1]["sessionId"], "kept")

    async def test_a_refusal_fails_the_turn(self):
        self.peer.prompt_result = {"stopReason": "refusal"}
        with self.assertRaises(RuntimeError):
            await adapter.CopilotAdapter(turn()).run()

    async def test_permission_prompts_follow_auto_approve(self):
        options = [{"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                   {"optionId": "reject_once", "kind": "reject_once", "name": "Deny"}]
        allowed = await adapter.CopilotAdapter(turn(auto_approve=True)).request(
            "session/request_permission", {"toolCall": {"title": "bash"}, "options": options})
        self.assertEqual(allowed, {"outcome": {"outcome": "selected", "optionId": "allow_once"}})
        with patch("arena.adapters.copilot.ask", AsyncMock(return_value="Deny")) as asked:
            denied = await adapter.CopilotAdapter(turn()).request(
                "session/request_permission", {"toolCall": {"title": "bash"}, "options": options})
        self.assertEqual(asked.call_args.args[1:], (["Allow once", "Deny"], "approval"))
        self.assertEqual(denied, {"outcome": {"outcome": "selected", "optionId": "reject_once"}})

    async def test_cancel_sends_session_cancel(self):
        run = adapter.CopilotAdapter(turn())
        await run.run()
        run.rpc = self.peer
        await run.cancel()
        self.assertEqual(self.peer.notifications, [("session/cancel", {"sessionId": "sess-1"})])


class ConfigurationTests(unittest.TestCase):
    def resolve(self, properties: str, toml: str = ""):
        from arena.config import resolve_config
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "deploy.properties").write_text(properties)
            (Path(td) / "config.toml").write_text(toml)
            return resolve_config(Path(td) / "config.toml", Path(td) / "deploy.properties")[0]

    def test_copilot_is_a_harness_with_its_api_key_forwarded_by_default(self):
        from arena.participants import NAMES
        from arena.store import DEFAULT_HARNESSES, HARNESS_NAMES
        self.assertIn("copilot", HARNESS_NAMES)
        self.assertEqual(DEFAULT_HARNESSES, ("claude", "codex", "kiro"))
        self.assertEqual(NAMES["copilot"], "GitHub Copilot")
        self.assertEqual(Config().harnesses["copilot"].env, ["COPILOT_PROVIDER_API_KEY"])

    def test_a_configuration_naming_only_some_harnesses_still_has_copilot(self):
        config = Config(harnesses={"claude": HarnessConfig(model="m")})
        self.assertEqual(config.harnesses["claude"].model, "m")
        self.assertEqual(config.harnesses["copilot"].env, ["COPILOT_PROVIDER_API_KEY"])

    def test_copilot_keys_fill_the_copilot_harness(self):
        config = self.resolve("AWS_REGION = eu-west-1\nCOPILOT_MODEL = us.anthropic.claude-opus-5\n"
                              "COPILOT_MODE = agent\nAUTO_APPROVE = true\n"
                              "COPILOT_PROVIDER_BASE_URL = https://bedrock-runtime.${AWS_REGION}.amazonaws.com/anthropic\n"
                              "COPILOT_HARNESS_VERSION = 1.0.114\n")
        copilot = config.harnesses["copilot"]
        self.assertEqual((copilot.model, copilot.mode, copilot.auto_approve, copilot.harness_version),
                         ("us.anthropic.claude-opus-5", "agent", True, "1.0.114"))
        self.assertEqual(copilot.provider, "https://bedrock-runtime.eu-west-1.amazonaws.com/anthropic")

    def test_copilot_mode_is_validated(self):
        from arena import properties as props
        with self.assertRaisesRegex(props.PropertiesError, "COPILOT_MODE must be one of autopilot, agent"):
            self.resolve("COPILOT_MODE = plan\n")

    def test_the_api_key_cannot_be_put_in_deploy_properties(self):
        from arena import properties as props
        with self.assertRaisesRegex(props.PropertiesError, "looks like a credential"):
            props.parse("COPILOT_PROVIDER_API_KEY = ABSK123\n")

    def test_the_example_pins_copilot_and_defaults_to_autopilot(self):
        from arena import properties as props
        from harness_image.versions import harness_version
        example = (Path(__file__).parent.parent / "deploy.properties.example").read_text()
        values = props.parse(example, resolve=False)
        self.assertEqual(values["COPILOT_MODE"], "autopilot")
        self.assertIsNotNone(adapter.bedrock_api(values["COPILOT_MODEL"]))
        # Unset, so each model goes to the Bedrock runtime API that serves it.
        self.assertNotIn("COPILOT_PROVIDER_BASE_URL", values)
        self.assertRegex(harness_version({}, "copilot"), r"^\d+\.\d+\.\d+$")
        self.assertNotIn("API_KEY =", example.replace("COPILOT_PROVIDER_API_KEY", ""))

    def test_a_comparison_naming_no_harnesses_keeps_three_slots(self):
        from arena.service import legacy_participants
        self.assertEqual([p["harness"] for p in legacy_participants()], ["claude", "codex", "kiro"])
        self.assertEqual([p["harness"] for p in legacy_participants(["copilot", "kiro"])],
                         ["kiro", "copilot"])

    def test_the_api_accepts_a_copilot_slot(self):
        from arena.api import ParticipantIn, Submission
        self.assertEqual(ParticipantIn(harness="copilot", model_id=MODEL).harness, "copilot")
        self.assertEqual(Submission(prompt="x").harnesses, ["claude", "codex", "kiro"])


class HomeSetupTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        source = self.root / "copilot-config"
        (source / "instructions").mkdir(parents=True)
        (source / "session-state" / "s1").mkdir(parents=True)
        (source / "settings.json").write_text('{"theme": "dark"}')
        (source / "copilot-instructions.md").write_text("Be brief.")
        (source / "mcp-config.json").write_text('{"mcpServers": {"docs": {"type": "http", "url": "https://d"}}}')
        (source / "instructions" / "python.instructions.md").write_text("PEP 8")
        (source / "config.json").write_text('{"trustedFolders": [], "accounts": ["me"]}')
        (source / "providers.json").write_text('{"providers": [{"apiKey": "SECRET"}]}')
        (source / "session-state" / "s1" / "events.jsonl").write_text("{}")
        self.source = source

    def tearDown(self):
        self.td.cleanup()

    def test_default_source_is_copilot_home(self):
        from arena.host_setup import default_home_source
        with patch.dict(os.environ, {"COPILOT_HOME": str(self.source)}):
            self.assertEqual(default_home_source("copilot"), (self.source, ".copilot"))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COPILOT_HOME", None)
            self.assertEqual(default_home_source("copilot")[0], Path("~/.copilot").expanduser())

    def test_only_non_secret_configuration_is_copied(self):
        from arena.host_setup import prepare_home
        home = self.root / "home"
        prepare_home("copilot", HarnessConfig(config_dir=str(self.source)), home)
        copied = sorted(str(p.relative_to(home)) for p in home.rglob("*") if p.is_file())
        self.assertEqual(copied, [".copilot/copilot-instructions.md",
                                  ".copilot/instructions/python.instructions.md",
                                  ".copilot/mcp-config.json", ".copilot/settings.json"])

    def test_overlays_land_where_copilot_reads_them(self):
        from arena.host_setup import prepare_home
        steering = self.root / "AGENTS.md"
        steering.write_text("Team rules")
        skills = self.root / "skills" / "deploy"
        skills.mkdir(parents=True)
        (skills / "SKILL.md").write_text("---\nname: deploy\n---")
        mcp = self.root / "extra-mcp.json"
        mcp.write_text('{"mcpServers": {"tool": {"command": "/bin/tool"}}}')
        home = self.root / "home"
        prepare_home("copilot", HarnessConfig(config_dir=str(self.source), steering_files=[str(steering)],
                                              skills_dirs=[str(skills.parent)], mcp_config=str(mcp)), home)
        self.assertEqual((home / ".copilot/instructions/AGENTS.instructions.md").read_text(), "Team rules")
        self.assertTrue((home / ".copilot/skills/deploy/SKILL.md").is_file())
        merged = json.loads((home / ".copilot/mcp-config.json").read_text())["mcpServers"]
        self.assertEqual(sorted(merged), ["docs", "tool"])

    def test_authentication_needs_no_file_and_never_reports_the_key(self):
        from arena.host_setup import authentication_plan
        config = Config(harnesses={"copilot": HarnessConfig(env=["COPILOT_PROVIDER_API_KEY"])})
        with patch.dict(os.environ, {"COPILOT_PROVIDER_API_KEY": KEY}):
            plan = authentication_plan(config, "copilot")
        self.assertIsNone(plan["blocked"])
        self.assertTrue(plan["key_present"])
        self.assertEqual(plan["method"], "Amazon Bedrock API key")
        self.assertNotIn(KEY, json.dumps(plan))
        blocked = authentication_plan(Config(harnesses={"copilot": HarnessConfig(env=[])}), "copilot")
        self.assertIn("COPILOT_ENV_PASSTHROUGH", blocked["blocked"])

    def test_saved_providers_are_withheld_like_a_login(self):
        from arena.host_setup import default_home_plan
        plan = default_home_plan("copilot", HarnessConfig(config_dir=str(self.source)))
        self.assertEqual(plan["secrets_withheld"], ["providers.json"])
        self.assertNotIn("providers.json", plan["configuration_files"])

    def test_copilot_credentials_stay_out_of_artifact_archives(self):
        from arena.artifact_storage import ArtifactStorage
        storage = ArtifactStorage.__new__(ArtifactStorage)
        storage.config = Config()
        for name in ("runs/r1/home/.copilot/providers.json", "runs/r1/home/.copilot/config.json",
                     "runs/r1/home/.copilot/mcp-config.json"):
            self.assertTrue(storage._private(name), name)
        self.assertFalse(storage._private("runs/r1/home/.copilot/session-state/s1/events.jsonl"))
        self.assertFalse(storage._private("runs/r1/workspace/config.json"))

    def test_copilots_directory_is_never_baked_into_a_bundle(self):
        from arena.host_setup import collect_config_snapshot
        config = Config(harnesses={"copilot": HarnessConfig(config_dir=str(self.source))})
        self.assertNotIn("copilot", collect_config_snapshot(["copilot"], config=config))


class AgentCoreTests(unittest.TestCase):
    def test_environment_credentials_are_collected_only_when_forwarded(self):
        from arena.agentcore_sandbox import _collect_env_secrets
        with patch.dict(os.environ, {"COPILOT_PROVIDER_API_KEY": KEY, "ANTHROPIC_API_KEY": "x"}):
            self.assertEqual(_collect_env_secrets("copilot", HarnessConfig(env=["COPILOT_PROVIDER_API_KEY"])),
                             {"COPILOT_PROVIDER_API_KEY": KEY})
            self.assertEqual(_collect_env_secrets("copilot", HarnessConfig(env=[])), {})
            self.assertEqual(_collect_env_secrets("claude", HarnessConfig(env=["ANTHROPIC_API_KEY"])), {})

    def test_the_job_environment_holds_no_key(self):
        from arena.agentcore_sandbox import _harness_env
        cfg = AgentCoreConfig(transfer_s3_uri="s3://b/p", region="eu-west-1")
        with patch.dict(os.environ, {"COPILOT_PROVIDER_API_KEY": KEY}):
            env = _harness_env("copilot", cfg, HarnessConfig(model=MODEL, env=["COPILOT_PROVIDER_API_KEY"]))
        self.assertEqual(env["COPILOT_PROVIDER_BASE_URL"],
                         "https://bedrock-runtime.eu-west-1.amazonaws.com/anthropic")
        self.assertEqual(env["AWS_REGION"], "eu-west-1")
        self.assertNotIn(KEY, json.dumps(env))

    def test_launch_sends_the_key_only_in_the_secrets_object(self):
        from arena.agentcore_sandbox import AgentCore
        from arena.bridge import atomic_json
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"COPILOT_PROVIDER_API_KEY": KEY}):
            base = Path(td)
            config = Config(runtime="agentcore", data_dir=str(base / "data"),
                            agentcore=AgentCoreConfig(transfer_s3_uri="s3://test-bucket/pfx", region="us-east-1"),
                            harnesses={"copilot": HarnessConfig(model=MODEL, env=["COPILOT_PROVIDER_API_KEY"])})
            ac = AgentCore(config)
            puts = {}
            s3 = Mock()
            s3.put_object.side_effect = lambda **kw: puts.__setitem__(kw["Key"], kw["Body"]) or {}
            ac._s3_client = lambda: s3
            control = Mock()
            control.get_agent_runtime.return_value = {"status": "READY", "agentRuntimeArtifact": {},
                                                      "agentRuntimeVersion": "1"}
            control.list_agent_runtimes.return_value = {"agentRuntimes": [
                {"agentRuntimeName": "mchc_copilot", "agentRuntimeArn": "arn:fake",
                 "agentRuntimeId": "mchc_copilot-fake"}]}
            ac._control_client = lambda: control
            data = Mock()
            data.invoke_agent_runtime.return_value = {"response": io.BytesIO(b"{}"), "statusCode": 200}
            data.invoke_agent_runtime_command.return_value = {
                "stream": [{"chunk": {"contentStop": {"exitCode": 0, "status": "COMPLETED"}}}]}
            ac._data_client = lambda: data
            session = Mock()
            session.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
            ac._boto_session = session
            root = base / "run-cp"
            for d in ("workspace", "bridge/requests", "bridge/answers", "control", "home"):
                (root / d).mkdir(parents=True, exist_ok=True)
            atomic_json(root / "bridge" / "turn.json", {"turn_key": "t1", "phase": "develop"})
            atomic_json(root / "control" / "state.json", {"seq": 0, "signal": None})

            async def resolved(harness):
                return "arn:fake", "DEFAULT", {"agentRuntimeStatus": "READY", "agentRuntimeArtifact": {},
                                               "agentRuntimeVersion": "1"}

            async def go():
                ac._resolve_runtime = resolved
                await ac.start({"id": "run-cp", "harness": "copilot"}, root, "develop")
                await ac.launch("arena-run-cp", args=["python", "-c", "pass"])
            asyncio.run(go())
            job_key = next(k for k in puts if k.endswith("job.tar.gz"))
            secrets_key = next(k for k in puts if "/secrets/" in k)
            with tarfile.open(fileobj=io.BytesIO(puts[job_key]), mode="r:gz") as tf:
                job = json.loads(tf.extractfile("job.json").read())
                everything = b"".join(tf.extractfile(m).read() for m in tf.getmembers() if m.isfile())
            self.assertNotIn(KEY.encode(), everything)
            self.assertEqual(job["secrets"]["key"], secrets_key)
            self.assertEqual(job["env"]["COPILOT_PROVIDER_WIRE_MODEL"], MODEL)
            self.assertEqual(json.loads(zlib.decompress(puts[secrets_key]))["env"],
                             {"COPILOT_PROVIDER_API_KEY": KEY})

    def test_the_microvm_hands_environment_credentials_to_the_harness_only(self):
        from arena.agentcore_agent import _fetch_and_install_secrets
        payload = zlib.compress(json.dumps({"v": 1, "files": {}, "env": {"COPILOT_PROVIDER_API_KEY": KEY}}).encode())
        s3 = Mock()
        s3.get_object.return_value = {"Body": io.BytesIO(payload)}
        s3.list_object_versions.return_value = {"Versions": [], "DeleteMarkers": []}
        boto3 = Mock()
        boto3.client.return_value = s3
        with tempfile.TemporaryDirectory() as td, patch.dict("sys.modules", {"boto3": boto3}):
            env = _fetch_and_install_secrets({"secrets": {"bucket": "b", "key": "k"}}, Path(td), "us-east-1")
            self.assertEqual(list(Path(td).rglob("*")), [])
        self.assertEqual(env, {"COPILOT_PROVIDER_API_KEY": KEY})
        s3.delete_object.assert_called_once_with(Bucket="b", Key="k")

    def test_the_microvm_links_a_staged_copilot_onto_path(self):
        from arena.agentcore_agent import _resolve_tools
        with tempfile.TemporaryDirectory() as td:
            tools, home_bin = Path(td) / "tools", Path(td) / "bin"
            tools.mkdir()
            home_bin.mkdir()
            (tools / "copilot").write_text("#!/bin/sh\n")
            with patch("arena.agentcore_agent._ensure_staged_tools", return_value=str(tools)):
                tool_dir, extra = _resolve_tools({"harness": "copilot", "tools_stage": {"key": "k"}}, home_bin)
            self.assertEqual((tool_dir, extra["MCHC_COPILOT_CLI"]), (str(tools), str(tools / "copilot")))
            self.assertTrue((home_bin / "copilot").is_symlink())


class HarnessImageTests(unittest.TestCase):
    def test_copilot_is_built_and_deployed_like_the_others(self):
        from harness_image import versions
        from harness_image.iam import runtime_name
        self.assertIn("copilot", versions.HARNESSES)
        self.assertEqual(runtime_name("mchc", "copilot", None), "mchc_copilot")

    def test_a_pinned_version_resolves_to_the_npm_package_and_its_integrity(self):
        from harness_image import sources
        tarball = "https://registry.npmjs.org/@github/copilot-linux-arm64/-/copilot-linux-arm64-1.0.114.tgz"
        with patch.object(sources, "_fetch_json", return_value={
                "dist": {"tarball": tarball, "integrity": "sha512-QUJD"}}) as fetched:
            resolved = sources.resolve("copilot", "pinned", "1.0.114")
        fetched.assert_called_once_with(
            "https://registry.npmjs.org/@github/copilot-linux-arm64/1.0.114", sources._DEFAULT_TRUSTED_HOSTS)
        self.assertEqual((resolved.version, resolved.uri, resolved.integrity, resolved.package),
                         ("1.0.114", tarball, "sha512:QUJD", "@github/copilot-linux-arm64@1.0.114"))

    def test_latest_reads_the_npm_dist_tag(self):
        from harness_image import sources
        replies = [{"dist-tags": {"latest": "1.0.115"}},
                   {"dist": {"tarball": "https://registry.npmjs.org/x.tgz", "integrity": "sha512-QQ=="}}]
        with patch.object(sources, "_fetch_json", side_effect=replies):
            self.assertEqual(sources.resolve("copilot", "latest", None).version, "1.0.115")

    def test_a_download_url_must_be_a_trusted_host(self):
        from harness_image import sources
        with self.assertRaisesRegex(ValueError, "not in the trusted sources"):
            sources.resolve("copilot", "pinned", "1.0.114",
                            copilot_url_template="https://mirror.example/{version}.tgz")

    def test_the_installed_version_is_read_from_copilot(self):
        from harness_image import sources
        with patch("harness_image.sources.subprocess.run",
                   return_value=Mock(stdout="GitHub Copilot CLI 1.0.114.\nRun 'copilot update'.", stderr="")):
            self.assertEqual(sources._detect_installed("copilot"), "1.0.114")

    def test_the_plan_takes_the_download_url_from_deploy_properties(self):
        from harness_image.deploy import DeployConfig, plan
        from harness_image.sources import ResolvedVersion
        seen = {}

        def resolve(harness, source, version, *args, copilot_url_template=None, **kwargs):
            seen[harness] = copilot_url_template
            return ResolvedVersion(harness, version or "1", "https://registry.npmjs.org/x", "", source)
        with patch("harness_image.deploy.resolve", side_effect=resolve):
            plan(DeployConfig(transfer_s3_uri="s3://b/p/", region="us-east-1"), ["copilot"],
                 {"COPILOT_HARNESS_VERSION": "1.0.114",
                  "COPILOT_DOWNLOAD_URL": "https://registry.npmjs.org/{version}.tgz"})
        self.assertEqual(seen, {"copilot": "https://registry.npmjs.org/{version}.tgz"})

    def package(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in (("package/copilot", b"\x7fELF fake"), ("package/LICENSE.md", b"MIT"),
                               ("package/package.json", b"{}")):
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data), 0o755
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def opener(self, data):
        response = Mock()
        response.read.return_value = data
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return Mock(open=Mock(return_value=response))

    def test_the_bundle_keeps_the_verified_binary(self):
        from harness_image import bundle
        data = self.package()
        integrity = "sha512:" + base64.b64encode(hashlib.sha512(data).digest()).decode()
        with tempfile.TemporaryDirectory() as td, \
                patch.object(bundle, "_trusted_opener", return_value=self.opener(data)):
            bundle._fetch_copilot(Path(td), "1.0.114", expected_integrity=integrity)
            self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["LICENSE.md", "copilot"])
            self.assertTrue(os.access(Path(td) / "copilot", os.X_OK))

    def test_a_tampered_package_is_refused(self):
        from harness_image import bundle
        with tempfile.TemporaryDirectory() as td, \
                patch.object(bundle, "_trusted_opener", return_value=self.opener(self.package())):
            with self.assertRaisesRegex(RuntimeError, "integrity check failed"):
                bundle._fetch_copilot(Path(td), "1.0.114", expected_integrity="sha256:" + "0" * 64)
            self.assertEqual(list(Path(td).iterdir()), [])


class UsageAndStartTests(unittest.TestCase):
    def test_copilot_usage_is_summed_per_turn_without_double_counting_cache(self):
        from arena.telemetry import usage_summary
        records = [adapter.usage_record({"usage": {"inputTokens": 100, "outputTokens": 10, "totalTokens": 110,
                                                   "thoughtTokens": 3, "cachedReadTokens": 60,
                                                   "cachedWriteTokens": 40}}, "s", turn_key)
                   for turn_key in ("t1", "t2")]
        summary = usage_summary(records, "copilot")
        self.assertEqual((summary["input"], summary["output"], summary["cache_read"], summary["cache_write"],
                          summary["reasoning"], summary["total"]), (200, 20, 120, 80, 6, 220))
        self.assertEqual(summary["completeness"], "partial")

    def test_start_takes_the_key_from_its_shell(self):
        from arena.cli import copilot_api_key
        with patch.dict(os.environ, {"COPILOT_PROVIDER_API_KEY": KEY}):
            env, note = copilot_api_key(Config())
        self.assertEqual(env, {})
        self.assertNotIn(KEY, note)

    def test_start_asks_at_a_terminal_and_keeps_the_key_for_the_worker(self):
        from arena.cli import copilot_api_key
        with patch.dict(os.environ, {}), patch("sys.stdin.isatty", return_value=True), \
                patch("getpass.getpass", return_value=f"  {KEY}\n") as asked:
            os.environ.pop("COPILOT_PROVIDER_API_KEY", None)
            env, note = copilot_api_key(Config())
        prompt = asked.call_args.args[0]
        self.assertIn("hidden", prompt)
        # It follows minutes of bootstrap log lines, so it must stand out from them.
        self.assertTrue(prompt.startswith("\n") and "ACTION NEEDED" in prompt and "\n====" in prompt)
        self.assertEqual(env, {"COPILOT_PROVIDER_API_KEY": KEY})
        self.assertNotIn(KEY, note)

    def test_start_without_a_terminal_says_how_to_provide_the_key(self):
        from arena.cli import copilot_api_key
        with patch.dict(os.environ, {}), patch("sys.stdin.isatty", return_value=False), \
                patch("getpass.getpass") as asked:
            os.environ.pop("COPILOT_PROVIDER_API_KEY", None)
            env, note = copilot_api_key(Config())
        asked.assert_not_called()
        self.assertEqual(env, {})
        self.assertIn("Terminal.app", note)

    def test_only_the_worker_receives_the_key(self):
        from arena import cli
        launched = {}

        def popen(argv, **kwargs):
            launched[argv[-1]] = kwargs["env"]
            return Mock(poll=Mock(return_value=None), pid=100 + len(launched))
        with tempfile.TemporaryDirectory() as td, \
                patch.object(cli, "copilot_api_key", return_value=({"COPILOT_PROVIDER_API_KEY": KEY}, "note")), \
                patch.object(cli.socket, "create_connection", side_effect=OSError), \
                patch.object(cli.subprocess, "Popen", side_effect=popen), \
                patch.object(cli.time, "sleep"), patch("builtins.print"):
            os.environ.pop("COPILOT_PROVIDER_API_KEY", None)
            cli.start_background(Config(data_dir=td))
            stored = (Path(td) / "services.json").read_text()
        self.assertEqual(launched["worker"]["COPILOT_PROVIDER_API_KEY"], KEY)
        self.assertNotIn("COPILOT_PROVIDER_API_KEY", launched["serve"])
        self.assertNotIn(KEY, stored)
        self.assertIs(json.loads(stored)["copilot_key"], True)  # whether, never which

    def _start(self, td, *, listening, worker_running, key=None):
        """Run start; return what it printed and what it launched. getpass must not be needed."""
        from arena import cli
        printed, launched = [], {}

        def popen(argv, **kwargs):
            launched[argv[-1]] = kwargs["env"]
            return Mock(poll=Mock(return_value=None), pid=200 + len(launched))
        connect = MagicMock() if listening else Mock(side_effect=OSError)
        env = {"COPILOT_PROVIDER_API_KEY": key} if key else {}
        with patch.dict(os.environ, env), patch("sys.stdin.isatty", return_value=False), \
                patch("getpass.getpass") as asked, \
                patch.object(cli.socket, "create_connection", connect), \
                patch.object(cli.subprocess, "Popen", side_effect=popen), \
                patch.object(cli.time, "sleep"), \
                patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            if not key:
                os.environ.pop("COPILOT_PROVIDER_API_KEY", None)
            with open(Path(td) / "worker.lock", "a+") as lock:
                if worker_running:  # another open file description holds it, as a running worker would
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX)
                cli.start_background(Config(data_dir=td))
            asked.assert_not_called()
        return printed, launched

    def test_a_running_worker_is_not_asked_again_and_start_says_why(self):
        for recorded, expected in ((True, "keeps the Amazon Bedrock API key it was started with"),
                                   (False, "has no Amazon Bedrock API key, so GitHub Copilot slots stop"),
                                   (None, "only if it was started with one")):
            with self.subTest(recorded=recorded), tempfile.TemporaryDirectory() as td:
                services = {"pids": {"serve": 101, "worker": 102}}
                if recorded is not None:
                    services["copilot_key"] = recorded
                (Path(td) / "services.json").write_text(json.dumps(services))
                printed, launched = self._start(td, listening=True, worker_running=True)
                note = next(line for line in printed if line.startswith("GitHub Copilot: "))
                self.assertIn("not asked for a key, because the worker was already running", note)
                self.assertIn(expected, note)
                self.assertIn("multi-coding-harness-compare stop", note)
                self.assertEqual(launched, {})

    def test_restarting_only_the_api_keeps_what_start_knows_about_the_workers_key(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "services.json").write_text(json.dumps({"pids": {"worker": 102}, "copilot_key": True}))
            printed, launched = self._start(td, listening=False, worker_running=True)
            self.assertEqual(set(launched), {"serve"})
            self.assertIs(json.loads((Path(td) / "services.json").read_text())["copilot_key"], True)

    def test_start_records_a_worker_started_without_a_key(self):
        with tempfile.TemporaryDirectory() as td:
            printed, launched = self._start(td, listening=False, worker_running=False)
            self.assertEqual(set(launched), {"serve", "worker"})
            self.assertIs(json.loads((Path(td) / "services.json").read_text())["copilot_key"], False)
            self.assertTrue(any("no terminal to ask in" in line for line in printed))

    def test_a_key_exported_in_the_shell_reaches_the_worker_but_not_the_api(self):
        from arena import cli
        launched = {}

        def popen(argv, **kwargs):
            launched[argv[-1]] = kwargs["env"]
            return Mock(poll=Mock(return_value=None), pid=100 + len(launched))
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"COPILOT_PROVIDER_API_KEY": KEY}), \
                patch.object(cli.socket, "create_connection", side_effect=OSError), \
                patch.object(cli.subprocess, "Popen", side_effect=popen), \
                patch.object(cli.time, "sleep"), patch("builtins.print"):
            cli.start_background(Config(data_dir=td))
        self.assertEqual(launched["worker"]["COPILOT_PROVIDER_API_KEY"], KEY)
        self.assertNotIn("COPILOT_PROVIDER_API_KEY", launched["serve"])


if __name__ == "__main__":
    unittest.main()
