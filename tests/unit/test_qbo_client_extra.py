"""
tests/unit/test_qbo_client_extra.py
Supplemental coverage tests for ``bookbot_qbo.qbo_client``.

Sister files:
    * ``test_qbo_kill_switch.py`` — kill-switch / writes-disabled gating.
    * ``test_qbo_client.py`` — _request retry/backoff, get/query happy paths,
      4xx/5xx error mapping, in-process rate limiter.

This file targets the lines that remained uncovered after those two:
    * 64-84  → ``_InProcessRateLimiter.acquire`` re-prune branch after sleep
    * 94-96  → ``QBOValidationError.__init__`` attribute storage
    * 105    → ``_is_retryable`` False return for unrelated exceptions
    * 163-164→ ``query()`` empty/missing QueryResponse short-circuit
    * 179-216→ ``_request`` end-to-end (rate-limit + auth header + log + json)
    * 220    → ``_enforce_rate_limit`` delegation to the rate limiter
    * 225    → ``_log_request`` structured log emission
"""
from __future__ import annotations

import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

# Pre-seed BOOKBOT_* env vars so any transitive get_settings() call succeeds.
os.environ.setdefault("BOOKBOT_AZURE_KEY_VAULT_URL", "https://kv.example/")
os.environ.setdefault(
    "BOOKBOT_AZURE_SERVICE_BUS_NAMESPACE", "sb-test.servicebus.windows.net"
)
os.environ.setdefault("BOOKBOT_AZURE_STORAGE_ACCOUNT_NAME", "stbookbottest")
os.environ.setdefault(
    "BOOKBOT_AZURE_APP_CONFIG_ENDPOINT", "https://appcs-test.azconfig.io"
)
os.environ.setdefault(
    "BOOKBOT_AZURE_POSTGRES_HOST", "psql-test.postgres.database.azure.com"
)
os.environ.setdefault("BOOKBOT_AZURE_POSTGRES_USER", "tester@example.com")

from bookbot_qbo.qbo_client import (  # noqa: E402
    QBOClient,
    QBOServerError,
    QBOValidationError,
    _InProcessRateLimiter,
    _is_retryable,
)

# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_client(rate_limiter=None) -> QBOClient:
    token_mgr = MagicMock()
    token_mgr.get_access_token = AsyncMock(return_value="auth-token")
    return QBOClient(
        realm_id="realm-x",
        token_manager=token_mgr,
        rate_limiter=rate_limiter,
    )


