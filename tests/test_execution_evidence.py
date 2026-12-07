# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Native executions are kept as evidence whatever a harness reports for a silent command."""
import tempfile
import unittest
from pathlib import Path

from arena.execution_evidence import native_execution_evidence
from arena.store import Store


class EvidenceTests(unittest.TestCase):
    def test_a_command_that_printed_nothing_is_kept_with_empty_output(self):
        events = [
            # Codex reports null output for a command whose output went to files.
            {"method": "item/completed", "params": {"item": {
                "type": "commandExecution", "command": "uv run python main.py > /tmp/out 2> /tmp/err",
                "aggregatedOutput": None, "exitCode": 130}}},
            {"method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call_update", "kind": "execute", "status": "completed",
                "rawInput": {"command": "python3 check.py --fast"},
                "rawOutput": {"items": [{"Json": {"stdout": None, "stderr": None,
                                                  "exit_status": "exit status: 0"}}]}}}},
            {"message_type": "AssistantMessage", "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "python run.py --quiet"}}]},
            {"message_type": "UserMessage", "content": [{"tool_use_id": "t1", "content": None}],
             "tool_use_result": {"stdout": None, "stderr": None}},
        ]
        run = {"id": "r1", "comparison_id": "c1", "spec_version": 1,
               "attempts": [{"phase": "develop", "spec_version": 1, "started_at": 0}]}
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td))
            (Path(td) / "comparisons/c1/runs/r1/workspace").mkdir(parents=True)
            for data in events:
                store.event("c1", "native", data, "r1")
            evidence = native_execution_evidence(store, run)
        self.assertEqual([(e["command"].split()[0], e["output"].strip(), e["exit_code"])
                          for e in evidence["executions"]],
                         [("uv", "", 130), ("python3", "", 0), ("python", "", None)])


if __name__ == "__main__":
    unittest.main()
