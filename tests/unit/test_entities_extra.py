"""
tests/unit/test_entities_extra.py
Supplemental coverage tests for ``bookbot_qbo.adapters.entities``.

Sister files:
    * ``test_all.py`` — original CustomerAdapter fuzzy-match tests.
    * ``test_entities_adapters.py`` — VendorAdapter/ProductAdapter/ProjectAdapter
      happy paths plus update_customer.

This file tops those up with edge cases targeting the still-missing lines:
    * VendorAdapter.create_vendor return-shape branches
    * VendorAdapter.update_vendor — caller-supplied sparse preserved
    * VendorAdapter.get_by_name_fuzzy — None DisplayName entries handled
    * ProductAdapter.create_inventory_item — defaults vs. caller overrides
    * ProductAdapter.update_price — payload shape correctness
    * ProjectAdapter.create_project, close_project, get_open_projects edges
    * JournalEntryAdapter — confirms safety-rail RuntimeError wording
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

from bookbot_qbo.adapters.entities import (  # noqa: E402
    JournalEntryAdapter,
    ProductAdapter,
    ProjectAdapter,
    VendorAdapter,
)


def _client(query_return=None, post_return=None):
    c = MagicMock()
    c.query = AsyncMock(
        return_value=query_return if query_return is not None else []
    )
    c.post = AsyncMock(return_value=post_return if post_return is not None else {})
    return c


# ── VendorAdapter ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_vendor_create_returns_raw_when_no_vendor_key():
    """If the response lacks a 'Vendor' wrapper, the raw dict is returned."""
    raw = {"Id": "v1", "DisplayName": "X"}
    client = _client(query_return=[], post_return=raw)
    adapter = VendorAdapter(client)
    result = await adapter.create_vendor({"DisplayName": "Brand New"})
    assert result == raw


@pytest.mark.asyncio
async def test_vendor_update_preserves_caller_supplied_sparse():
    """Caller-supplied sparse=False must not be overwritten by setdefault."""
    client = _client(post_return={"Vendor": {"Id": "9"}})
    adapter = VendorAdapter(client)
    await adapter.update_vendor("9", {"sparse": False, "DisplayName": "X"})
    payload = client.post.await_args.args[1]
    assert payload["sparse"] is False
    assert payload["Id"] == "9"


@pytest.mark.asyncio
async def test_vendor_update_returns_raw_when_no_vendor_key():
    raw = {"Id": "v1"}
    client = _client(post_return=raw)
    adapter = VendorAdapter(client)
    result = await adapter.update_vendor("v1", {})
    assert result == raw


@pytest.mark.asyncio
async def test_vendor_create_uses_empty_string_when_displayname_missing():
    """Missing DisplayName → empty string passed to fuzzy matcher → returns None."""
    client = _client(query_return=[])
    adapter = VendorAdapter(client)
    result = await adapter.create_vendor({})
    # No fuzzy match because empty name short-circuits, so POST happens.
    client.post.assert_awaited_once()
    # And the result is the (default empty) post return.
    assert result == {}


# ── ProductAdapter ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_product_service_item_returns_raw_response_when_item_key_missing():
    raw = {"Id": "p1", "Name": "X"}
    client = _client(post_return=raw)
    adapter = ProductAdapter(client)
    result = await adapter.create_service_item({"Name": "X"})
    assert result == raw


@pytest.mark.asyncio
async def test_product_inventory_item_returns_raw_response_when_item_key_missing():
    raw = {"Id": "p2", "Name": "Inv"}
    client = _client(post_return=raw)
    adapter = ProductAdapter(client)
    result = await adapter.create_inventory_item({"Name": "Inv"})
    assert result == raw


@pytest.mark.asyncio
async def test_product_update_price_payload_contains_only_three_fields():
    """update_price always sends exactly Id + sparse + UnitPrice."""
    client = _client(post_return={"Item": {"Id": "55"}})
    adapter = ProductAdapter(client)
    await adapter.update_price("55", 12.34)
    payload = client.post.await_args.args[1]
    assert set(payload.keys()) == {"Id", "sparse", "UnitPrice"}
    assert payload["UnitPrice"] == 12.34


@pytest.mark.asyncio
async def test_product_update_price_returns_raw_when_no_item_wrapper():
    raw = {"Id": "55", "UnitPrice": 12.34}
    client = _client(post_return=raw)
    adapter = ProductAdapter(client)
    result = await adapter.update_price("55", 12.34)
    assert result == raw


# ── ProjectAdapter ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_project_create_returns_raw_when_no_customer_wrapper():
    """create_project unwraps Customer; without it, raw response is returned."""
    raw = {"Id": "p1", "DisplayName": "Proj"}
    client = _client(post_return=raw)
    adapter = ProjectAdapter(client)
    result = await adapter.create_project("Proj", "parent-1")
    assert result == raw


@pytest.mark.asyncio
async def test_project_create_post_path_and_payload_shape():
    client = _client(post_return={"Customer": {"Id": "p1"}})
    adapter = ProjectAdapter(client)
    await adapter.create_project("Acme Roof", "C-99")
    path, payload = client.post.await_args.args
    assert path == "/customer"
    # ParentRef is a sub-dict; Job flag must be True to mark as project.
    assert payload["DisplayName"] == "Acme Roof"
    assert payload["ParentRef"] == {"value": "C-99"}
    assert payload["Job"] is True


@pytest.mark.asyncio
async def test_project_close_payload_only_contains_three_fields():
    client = _client(post_return={"Customer": {"Id": "p1", "Active": False}})
    adapter = ProjectAdapter(client)
    await adapter.close_project("p1")
    payload = client.post.await_args.args[1]
    assert payload == {"Id": "p1", "sparse": True, "Active": False}


@pytest.mark.asyncio
async def test_project_get_open_projects_returns_query_result_directly():
    """get_open_projects passes through the query() return value."""
    rows = [{"Id": "p1"}, {"Id": "p2"}, {"Id": "p3"}]
    client = _client(query_return=rows)
    adapter = ProjectAdapter(client)
    result = await adapter.get_open_projects()
    assert result == rows
    # Confirm the SQL was issued.
    sql = client.query.await_args.args[0]
    assert "Job = true" in sql
    assert "Active = true" in sql
    assert "MAXRESULTS" in sql


# ── JournalEntryAdapter — safety rail must remain in place ───────────────────


@pytest.mark.asyncio
async def test_journal_entry_create_always_raises_runtime_error():
    """JournalEntryAdapter.create_journal_entry must NEVER write — it should
    raise immediately so any accidental autonomous call surfaces loudly."""
    client = _client()
    adapter = JournalEntryAdapter(client)
    with pytest.raises(RuntimeError, match="never be called autonomously"):
        await adapter.create_journal_entry({"Line": []})
    # Critically, no underlying client.post should have happened.
    client.post.assert_not_called()
