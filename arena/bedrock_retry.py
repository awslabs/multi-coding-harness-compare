# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared retry helpers for every Amazon Bedrock inference call the application makes.

Keeping retry logic in one module ensures that every Strands Agent and every
direct Converse/InvokeModel loop uses the same backoff formula, the same set of
retryable error codes, and the same configuration knobs.

Boto-level retries are disabled on inference clients (retries={"total_max_attempts": 1})
so there is exactly one retry layer in the application; this module owns it.
"""

import random as _random_module

from strands.event_loop._retry import ModelRetryStrategy


# ---------------------------------------------------------------------------
# Backoff formula
# ---------------------------------------------------------------------------

def backoff_delay(attempt: int, base: float, cap: float, rng=_random_module) -> float:
    """Full-jitter exponential backoff.

    Returns a delay uniformly sampled from ``[0, min(cap, base * 2**attempt)]``.
    ``attempt`` is 0-based: the first retry is attempt 0.

    Args:
        attempt:  0-based retry attempt number.
        base:     Base delay in seconds; the ceiling for attempt 0.
        cap:      Upper bound on the ceiling; delays never exceed this value.
        rng:      Object with a ``uniform(a, b)`` method (default: ``random`` module).

    Returns:
        A non-negative delay in seconds no greater than ``min(cap, base * 2**attempt)``.
    """
    return rng.uniform(0, min(cap, base * (2 ** attempt)))


# ---------------------------------------------------------------------------
# Transient error classification
# ---------------------------------------------------------------------------

def _is_one_error_transient(exc: Exception) -> bool:
    """Test a single exception (no cause-chain walking) for transience."""
    # --- botocore connection-level errors (always transient) ----------------
    try:
        from botocore.exceptions import (
            ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError,
        )
        if isinstance(exc, (ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError)):
            return True
    except ImportError:
        pass

    # --- Read timeouts are NOT retried here: callers own per-attempt budgets -
    try:
        from botocore.exceptions import ReadTimeoutError
        if isinstance(exc, ReadTimeoutError):
            return False
    except ImportError:
        pass

    # --- Strands throttle wrapper ------------------------------------------
    try:
        from strands.types.exceptions import (
            ContextWindowOverflowException, ModelThrottledException,
        )
        if isinstance(exc, ModelThrottledException):
            return True
        if isinstance(exc, ContextWindowOverflowException):
            return False
    except ImportError:
        pass

    # --- botocore ClientError: code and status -based classification --------
    try:
        from botocore.exceptions import ClientError
        if isinstance(exc, ClientError):
            resp = exc.response
            code = resp.get("Error", {}).get("Code", "")
            status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)

            # Permanent / auth errors — stop immediately.
            if code in {
                "ValidationException",
                "AccessDeniedException",
                "ResourceNotFoundException",
                "UnrecognizedClientException",
                "ExpiredTokenException",
            }:
                return False

            # Bedrock context-window overflow carried as a 400 ValidationException
            # variant sometimes surfaces with a different code; the error message
            # check below catches that case generically.
            if "input exceeds" in str(exc).lower() and "context window" in str(exc).lower():
                return False

            transient_codes = {
                "ThrottlingException",
                "TooManyRequestsException",
                "ServiceUnavailableException",
                "ServiceUnavailable",
                "InternalServerException",
                "InternalFailure",
                "ModelNotReadyException",
                "ModelStreamErrorException",
                "RequestTimeout",
                "RequestTimeoutException",
                "ModelTimeoutException",
            }
            return code in transient_codes or status == 429 or status >= 500
    except ImportError:
        pass

    return False


def transient_bedrock_error(exc: Exception) -> bool:
    """Return True when *exc* (or a chained cause) is a transient Bedrock/network error.

    Strands wraps provider exceptions, so the original botocore error may be
    ``exc.__cause__`` or ``exc.__context__``.  This function walks the full
    cause chain before returning False.

    Returns False for:
    - ``ValidationException``, ``AccessDeniedException``, ``ResourceNotFoundException``,
      ``UnrecognizedClientException``, ``ExpiredTokenException``
    - Strands ``ContextWindowOverflowException`` or any error whose message indicates
      that the input exceeds the context window
    - ``ReadTimeoutError`` / ``asyncio.TimeoutError`` — callers own per-attempt budgets

    Returns True for:
    - Strands ``ModelThrottledException``
    - botocore ``ClientError`` with codes: ThrottlingException, TooManyRequestsException,
      ServiceUnavailableException, ServiceUnavailable, InternalServerException,
      InternalFailure, ModelNotReadyException, ModelStreamErrorException,
      RequestTimeout, RequestTimeoutException, ModelTimeoutException, or HTTP status 429 or 5xx
    - botocore ``EndpointConnectionError``, ``ConnectionClosedError``, ``ConnectTimeoutError``
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _is_one_error_transient(current):
            return True
        # Prefer __cause__ (explicit raise … from …) over __context__.
        nxt: BaseException | None = current.__cause__
        if nxt is None:
            nxt = current.__context__
        current = nxt
    return False


# ---------------------------------------------------------------------------
# JitteredRetryStrategy
# ---------------------------------------------------------------------------

class JitteredRetryStrategy(ModelRetryStrategy):
    """ModelRetryStrategy with full-jitter backoff and expanded transient error detection.

    Design note: we override ``_calculate_delay`` (a documented hook method on the
    parent class) rather than re-implementing the event-loop hook flow.  A test
    (``test_jittered_strategy_delay_hook_is_called``) verifies that Strands still
    invokes ``_calculate_delay`` so that if a future Strands version removes that
    hook we detect it immediately rather than silently falling back to the parent's
    no-jitter formula.

    Args:
        max_attempts:   Total model attempts (including the first) before giving up.
        base_seconds:   Base delay seconds for attempt 0 (full-jitter floor=0).
        max_seconds:    Hard cap on the delay ceiling.
        rng:            Random number source (default: ``random`` module); injectable
                        for deterministic tests.
    """

    def __init__(
        self,
        *,
        max_attempts: int,
        base_seconds: float,
        max_seconds: float,
        rng=_random_module,
    ) -> None:
        # Pass integer approximations to the parent so it stores valid values;
        # the actual delay comes from our override of _calculate_delay.
        super().__init__(
            max_attempts=max_attempts,
            initial_delay=max(1, int(base_seconds)),
            max_delay=max(1, int(max_seconds)),
        )
        self._base = base_seconds
        self._cap = max_seconds
        self._rng = rng

    def is_retryable(self, exception: Exception) -> bool:  # type: ignore[override]
        """Delegate to ``transient_bedrock_error`` for expanded error coverage."""
        return transient_bedrock_error(exception)

    def _calculate_delay(self, attempt: int) -> float:  # type: ignore[override]
        """Full-jitter backoff; called by the parent's ``_handle_after_model_call``."""
        return backoff_delay(attempt, self._base, self._cap, self._rng)


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def retry_strategy(config) -> JitteredRetryStrategy:
    """Build a ``JitteredRetryStrategy`` from the application config object.

    Args:
        config: ``arena.config.Config`` instance with ``bedrock_retry_attempts``,
                ``bedrock_retry_base_seconds``, and ``bedrock_retry_max_seconds``.

    Returns:
        A configured ``JitteredRetryStrategy`` ready to pass to ``Agent(...)``.
    """
    return JitteredRetryStrategy(
        max_attempts=config.bedrock_retry_attempts,
        base_seconds=config.bedrock_retry_base_seconds,
        max_seconds=config.bedrock_retry_max_seconds,
    )
