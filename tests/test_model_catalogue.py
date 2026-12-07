# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from arena.config import Config
from arena.models import ModelCatalogue
from arena.store import Store


class ModelCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.td.name))
        self.catalogue = ModelCatalogue(Config(runtime="native", data_dir=self.td.name), self.store)

    def tearDown(self):
        self.td.cleanup()

    def test_reads_serve_an_old_cache_without_probing(self):
        self.store.put("system", {**self.catalogue.cached(), "checked_at": 1.0})
        with patch.object(self.catalogue, "discover_all", AsyncMock()) as discover:
            asyncio.run(self.catalogue.get())
        discover.assert_not_called()

    def test_refresh_lists_bedrock_profiles_on_native_only_for_copilot(self):
        # Claude Code and Codex use their host setups natively; GitHub Copilot invokes
        # Bedrock on every runtime, so only its list gains Bedrock's models.
        profiles = {"us.anthropic.claude-sonnet-5-5": "US Sonnet 5.5", "us.openai.gpt-6-sol": "GPT"}
        with patch.object(self.catalogue.runtime, "cleanup_owned", AsyncMock()), \
                patch.object(self.catalogue, "bedrock_profiles", return_value=profiles), \
                patch.object(self.catalogue, "bedrock_models", return_value={"zai.glm-5": "GLM 5"}), \
                patch.object(self.catalogue, "probe", AsyncMock(return_value={"models": [{"id": "m"}]})):
            data = asyncio.run(self.catalogue.get(refresh=True))
        ids = {h: [m["id"] for m in e["models"]] for h, e in data["harnesses"].items()}
        self.assertEqual(ids["claude"], ["m"])
        self.assertEqual(ids["codex"], ["m"])
        self.assertEqual(ids["kiro"], ["m"])
        self.assertEqual(ids["copilot"], ["m", "us.anthropic.claude-sonnet-5-5", "us.openai.gpt-6-sol", "zai.glm-5"])

    def test_refresh_appends_bedrock_profiles_for_claude_and_codex(self):
        self.catalogue.config = self.catalogue.config.model_copy(update={"runtime": "agentcore"})
        profiles = {"us.anthropic.claude-sonnet-5-5": "US Sonnet 5.5",
                    "us.openai.gpt-6-sol": "US GPT-6 Sol", "us.amazon.nova-pro-v1:0": "US Nova Pro"}
        probe = AsyncMock(return_value={"models": [{"id": "us.openai.gpt-6-sol"}], "source": "native"})
        with patch.object(self.catalogue.runtime, "cleanup_owned", AsyncMock()), \
                patch.object(self.catalogue, "bedrock_profiles", return_value=profiles), \
                patch.object(self.catalogue, "bedrock_models", return_value={}), \
                patch.object(self.catalogue, "probe", probe):
            data = asyncio.run(self.catalogue.get(refresh=True))
        ids = {h: [m["id"] for m in e["models"]] for h, e in data["harnesses"].items()}
        self.assertEqual(ids["claude"], ["us.openai.gpt-6-sol", "us.anthropic.claude-sonnet-5-5"])
        self.assertEqual(ids["codex"], ["us.openai.gpt-6-sol"])
        self.assertEqual(ids["kiro"], ["us.openai.gpt-6-sol"])
        self.assertEqual(ids["copilot"], ["us.openai.gpt-6-sol", "us.anthropic.claude-sonnet-5-5"])

    def test_copilot_lists_every_bedrock_model_it_can_reach_whatever_the_provider(self):
        # Inference profiles and on-demand models, kept where Bedrock serves them through an
        # API GitHub Copilot speaks; Nova and the earlier Claude models have none.
        profiles = {"us.anthropic.claude-sonnet-5-5": "US Sonnet 5.5", "us.anthropic.claude-sonnet-4-6": "US Sonnet 4.6",
                    "us.openai.gpt-5.6-sol": "US GPT-5.6 Sol", "us.amazon.nova-pro-v1:0": "US Nova Pro"}
        models = {"qwen.qwen3-coder-480b-a35b-v1:0": "Qwen3 Coder 480B", "openai.gpt-oss-120b-1:0": "gpt-oss-120b",
                  "meta.llama3-3-70b-instruct-v1:0": "Llama 3.3 70B"}
        with patch.object(self.catalogue.runtime, "cleanup_owned", AsyncMock()), \
                patch.object(self.catalogue, "bedrock_profiles", return_value=profiles), \
                patch.object(self.catalogue, "bedrock_models", return_value=models), \
                patch.object(self.catalogue, "probe", AsyncMock(side_effect=RuntimeError("no CLI"))):
            data = asyncio.run(self.catalogue.get(refresh=True))
        listed = {m["id"]: m["description"] for m in data["harnesses"]["copilot"]["models"]}
        self.assertEqual(listed, {
            "us.anthropic.claude-sonnet-5-5": "Bedrock inference profile · Anthropic Messages API",
            "us.openai.gpt-5.6-sol": "Bedrock inference profile · OpenAI Responses API",
            "openai.gpt-oss-120b-1:0": "Bedrock model · OpenAI Chat Completions API",
            "qwen.qwen3-coder-480b-a35b-v1:0": "Bedrock model · OpenAI Chat Completions API"})

    def test_on_demand_text_models_are_read_from_bedrock(self):
        from unittest.mock import Mock
        summaries = [
            {"modelId": "zai.glm-5", "modelName": "GLM 5", "inferenceTypesSupported": ["ON_DEMAND"],
             "inputModalities": ["TEXT"], "outputModalities": ["TEXT"], "modelLifecycle": {"status": "ACTIVE"}},
            {"modelId": "qwen.qwen3-coder-480b-a35b-v1:0", "modelName": "Qwen3 Coder",
             "inferenceTypesSupported": ["ON_DEMAND"], "inputModalities": ["TEXT"], "outputModalities": ["TEXT"],
             "modelLifecycle": {"status": "LEGACY"}},
            {"modelId": "anthropic.claude-sonnet-5-5", "inferenceTypesSupported": ["INFERENCE_PROFILE"],
             "inputModalities": ["TEXT"], "outputModalities": ["TEXT"], "modelLifecycle": {"status": "ACTIVE"}},
            {"modelId": "amazon.titan-embed-text-v2:0", "inferenceTypesSupported": ["ON_DEMAND"],
             "inputModalities": ["TEXT"], "outputModalities": ["EMBEDDING"], "modelLifecycle": {"status": "ACTIVE"}}]
        session = Mock()
        session.return_value.client.return_value.list_foundation_models.return_value = {"modelSummaries": summaries}
        with patch("boto3.Session", session):
            self.assertEqual(self.catalogue.bedrock_models(),
                             {"zai.glm-5": "GLM 5", "qwen.qwen3-coder-480b-a35b-v1:0": "Qwen3 Coder"})


if __name__ == "__main__":
    unittest.main()
