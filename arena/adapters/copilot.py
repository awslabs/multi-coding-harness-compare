# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GitHub Copilot CLI over the Agent Client Protocol (`copilot --acp`).

Copilot reaches Amazon Bedrock through its own bring-your-own-key variables
(`copilot help providers-env`) and an Amazon Bedrock API key in COPILOT_PROVIDER_API_KEY,
which only ever lives in the environment. No GitHub sign-in or Copilot subscription is
involved. Copilot speaks the Anthropic Messages API and the OpenAI Chat Completions and
Responses APIs, and the Bedrock runtime serves all three, so a Copilot slot can use any
Bedrock model offered through one of them (bedrock_api), not only Claude.
"""
import json
import os
import re

from arena.bridge import ask
from .common import (BRIDGE_SERVER, RPC, HarnessTurnError, emit,
                     plugin_mcp_servers, plugin_mcp_to_copilot,
                     session_missing, version)

API_KEY = "COPILOT_PROVIDER_API_KEY"
DEFAULT_MODE = "autopilot"
# Copilot's ACP session modes end in the mode's name, e.g.
# https://agentclientprotocol.com/protocol/session-modes#autopilot.
ACP_MODES = {"autopilot", "agent"}
EFFORT_OPTION = "reasoning_effort"

# The Bedrock APIs Copilot speaks: COPILOT_PROVIDER_TYPE=anthropic sends the Messages API,
# COPILOT_PROVIDER_TYPE=openai the Chat Completions or Responses API (its WIRE_API).
MESSAGES, COMPLETIONS, RESPONSES = "messages", "completions", "responses"
API_NAMES = {MESSAGES: "Anthropic Messages API", COMPLETIONS: "OpenAI Chat Completions API",
             RESPONSES: "OpenAI Responses API"}
# Where the Bedrock runtime endpoint serves each of them
# (https://docs.aws.amazon.com/bedrock/latest/userguide/endpoints.html).
API_PATHS = {MESSAGES: "/anthropic", COMPLETIONS: "/openai/v1", RESPONSES: "/openai/v1"}
# The geography that starts a cross-Region inference profile ID: us.anthropic.claude-sonnet-5-5.
GEOGRAPHIES = {"us", "us-gov", "ca", "eu", "apac", "jp", "au", "global"}
# Models Bedrock serves only through InvokeModel and Converse, which Copilot does not speak:
# name prefixes by provider, "" for a whole provider. Taken from Bedrock's API table
# (https://docs.aws.amazon.com/bedrock/latest/userguide/models-api-compatibility.html);
# any model not named here is taken to have the API bedrock_api names.
WITHOUT_COPILOT_API = {
    "anthropic": ("claude-3", "claude-instant", "claude-v2", "claude-sonnet-4-2", "claude-sonnet-4-5",
                  "claude-sonnet-4-6", "claude-opus-4-2", "claude-opus-4-1", "claude-opus-4-5",
                  "claude-opus-4-6"),
    "deepseek": ("r1",),
    "mistral": ("mistral-7b", "mixtral-", "mistral-large-24", "mistral-small-24", "pixtral-"),
    "moonshot": ("kimi-k2-thinking",), "moonshotai": ("kimi-k2-thinking",),
    "writer": ("palmyra-x4", "palmyra-x5"),
    **{provider: ("",) for provider in ("amazon", "meta", "cohere", "ai21", "stability",
                                         "twelvelabs", "luma")},
}


def model_parts(model: str) -> tuple[str, str]:
    """The provider and the model name in a Bedrock model or inference profile ID.

    us.anthropic.claude-sonnet-5-5 is ("anthropic", "claude-sonnet-5-5"); an ID without a
    provider, such as claude-haiku-5-5, is ("", "claude-haiku-5-5").
    """
    if model.startswith("arn:"):
        model = model.rsplit("/", 1)[-1]
    first, _, rest = model.partition(".")
    if first in GEOGRAPHIES and "." in rest:
        first, _, rest = rest.partition(".")
    return (first, rest) if rest and re.fullmatch(r"[a-z][a-z0-9]*", first) else ("", model)


def bedrock_api(model: str) -> str | None:
    """The Bedrock API Copilot uses for *model*; None where Bedrock serves it through none of them.

    Claude takes the Messages API. Copilot sends OpenAI's GPT-5 and later models through the
    Responses API (`copilot help providers-env`); every other model with an OpenAI-compatible
    API takes Chat Completions, which Bedrock offers wherever it offers Responses.
    """
    provider, name = model_parts(model)
    if any(name.startswith(prefix) for prefix in WITHOUT_COPILOT_API.get(provider, ())):
        return None
    if provider == "anthropic" or (not provider and name.startswith("claude-")):
        return MESSAGES
    if provider in ("openai", "") and name.startswith("gpt-") and not name.startswith("gpt-oss"):
        return RESPONSES
    return COMPLETIONS


def bedrock_endpoint(region: str | None, api: str = MESSAGES) -> str | None:
    """Where the Bedrock runtime in *region* serves *api*."""
    return f"https://bedrock-runtime.{region}.amazonaws.com{API_PATHS[api]}" if region else None


def copilot_model(model: str) -> str:
    """Copilot's name for a Bedrock model ID: the model without geography, provider or version.

    us.anthropic.claude-sonnet-5-5 is claude-sonnet-5-5 to Copilot, openai.gpt-oss-120b-1:0
    is gpt-oss-120b. Copilot shapes its requests by the model it recognises (current Claude
    models refuse `temperature`), and sends the Bedrock ID itself as COPILOT_PROVIDER_WIRE_MODEL.
    """
    return re.sub(r"-(?:v\d+(?::\d+)?|\d+:\d+)$", "", model_parts(model)[1])


def provider_environment(config: dict, region: str | None = None) -> dict:
    """Copilot's own provider variables for this configuration's model (no credentials).

    The model picks the provider type, wire API and Bedrock runtime path; a configured
    endpoint (COPILOT_PROVIDER_BASE_URL) replaces only the URL.
    """
    model = config.get("model")
    # A model Bedrock serves through no API Copilot speaks can still sit behind a configured
    # gateway; that is OpenAI-compatible unless it is Claude. The adapter refuses it otherwise.
    api = (bedrock_api(model) if model else None) or COMPLETIONS
    env = {"COPILOT_PROVIDER_TYPE": "anthropic" if api == MESSAGES else "openai",
           # Versions are pinned by deploy.properties; Copilot would otherwise update itself.
           "COPILOT_AUTO_UPDATE": "false",
           # Copilot re-reads a login shell's PATH for its commands, which on macOS puts the
           # system interpreters ahead of the run's own; keep the environment the run was given.
           "COPILOT_DISABLE_LOGIN_SHELL_ENV": "1"}
    if api != MESSAGES:
        env["COPILOT_PROVIDER_WIRE_API"] = api
    endpoint = config.get("provider") or bedrock_endpoint(region, api)
    if endpoint:
        env["COPILOT_PROVIDER_BASE_URL"] = endpoint
    if model:
        env.update(COPILOT_MODEL=copilot_model(model), COPILOT_PROVIDER_MODEL_ID=copilot_model(model),
                   COPILOT_PROVIDER_WIRE_MODEL=model)
    return env


def mcp_configuration(config: dict, plugins: list[dict] | None = None) -> dict:
    """Copilot's mcpServers block: the app's clarification bridge, configured servers, and the
    comparison's plugins' servers (Copilot does not load Claude Code plugins; their skills are
    in HOME already).

    Copilot's ACP server refuses stdio servers a client sends in session/new, so they are
    given to it the way it loads its own: --additional-mcp-config.
    """
    def entry(server: dict) -> dict:
        if server.get("url"):
            return {"type": server.get("type") or "http", "tools": ["*"], **server}
        return {"type": "local", "tools": ["*"], **server}
    servers = {name: entry(server) for name, server in config.get("mcp_servers", {}).items()
               if name != "arena" and isinstance(server, dict)}
    servers |= plugin_mcp_servers(plugins, plugin_mcp_to_copilot, {"arena", *servers}, "GitHub Copilot",
                                  set(config.get("env") or []))
    return {"mcpServers": {"arena": entry(dict(BRIDGE_SERVER)), **servers}}


def acp_command(executable: str, config: dict, plugins: list[dict] | None = None) -> list[str]:
    command = [executable, "--acp", "--additional-mcp-config", json.dumps(mcp_configuration(config, plugins)),
               # The arena tools are the run's channel to the user; they run without an
               # approval round of their own, as the other harnesses run them.
               "--allow-tool=arena"]
    secrets = [name for name in config.get("env", []) if name]
    if secrets:
        # Forwarded credentials are Copilot's own; its shell and MCP servers never see them.
        command.append("--secret-env-vars=" + ",".join(secrets))
    if config.get("agent"):
        command += ["--agent", config["agent"]]
    return command


def usage_record(result: dict, session_id: str | None, turn_key: str) -> dict | None:
    usage = result.get("usage")
    if not isinstance(usage, dict) or not usage.get("totalTokens"):
        return None
    return {"source": "copilot.ACP.session/prompt", "mode": "delta", "scope": session_id,
            "event_id": f"{turn_key}:{session_id}", "raw": usage, "coverage": "partial",
            "included_activity": "The whole prompt turn, as Copilot reports it.",
            "exclusions": ["Copilot's inputTokens include its cached reads and writes; "
                           "they are not added again."]}


class CopilotAdapter:
    def __init__(self, turn):
        self.turn = turn
        self.session_id = turn.get("session_id")
        self.rpc = None

    async def request(self, method, p):
        if method == "session/request_permission":
            # Only reached in agent mode: autopilot approves Copilot's own tool use.
            options = p.get("options", [])
            if self.turn["config"]["auto_approve"]:
                selected = next((o for o in options if o.get("kind") == "allow_once"), None)
            else:
                text = json.dumps(p.get("toolCall", {}), indent=2)
                answer = await ask(text, [o["name"] for o in options], "approval")
                selected = next((o for o in options if o["name"] == answer), None)
            return {"outcome": {"outcome": "selected", "optionId": selected["optionId"]} if selected
                    else {"outcome": "cancelled"}}
        raise RuntimeError(f"Unsupported ACP request: {method}; client capability not advertised")

    async def notification(self, method, p):
        emit("native", {"method": method, "params": p})
        update = p.get("update", {})
        if update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content", {})
            if isinstance(content, dict) and content.get("text"):
                emit("text", {"text": content["text"]})

    async def select(self, session, mode, effort):
        """Put the session in the configured mode and effort, if Copilot offers them."""
        modes = (session.get("modes") or {}).get("availableModes") or []
        wanted = next((m["id"] for m in modes if m.get("id", "").rsplit("#", 1)[-1] == mode), None)
        if wanted is None:
            emit("diagnostic", {"text": f"This Copilot CLI offers no {mode} mode; "
                                        "the session keeps its default mode."})
        elif wanted != (session.get("modes") or {}).get("currentModeId"):
            await self.rpc.call("session/set_mode", {"sessionId": self.session_id, "modeId": wanted},
                                self.turn.get("setup_seconds", 90))
        if effort:
            option = next((o for o in session.get("configOptions") or []
                           if o.get("id") == EFFORT_OPTION), None)
            if option and effort in {v.get("value") for v in option.get("options", [])}:
                await self.rpc.call("session/set_config_option", {
                    "sessionId": self.session_id, "configId": EFFORT_OPTION, "value": effort},
                    self.turn.get("setup_seconds", 90))
            else:
                emit("diagnostic", {"text": f"Copilot does not offer effort {effort} here; "
                                            "the model's default effort applies."})
        emit("capabilities", {"mode": wanted or (session.get("modes") or {}).get("currentModeId"),
                              "effort": effort})

    async def run(self):
        config = self.turn["config"]
        setup_seconds = self.turn.get("setup_seconds", 90)
        # A host cli_path means nothing inside an AgentCore microVM, where copilot is linked
        # onto PATH; honour it only where that file exists.
        configured = config.get("cli_path")
        executable = (os.environ.get("MCHC_COPILOT_CLI")
                      or (configured if configured and os.path.isfile(configured) else None) or "copilot")
        model = config.get("model")
        if not model:
            raise HarnessTurnError(
                "GitHub Copilot has no model: choose one for this slot, or set COPILOT_MODEL in "
                "deploy.properties to a Bedrock model or inference profile ID", terminal=True)
        api = bedrock_api(model)
        if api is None and not config.get("provider"):
            raise HarnessTurnError(
                f"GitHub Copilot cannot use {model}: Amazon Bedrock serves it only through "
                "InvokeModel and Converse, and Copilot speaks the Anthropic Messages API and the "
                "OpenAI Chat Completions and Responses APIs. Choose another model for this slot",
                terminal=True)
        if not os.environ.get(API_KEY):
            raise HarnessTurnError(
                "GitHub Copilot needs an Amazon Bedrock API key, and the services were started "
                "without one: stop them, then start them again from a terminal "
                "(`multi-coding-harness-compare start` asks for the key without showing or "
                "saving it)", terminal=True)
        provider = provider_environment(config, os.environ.get("AWS_REGION"))
        if "COPILOT_PROVIDER_WIRE_API" not in provider:
            os.environ.pop("COPILOT_PROVIDER_WIRE_API", None)
        # Without AWS_REGION here, the endpoint the sandbox derived for this same model stands.
        os.environ.update(provider)
        if not os.environ.get("COPILOT_PROVIDER_BASE_URL"):
            raise HarnessTurnError(
                "GitHub Copilot has no model endpoint: set AWS_REGION (or COPILOT_PROVIDER_BASE_URL) "
                "in deploy.properties", terminal=True)
        reported = await version(executable, "--version", timeout=setup_seconds)
        mode = config.get("mode") or DEFAULT_MODE
        emit("capabilities", {"version": reported, "cli_path": executable, "interface": "ACP",
                              "provider": os.environ["COPILOT_PROVIDER_BASE_URL"],
                              "provider_api": API_NAMES.get(api or COMPLETIONS),
                              "model_requested": model, "effort_requested": config.get("effort"),
                              "mode_requested": mode})
        self.rpc = await RPC(acp_command(executable, config, self.turn.get("plugins")),
                             self.request, self.notification).start()
        try:
            result = await self.rpc.call("initialize", {
                "protocolVersion": 1, "clientCapabilities": {},
                "clientInfo": {"name": "mchc", "version": "1.5.0"}}, setup_seconds)
            emit("capabilities", result)
            params = {"cwd": self.turn.get("workspace", "/workspace"), "mcpServers": []}
            session = None
            if self.session_id:
                try:
                    session = await self.rpc.call("session/load", {**params, "sessionId": self.session_id},
                                                  setup_seconds)
                except RuntimeError as exc:
                    # The session lives in a HOME that a turn killed mid-flight never returned.
                    if not (session_missing(exc) or "-32002" in str(exc)):
                        raise
                    emit("diagnostic", {"text": f"Copilot has no record of session {self.session_id}; "
                                                "starting a new one"})
                    self.session_id = None
            if not self.session_id:
                session = await self.rpc.call("session/new", params, setup_seconds)
                self.session_id = session["sessionId"]
            session = session or {}
            # Copilot lists the Bedrock ID it sends as the name of its own model entry.
            current = (session.get("models") or {}).get("currentModelId")
            names = {m.get("modelId"): m.get("name") for m in (session.get("models") or {})
                     .get("availableModels", [])}
            emit("session", {"session_id": self.session_id, "configuration": session,
                              "model": names.get(current) or model})
            await self.select(session, mode, config.get("effort"))
            final = await self.rpc.call("session/prompt", {
                "sessionId": self.session_id,
                "prompt": [{"type": "text", "text": self.turn["prompt"]}]})
            usage = usage_record(final, self.session_id, self.turn["turn_key"])
            if usage:
                emit("usage", usage)
            if final.get("stopReason") in ("cancelled", "max_tokens", "max_turn_requests", "refusal"):
                raise RuntimeError("Copilot stopped: " + json.dumps(final))
            emit("turn_complete", {"session_id": self.session_id, **final})
        finally:
            await self.rpc.close()

    async def cancel(self):
        if self.rpc and self.session_id:
            await self.rpc.notify("session/cancel", {"sessionId": self.session_id})
