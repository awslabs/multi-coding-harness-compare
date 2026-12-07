# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for arena/bedrock_retry.py — fakes only, no real AWS or Bedrock calls."""

import asyncio
import random
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from strands.types.exceptions import ContextWindowOverflowException, ModelThrottledException

from arena.bedrock_retry import (
    JitteredRetryStrategy,
    backoff_delay,
    retry_strategy,
    transient_bedrock_error,
)
from arena.config import Config


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _client_error(code, status=400):
    return ClientError(
        {"Error": {"Code": code, "Message": "test"},
         "ResponseMetadata": {"HTTPStatusCode": status}},
        "op",
    )


def _wrap(exc):
    """Return a generic RuntimeError whose __cause__ is *exc*."""
    wrapper = RuntimeError("wrapped")
    wrapper.__cause__ = exc
    return wrapper


# ---------------------------------------------------------------------------
# 1. backoff_delay — bounds and formula
# ---------------------------------------------------------------------------

class TestBackoffDelay(unittest.TestCase):
    """backoff_delay must stay within [0, min(cap, base * 2**attempt)]."""

    def test_zero_attempt_ceiling_equals_base(self):
        # min(120, 4.0 * 2^0) = 4.0
        for _ in range(50):
            d = backoff_delay(0, 4.0, 120.0)
            self.assertGreaterEqual(d, 0)
            self.assertLessEqual(d, 4.0)

    def test_ceiling_doubles_per_attempt(self):
        for attempt in range(5):
            ceiling = min(120.0, 4.0 * (2 ** attempt))
            for _ in range(30):
                d = backoff_delay(attempt, 4.0, 120.0)
                self.assertGreaterEqual(d, 0)
                self.assertLessEqual(d, ceiling + 1e-9)

    def test_cap_clamps_ceiling(self):
        # attempt=10 → 4 * 1024 = 4096 > cap=10; delay must be ≤ 10
        for _ in range(50):
            d = backoff_delay(10, 4.0, 10.0)
            self.assertGreaterEqual(d, 0)
            self.assertLessEqual(d, 10.0)

    def test_seeded_samples_all_within_bounds(self):
        rng = random.Random(0)
        for attempt in range(8):
            ceiling = min(120.0, 4.0 * (2 ** attempt))
            for _ in range(100):
                d = backoff_delay(attempt, 4.0, 120.0, rng=rng)
                self.assertGreaterEqual(d, 0, f"attempt={attempt}")
                self.assertLessEqual(d, ceiling + 1e-9, f"attempt={attempt}")

    def test_injectable_rng(self):
        mock_rng = MagicMock()
        mock_rng.uniform.return_value = 1.5
        d = backoff_delay(2, 4.0, 120.0, rng=mock_rng)
        # ceiling = min(120, 4*4) = 16; uniform called with (0, 16)
        mock_rng.uniform.assert_called_once_with(0, 16.0)
        self.assertEqual(d, 1.5)


# ---------------------------------------------------------------------------
# 2. transient_bedrock_error — classification matrix
# ---------------------------------------------------------------------------

