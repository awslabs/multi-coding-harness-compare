# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import base64
import json
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from arena.adapters.claude import MESSAGE_LIMIT, ClaudeAdapter
from arena.adapters.common import without_inline_files


class ClaudeStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_pending_bridge_is_connected_before_task_can_start(self):
        client = AsyncMock()
        client.get_mcp_status.side_effect = [
            {"mcpServers": [{"name": "arena", "status": "pending"}]},
            {"mcpServers": [{"name": "arena", "status": "connected",
                            "tools": [{"name": "ask_user"}, {"name": "ready"}]}]},
        ]
        with patch("arena.adapters.claude.emit"):
            await ClaudeAdapter({"setup_seconds": 2}).wait_for_bridge(client)
        client.reconnect_mcp_server.assert_awaited_once_with("arena")
        client.query.assert_not_awaited()

    async def test_connection_failure_is_bounded_and_does_not_submit_task(self):
        client = AsyncMock()
        client.get_mcp_status.return_value = {
            "mcpServers": [{"name": "arena", "status": "failed"}]}
        with patch("arena.adapters.claude.emit"):
            with self.assertRaisesRegex(RuntimeError, "bridge unavailable: failed"):
                await ClaudeAdapter({"setup_seconds": 2}).wait_for_bridge(client)
        client.reconnect_mcp_server.assert_awaited_once_with("arena")
        client.query.assert_not_awaited()

    async def test_connection_requires_clarification_tools(self):
        client = AsyncMock()
        client.get_mcp_status.return_value = {
            "mcpServers": [{"name": "arena", "status": "connected",
                            "tools": [{"name": "shared_specification"}]}]}
        with patch("arena.adapters.claude.emit"):
            with self.assertRaisesRegex(RuntimeError, "missing its required tools"):
                await ClaudeAdapter({"setup_seconds": 2}).wait_for_bridge(client)
        client.query.assert_not_awaited()


class ClaudeInlineFileTests(unittest.IsolatedAsyncioTestCase):
    """A screenshot Claude Code reads must neither end the turn nor flood the event stream."""

    async def _run(self, messages):
        seen, events = {}, []

        class Client:
            def __init__(self, options):
                seen["options"] = options

            async def __aenter__(self):
                async def receive_response():
                    for message in messages:
                        yield message
                return Mock(query=AsyncMock(), receive_response=receive_response)

            async def __aexit__(self, *exc):
                return False

        adapter = ClaudeAdapter({"config": {"auto_approve": True}, "max_turns": 1, "prompt": "p",
                                 "turn_key": "turn-1"})
        with patch("arena.adapters.claude.emit", lambda type, data: events.append((type, data))), \
             patch("claude_agent_sdk.ClaudeSDKClient", Client), \
             patch.object(ClaudeAdapter, "wait_for_bridge", AsyncMock()):
            await adapter.run()
        return seen["options"], events

    async def test_a_read_screenshot_reaches_the_transcript_without_its_bytes(self):
        from claude_agent_sdk import ResultMessage, ToolResultBlock, UserMessage
        png = base64.b64encode(os.urandom(1_500_000)).decode()  # 2 MB of base64, past the SDK default
        read = UserMessage(
            content=[ToolResultBlock(tool_use_id="toolu_1", content=[
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png}}])],
            tool_use_result={"type": "image", "file": {"base64": png, "type": "image/png",
                                                       "originalSize": 1_500_000}})
        done = ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                             num_turns=1, session_id="s")
        options, events = await self._run([read, done])
        self.assertEqual(options.max_buffer_size, MESSAGE_LIMIT)
        self.assertGreater(options.max_buffer_size, 4 * len(png))
        native = next(data for type, data in events if type == "native" and data["message_type"] == "UserMessage")
        line = json.dumps(native)
        self.assertNotIn(png, line)
        self.assertLess(len(line), 2000)
        omitted = f"<{len(png)} characters of base64 omitted>"
        self.assertEqual(native["content"][0]["content"][0]["source"],
                         {"type": "base64", "media_type": "image/png", "data": omitted})
        self.assertEqual(native["tool_use_result"]["file"]["base64"], omitted)
        self.assertIn(("turn_complete", {"session_id": "s"}), events)

    def test_text_and_short_values_are_kept_whatever_their_length(self):
        values = {"stdout": "PASS test_case\n" * 10_000, "digits": "\n".join(map(str, range(20_000))),
                  "id": "toolu_bdrk_01VAFt7MiZ9NP9KAhq3nUiNo", "count": 3, "nested": [{"ok": True}]}
        self.assertEqual(without_inline_files(values), values)


if __name__ == "__main__":
    unittest.main()
