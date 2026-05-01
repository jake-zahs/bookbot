"""
tests/unit/test_invoice_bill.py
Unit tests for InvoiceAdapter and BillAdapter QBO entity wrappers.
"""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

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

from bookbot_qbo.adapters.invoice_bill import BillAdapter, InvoiceAdapter  # noqa: E402


def _client(post_return=None, get_return=None):
    c = MagicMock()
    c.post = AsyncMock(return_value=post_return or {})
    c.get = AsyncMock(return_value=get_return or {})
    return c


# ── InvoiceAdapter ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_invoice_posts_with_sparse_default_false():
    client = _client(post_return={"Invoice": {"Id": "42"}})
    adapter = InvoiceAdapter(client)

    result = await adapter.create_invoice({"CustomerRef": {"name": "ACME"}})

    assert result == {"Id": "42"}
    client.post.assert_awaited_once()
    path, payload = client.post.await_args.args
    assert path == "/invoice"
    assert payload["sparse"] is False
    assert payload["CustomerRef"]["name"] == "ACME"


@pytest.mark.asyncio
async def test_create_invoice_preserves_explicit_sparse_value():
    client = _client(post_return={"Invoice": {"Id": "1"}})
    adapter = InvoiceAdapter(client)

    await adapter.create_invoice({"sparse": True, "CustomerRef": {"name": "X"}})

    payload = client.post.await_args.args[1]
    assert payload["sparse"] is True


@pytest.mark.asyncio
async def test_create_invoice_returns_full_response_when_invoice_key_absent():
    client = _client(post_return={"Fault": {"type": "ValidationFault"}})
    adapter = InvoiceAdapter(client)

    result = await adapter.create_invoice({"CustomerRef": {"name": "X"}})

    assert result == {"Fault": {"type": "ValidationFault"}}


@pytest.mark.asyncio
async def test_update_invoice_sets_id_and_sparse():
    client = _client(post_return={"Invoice": {"Id": "99", "DocNumber": "INV-1"}})
    adapter = InvoiceAdapter(client)

    result = await adapter.update_invoice("99", {"DocNumber": "INV-1"})

    assert result["Id"] == "99"
    payload = client.post.await_args.args[1]
    assert payload["Id"] == "99"
    assert payload["sparse"] is True


@pytest.mark.asyncio
async def test_update_invoice_keeps_caller_sparse_false():
    client = _client(post_return={"Invoice": {"Id": "5"}})
    adapter = InvoiceAdapter(client)

    await adapter.update_invoice("5", {"sparse": False, "TotalAmt": 100})

    payload = client.post.await_args.args[1]
    assert payload["sparse"] is False


@pytest.mark.asyncio
async def test_void_invoice_uses_void_operation():
    client = _client(post_return={"Invoice": {"Id": "7", "Voided": True}})
    adapter = InvoiceAdapter(client)

    result = await adapter.void_invoice("7", "1")

    assert result == {"Id": "7", "Voided": True}
    path, payload = client.post.await_args.args
    assert path == "/invoice?operation=void"
    assert payload == {"Id": "7", "SyncToken": "1", "sparse": True}


@pytest.mark.asyncio
async def test_get_invoice_uses_id_in_url():
    client = _client(get_return={"Invoice": {"Id": "11", "DocNumber": "X"}})
    adapter = InvoiceAdapter(client)

    result = await adapter.get_invoice("11")

    assert result == {"Id": "11", "DocNumber": "X"}
    client.get.assert_awaited_once_with("/invoice/11")


@pytest.mark.asyncio
async def test_get_invoice_returns_full_response_when_invoice_key_absent():
    client = _client(get_return={"unexpected": "shape"})
    adapter = InvoiceAdapter(client)

    result = await adapter.get_invoice("11")

    assert result == {"unexpected": "shape"}


# ── BillAdapter ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_bill_posts_payload():
    client = _client(post_return={"Bill": {"Id": "88"}})
    adapter = BillAdapter(client)

    result = await adapter.create_bill({"VendorRef": {"name": "VENDOR"}})

    assert result == {"Id": "88"}
    path, payload = client.post.await_args.args
    assert path == "/bill"
    assert payload["VendorRef"]["name"] == "VENDOR"


@pytest.mark.asyncio
async def test_create_bill_returns_full_response_when_bill_key_absent():
    client = _client(post_return={"Fault": "x"})
    adapter = BillAdapter(client)

    result = await adapter.create_bill({})

    assert result == {"Fault": "x"}


@pytest.mark.asyncio
async def test_update_bill_sets_id_and_sparse():
    client = _client(post_return={"Bill": {"Id": "55"}})
    adapter = BillAdapter(client)

    await adapter.update_bill("55", {"TotalAmt": 250})

    payload = client.post.await_args.args[1]
    assert payload["Id"] == "55"
    assert payload["sparse"] is True


@pytest.mark.asyncio
async def test_update_bill_preserves_explicit_sparse():
    client = _client(post_return={"Bill": {"Id": "55"}})
    adapter = BillAdapter(client)

    await adapter.update_bill("55", {"sparse": False})

    payload = client.post.await_args.args[1]
    assert payload["sparse"] is False


@pytest.mark.asyncio
async def test_void_bill_uses_void_operation():
    client = _client(post_return={"Bill": {"Id": "9", "Voided": True}})
    adapter = BillAdapter(client)

    result = await adapter.void_bill("9", "0")

    assert result == {"Id": "9", "Voided": True}
    path, payload = client.post.await_args.args
    assert path == "/bill?operation=void"
    assert payload == {"Id": "9", "SyncToken": "0", "sparse": True}