class TestTransientBedrockError(unittest.TestCase):

    # --- always transient ---------------------------------------------------

    def test_model_throttled_exception(self):
        self.assertTrue(transient_bedrock_error(ModelThrottledException("throttled")))

    def test_endpoint_connection_error(self):
        self.assertTrue(transient_bedrock_error(
            EndpointConnectionError(endpoint_url="https://example.com")))

    def test_connection_closed_error(self):
        self.assertTrue(transient_bedrock_error(ConnectionClosedError(endpoint_url="x")))

    def test_connect_timeout_error(self):
        self.assertTrue(transient_bedrock_error(ConnectTimeoutError(endpoint_url="x")))

    def test_throttling_client_error(self):
        self.assertTrue(transient_bedrock_error(_client_error("ThrottlingException", 429)))

    def test_too_many_requests_client_error(self):
        self.assertTrue(transient_bedrock_error(_client_error("TooManyRequestsException", 429)))

    def test_service_unavailable_code(self):
        self.assertTrue(transient_bedrock_error(_client_error("ServiceUnavailableException", 503)))

    def test_service_unavailable_bare_code(self):
        self.assertTrue(transient_bedrock_error(_client_error("ServiceUnavailable", 503)))

    def test_internal_server_exception(self):
        self.assertTrue(transient_bedrock_error(_client_error("InternalServerException", 500)))

    def test_internal_failure(self):
        self.assertTrue(transient_bedrock_error(_client_error("InternalFailure", 500)))

    def test_model_not_ready(self):
        self.assertTrue(transient_bedrock_error(_client_error("ModelNotReadyException")))

    def test_model_stream_error(self):
        self.assertTrue(transient_bedrock_error(_client_error("ModelStreamErrorException")))

    def test_request_timeout_code(self):
        self.assertTrue(transient_bedrock_error(_client_error("RequestTimeout")))

    def test_request_timeout_exception_code(self):
        self.assertTrue(transient_bedrock_error(_client_error("RequestTimeoutException")))

    def test_model_timeout_and_any_5xx_stay_retryable_as_before(self):
        # The judge and test-review loops retried these before this module existed.
        self.assertTrue(transient_bedrock_error(_client_error("ModelTimeoutException", 408)))
        self.assertTrue(transient_bedrock_error(_client_error("SomeCode", 501)))

    def test_http_429(self):
        self.assertTrue(transient_bedrock_error(_client_error("SomeCode", 429)))

    def test_http_500(self):
        self.assertTrue(transient_bedrock_error(_client_error("SomeCode", 500)))

    def test_http_502(self):
        self.assertTrue(transient_bedrock_error(_client_error("SomeCode", 502)))

    def test_http_503(self):
        self.assertTrue(transient_bedrock_error(_client_error("SomeCode", 503)))

    def test_http_504(self):
        self.assertTrue(transient_bedrock_error(_client_error("SomeCode", 504)))

    # --- never retried -------------------------------------------------------

    def test_read_timeout_not_retried(self):
        self.assertFalse(transient_bedrock_error(ReadTimeoutError(endpoint_url="x")))

    def test_asyncio_timeout_not_retried(self):
        self.assertFalse(transient_bedrock_error(asyncio.TimeoutError()))

    def test_validation_exception_not_retried(self):
        self.assertFalse(transient_bedrock_error(_client_error("ValidationException")))

    def test_access_denied_not_retried(self):
        self.assertFalse(transient_bedrock_error(_client_error("AccessDeniedException", 403)))

    def test_resource_not_found_not_retried(self):
        self.assertFalse(transient_bedrock_error(_client_error("ResourceNotFoundException", 404)))

    def test_unrecognized_client_not_retried(self):
        self.assertFalse(transient_bedrock_error(_client_error("UnrecognizedClientException", 403)))

    def test_expired_token_not_retried(self):
        self.assertFalse(transient_bedrock_error(_client_error("ExpiredTokenException", 401)))

    def test_context_window_overflow_not_retried(self):
        self.assertFalse(transient_bedrock_error(ContextWindowOverflowException("too big")))

    def test_generic_exception_not_retried(self):
        self.assertFalse(transient_bedrock_error(ValueError("oops")))

    # --- cause-chain walking -------------------------------------------------

    def test_wrapped_throttle_is_retried(self):
        inner = ModelThrottledException("throttled")
        self.assertTrue(transient_bedrock_error(_wrap(inner)))

    def test_wrapped_access_denied_not_retried(self):
        inner = _client_error("AccessDeniedException", 403)
        self.assertFalse(transient_bedrock_error(_wrap(inner)))

    def test_wrapped_throttle_via_context(self):
        wrapper = RuntimeError("oops")
        wrapper.__context__ = ModelThrottledException("throttled")
        self.assertTrue(transient_bedrock_error(wrapper))

    def test_double_wrapped_client_error(self):
        inner = _client_error("ThrottlingException", 429)
        middle = _wrap(inner)
        outer = _wrap(middle)
        self.assertTrue(transient_bedrock_error(outer))

    def test_circular_cause_does_not_loop(self):
        a = RuntimeError("a")
        b = RuntimeError("b")
        a.__cause__ = b
        b.__cause__ = a  # cycle
        # Should terminate without infinite loop
        result = transient_bedrock_error(a)
        self.assertIsInstance(result, bool)


