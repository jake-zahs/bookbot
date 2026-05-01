"""
tests/unit/test_entities_adapters.py
Coverage tests for VendorAdapter, ProductAdapter, ProjectAdapter, and the
update_customer path on CustomerAdapter. Sister file to test_all.py which
already covers customer fuzzy-match creation.
"""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

import pytest

# Same env-var seeding the other unit-test files use so module imports don't
# fail when settings load.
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
    CustomerAdapter,
    ProductAdapter,
    ProjectAdapter,
    VendorAdapter,
)


def _make_client(*, query_return=None, post_return=None) -> MagicMock:
    client = MagicMock()
    client.query = AsyncMock(
        return_value=query_return if query_return is not None else []
    )
    client.post = AsyncMock(
        return_value=post_return if post_return is not None else {}
    )
    return client


# ── CustomerAdapter.update_customer ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_update_customer_sets_id_and_sparse_flag():
    """update_customer should inject Id, default sparse=True, and POST to /customer."""
    client = _make_client(post_return={"Customer": {"Id": "42", "DisplayName": "X"}})
    adapter = CustomerAdapter(client)

    result = await adapter.update_customer("42", {"DisplayName": "X"})

    client.post.assert_awaited_once()
    args = client.post.await_args.args
    assert args[0] == "/customer"
    payload = args[1]
    assert payload["Id"] == "42"
    assert payload["sparse"] is True
    assert payload["DisplayName"] == "X"
    assert result == {"Id": "42", "DisplayName": "X"}


@pytest.mark.asyncio
async def test_update_customer_preserves_caller_supplied_sparse():
    """If the caller passes sparse=False, setdefault must not overwrite it."""
    client = _make_client(post_return={"Customer": {"Id": "1"}})
    adapter = CustomerAdapter(client)

    await adapter.update_customer("1", {"DisplayName": "X", "sparse": False})

    payload = client.post.await_args.args[1]
    assert payload["sparse"] is False


@pytest.mark.asyncio
async def test_update_customer_returns_response_when_no_customer_key():
    """If response lacks 'Customer' wrapper, return the raw response."""
    raw_response = {"Id": "1", "DisplayName": "X"}
    client = _make_client(post_return=raw_response)
    adapter = CustomerAdapter(client)

    result = await adapter.update_customer("1", {})
    assert result == raw_response


# ── VendorAdapter ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_vendor_skips_when_fuzzy_match_found():
    """If a near-duplicate vendor exists, return it without POSTing."""
    existing = [{"Id": "55", "DisplayName": "ACME Supplies"}]
    client = _make_client(query_return=existing)
    adapter = VendorAdapter(client)

    result = await adapter.create_vendor({"DisplayName": "acme supplies"})
    assert result["Id"] == "55"
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_create_vendor_posts_when_no_match():
    client = _make_client(
        query_return=[],
        post_return={"Vendor": {"Id": "100", "DisplayName": "Brand New Vendor"}},
    )
    adapter = VendorAdapter(client)

    result = await adapter.create_vendor({"DisplayName": "Brand New Vendor"})
    client.post.assert_awaited_once()
    args = client.post.await_args.args
    assert args[0] == "/vendor"
    assert result["Id"] == "100"


@pytest.mark.asyncio
async def test_update_vendor_sets_id_and_sparse_flag():
    client = _make_client(post_return={"Vendor": {"Id": "7"}})
    adapter = VendorAdapter(client)

    await adapter.update_vendor("7", {"DisplayName": "Updated"})

    args = client.post.await_args.args
    assert args[0] == "/vendor"
    payload = args[1]
    assert payload["Id"] == "7"
    assert payload["sparse"] is True


@pytest.mark.asyncio
async def test_vendor_get_by_name_fuzzy_empty_input():
    """Empty name short-circuits to None without hitting the API."""
    client = _make_client()
    adapter = VendorAdapter(client)
    assert await adapter.get_by_name_fuzzy("") is None
    client.query.assert_not_called()


@pytest.mark.asyncio
async def test_vendor_get_by_name_fuzzy_no_rows():
    """Empty result set → None."""
    client = _make_client(query_return=[])
    adapter = VendorAdapter(client)
    assert await adapter.get_by_name_fuzzy("Anything") is None


@pytest.mark.asyncio
async def test_vendor_get_by_name_fuzzy_below_threshold():
    """A wildly different name should not match."""
    existing = [{"Id": "1", "DisplayName": "Northwind Traders"}]
    client = _make_client(query_return=existing)
    adapter = VendorAdapter(client)
    result = await adapter.get_by_name_fuzzy("Completely Unrelated Inc")
    assert result is None


