"""
bookbot_core/error_handling.py

Cross-cutting retry + circuit-breaker decorator for external integrations.

Why we need this in addition to per-client tenacity decorators
--------------------------------------------------------------
The Claude client and QBO client already have their own retry policies tuned
to those services' specific error shapes. This module is for the *other*
integrations — Service Bus publish, Storage append, Document Intelligence,
Microsoft Graph, embeddings — where we want a single consistent policy:

* Bounded retry with exponential backoff and jitter.
* A circuit-breaker that trips after N consecutive failures so a degraded
  upstream doesn't cascade into a stuck cycle (the orchestrator's run-to-
  completion model already bounds the blast radius, but a tripped breaker
  surfaces the failure in logs immediately).
* Structured logging that includes the operation name, attempt number, and
  failure mode — so when a cycle exits with errors we can pinpoint which
  integration was flaky without scraping stack traces.

Usage
-----
    from bookbot_core.error_handling import resilient

    @resilient(
        operation="storage.append_block",
        max_attempts=4,
        retryable=(httpx.TimeoutException, ResourceExistsError),
    )
    async def append_to_blob(...): ...

The decorator is async-only by design. Sync wrappers are not provided because
every BookBot integration that needs retry is already async (asyncio is the
correct concurrency primitive for I/O fan-out).

Tests live in tests/unit/test_error_handling.py.
"""
from __future__ import annotations

import asyncio
import functools
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from bookbot_core.logging import get_logger

logger = get_logger(__name__)

T = TypeVar("T")
AsyncCallable = Callable[..., Awaitable[T]]


# ── Circuit breaker state (per-operation, process-local) ─────────────────────

@dataclass
class _BreakerState:
    """Tracks consecutive failures for a single operation key.

    The breaker is process-local — fine for a Container Apps Job that exits
    every 90 minutes. We don't need cross-process consensus here; the goal
    is "stop hammering this dependency for the rest of the cycle if it's
    clearly broken", not "global circuit breaker for an HA fleet".
    """
    consecutive_failures: int = 0
    open_until_monotonic: float = 0.0
    history: list[float] = field(default_factory=list)


_BREAKERS: dict[str, _BreakerState] = {}


class CircuitOpenError(Exception):
    """Raised when an operation is short-circuited because its breaker is open."""


# ── Decorator ────────────────────────────────────────────────────────────────

def resilient(
    *,
    operation: str,
    max_attempts: int = 3,
    base_delay_seconds: float = 1.0,
    max_delay_seconds: float = 30.0,
    breaker_threshold: int = 5,
    breaker_cooldown_seconds: float = 60.0,
    retryable: tuple[type[BaseException], ...] | None = None,
    non_retryable: tuple[type[BaseException], ...] | None = None,
) -> Callable[[AsyncCallable[T]], AsyncCallable[T]]:
    """Decorator: bound retries + circuit breaker around an async call.

    Parameters
    ----------
    operation:
        Logical name (e.g. ``"storage.append_block"``). Logged on every
        attempt and used as the breaker's key. Pick something stable —
        per-task IDs are NOT a good operation name.
    max_attempts:
        Total attempts including the first. ``1`` disables retry.
    base_delay_seconds, max_delay_seconds:
        Exponential backoff: ``min(max_delay, base * 2**(attempt-1))``,
        with ±25% jitter to avoid synchronized retry storms across replicas.
    breaker_threshold:
        Consecutive failures across calls before the breaker opens. Default
        5 matches the Service Bus tasks-queue ``maxDeliveryCount`` so a
        message that triggers the same downstream failure five times in a
        row is also dead-lettered upstream.
    breaker_cooldown_seconds:
        How long the breaker stays open before a probe attempt is allowed.
    retryable:
        Exception types that should be retried. Defaults to ``(Exception,)``
        which retries everything except KeyboardInterrupt/SystemExit.
    non_retryable:
        Exception types that should immediately propagate. Takes precedence
        over ``retryable``. Use for validation errors etc.

    Notes
    -----
    * The decorator does NOT swallow the final exception — it re-raises
      after exhausting retries so the caller can route to the exception
      queue / dead-letter.
    * The breaker does not need explicit reset — a single success closes it.
    """
    retryable_types = retryable or (Exception,)
    non_retryable_types = non_retryable or ()

    def decorator(fn: AsyncCallable[T]) -> AsyncCallable[T]:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            breaker = _BREAKERS.setdefault(operation, _BreakerState())

            # ── Breaker open? ───────────────────────────────────────────────
            now = time.monotonic()
            if breaker.open_until_monotonic > now:
                seconds_remaining = breaker.open_until_monotonic - now
                logger.warning(
                    "circuit_open_short_circuited",
                    operation=operation,
                    cooldown_remaining=round(seconds_remaining, 1),
                    consecutive_failures=breaker.consecutive_failures,
                )
                raise CircuitOpenError(
                    f"Circuit '{operation}' is open for "
                    f"{seconds_remaining:.1f}s more"
                )

            # ── Attempt loop ────────────────────────────────────────────────
            last_exc: BaseException | None = None
            for attempt in range(1, max_attempts + 1):
                try:
                    result = await fn(*args, **kwargs)
                except non_retryable_types as exc:
                    logger.error(
                        "non_retryable_error",
                        operation=operation,
                        attempt=attempt,
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                    raise
                except retryable_types as exc:
                    last_exc = exc
                    is_last = attempt >= max_attempts
                    delay = _backoff_delay(
                        attempt, base_delay_seconds, max_delay_seconds
                    )
                    logger.warning(
                        "retryable_error" if not is_last else "retries_exhausted",
                        operation=operation,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        error=str(exc),
                        error_type=type(exc).__name__,
                        retry_in_seconds=round(delay, 2) if not is_last else None,
                    )
                    if is_last:
                        break
                    await asyncio.sleep(delay)
                    continue

                # Success path — close the breaker if it had failures.
                if breaker.consecutive_failures > 0:
                    logger.info(
                        "circuit_recovered",
                        operation=operation,
                        previous_failures=breaker.consecutive_failures,
                    )
                breaker.consecutive_failures = 0
                breaker.open_until_monotonic = 0.0
                return result

            # ── Out of attempts: trip the breaker if needed ─────────────────
            breaker.consecutive_failures += 1
            if breaker.consecutive_failures >= breaker_threshold:
                breaker.open_until_monotonic = (
                    time.monotonic() + breaker_cooldown_seconds
                )
                logger.error(
                    "circuit_opened",
                    operation=operation,
                    consecutive_failures=breaker.consecutive_failures,
                    cooldown_seconds=breaker_cooldown_seconds,
                )
            assert last_exc is not None
            raise last_exc

        return wrapper

    return decorator


# ── Helpers ──────────────────────────────────────────────────────────────────

def _backoff_delay(attempt: int, base: float, cap: float) -> float:
    """Exponential backoff with ±25% jitter."""
    raw = min(cap, base * (2 ** (attempt - 1)))
    jitter = raw * 0.25
    return max(0.0, raw + random.uniform(-jitter, jitter))


def reset_breaker(operation: str) -> None:
    """Test helper: reset the breaker for an operation.

    Production code should never call this — successful calls close the
    breaker automatically.
    """
    _BREAKERS.pop(operation, None)


__all__ = ["resilient", "CircuitOpenError", "reset_breaker"]