# ---------------------------------------------------------------------------
# 3. Every Agent factory passes retry_strategy
# ---------------------------------------------------------------------------

class TestAgentFactoriesPassRetryStrategy(unittest.TestCase):
    """Verify that every Agent() construction in the app forwards retry_strategy.

    Because Agent is imported inside each function (not at module level), we
    patch `strands.Agent` — the source from which all these functions import —
    and capture constructor keyword arguments.
    """

    def test_prepare_plan_passes_retry_strategy(self):
        """prepare_plan builds an Agent; verify retry_strategy is provided."""
        import arena.evaluation as ev_mod

        captured = {}

        class FakeAgent:
            def __init__(self, **kwargs):
                captured["kwargs"] = kwargs

            async def invoke_async(self, *a, **kw):
                return MagicMock(structured_output=MagicMock())

        # Agent is imported inside prepare_plan via `from strands import Agent`,
        # so patch strands.Agent directly.
        with patch("strands.Agent", FakeAgent), \
             patch("arena.evaluation.judge_model", return_value=object()):
            try:
                asyncio.run(ev_mod.prepare_plan(
                    {"prompt": "test", "answers": [], "spec_version": 1},
                    __import__("pathlib").Path("/nonexistent"),
                    Config(judge_model="test-only"),
                ))
            except Exception:
                pass  # errors after Agent construction are fine
        self.assertIn("retry_strategy", captured.get("kwargs", {}),
                      "prepare_plan must pass retry_strategy= to Agent()")

    def test_run_status_passes_retry_strategy(self):
        """explain() builds an Agent; verify retry_strategy is provided."""
        import arena.run_status as rs_mod

        captured = {}

        class FakeAgent:
            def __init__(self, **kwargs):
                captured["kwargs"] = kwargs

            async def invoke_async(self, *a, **kw):
                return "summary"

        # judge_model is imported inside explain() via `from .evaluation import judge_model`;
        # patch it at the source so the in-function import picks up the fake.
        with patch("strands.Agent", FakeAgent), \
             patch("arena.evaluation.judge_model", return_value=object()):
            asyncio.run(rs_mod.explain(
                Config(judge_model="test-only"),
                {"harness": "claude", "status": "running", "headline": "...", "recent": []},
            ))
        self.assertIn("retry_strategy", captured.get("kwargs", {}),
                      "explain() must pass retry_strategy= to Agent()")

    def test_test_review_proposal_passes_retry_strategy(self):
        """propose_tests builds an Agent; verify retry_strategy is provided."""
        import arena.test_review as tr_mod

        captured = {}

        class FakeAgent:
            def __init__(self, **kwargs):
                captured["kwargs"] = kwargs

            async def invoke_async(self, *a, **kw):
                return MagicMock(structured_output=MagicMock())

        # propose_tests(task, baseline, config, review)
        with patch("strands.Agent", FakeAgent), \
             patch("arena.evaluation.judge_model", return_value=object()):
            try:
                asyncio.run(tr_mod.propose_tests(
                    {"prompt": "test", "answers": [], "spec_version": 1},
                    __import__("pathlib").Path("/nonexistent"),
                    Config(judge_model="test-only"),
                    {},
                ))
            except Exception:
                pass
        self.assertIn("retry_strategy", captured.get("kwargs", {}),
                      "propose_tests must pass retry_strategy= to Agent()")


# ---------------------------------------------------------------------------
# 4. JitteredRetryStrategy — _calculate_delay hook verification
# ---------------------------------------------------------------------------

