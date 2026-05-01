"""
tests/unit/test_error_handling.py
Unit tests for the @resilient decorator: retry semantics, circuit breaker,
and non-retryable propagation.
"""
from __future__ import annotations

import pytest

from bookbot_core.error_handling import (
    CircuitOpenError,
    _backoff_delay,
    reset_breaker,
    resilient,
)

# ── Retry semantics ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_first_call_succeeds_no_retry():
    reset_breaker("op.success")
    calls = {"n": 0}

    @resilient(operation="op.success", max_attempts=3, base_delay_seconds=0)
    async def fn():
        calls["n"] += 1
        return "ok"

    assert await fn() == "ok"
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_retries_until_success():
    reset_breaker("op.flaky")
    calls = {"n": 0}

    @resilient(operation="op.flaky", max_attempts=3, base_delay_seconds=0)
    async def fn():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("transient")
        return "ok"

    assert await fn() == "ok"
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_exhausts_attempts_and_reraises():
    reset_breaker("op.exhaust")
    calls = {"n": 0}

    @resilient(operation="op.exhaust", max_attempts=2, base_delay_seconds=0)
    async def fn():
        calls["n"] += 1
        raise RuntimeError("always fails")

    with pytest.raises(RuntimeError, match="always fails"):
        await fn()
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_max_attempts_one_disables_retry():
    reset_breaker("op.no_retry")
    calls = {"n": 0}

    @resilient(operation="op.no_retry", max_attempts=1, base_delay_seconds=0)
    async def fn():
        calls["n"] += 1
        raise RuntimeError("nope")

    with pytest.raises(RuntimeError):
        await fn()
    assert calls["n"] == 1


# ── Non-retryable exceptions ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_non_retryable_propagates_immediately():
    reset_breaker("op.fatal")
    calls = {"n": 0}

    class ValidationError(Exception):
        pass

    @resilient(
        operation="op.fatal",
        max_attempts=5,
        base_delay_seconds=0,
        non_retryable=(ValidationError,),
    )
    async def fn():
        calls["n"] += 1
        raise ValidationError("bad input")

    with pytest.raises(ValidationError):
        await fn()
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_non_retryable_takes_precedence_over_retryable():
    reset_breaker("op.precedence")
    calls = {"n": 0}

    class FatalError(RuntimeError):
        pass

    @resilient(
        operation="op.precedence",
        max_attempts=5,
        base_delay_seconds=0,
        retryable=(RuntimeError,),
        non_retryable=(FatalError,),
    )
    async def fn():
        calls["n"] += 1
        raise FatalError("stop")

    with pytest.raises(FatalError):
        await fn()
    assert calls["n"] == 1


# ── Circuit breaker ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_breaker_opens_after_threshold():
    reset_breaker("op.breaker")

    @resilient(
        operation="op.breaker",
        max_attempts=1,
        base_delay_seconds=0,
        breaker_threshold=3,
        breaker_cooldown_seconds=60.0,
    )
    async def fn():
        raise RuntimeError("down")

    # First 3 calls trip the breaker (each one is a single attempt that fails).
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await fn()

    # 4th call should be short-circuited.
    with pytest.raises(CircuitOpenError):
        await fn()


@pytest.mark.asyncio
async def test_success_resets_breaker():
    reset_breaker("op.recover")
    calls = {"n": 0}

    @resilient(
        operation="op.recover",
        max_attempts=1,
        base_delay_seconds=0,
        breaker_threshold=5,
    )
    async def fn():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("transient")
        return "ok"

    # 2 failures, then success → breaker not yet open, should reset on success.
    with pytest.raises(RuntimeError):
        await fn()
    with pytest.raises(RuntimeError):
        await fn()

    assert await fn() == "ok"

    # Subsequent failures should not have a 'head start' from the prior 2.
    calls["n"] = 0  # reset to force failure again

    @resilient(
        operation="op.recover",  # same operation key
        max_attempts=1,
        base_delay_seconds=0,
        breaker_threshold=5,
    )
    async def fn2():
        calls["n"] += 1
        raise RuntimeError("down")

    # Should take 5 more failures to open the breaker, not 3.
    for _ in range(4):
        with pytest.raises(RuntimeError):
            await fn2()
    # 5th failure trips it, 6th raises CircuitOpenError.
    with pytest.raises(RuntimeError):
        await fn2()
    with pytest.raises(CircuitOpenError):
        await fn2()


# ── Backoff helper ───────────────────────────────────────────────────────────


def test_backoff_first_attempt_at_base():
    # attempt=1 → raw = base * 2**0 = base; jitter ±25%
    delay = _backoff_delay(attempt=1, base=1.0, cap=30.0)
    assert 0.75 <= delay <= 1.25


def test_backoff_capped_at_max():
    # attempt=10 with base=1, cap=5 → never exceeds cap+jitter
    for _ in range(20):
        delay = _backoff_delay(attempt=10, base=1.0, cap=5.0)
        # cap=5, jitter ±25% → at most 6.25
        assert delay <= 6.25
        assert delay >= 3.75


def test_backoff_never_negative():
    # Even with jitter, delay must clamp to >= 0
    for _ in range(50):
        delay = _backoff_delay(attempt=1, base=0.01, cap=1.0)
        assert delay >= 0.0
