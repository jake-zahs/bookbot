"""
tests/unit/test_qbo_kill_switch.py
Verify that BOOKBOT_QBO_WRITES_ENABLED=false blocks POSTs but not reads.
"""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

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

from bookbot_qbo.qbo_client import QBOClient, QBOWritesDisabledError  # noqa: E402


def _make_client() -> QBOClient:
    """Build a QBOClient whose underlying _request is patched."""
    token_mgr = MagicMock()
    token_mgr.get_access_token = AsyncMock(return_value="fake-token")
    return QBOClient(realm_id="123", token_manager=token_mgr)


@pytest.mark.asyncio
async def test_post_blocked_when_writes_disabled():
    client = _make_client()
    with patch.dict(os.environ, {"BOOKBOT_QBO_WRITES_ENABLED": "false"}):
        with pytest.raises(QBOWritesDisabledError):
            await client.post("/customer", {"DisplayName": "Test"})


@pytest.mark.asyncio
async def test_post_allowed_by_default():
    client = _make_client()
    with patch.object(
        client, "_request", new=AsyncMock(return_value={"Customer": {"Id": "1"}})
    ):
        result = await client.post("/customer", {"DisplayName": "Test"})
    assert result == {"Customer": {"Id": "1"}}


@pytest.mark.asyncio
async def test_post_blocked_by_master_switch():
    client = _make_client()
    with patch.dict(os.environ, {"BOOKBOT_ENABLED": "false"}):
        with pytest.raises(QBOWritesDisabledError):
            await client.post("/customer", {"DisplayName": "Test"})


@pytest.mark.asyncio
async def test_get_still_works_when_writes_disabled():
    """Reads must continue to function so reconciliation / queries still run."""
    client = _make_client()
    with patch.object(
        client, "_request", new=AsyncMock(return_value={"QueryResponse": {"Customer": []}})
    ):
        with patch.dict(os.environ, {"BOOKBOT_QBO_WRITES_ENABLED": "false"}):
            # GET / query path does NOT go through the kill switch.
            result = await client.get("/companyinfo/123")
            assert result == {"QueryResponse": {"Customer": []}}