class TestJitteredRetryStrategyHook(unittest.TestCase):
    """Verify that the installed Strands version still calls _calculate_delay.

    If a future Strands release removes that hook, this test will fail loudly
    instead of silently falling back to the parent's no-jitter formula.
    """

    def test_calculate_delay_is_called_during_retry(self):
        """The parent's _handle_after_model_call must call _calculate_delay.

        If a future Strands version stops calling that method, this test fails
        loudly rather than silently using the parent's no-jitter formula.
        """
        delays_seen = []

        class TrackedStrategy(JitteredRetryStrategy):
            def _calculate_delay(self, attempt):
                d = super()._calculate_delay(attempt)
                delays_seen.append(d)
                return d

        strategy = TrackedStrategy(max_attempts=3, base_seconds=4.0, max_seconds=120.0)

        # Build a minimal AfterModelCallEvent with a retryable exception.
        # AfterModelCallEvent requires an `agent` positional argument.
        from strands.hooks.events import AfterModelCallEvent
        event = AfterModelCallEvent(agent=MagicMock(), exception=ModelThrottledException("x"))

        # asyncio.sleep is called inside the parent (strands.event_loop._retry);
        # patch it there so the test does not actually wait.
        with patch("strands.event_loop._retry.asyncio.sleep", new_callable=AsyncMock):
            asyncio.run(strategy._handle_after_model_call(event))

        self.assertTrue(
            len(delays_seen) >= 1,
            "JitteredRetryStrategy._calculate_delay was never called by the parent's "
            "_handle_after_model_call hook. The installed Strands version may have "
            "changed its retry hook flow. Update JitteredRetryStrategy accordingly.",
        )

    def test_is_retryable_returns_true_for_throttling(self):
        strategy = JitteredRetryStrategy(max_attempts=3, base_seconds=4.0, max_seconds=120.0)
        self.assertTrue(strategy.is_retryable(ModelThrottledException("x")))

    def test_is_retryable_returns_false_for_access_denied(self):
        strategy = JitteredRetryStrategy(max_attempts=3, base_seconds=4.0, max_seconds=120.0)
        self.assertFalse(strategy.is_retryable(_client_error("AccessDeniedException", 403)))

    def test_jitter_applied_in_calculate_delay(self):
        rng = random.Random(42)
        strategy = JitteredRetryStrategy(max_attempts=3, base_seconds=4.0, max_seconds=120.0, rng=rng)
        d = strategy._calculate_delay(0)
        # Ceiling is min(120, 4*1) = 4; delay must be in [0, 4]
        self.assertGreaterEqual(d, 0)
        self.assertLessEqual(d, 4.0)


# ---------------------------------------------------------------------------
# 5. retry_strategy factory
# ---------------------------------------------------------------------------

class TestRetryStrategyFactory(unittest.TestCase):
    def test_factory_uses_config_values(self):
        cfg = Config(bedrock_retry_attempts=5, bedrock_retry_base_seconds=2.0,
                     bedrock_retry_max_seconds=60.0)
        s = retry_strategy(cfg)
        self.assertIsInstance(s, JitteredRetryStrategy)
        self.assertEqual(s._max_attempts, 5)
        self.assertAlmostEqual(s._base, 2.0)
        self.assertAlmostEqual(s._cap, 60.0)

    def test_factory_defaults(self):
        s = retry_strategy(Config())
        self.assertEqual(s._max_attempts, 6)
        self.assertAlmostEqual(s._base, 4.0)
        self.assertAlmostEqual(s._cap, 120.0)


# ---------------------------------------------------------------------------
# 6. Config validation
# ---------------------------------------------------------------------------

class TestConfigValidation(unittest.TestCase):
    def test_base_greater_than_max_raises(self):
        with self.assertRaises(Exception):
            Config(bedrock_retry_base_seconds=50.0, bedrock_retry_max_seconds=10.0)

    def test_base_equal_to_max_is_valid(self):
        cfg = Config(bedrock_retry_base_seconds=10.0, bedrock_retry_max_seconds=10.0)
        self.assertAlmostEqual(cfg.bedrock_retry_base_seconds, 10.0)


# ---------------------------------------------------------------------------
# 7. request_judge uses new backoff and retries throttling
# ---------------------------------------------------------------------------

