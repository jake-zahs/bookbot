"""
tests/unit/test_qbo_client.py
Coverage tests for the QBOClient _request retry/backoff path, query() and
get() happy paths, 4xx vs 5xx error handling, rate-limit handling, and the
in-process sliding-window rate limiter.

Sister file to test_qbo_kill_switch.py (which exercises the kill-switch
gating). These tests focus on the HTTP request layer.
"""
from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

# Settings come from BOOKBOT_* env vars; provide a minimal fake set so the
# module-level get_settings() inside qbo_client doesn't fail at import time.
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
    token_mgr.get_access_token = AsyncMock(return_value="fake-access-token")
    return QBOClient(
        realm_id="123",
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


# ── _is_retryable helper ─────────────────────────────────────────────────────

def test_is_retryable_returns_true_for_server_error():
    assert _is_retryable(QBOServerError("boom")) is True


def test_is_retryable_returns_true_for_timeout():
    assert _is_retryable(httpx.TimeoutException("slow")) is True


def test_is_retryable_returns_false_for_validation_error():
    assert _is_retryable(QBOValidationError("bad", 400, "{}")) is False


def test_is_retryable_returns_false_for_random_exception():
    assert _is_retryable(ValueError("nope")) is False


# ── _InProcessRateLimiter ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rate_limiter_allows_under_limit():
    """Below the limit, acquire() returns immediately without sleeping."""
    rl = _InProcessRateLimiter(limit_per_window=5, window_seconds=60)
    with patch("bookbot_qbo.qbo_client.asyncio.sleep", new=AsyncMock()) as sleep_mock:
        for _ in range(5):
            await rl.acquire()
    assert sleep_mock.await_count == 0


@pytest.mark.asyncio
async def test_rate_limiter_throttles_when_full():
    """When the window is full, acquire() sleeps until the oldest entry expires."""
    rl = _InProcessRateLimiter(limit_per_window=2, window_seconds=60)
    # Pre-fill by acquiring twice.
    await rl.acquire()
    await rl.acquire()

    # Patch time + sleep so the third acquire triggers the throttle branch
    # and we can verify it without actually waiting.
    with patch("bookbot_qbo.qbo_client.asyncio.sleep", new=AsyncMock()) as sleep_mock:
        await rl.acquire()
    assert sleep_mock.await_count == 1
    # Sleep duration should be a non-negative number of seconds.
    sleep_arg = sleep_mock.await_args.args[0]
    assert sleep_arg >= 0.0


@pytest.mark.asyncio
async def test_rate_limiter_prunes_expired_entries():
    """Entries older than the window get popped left without throttling."""
    rl = _InProcessRateLimiter(limit_per_window=2, window_seconds=0.0001)
    await rl.acquire()
    await rl.acquire()
    # Wait long enough for the entries to fall outside the window.
    await asyncio.sleep(0.01)
    with patch("bookbot_qbo.qbo_client.asyncio.sleep", new=AsyncMock()) as sleep_mock:
        await rl.acquire()
    # No throttle needed because pruning happened first.
    assert sleep_mock.await_count == 0


# ── get() / query() happy path ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_happy_path_returns_json_body():
    client = _make_client()
    mock_resp = _mock_response(200, json_body={"CompanyInfo": {"Id": "1"}})
    with patch.object(client._http, "request", new=AsyncMock(return_value=mock_resp)):
        result = await client.get("/companyinfo/1")
    assert result == {"CompanyInfo": {"Id": "1"}}


@pytest.mark.asyncio
async def test_get_passes_params_through():
    client = _make_client()
    mock_resp = _mock_response(200, json_body={"ok": True})
    request_mock = AsyncMock(return_value=mock_resp)
    with patch.object(client._http, "request", new=request_mock):
        await client.get("/something", params={"foo": "bar"})
    # The HTTP layer should receive our params.
    kwargs = request_mock.await_args.kwargs
    assert kwargs.get("params") == {"foo": "bar"}


@pytest.mark.asyncio
async def test_query_returns_first_resource_list():
    """query() unwraps the nested QueryResponse and returns the first entity list."""
    client = _make_client()
    mock_resp = _mock_response(
        200,
        json_body={
            "QueryResponse": {
                "Customer": [{"Id": "1", "DisplayName": "A"},
                             {"Id": "2", "DisplayName": "B"}],
                "startPosition": 1,
                "maxResults": 2,
            }
        },
    )
    with patch.object(client._http, "request", new=AsyncMock(return_value=mock_resp)):
        rows = await client.query("SELECT * FROM Customer")
    # First key in QueryResponse is 'Customer'; should give us the two-row list.
    assert rows == [
        {"Id": "1", "DisplayName": "A"},
        {"Id": "2", "DisplayName": "B"},
    ]


@pytest.mark.asyncio
async def test_query_empty_response_returns_empty_list():
    client = _make_client()
    mock_resp = _mock_response(200, json_body={})
    with patch.object(client._http, "request", new=AsyncMock(return_value=mock_resp)):
        rows = await client.query("SELECT * FROM Vendor")
    assert rows == []


@pytest.mark.asyncio
async def test_query_uses_query_endpoint_with_minorversion():
    client = _make_client()
    mock_resp = _mock_response(
        200, json_body={"QueryResponse": {"Customer": []}}
    )
    request_mock = AsyncMock(return_value=mock_resp)
    with patch.object(client._http, "request", new=request_mock):
        await client.query("SELECT * FROM Customer")
    args, kwargs = request_mock.await_args.args, request_mock.await_args.kwargs
    assert args[0] == "GET"
    assert args[1] == "/query"
    assert kwargs["params"]["query"] == "SELECT * FROM Customer"
    assert kwargs["params"]["minorversion"] == 70


# ── 4xx / 5xx / 429 ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_4xx_raises_validation_error_no_retry():
    """4xx responses raise QBOValidationError immediately — no retries."""
    client = _make_client()
    mock_resp = _mock_response(
        400, json_body={}, text='{"Fault": "BadRequest"}'
    )
    request_mock = AsyncMock(return_value=mock_resp)
    with patch.object(client._http, "request", new=request_mock):
        with pytest.raises(QBOValidationError) as exc_info:
            await client.get("/customer/999")
    assert exc_info.value.status_code == 400
    assert exc_info.value.response_body == '{"Fault": "BadRequest"}'
    # No retries — exactly one call.
    assert request_mock.await_count == 1


@pytest.mark.asyncio
async def test_5xx_raises_server_error_and_retries():
    """5xx responses raise QBOServerError; tenacity retries up to 3 attempts."""
    client = _make_client()
    mock_resp = _mock_response(500, json_body={}, text="internal blew up")
    request_mock = AsyncMock(return_value=mock_resp)
    # Patch asyncio.sleep so backoff waits are instant (tenacity async uses it).
    with patch.object(client._http, "request", new=request_mock), \
         patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(QBOServerError):
            await client.get("/customer/1")
    # 3 attempts total (stop_after_attempt(3)).
    assert request_mock.await_count == 3


@pytest.mark.asyncio
async def test_429_sleeps_and_raises_server_error_for_retry():
    """429 should sleep retry-after seconds then raise QBOServerError so tenacity retries."""
    client = _make_client()
    mock_resp = _mock_response(
        429, json_body={}, text="slow down", headers={"Retry-After": "1"}
    )
    request_mock = AsyncMock(return_value=mock_resp)
    sleep_mock = AsyncMock()
    with patch.object(client._http, "request", new=request_mock), \
         patch("asyncio.sleep", new=sleep_mock):
        with pytest.raises(QBOServerError):
            await client.get("/customer/1")
    # Each 429 hop calls asyncio.sleep(retry_after); 3 attempts → at least 3 sleeps.
    assert sleep_mock.await_count >= 3


@pytest.mark.asyncio
async def test_5xx_then_200_eventually_succeeds():
    """First call 503, retry returns 200 — final result should be the JSON body."""
    client = _make_client()
    err_resp = _mock_response(503, json_body={}, text="oops")
    ok_resp = _mock_response(200, json_body={"ok": True})
    request_mock = AsyncMock(side_effect=[err_resp, ok_resp])
    with patch.object(client._http, "request", new=request_mock), \
         patch("asyncio.sleep", new=AsyncMock()):
        result = await client.get("/customer/1")
    assert result == {"ok": True}
    assert request_mock.await_count == 2


@pytest.mark.asyncio
async def test_timeout_is_retried():
    """httpx.TimeoutException is retryable — should hit max attempts then re-raise."""
    client = _make_client()
    request_mock = AsyncMock(side_effect=httpx.TimeoutException("slow"))
    with patch.object(client._http, "request", new=request_mock), \
         patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(httpx.TimeoutException):
            await client.get("/customer/1")
    assert request_mock.await_count == 3


# ── Token-manager interaction (auth header is built per-request) ─────────────

@pytest.mark.asyncio
async def test_request_fetches_fresh_token_each_call():
    """Each _request reads the latest access token from the manager."""
    token_mgr = MagicMock()
    token_mgr.get_access_token = AsyncMock(side_effect=["tok-1", "tok-2"])
    client = QBOClient(realm_id="999", token_manager=token_mgr)

    mock_resp = _mock_response(200, json_body={})
    request_mock = AsyncMock(return_value=mock_resp)
    with patch.object(client._http, "request", new=request_mock):
        await client.get("/a")
        await client.get("/b")

    # The header on each call carries the freshly-fetched token.
    headers_first = request_mock.await_args_list[0].kwargs["headers"]
    headers_second = request_mock.await_args_list[1].kwargs["headers"]
    assert headers_first["Authorization"] == "Bearer tok-1"
    assert headers_second["Authorization"] == "Bearer tok-2"
    assert token_mgr.get_access_token.await_count == 2


@pytest.mark.asyncio
async def test_request_logs_audit_entry():
    """_request calls _log_request after every HTTP call."""
    client = _make_client()
    mock_resp = _mock_response(200, json_body={"ok": True})
    log_mock = AsyncMock()
    with patch.object(client._http, "request", new=AsyncMock(return_value=mock_resp)), \
         patch.object(client, "_log_request", new=log_mock):
        await client.get("/x")
    assert log_mock.await_count == 1
    args = log_mock.await_args.args
    # method, path, status, latency_ms, preview
    assert args[0] == "GET"
    assert args[1] == "/x"
    assert args[2] == 200


@pytest.mark.asyncio
async def test_log_request_does_not_raise_with_no_db_session():
    """_log_request is a no-op-ish logger call — must work even when self._db is None."""
    client = _make_client()
    # Should not raise.
    await client._log_request("GET", "/x", 200, 42, "preview")


# ── Token refresh on 401 (4xx surface) ───────────────────────────────────────

@pytest.mark.asyncio
async def test_401_surfaces_as_validation_error():
    """A 401 is in the 4xx range → QBOValidationError, no automatic retry.

    Token-refresh-on-401 is the responsibility of the QBOTokenManager, which
    is called fresh on every _request. We just verify the surface here.
    """
    client = _make_client()
    mock_resp = _mock_response(
        401, json_body={}, text='{"Fault": "AuthenticationFailed"}'
    )
    request_mock = AsyncMock(return_value=mock_resp)
    with patch.object(client._http, "request", new=request_mock):
        with pytest.raises(QBOValidationError) as exc_info:
            await client.get("/customer/1")
    assert exc_info.value.status_code == 401
    # No retry — token-refresh is the manager's job, not the client's.
    assert request_mock.await_count == 1
