"""
bookbot_qbo/qbo_client.py
QBO API base client with sliding-window rate limiter, retry logic,
full audit logging, and abstract QBOAdapter Protocol.

The rate limiter is in-process — see ``_InProcessRateLimiter`` below. The
scheduled-batch orchestrator runs a single replica per cycle, so we don't
need cross-process consensus on the rate-limit counter. This eliminates
the dependency on Azure Cache for Redis (~$50/month) which was the only
reason Redis was in the bicep at all.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any, Protocol, runtime_checkable

import httpx
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from bookbot_core.kill_switches import (
    integration_disabled_reason,
    is_qbo_writes_enabled,
)
from bookbot_core.logging import get_logger

logger = get_logger(__name__)

QBO_BASE_URL = "https://quickbooks.api.intuit.com/v3/company"
_RATE_WINDOW_SECONDS = 60


class QBOWritesDisabledError(RuntimeError):
    """Raised when BOOKBOT_QBO_WRITES_ENABLED=false blocks a mutating call."""


class _InProcessRateLimiter:
    """Sliding-window rate limiter scoped to a single process.

    Tracks request timestamps in a deque; when the window count exceeds
    the limit, sleeps until the oldest request falls out of the window.
    This is intentionally simple — we run one orchestrator replica per
    cycle, so a global rate-limit counter is unnecessary. If we ever
    scale the QBO writer to multiple replicas, swap this for a
    Postgres-backed advisory lock or a Service Bus delayed-message
    governor — NOT Redis, which was retired with the scheduled-batch
    refactor.
    """

    def __init__(self, limit_per_window: int, window_seconds: float) -> None:
        self._limit = limit_per_window
        self._window = window_seconds
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            cutoff = now - self._window
            while self._timestamps and self._timestamps[0] < cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) >= self._limit:
                # Sleep until the oldest entry exits the window.
                wait = self._timestamps[0] + self._window - now
                logger.warning(
                    "rate_limit_self_throttle",
                    in_window=len(self._timestamps),
                    limit=self._limit,
                    sleep_seconds=round(wait, 2),
                )
                await asyncio.sleep(max(wait, 0.0))
                # Re-prune after the sleep.
                now = time.monotonic()
                cutoff = now - self._window
                while self._timestamps and self._timestamps[0] < cutoff:
                    self._timestamps.popleft()
            self._timestamps.append(now)


class QBORateLimitError(Exception):
    pass


class QBOValidationError(Exception):
    """HTTP 4xx — do not retry; route to exception queue."""
    def __init__(self, message: str, status_code: int, response_body: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class QBOServerError(Exception):
    """HTTP 5xx — retry up to 3 times."""
    pass


def _is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, (QBOServerError, httpx.TimeoutException))


@runtime_checkable
class QBOAdapterProtocol(Protocol):
    """Abstract interface — enables mock adapters in tests."""
    async def create(self, entity_type: str, payload: dict[str, Any]) -> dict[str, Any]: ...
    async def update(
        self, entity_type: str, entity_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]: ...
    async def void(self, entity_type: str, entity_id: str) -> dict[str, Any]: ...
    async def query(self, sql: str) -> list[dict[str, Any]]: ...


class QBOClient:
    """
    Low-level QBO REST API client.
    Handles auth headers, rate limiting, retry, and audit logging.
    """

    def __init__(
        self,
        realm_id: str,
        token_manager,          # QBOTokenManager
        rate_limit_per_min: int = 450,
        db_session=None,        # SQLAlchemy async session for audit log
        rate_limiter: _InProcessRateLimiter | None = None,
    ) -> None:
        self._realm_id = realm_id
        self._tokens = token_manager
        self._rate_limit = rate_limit_per_min
        self._db = db_session
        self._rate_limiter = rate_limiter or _InProcessRateLimiter(
            limit_per_window=rate_limit_per_min,
            window_seconds=_RATE_WINDOW_SECONDS,
        )
        self._http = httpx.AsyncClient(
            base_url=f"{QBO_BASE_URL}/{realm_id}",
            timeout=30.0,
            headers={"Accept": "application/json"},
        )

    async def get(self, path: str, params: dict | None = None) -> dict[str, Any]:
        return await self._request("GET", path, params=params)

    async def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        # All POSTs to QBO are writes (create/update/void). Gated by the
        # BOOKBOT_QBO_WRITES_ENABLED kill-switch so an operator can pause
        # all autonomous bookkeeping while still allowing reads/queries.
        if not is_qbo_writes_enabled():
            reason = integration_disabled_reason("qbo_writes")
            logger.warning(
                "qbo_write_blocked_by_kill_switch",
                path=path,
                reason=reason,
            )
            raise QBOWritesDisabledError(reason or "qbo writes disabled")
        return await self._request("POST", path, json=payload)

    async def query(self, sql: str) -> list[dict[str, Any]]:
        resp = await self._request("GET", "/query", params={"query": sql, "minorversion": 70})
        qr = resp.get("QueryResponse", {})
        return qr.get(list(qr.keys())[0], []) if qr else []

    @retry(
        retry=retry_if_exception(_is_retryable),
        wait=wait_exponential_jitter(initial=2, max=30, jitter=3),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _request(
        self,
        method: str,
        path: str,
        json: dict | None = None,
        params: dict | None = None,
    ) -> dict[str, Any]:
        await self._enforce_rate_limit()

        access_token = await self._tokens.get_access_token()
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

        start = time.perf_counter()
        try:
            resp = await self._http.request(
                method, path, json=json, params=params, headers=headers
            )
        except httpx.TimeoutException:
            logger.warning("qbo_request_timeout", path=path)
            raise

        latency_ms = int((time.perf_counter() - start) * 1000)
        await self._log_request(method, path, resp.status_code, latency_ms, resp.text[:500])

        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 10))
            logger.warning("qbo_rate_limited", retry_after=retry_after)
            import asyncio
            await asyncio.sleep(retry_after)
            raise QBOServerError(f"Rate limited (429) — retrying after {retry_after}s")

        if 500 <= resp.status_code < 600:
            raise QBOServerError(f"QBO server error {resp.status_code}: {resp.text[:200]}")

        if 400 <= resp.status_code < 500:
            raise QBOValidationError(
                f"QBO validation error {resp.status_code}",
                resp.status_code,
                resp.text,
            )

        return resp.json()

    async def _enforce_rate_limit(self) -> None:
        """Per-process sliding-window rate limit. See ``_InProcessRateLimiter``."""
        await self._rate_limiter.acquire()

    async def _log_request(
        self, method: str, path: str, status: int, latency_ms: int, response_preview: str
    ) -> None:
        logger.info(
            "qbo_api_call",
            method=method,
            path=path,
            status_code=status,
            latency_ms=latency_ms,
        )
        # TODO: persist to PostgreSQL qbo_writes table via self._db
