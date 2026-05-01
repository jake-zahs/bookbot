"""
tests/unit/test_token_manager.py
Unit tests for QBOTokenManager: in-memory cache, refresh from
Intuit, refresh-token rotation, failure alerts.

Redis was removed 2026-04 — orchestrator runs as a single-replica
Container Apps Job, so an in-process cache is sufficient.
"""
from __future__ import annotations

import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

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

from bookbot_qbo.token_manager import (  # noqa: E402
    _REFRESH_BUFFER_SECONDS,
    QBOTokenManager,
    QBOTokens,
)


def _make_manager(
    feature_flags_client=None,
    pagerduty_webhook=None,
):
    """Build a QBOTokenManager with mocked Key Vault + httpx."""
    with patch("bookbot_qbo.token_manager.DefaultAzureCredential"), patch(
        "bookbot_qbo.token_manager.SecretClient"
    ) as mock_sc, patch("bookbot_qbo.token_manager.httpx.AsyncClient") as mock_http:
        mock_sc.return_value = MagicMock()
        mock_http.return_value = MagicMock()
        mgr = QBOTokenManager(
            key_vault_url="https://kv.example/",
            qbo_client_id="cid",
            qbo_client_secret="csecret",
            realm_id="realm-123",
            feature_flags_client=feature_flags_client,
            pagerduty_webhook=pagerduty_webhook,
        )
    return mgr


# ── In-memory cache short-circuit ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_access_token_returns_in_memory_when_fresh():
    mgr = _make_manager()
    mgr._in_memory_token = QBOTokens(
        access_token="in-mem-token",
        expires_at=time.monotonic() + 3600,
        realm_id="realm-123",
    )

    token = await mgr.get_access_token()

    assert token == "in-mem-token"


@pytest.mark.asyncio
async def test_get_access_token_skips_expired_in_memory():
    """Expired in-memory token should fall through to refresh."""
    mgr = _make_manager()
    mgr._in_memory_token = QBOTokens(
        access_token="stale",
        expires_at=time.monotonic() - 10,
        realm_id="realm-123",
    )
    mgr._refresh = AsyncMock(return_value="fresh-token")

    token = await mgr.get_access_token()

    assert token == "fresh-token"
    mgr._refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_access_token_refreshes_within_buffer():
    """If in-memory token expires within the refresh buffer, must refresh."""
    mgr = _make_manager()
    mgr._in_memory_token = QBOTokens(
        access_token="almost-expired",
        # Expires inside the buffer → triggers refresh
        expires_at=time.monotonic() + (_REFRESH_BUFFER_SECONDS - 10),
        realm_id="realm-123",
    )
    mgr._refresh = AsyncMock(return_value="fresh-token")

    token = await mgr.get_access_token()

    assert token == "fresh-token"
    mgr._refresh.assert_awaited_once()


# ── Refresh from Intuit ──────────────────────────────────────────────────────


def _make_refresh_response(
    access_token="new-access",
    expires_in=3600,
    refresh_token=None,
):
    body = {"access_token": access_token, "expires_in": expires_in}
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    resp = MagicMock()
    resp.json = MagicMock(return_value=body)
    resp.raise_for_status = MagicMock()
    return resp


@pytest.mark.asyncio
async def test_refresh_happy_path():
    mgr = _make_manager()

    # Mock Key Vault: returns existing refresh token
    secret = MagicMock()
    secret.value = "old-refresh-token"
    mgr._kv.get_secret = MagicMock(return_value=secret)
    mgr._kv.set_secret = MagicMock()

    # Mock Intuit response (no rotation)
    resp = _make_refresh_response(
        access_token="brand-new-access",
        expires_in=3600,
        refresh_token="old-refresh-token",
    )
    mgr._http.post = AsyncMock(return_value=resp)

    token = await mgr._refresh()

    assert token == "brand-new-access"
    # Refresh token unchanged → set_secret NOT called
    mgr._kv.set_secret.assert_not_called()
    # In-memory cache populated
    assert mgr._in_memory_token is not None
    assert mgr._in_memory_token.access_token == "brand-new-access"
    # Expiry roughly matches expires_in
    assert mgr._in_memory_token.expires_at > time.monotonic() + 3500