class TestRequestJudgeBackoff(unittest.IsolatedAsyncioTestCase):
    """request_judge must use backoff_delay and treat throttling as retryable."""

    def _make_request(self):
        from arena.evaluation import Check, Criterion, Plan, judge_request
        task = {"prompt": "test task", "answers": [], "spec_version": 1}
        plan = Plan(
            criteria=[Criterion(id="t", requirement="test")],
            checks=[Check(id="t", group="acceptance", command="pytest")],
            excluded_groups={g: "n/a" for g in ("regression", "candidate", "project")},
        )
        candidate = {
            "snapshot_sha256": "abc",
            "diff": "+pass\n",
            "files": [{"path": "app.py", "content": "pass\n"}],
            "repository_context": [],
            "evidence": {"checks": [{"id": "t", "group": "acceptance",
                                     "command": "pytest", "status": "passed",
                                     "exit_code": 0, "counts": {}, "weight": 1,
                                     "mandatory": True}]},
        }
        return judge_request(task, plan, candidate)

    async def test_throttling_error_is_retried(self):
        """A ModelThrottledException on the first attempt triggers a retry."""
        from strands_evals.types import EvaluationOutput
        good = EvaluationOutput(score=0.8, test_pass=False,
                                reason="app.py:1 implements the requested behavior.")
        throttle = ModelThrottledException("rate limited")
        evaluator = MagicMock()
        evaluator.evaluate_async = AsyncMock(side_effect=[throttle, [good]])

        with patch("arena.evaluation.OutputEvaluator", return_value=evaluator), \
             patch("arena.evaluation.judge_model", return_value=object()), \
             patch("arena.evaluation.asyncio.sleep", new_callable=AsyncMock) as sleep, \
             patch("arena.evaluation.random.uniform", return_value=1.0):
            result, attempts, error = await __import__("arena.evaluation",
                fromlist=["request_judge"]).request_judge(
                    self._make_request(), Config(judge_model="test-only"))

        self.assertIsNone(error)
        self.assertEqual(attempts[0]["outcome"], "error")
        self.assertTrue(attempts[0]["retryable"])
        self.assertEqual(attempts[-1]["outcome"], "completed")
        sleep.assert_awaited_once_with(1.0)

    async def test_access_denied_not_retried(self):
        """An AccessDeniedException stops immediately."""
        exc = _client_error("AccessDeniedException", 403)
        evaluator = MagicMock()
        evaluator.evaluate_async = AsyncMock(side_effect=[exc])

        with patch("arena.evaluation.OutputEvaluator", return_value=evaluator), \
             patch("arena.evaluation.judge_model", return_value=object()), \
             patch("arena.evaluation.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result, attempts, error = await __import__("arena.evaluation",
                fromlist=["request_judge"]).request_judge(
                    self._make_request(), Config(judge_model="test-only"))

        self.assertIsNone(result)
        self.assertFalse(attempts[0]["retryable"])
        sleep.assert_not_awaited()

    async def test_backoff_delay_called_with_correct_attempt(self):
        """Delay grows with 0-based attempt index (0 on first retry)."""
        from strands_evals.types import EvaluationOutput
        good = EvaluationOutput(score=0.8, test_pass=False,
                                reason="app.py:1 implements the requested behavior.")
        throttle = ModelThrottledException("rate limited")
        evaluator = MagicMock()
        evaluator.evaluate_async = AsyncMock(side_effect=[throttle, [good]])

        delays_called = []

        def fake_uniform(a, b):
            delays_called.append(b)  # capture the ceiling
            return 0.0

        with patch("arena.evaluation.OutputEvaluator", return_value=evaluator), \
             patch("arena.evaluation.judge_model", return_value=object()), \
             patch("arena.evaluation.asyncio.sleep", new_callable=AsyncMock), \
             patch("arena.evaluation.random.uniform", side_effect=fake_uniform):
            await __import__("arena.evaluation",
                fromlist=["request_judge"]).request_judge(
                    self._make_request(), Config(judge_model="test-only"))

        # First retry (number=1, attempt=0): ceiling = min(120, 4*1) = 4.0
        self.assertTrue(len(delays_called) >= 1)
        self.assertAlmostEqual(delays_called[0], 4.0)


if __name__ == "__main__":
    unittest.main()