def _mock_response(status_code: int, json_body: dict | None = None,
                   text: str = "", headers: dict | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text or ""
    resp.headers = headers or {}
    resp.json = MagicMock(return_value=json_body or {})
    return resp


# ── QBOValidationError dataclass-like behaviour (lines 94-96) ────────────────


def test_validation_error_stores_status_and_body():
    err = QBOValidationError("bad", 422, '{"Fault": "x"}')
    # Attributes set by __init__
    assert err.status_code == 422
    assert err.response_body == '{"Fault": "x"}'
    # Inherits from Exception so str() works.
    assert "bad" in str(err)


# ── _is_retryable additional negative paths (line 105) ───────────────────────


def test_is_retryable_returns_false_for_runtime_error():
    assert _is_retryable(RuntimeError("nope")) is False


def test_is_retryable_returns_false_for_keyboard_interrupt():
    assert _is_retryable(KeyboardInterrupt()) is False


# ── _InProcessRateLimiter — re-prune-after-sleep branch (lines 78-84) ────────


@pytest.mark.asyncio
async def test_rate_limiter_reprunes_after_sleep_and_appends():
    """The throttle branch sleeps, then re-checks the deque and pops expired
    entries before appending the new timestamp. We force that branch by
    pre-filling the limiter and patching asyncio.sleep so we don't wait."""
    rl = _InProcessRateLimiter(limit_per_window=1, window_seconds=60)
    # Manually push a stale timestamp so acquire() will throttle then prune it.
    rl._timestamps.append(time.monotonic())

    # Patch sleep to advance our perceived clock past the window so the
    # post-sleep prune loop fires and pops the stale entry. acquire() calls
    # time.monotonic() exactly twice — once on entry and once after the sleep;
    # cutoff is pure arithmetic and doesn't call back through the module.
    real_now = time.monotonic()
    fake_times = iter(
        [
            real_now,           # entry into acquire()
            real_now + 120.0,   # post-sleep — far enough past window to prune
        ]
    )

    with patch("bookbot_qbo.qbo_client.asyncio.sleep", new=AsyncMock()), \
         patch("bookbot_qbo.qbo_client.time.monotonic", side_effect=lambda: next(fake_times, real_now + 120.0)):
        await rl.acquire()

    # After acquire, exactly one fresh entry should be in the deque.
    assert len(rl._timestamps) == 1


@pytest.mark.asyncio
async def test_rate_limiter_negative_wait_clamped_to_zero():
    """If the wait calculation would be negative, max(wait, 0.0) keeps the
    sleep call non-negative."""
    rl = _InProcessRateLimiter(limit_per_window=1, window_seconds=60)
    # A timestamp far in the past would give a negative wait; ensure clamp.
    rl._timestamps.append(time.monotonic() - 9999)
    sleep_mock = AsyncMock()
    with patch("bookbot_qbo.qbo_client.asyncio.sleep", new=sleep_mock):
        await rl.acquire()
    # Either no sleep (because pruning happened first) or sleep arg >= 0.
    if sleep_mock.await_count:
        assert sleep_mock.await_args.args[0] >= 0.0


# ── query() short-circuit (lines 163-164) ────────────────────────────────────


@pytest.mark.asyncio
async def test_query_short_circuits_on_missing_query_response():
    """If the response has no QueryResponse key at all, return []."""
    client = _make_client()
    mock_resp = _mock_response(200, json_body={"unrelated": "shape"})
    with patch.object(client._http, "request", new=AsyncMock(return_value=mock_resp)):
        rows = await client.query("SELECT * FROM Item")
    assert rows == []


@pytest.mark.asyncio
async def test_query_with_query_response_but_empty_dict():
    """QueryResponse exists but has no resource lists — falsy → []."""
    client = _make_client()
    mock_resp = _mock_response(200, json_body={"QueryResponse": {}})
    with patch.object(client._http, "request", new=AsyncMock(return_value=mock_resp)):
        rows = await client.query("SELECT * FROM Item")
    assert rows == []


# ── _request end-to-end (lines 179-216) ──────────────────────────────────────


@pytest.mark.asyncio
async def test_request_builds_authorization_and_content_type_headers():
    """_request must inject Bearer + JSON content-type on every call."""
    client = _make_client()
    mock_resp = _mock_response(200, json_body={"ok": True})
    request_mock = AsyncMock(return_value=mock_resp)
    with patch.object(client._http, "request", new=request_mock):
        result = await client.get("/companyinfo/1")
    assert result == {"ok": True}
    headers = request_mock.await_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer auth-token"
    assert headers["Content-Type"] == "application/json"


@pytest.mark.asyncio
async def test_request_passes_json_body_for_post_calls():
    """POST should propagate ``json=payload`` to httpx.request."""
    client = _make_client()
    mock_resp = _mock_response(200, json_body={"Customer": {"Id": "1"}})
    request_mock = AsyncMock(return_value=mock_resp)
    with patch.object(client._http, "request", new=request_mock):
        result = await client.post("/customer", {"DisplayName": "X"})
    assert result == {"Customer": {"Id": "1"}}
    kwargs = request_mock.await_args.kwargs
    assert kwargs["json"] == {"DisplayName": "X"}
    assert kwargs.get("params") is None


@pytest.mark.asyncio
async def test_request_timeout_logs_and_propagates():
    """A timeout should hit the warning branch then bubble up via tenacity retry."""
    client = _make_client()
    request_mock = AsyncMock(side_effect=httpx.TimeoutException("slow"))
    with patch.object(client._http, "request", new=request_mock), \
         patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(httpx.TimeoutException):
            await client.get("/x")
    # tenacity stop_after_attempt(3) → exactly 3 calls
    assert request_mock.await_count == 3


@pytest.mark.asyncio
async def test_request_calls_rate_limiter_acquire_each_call():
    """Each _request must go through the rate limiter (line 220)."""
    rl = MagicMock()
    rl.acquire = AsyncMock(return_value=None)
    client = _make_client(rate_limiter=rl)

    mock_resp = _mock_response(200, json_body={})
    with patch.object(client._http, "request", new=AsyncMock(return_value=mock_resp)):
        await client.get("/a")
        await client.get("/b")
    # Two requests → two acquires.
    assert rl.acquire.await_count == 2


@pytest.mark.asyncio
async def test_request_truncates_response_preview_to_500_chars():
    """_log_request receives at most the first 500 chars of resp.text."""
    client = _make_client()
    big_text = "x" * 1000
    mock_resp = _mock_response(200, json_body={"ok": True}, text=big_text)
    log_mock = AsyncMock()
    with patch.object(client._http, "request", new=AsyncMock(return_value=mock_resp)), \
         patch.object(client, "_log_request", new=log_mock):
        await client.get("/x")
    preview = log_mock.await_args.args[4]
    assert len(preview) == 500


# ── _enforce_rate_limit (line 220) ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_enforce_rate_limit_delegates_to_acquire():
    rl = MagicMock()
    rl.acquire = AsyncMock(return_value=None)
    client = _make_client(rate_limiter=rl)
    await client._enforce_rate_limit()
    rl.acquire.assert_awaited_once()


# ── _log_request (line 225) ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_log_request_emits_structured_log_fields():
    """_log_request produces a structured info() call with all fields."""
    client = _make_client()
    with patch("bookbot_qbo.qbo_client.logger") as logger_mock:
        await client._log_request("POST", "/customer", 201, 88, "{}")
    logger_mock.info.assert_called_once()
    args, kwargs = logger_mock.info.call_args
    assert args[0] == "qbo_api_call"
    assert kwargs["method"] == "POST"
    assert kwargs["path"] == "/customer"
    assert kwargs["status_code"] == 201
    assert kwargs["latency_ms"] == 88


# ── Constructor — default rate limiter is created when not supplied ──────────


def test_client_creates_default_rate_limiter_when_none_supplied():
    token_mgr = MagicMock()
    token_mgr.get_access_token = AsyncMock(return_value="t")
    client = QBOClient(realm_id="r", token_manager=token_mgr, rate_limit_per_min=42)
    assert isinstance(client._rate_limiter, _InProcessRateLimiter)
    assert client._rate_limiter._limit == 42


def test_client_uses_supplied_rate_limiter():
    token_mgr = MagicMock()
    token_mgr.get_access_token = AsyncMock(return_value="t")
    custom = _InProcessRateLimiter(limit_per_window=7, window_seconds=10)
    client = QBOClient(realm_id="r", token_manager=token_mgr, rate_limiter=custom)
    assert client._rate_limiter is custom


# ── 429 Retry-After defaults to 10 when header absent (line in 199-204) ──────


@pytest.mark.asyncio
async def test_429_without_retry_after_header_uses_default():
    client = _make_client()
    mock_resp = _mock_response(429, json_body={}, text="slow", headers={})
    request_mock = AsyncMock(return_value=mock_resp)
    sleep_mock = AsyncMock()
    with patch.object(client._http, "request", new=request_mock), \
         patch("asyncio.sleep", new=sleep_mock):
        with pytest.raises(QBOServerError):
            await client.get("/x")
    # First retry-after sleep should be the default of 10 seconds.
    sleep_args = [c.args[0] for c in sleep_mock.await_args_list]
    assert 10 in sleep_args