@pytest.mark.asyncio
async def test_refresh_rotates_refresh_token():
    mgr = _make_manager()

    secret = MagicMock()
    secret.value = "old-refresh-token"
    mgr._kv.get_secret = MagicMock(return_value=secret)
    mgr._kv.set_secret = MagicMock()

    resp = _make_refresh_response(refresh_token="ROTATED-refresh-token")
    mgr._http.post = AsyncMock(return_value=resp)

    await mgr._refresh()

    mgr._kv.set_secret.assert_called_once_with(
        "qbo-refresh-token", "ROTATED-refresh-token"
    )


@pytest.mark.asyncio
async def test_refresh_no_rotation_when_refresh_token_omitted():
    """When Intuit doesn't return a refresh_token, do not write to KV."""
    mgr = _make_manager()
    secret = MagicMock()
    secret.value = "existing-rt"
    mgr._kv.get_secret = MagicMock(return_value=secret)
    mgr._kv.set_secret = MagicMock()

    resp = _make_refresh_response(refresh_token=None)
    mgr._http.post = AsyncMock(return_value=resp)

    await mgr._refresh()

    mgr._kv.set_secret.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_raises_when_kv_secret_empty():
    mgr = _make_manager()
    secret = MagicMock()
    secret.value = ""
    mgr._kv.get_secret = MagicMock(return_value=secret)
    mgr._http.post = AsyncMock()
    mgr._on_refresh_failure = AsyncMock()

    with pytest.raises(ValueError, match="qbo-refresh-token is empty"):
        await mgr._refresh()

    mgr._on_refresh_failure.assert_awaited_once()


@pytest.mark.asyncio
async def test_refresh_raises_on_http_error():
    mgr = _make_manager()
    secret = MagicMock()
    secret.value = "good-rt"
    mgr._kv.get_secret = MagicMock(return_value=secret)

    resp = MagicMock()
    resp.raise_for_status = MagicMock(side_effect=RuntimeError("401 Unauthorized"))
    mgr._http.post = AsyncMock(return_value=resp)
    mgr._on_refresh_failure = AsyncMock()

    with pytest.raises(RuntimeError):
        await mgr._refresh()

    mgr._on_refresh_failure.assert_awaited_once()


@pytest.mark.asyncio
async def test_refresh_default_expires_in_used_when_missing():
    """Intuit response lacking expires_in should default to 3600 seconds."""
    mgr = _make_manager()
    secret = MagicMock()
    secret.value = "rt"
    mgr._kv.get_secret = MagicMock(return_value=secret)

    body = {"access_token": "ok"}  # no expires_in
    resp = MagicMock()
    resp.json = MagicMock(return_value=body)
    resp.raise_for_status = MagicMock()
    mgr._http.post = AsyncMock(return_value=resp)

    await mgr._refresh()

    # In-memory expiry roughly matches 3600s default
    assert mgr._in_memory_token.expires_at > time.monotonic() + 3500


# ── _on_refresh_failure ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_on_refresh_failure_skips_pagerduty_when_unconfigured():
    mgr = _make_manager(pagerduty_webhook=None)
    # Should run cleanly and not raise.
    await mgr._on_refresh_failure("some error")


@pytest.mark.asyncio
async def test_on_refresh_failure_posts_to_pagerduty():
    mgr = _make_manager(pagerduty_webhook="https://pd.example/hook")

    fake_post = AsyncMock()
    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)
    fake_client.post = fake_post

    with patch(
        "bookbot_qbo.token_manager.httpx.AsyncClient", return_value=fake_client
    ):
        await mgr._on_refresh_failure("token expired")

    fake_post.assert_awaited_once()
    args, kwargs = fake_post.await_args
    assert args[0] == "https://pd.example/hook"
    payload = kwargs["json"]
    assert payload["event_action"] == "trigger"
    assert payload["payload"]["severity"] == "critical"
    assert "token expired" in payload["payload"]["summary"]


@pytest.mark.asyncio
async def test_on_refresh_failure_swallows_pagerduty_error():
    """An exception while alerting should not propagate."""
    mgr = _make_manager(pagerduty_webhook="https://pd.example/hook")

    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)
    fake_client.post = AsyncMock(side_effect=RuntimeError("network down"))

    with patch(
        "bookbot_qbo.token_manager.httpx.AsyncClient", return_value=fake_client
    ):
        # Should NOT raise.
        await mgr._on_refresh_failure("err")


@pytest.mark.asyncio
async def test_on_refresh_failure_with_flags_client():
    """When a flags client is supplied, the warning branch executes."""
    flags = MagicMock()
    mgr = _make_manager(feature_flags_client=flags, pagerduty_webhook=None)

    # Should run cleanly with the flags branch active.
    await mgr._on_refresh_failure("err")
