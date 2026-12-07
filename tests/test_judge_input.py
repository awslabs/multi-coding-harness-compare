# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The relevance judge reads the candidate's own work, within the judge model's context window."""
import unittest
from unittest.mock import AsyncMock, patch

from botocore.exceptions import ClientError
from strands.types.exceptions import ContextWindowOverflowException

from arena.config import Config
from arena.evaluation import judge_request, request_judge
from arena.judge_input import judge_view, left_out, overflow, shrink, size

from test_judge_recovery import fixture, provider, verdict


def section(path, body):
    return f"diff --git a/{path} b/{path}\nindex 0000000..1111111 100644\n--- a/{path}\n+++ b/{path}\n{body}"


SOURCE = section("quoting.py", "@@ -0,0 +1,2 @@\n+def quote(load):\n+    return 1000\n")
LOCK = section("uv.lock", "@@ -0,0 +1 @@\n" + "+[[package]]\n" * 20_000)
SCREENSHOT = ("diff --git a/docs/evidence/quote.png b/docs/evidence/quote.png\nnew file mode 100644\n"
              "index 0000000..2222222\nGIT binary patch\nliteral 240000\n" + "zcmeAS@N?(olHy\n" * 15_000)
CACHE = section(".pytest_cache/README.md", "@@ -0,0 +1 @@\n+# pytest cache directory #\n")
DATA = section("dataset/fleet_availability.csv", "@@ -0,0 +1 @@\n" + "+T17,reefer,2026-12-01\n" * 2_000)


class ViewTests(unittest.TestCase):
    def test_lockfiles_media_caches_and_data_are_listed_not_shown(self):
        diff = SOURCE + LOCK + SCREENSHOT + CACHE + DATA
        files = [{"path": "quoting.py", "content": "def quote(load):\n    return 1000\n"},
                 {"path": "uv.lock", "content": "[[package]]\n" * 500},
                 {"path": ".pytest_cache/v/cache/nodeids", "content": "[]"},
                 {"path": "big_module.py", "omitted": "context budget"}]
        view, kept, omitted = judge_view(diff, files)
        self.assertIn("+def quote(load):", view)
        self.assertLess(len(view), len(diff) / 50)
        self.assertEqual({(o["path"], o["reason"]) for o in omitted}, {
            ("uv.lock", "lockfile"), ("docs/evidence/quote.png", "data, media or binary file"),
            (".pytest_cache/README.md", "cache"), ("dataset/fleet_availability.csv", "data, media or binary file"),
            (".pytest_cache/v/cache/nodeids", "cache")})
        # Still listed, so the judge knows they were delivered and may cite them.
        self.assertIn("diff --git a/uv.lock b/uv.lock\n# Left out of the judge's view: lockfile", view)
        self.assertEqual([f.get("omitted") for f in kept], [None, "lockfile", "cache", "context budget"])

    def test_a_binary_patch_is_left_out_whatever_its_name(self):
        binary = SCREENSHOT.replace("docs/evidence/quote.png", "assets/icon.raw")
        view, _, omitted = judge_view(binary, [])
        self.assertEqual(omitted[0]["reason"], "binary file")
        self.assertNotIn("zcmeAS", view)

    def test_source_and_project_files_stay(self):
        for path in ("quoting.py", "package.json", "pyproject.toml", "templates/review.html", "README.md"):
            with self.subTest(path=path):
                self.assertIsNone(left_out(path))


class ShrinkTests(unittest.TestCase):
    def view(self):
        diff = SOURCE + section("workflow.py", "@@ -0,0 +1 @@\n" + "+step()\n" * 9_000)
        return {"diff": diff, "files": [{"path": "agent.py", "content": "x = 1\n" * 4_000}],
                "validation": [], "left_out_of_this_view": [{"path": "uv.lock", "reason": "lockfile", "characters": 9}]}

    def test_the_largest_parts_go_first_until_the_view_fits(self):
        view = self.view()
        smaller = shrink(view, size(view) // 2)
        self.assertLessEqual(size(smaller), size(view) // 2)
        self.assertIn("+def quote(load):", smaller["diff"])       # the small source section stays
        self.assertIn("# Left out of the judge's view: over the judge's input budget", smaller["diff"])
        self.assertEqual([o["path"] for o in smaller["left_out_of_this_view"]], ["uv.lock", "workflow.py"])
        self.assertEqual(smaller["files"], view["files"])         # it already fitted

    def test_a_view_that_cannot_fit_is_reported_not_truncated(self):
        self.assertIsNone(shrink(self.view(), 100))


class OverflowTests(unittest.TestCase):
    def test_the_models_own_words_for_a_too_long_input(self):
        mantle = ClientError({"Error": {"Code": "validationException", "Message":
            "The model returned the following errors: Mantle streaming error for requestId x: "
            "Your input exceeds the context window of this model."}}, "ConverseStream")
        for exc in (mantle, ContextWindowOverflowException("anything"),
                    RuntimeError("prompt is too long: 250000 tokens > 200000 maximum")):
            with self.subTest(exc=type(exc).__name__):
                self.assertTrue(overflow(exc))
        self.assertFalse(overflow(RuntimeError("ThrottlingException: Rate exceeded")))


class JudgeCallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        task, plan, candidate = fixture()
        candidate["diff"] += section("weather_agent.py", "@@ -0,0 +1 @@\n" + "+forecast()\n" * 12_000)
        self.request = judge_request(task, plan, candidate)
        self.cfg = Config(judge_model="small-window-model")

    def refusing(self, limit):
        """A judge that, like Bedrock, refuses an input longer than its window."""
        async def evaluate(data):
            if size(data.actual_output) > limit:
                raise ClientError({"Error": {"Code": "validationException",
                                             "Message": "Your input exceeds the context window of this model."}},
                                  "ConverseStream")
            return [verdict()]
        return evaluate

    async def test_a_refused_input_is_retried_smaller_and_scored(self):
        limit = size(self.request["actual_output"]) // 3
        with provider([]) as (evaluator, _, _, _):
            evaluator.evaluate_async.side_effect = self.refusing(limit)
            result, attempts, error = await request_judge(self.request, self.cfg)
        self.assertIsNone(error)
        self.assertEqual(result[0].score, .7)
        outcomes = [a["outcome"] for a in attempts]
        self.assertEqual(outcomes[-1], "completed")
        self.assertTrue(outcomes[:-1] and set(outcomes[:-1]) == {"input_too_large"}, outcomes)
        self.assertLessEqual(attempts[-1]["input_characters"], limit)
        self.assertEqual(attempts[-1]["left_out_of_view"][-1]["path"], "weather_agent.py")

    async def test_a_window_too_small_for_any_view_says_what_to_do(self):
        with provider([]) as (evaluator, _, _, _):
            evaluator.evaluate_async.side_effect = self.refusing(10)
            result, attempts, error = await request_judge(self.request, self.cfg)
        self.assertIsNone(result)
        self.assertIn("small-window-model could not take this candidate's evidence", error)
        self.assertIn("judge model that has a larger context window", error)
        self.assertEqual(attempts[-1]["outcome"], "error")


if __name__ == "__main__":
    unittest.main()