@pytest.mark.asyncio
async def test_vendor_get_by_name_fuzzy_match_above_threshold():
    """Case- and punctuation-insensitive fuzzy match should hit."""
    existing = [
        {"Id": "1", "DisplayName": "ACME Supplies"},
        {"Id": "2", "DisplayName": "Northwind Traders"},
    ]
    client = _make_client(query_return=existing)
    adapter = VendorAdapter(client)
    result = await adapter.get_by_name_fuzzy("acme supplies")
    assert result is not None
    assert result["Id"] == "1"


# ── ProductAdapter ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_service_item_sets_type_service():
    client = _make_client(post_return={"Item": {"Id": "11", "Type": "Service"}})
    adapter = ProductAdapter(client)

    result = await adapter.create_service_item({"Name": "Consulting", "UnitPrice": 100})

    args = client.post.await_args.args
    assert args[0] == "/item"
    payload = args[1]
    assert payload["Type"] == "Service"
    assert payload["Name"] == "Consulting"
    assert result["Id"] == "11"


@pytest.mark.asyncio
async def test_create_inventory_item_sets_type_and_track_qty_default():
    client = _make_client(post_return={"Item": {"Id": "22"}})
    adapter = ProductAdapter(client)

    await adapter.create_inventory_item({"Name": "Widget", "UnitPrice": 5})

    payload = client.post.await_args.args[1]
    assert payload["Type"] == "Inventory"
    assert payload["TrackQtyOnHand"] is True


@pytest.mark.asyncio
async def test_create_inventory_item_preserves_caller_track_qty():
    """If TrackQtyOnHand is supplied as False, setdefault must not overwrite."""
    client = _make_client(post_return={"Item": {"Id": "22"}})
    adapter = ProductAdapter(client)

    await adapter.create_inventory_item({"Name": "Widget", "TrackQtyOnHand": False})

    payload = client.post.await_args.args[1]
    assert payload["TrackQtyOnHand"] is False


@pytest.mark.asyncio
async def test_update_price_posts_sparse_payload():
    client = _make_client(post_return={"Item": {"Id": "55", "UnitPrice": 49.99}})
    adapter = ProductAdapter(client)

    result = await adapter.update_price("55", 49.99)

    args = client.post.await_args.args
    assert args[0] == "/item"
    payload = args[1]
    assert payload["Id"] == "55"
    assert payload["sparse"] is True
    assert payload["UnitPrice"] == 49.99
    assert result["Id"] == "55"


@pytest.mark.asyncio
async def test_product_returns_raw_response_without_item_wrapper():
    """When the response has no Item key, the raw dict is returned."""
    raw = {"Id": "33", "Name": "Plain"}
    client = _make_client(post_return=raw)
    adapter = ProductAdapter(client)
    result = await adapter.create_service_item({"Name": "Plain"})
    assert result == raw


# ── ProjectAdapter ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_project_posts_sub_customer_with_job_flag():
    client = _make_client(
        post_return={"Customer": {"Id": "p1", "DisplayName": "April Roof Job"}}
    )
    adapter = ProjectAdapter(client)

    result = await adapter.create_project("April Roof Job", "parent-99")

    args = client.post.await_args.args
    assert args[0] == "/customer"
    payload = args[1]
    assert payload["DisplayName"] == "April Roof Job"
    assert payload["ParentRef"] == {"value": "parent-99"}
    assert payload["Job"] is True
    assert result["Id"] == "p1"


@pytest.mark.asyncio
async def test_close_project_sends_inactive_sparse_update():
    client = _make_client(post_return={"Customer": {"Id": "p1", "Active": False}})
    adapter = ProjectAdapter(client)

    result = await adapter.close_project("p1")

    args = client.post.await_args.args
    assert args[0] == "/customer"
    payload = args[1]
    assert payload["Id"] == "p1"
    assert payload["sparse"] is True
    assert payload["Active"] is False
    # close_project returns the raw response (no Customer-key unwrap).
    assert result == {"Customer": {"Id": "p1", "Active": False}}


@pytest.mark.asyncio
async def test_get_open_projects_queries_jobs():
    """get_open_projects sends a SELECT for Customer rows where Job=true."""
    expected_rows = [
        {"Id": "p1", "DisplayName": "Job 1", "Job": True, "Active": True},
        {"Id": "p2", "DisplayName": "Job 2", "Job": True, "Active": True},
    ]
    client = _make_client(query_return=expected_rows)
    adapter = ProjectAdapter(client)

    rows = await adapter.get_open_projects()

    client.query.assert_awaited_once()
    sql = client.query.await_args.args[0]
    assert "Customer" in sql
    assert "Job = true" in sql
    assert "Active = true" in sql
    assert rows == expected_rows


@pytest.mark.asyncio
async def test_get_open_projects_empty():
    client = _make_client(query_return=[])
    adapter = ProjectAdapter(client)
    rows = await adapter.get_open_projects()
    assert rows == []
