"""
tests/unit/test_csv_trigger.py

Unit tests for the CSV bank-statement ingestion Azure Function trigger.

Mirrors the structure of test_outlook_trigger.py:
    * method-not-allowed guard
    * kill switches (per-integration + master)
    * sender allowlist
    * file-size cap
    * happy path with row publishing
    * file-level idempotency (duplicate detection)
    * dry-run
    * malformed CSV / invalid headers
    * row-cap exceeded → review queue
    * daily budget gate (via cost_guards)
    * pure helper coverage
"""
from __future__ import annotations

import json
import os
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Settings come from BOOKBOT_* env vars; provide a minimal fake set so the
# module-level get_settings() doesn't fail when csv_trigger is imported.
os.environ.setdefault("BOOKBOT_AZURE_KEY_VAULT_URL", "https://kv.example/")
os.environ.setdefault(
    "BOOKBOT_AZURE_SERVICE_BUS_NAMESPACE", "sb-test.servicebus.windows.net"
)
os.environ.setdefault("BOOKBOT_AZURE_STORAGE_ACCOUNT_NAME", "stbookbottest")
os.environ.setdefault(
    "BOOKBOT_AZURE_APP_CONFIG_ENDPOINT", "https://appcs-test.azconfig.io"
)
os.environ.setdefault(
    "BOOKBOT_AZURE_REDIS_HOST", "redis-test.redis.cache.windows.net"
)
os.environ.setdefault(
    "BOOKBOT_AZURE_POSTGRES_HOST", "psql-test.postgres.database.azure.com"
)
os.environ.setdefault("BOOKBOT_AZURE_POSTGRES_USER", "tester@example.com")
os.environ.setdefault("BOOKBOT_ENVIRONMENT", "test")
os.environ.setdefault("BOOKBOT_GRAPH_CLIENT_STATE", "")

from bookbot_ingestion import csv_trigger  # noqa: E402

# ── Helpers / fakes ───────────────────────────────────────────────────────────


class FakeHttpRequest:
    """Stand-in for azure.functions.HttpRequest used in tests."""

    def __init__(
        self,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        method: str = "POST",
        params: dict[str, str] | None = None,
    ) -> None:
        self._body = body
        self.headers = headers or {}
        self.method = method
        self.params = params or {}

    def get_body(self) -> bytes:
        return self._body


def _read_sb_body(msg) -> bytes:
    """Materialize a ServiceBusMessage body across SDK shapes."""
    body = msg.body
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    return b"".join(bytes(chunk) for chunk in body)


def _read_resp_body(resp) -> bytes:
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    return body if isinstance(body, (bytes, bytearray)) else body.encode()


def _basic_csv() -> bytes:
    """Three-row CSV with canonical column names."""
    return (
        b"Date,Description,Amount,Reference\n"
        b"2026-04-01,Coffee Shop,-4.50,REF1\n"
        b"2026-04-02,Client Payment,1500.00,REF2\n"
        b"2026-04-03,Office Supplies,-89.99,\n"
    )


def _csv_with_split_debit_credit() -> bytes:
    return (
        b"Posted Date,Memo,Debit,Credit\n"
        b"04/01/2026,ATM Withdrawal,40.00,\n"
        b"04/02/2026,Deposit,,200.00\n"
    )


def _build_credential_mock() -> MagicMock:
    cred = MagicMock()
    cred.__aenter__ = AsyncMock(return_value=cred)
    cred.__aexit__ = AsyncMock(return_value=None)
    return cred


def _build_blob_client_mock(
    *, exists: bool, prefix_hits: list | None = None
) -> tuple[MagicMock, MagicMock]:
    """Return (BlobServiceClient factory mock, container_client mock)."""
    container_client = MagicMock()

    blob_client = MagicMock()
    if exists:
        blob_client.get_blob_properties = AsyncMock(return_value=MagicMock())
    else:
        from azure.core.exceptions import ResourceNotFoundError

        blob_client.get_blob_properties = AsyncMock(
            side_effect=ResourceNotFoundError("not found")
        )
    blob_client.upload_blob = AsyncMock(return_value=None)
    container_client.get_blob_client = MagicMock(return_value=blob_client)

    async def _list_blobs(name_starts_with=None):
        for hit in prefix_hits or []:
            yield hit

    container_client.list_blobs = MagicMock(side_effect=_list_blobs)

    svc = MagicMock()
    svc.get_container_client = MagicMock(return_value=container_client)
    svc.__aenter__ = AsyncMock(return_value=svc)
    svc.__aexit__ = AsyncMock(return_value=None)

    factory = MagicMock(return_value=svc)
    return factory, container_client


def _build_service_bus_mock() -> tuple[MagicMock, MagicMock]:
    sender = MagicMock()
    sender.send_messages = AsyncMock(return_value=None)
    sender.__aenter__ = AsyncMock(return_value=sender)
    sender.__aexit__ = AsyncMock(return_value=None)

    client = MagicMock()
    client.get_queue_sender = MagicMock(return_value=sender)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    factory = MagicMock(return_value=client)
    return factory, sender


# ── Tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_method_not_allowed():
    req = FakeHttpRequest(method="GET")
    resp = await csv_trigger.main(req)
    assert resp.status_code == 405
    assert b"method_not_allowed" in _read_resp_body(resp)


@pytest.mark.asyncio
async def test_method_post_lowercase_accepted():
    """The POST guard does .upper() so lowercase 'post' should not be rejected."""
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, _ = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_basic_csv(),
            headers={"Content-Type": "text/csv"},
            method="post",
        )
        resp = await csv_trigger.main(req)
    # not 405
    assert resp.status_code != 405


@pytest.mark.asyncio
async def test_kill_switch_short_circuits():
    """BOOKBOT_CSV_ENABLED=false → 202 disabled, no SDK clients touched."""
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()

    with patch.dict(os.environ, {"BOOKBOT_CSV_ENABLED": "false"}), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory):
        req = FakeHttpRequest(
            body=_basic_csv(), headers={"Content-Type": "text/csv"}
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 202
    body_bytes = _read_resp_body(resp)
    assert b"disabled" in body_bytes
    payload = json.loads(body_bytes)
    assert payload["status"] == "disabled"
    # No Azure clients should have been constructed.
    assert blob_factory.call_count == 0
    assert sb_factory.call_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_master_kill_switch_short_circuits():
    """BOOKBOT_ENABLED=false → master switch trips, integration also disabled."""
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()

    with patch.dict(os.environ, {"BOOKBOT_ENABLED": "false"}), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory):
        req = FakeHttpRequest(
            body=_basic_csv(), headers={"Content-Type": "text/csv"}
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 202
    body_bytes = _read_resp_body(resp)
    payload = json.loads(body_bytes)
    assert payload["status"] == "disabled"
    assert "master" in (payload.get("reason") or "").lower()
    assert blob_factory.call_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_no_body_returns_400():
    req = FakeHttpRequest(body=b"", headers={"Content-Type": "text/csv"})
    resp = await csv_trigger.main(req)
    assert resp.status_code == 400
    body = _read_resp_body(resp)
    assert b"no_csv_in_request" in body


@pytest.mark.asyncio
async def test_unsupported_content_type_returns_400():
    req = FakeHttpRequest(
        body=b"some data", headers={"Content-Type": "application/octet-stream"}
    )
    resp = await csv_trigger.main(req)
    assert resp.status_code == 400
    body = _read_resp_body(resp)
    assert b"unsupported_content_type" in body


@pytest.mark.asyncio
async def test_application_csv_content_type_accepted():
    """`application/csv` is also accepted as a raw-body CSV."""
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_basic_csv(), headers={"Content-Type": "application/csv"}
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_no_content_type_with_body_treated_as_unsupported():
    """A request with bytes but no Content-Type still hits the type guard."""
    req = FakeHttpRequest(body=b"some,thing\n1,2\n", headers={})
    resp = await csv_trigger.main(req)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_happy_path_publishes_one_message_per_row():
    """A new CSV with N rows → N Service Bus messages on the tasks queue."""
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    csv_bytes = _basic_csv()
    headers = {
        "Content-Type": "text/csv",
        "X-Bookbot-Filename": "april.csv",
        "X-Bookbot-Account-Hint": "Operating Checking 1234",
        "X-Bookbot-Sender": "ap@vendor.com",
    }

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=csv_bytes, headers=headers)
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "ingested"
    assert payload["filename"] == "april.csv"
    assert payload["rows_summary"]["total"] == 3
    assert payload["rows_summary"]["published"] == 3
    assert payload["rows_summary"]["failed"] == 0
    assert "sha256" in payload

    # Blob upload happened once for the CSV.
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 1

    # Three SB messages — one per row — all on the tasks queue.
    assert sender_mock.send_messages.await_count == 3
    sent_msg = sender_mock.send_messages.await_args.args[0]
    sent_payload = json.loads(_read_sb_body(sent_msg))
    assert sent_payload["document"]["source"] == "csv"
    assert sent_payload["document"]["document_type"] == "bank_transaction"
    md = sent_payload["document"]["metadata"]
    assert md["csv_filename"] == "april.csv"
    assert md["csv_account_hint"] == "Operating Checking 1234"
    assert md["csv_sender"] == "ap@vendor.com"
    assert "bank_row_key" in md
    # The bank-row-key shape is sha256[:16]:row_index
    assert ":" in md["bank_row_key"]


@pytest.mark.asyncio
async def test_idempotency_skip_when_blob_exists():
    """File-level idempotency: blob already there → outcome=duplicate, no SB."""
    blob_factory, container_mock = _build_blob_client_mock(exists=True)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_basic_csv(),
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "x.csv"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "duplicate"
    assert payload["filename"] == "x.csv"

    blob_client = container_mock.get_blob_client.return_value
    # No upload because blob already present.
    assert blob_client.upload_blob.await_count == 0
    # No tasks-queue publish.
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_idempotency_via_prefix_match():
    """Even when exact path is missing, a prefix match (different filename, same hash) → duplicate."""
    blob_factory, container_mock = _build_blob_client_mock(
        exists=False, prefix_hits=[MagicMock(name="2026/04/abc_old.csv")]
    )
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_basic_csv(),
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "renamed.csv"},
        )
        resp = await csv_trigger.main(req)

    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "duplicate"
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_sender_blocked_routes_to_review_queue():
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_SENDER_ALLOWLIST": "@trusted.com"}), \
         patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_basic_csv(),
            headers={
                "Content-Type": "text/csv",
                "X-Bookbot-Sender": "evil@untrusted.com",
            },
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "review"
    assert payload["reason"] == "sender_not_allowlisted"

    # No upload, but exactly one Service Bus publish — to the review queue.
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0
    assert sender_mock.send_messages.await_count == 1

    # Review-queue payload check.
    sent_msg = sender_mock.send_messages.await_args.args[0]
    review_payload = json.loads(_read_sb_body(sent_msg))
    assert review_payload["reason"] == "sender_not_allowlisted"
    assert review_payload["source"] == "csv"


@pytest.mark.asyncio
async def test_oversized_file_routes_to_review():
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    big_csv = b"Date,Description,Amount\n" + (b"2026-04-01,X,1.00\n" * 50_000)

    with patch.dict(os.environ, {"BOOKBOT_INGEST_MAX_FILE_BYTES": str(1024)}), \
         patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=big_csv,
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "big.csv"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "review"
    assert payload["reason"] == "file_too_large"

    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0
    assert sender_mock.send_messages.await_count == 1  # review-queue publish only


@pytest.mark.asyncio
async def test_dry_run_uploads_blob_but_skips_publishing():
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_DRY_RUN": "true"}), \
         patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_basic_csv(),
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "dry.csv"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "dry_run"
    assert payload["row_count"] == 3

    # Blob WAS uploaded (audit trail in dry-run).
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 1
    # No tasks-queue publish.
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_too_many_rows_routes_to_review():
    """row-count cap exceeded → review queue, no per-row publish."""
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    rows = b"".join(
        f"2026-04-{(i % 28) + 1:02d},Item {i},{i + 1}.00\n".encode()
        for i in range(20)
    )
    csv_bytes = b"Date,Description,Amount\n" + rows

    with patch.dict(os.environ, {"BOOKBOT_INGEST_MAX_CSV_ROWS": "5"}), \
         patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=csv_bytes,
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "many.csv"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "review"
    assert payload["reason"] == "csv_too_many_rows"
    assert payload["row_count"] == 20

    # Single review-queue publish, no upload.
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0
    assert sender_mock.send_messages.await_count == 1


@pytest.mark.asyncio
async def test_daily_budget_exceeded_routes_to_review():
    """Daily budget exhausted → entire file routed to review queue."""
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    # When budget is set and counter returns over-cap, gate blocks.
    counter = AsyncMock(return_value=999)

    with patch.dict(os.environ, {"BOOKBOT_INGEST_DAILY_BUDGET": "100"}), \
         patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=counter):
        req = FakeHttpRequest(
            body=_basic_csv(),
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "bud.csv"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "review"
    assert payload["reason"] == "daily_budget_exceeded"
    assert "sha256" in payload

    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0
    # One review-queue publish.
    assert sender_mock.send_messages.await_count == 1
    counter.assert_awaited()


@pytest.mark.asyncio
async def test_csv_no_header_returns_400_or_review():
    """A near-empty body with text/csv — sniffer/header path may yield 400 or 200/review."""
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, _ = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=b"\n",
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "empty.csv"},
        )
        resp = await csv_trigger.main(req)
    assert resp.status_code in (200, 400)


@pytest.mark.asyncio
async def test_csv_missing_date_column_returns_400():
    """CSV missing date column → parse error → 400."""
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, _ = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=b"Foo,Bar,Baz\n1,2,3\n",
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "bad.csv"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 400
    body = _read_resp_body(resp)
    assert b"csv_missing_date_column" in body


@pytest.mark.asyncio
async def test_csv_missing_description_column_returns_400():
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, _ = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=b"Date,Amount\n2026-04-01,10.00\n",
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "bad.csv"},
        )
        resp = await csv_trigger.main(req)
    assert resp.status_code == 400
    assert b"csv_missing_description_column" in _read_resp_body(resp)


@pytest.mark.asyncio
async def test_csv_missing_amount_columns_returns_400():
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, _ = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=b"Date,Description\n2026-04-01,Coffee\n",
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "bad.csv"},
        )
        resp = await csv_trigger.main(req)
    assert resp.status_code == 400
    assert b"csv_missing_amount_columns" in _read_resp_body(resp)


@pytest.mark.asyncio
async def test_csv_no_rows_routes_to_review():
    """Header-only CSV (no data rows) → outcome=review with csv_no_rows reason."""
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=b"Date,Description,Amount\n",
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "empty.csv"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "review"
    assert payload["reason"] == "csv_no_rows"


@pytest.mark.asyncio
async def test_split_debit_credit_columns_synthesise_amount():
    """A CSV with separate Debit/Credit columns parses to signed amounts."""
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_csv_with_split_debit_credit(),
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "split.csv"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "ingested"
    assert payload["rows_summary"]["published"] == 2


@pytest.mark.asyncio
async def test_csv_skips_blank_rows():
    """Trailing blank rows banks like to add → silently skipped."""
    csv_bytes = (
        b"Date,Description,Amount\n"
        b"2026-04-01,Coffee,-4.50\n"
        b",,\n"  # blank
        b"2026-04-02,Lunch,-12.00\n"
        b",,\n"  # blank
    )
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=csv_bytes,
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "skip.csv"},
        )
        resp = await csv_trigger.main(req)

    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "ingested"
    assert payload["rows_summary"]["total"] == 2


@pytest.mark.asyncio
async def test_csv_skips_unparseable_rows():
    """An individual bad row doesn't block the rest of the file."""
    csv_bytes = (
        b"Date,Description,Amount\n"
        b"2026-04-01,Coffee,-4.50\n"
        b"BADDATE,Strange,xx-not-a-number\n"
        b"2026-04-02,Lunch,-12.00\n"
    )
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=csv_bytes,
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "mixed.csv"},
        )
        resp = await csv_trigger.main(req)

    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "ingested"
    # 2 good rows out of 3 raw rows.
    assert payload["rows_summary"]["total"] == 2


@pytest.mark.asyncio
async def test_csv_with_bom_parses():
    """UTF-8 BOM at the start of the file is silently stripped."""
    csv_bytes = b"\xef\xbb\xbf" + _basic_csv()
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, _ = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=csv_bytes,
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "bom.csv"},
        )
        resp = await csv_trigger.main(req)
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "ingested"


@pytest.mark.asyncio
async def test_publish_partial_failure_reported():
    """If publish_row raises for some rows, the response counts failed ones."""
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    # Make the underlying send_messages raise for one of the rows.
    call_results = [None, RuntimeError("kaboom"), None]

    async def _send(*args, **kwargs):
        result = call_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    sender_mock.send_messages = AsyncMock(side_effect=_send)

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_basic_csv(),
            headers={"Content-Type": "text/csv", "X-Bookbot-Filename": "fail.csv"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "ingested"
    summary = payload["rows_summary"]
    assert summary["total"] == 3
    assert summary["failed"] >= 1


@pytest.mark.asyncio
async def test_review_queue_publish_failure_swallowed():
    """If the review-queue publish itself raises, it is logged not propagated."""
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    sender_mock.send_messages = AsyncMock(side_effect=RuntimeError("sb down"))

    # Trigger the review-queue path via sender allowlist mismatch.
    with patch.dict(os.environ, {"BOOKBOT_INGEST_SENDER_ALLOWLIST": "@trusted.com"}), \
         patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_basic_csv(),
            headers={
                "Content-Type": "text/csv",
                "X-Bookbot-Sender": "evil@untrusted.com",
            },
        )
        resp = await csv_trigger.main(req)

    # Even though the SB publish blew up, the response should still be a 200 review.
    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "review"


# ── Multipart parsing ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_multipart_upload_works():
    boundary = "----testboundary"
    csv_part = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="m.csv"\r\n'
        "Content-Type: text/csv\r\n\r\n"
    ).encode() + _basic_csv() + f"\r\n--{boundary}--\r\n".encode()

    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=csv_part,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    payload = json.loads(_read_resp_body(resp))
    assert payload["outcome"] == "ingested"
    assert payload["filename"] == "m.csv"


@pytest.mark.asyncio
async def test_multipart_with_form_fields():
    """Multipart with extra sender + account_hint form fields takes the fields."""
    boundary = "----b2"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="sender"\r\n\r\n'
        "form-sender@vendor.com\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="account_hint"\r\n\r\n'
        "Operating Checking 9999\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="mp.csv"\r\n'
        "Content-Type: text/csv\r\n\r\n"
    ).encode() + _basic_csv() + f"\r\n--{boundary}--\r\n".encode()

    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()

    with patch.object(csv_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(csv_trigger, "BlobServiceClient", blob_factory), \
         patch.object(csv_trigger, "ServiceBusClient", sb_factory), \
         patch.object(csv_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        resp = await csv_trigger.main(req)

    assert resp.status_code == 200
    sent_msg = sender_mock.send_messages.await_args.args[0]
    sent_payload = json.loads(_read_sb_body(sent_msg))
    md = sent_payload["document"]["metadata"]
    assert md["csv_sender"] == "form-sender@vendor.com"
    assert md["csv_account_hint"] == "Operating Checking 9999"


@pytest.mark.asyncio
async def test_multipart_no_file_returns_400():
    boundary = "----testboundary"
    body_parts = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="sender"\r\n\r\n'
        "ap@vendor.com\r\n"
        f"--{boundary}--\r\n"
    ).encode()

    req = FakeHttpRequest(
        body=body_parts,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    resp = await csv_trigger.main(req)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_multipart_malformed_returns_400():
    """A multipart content-type but no actual multipart structure."""
    req = FakeHttpRequest(
        body=b"definitely not multipart",
        headers={"Content-Type": "multipart/form-data; boundary=xxx"},
    )
    resp = await csv_trigger.main(req)
    assert resp.status_code == 400


# ── Pure helpers ──────────────────────────────────────────────────────────────


def test_normalise_header_strips_and_lowercases():
    assert csv_trigger._normalise_header("  Posted_Date  ") == "posted date"
    assert csv_trigger._normalise_header("Transaction-ID") == "transaction id"
    assert csv_trigger._normalise_header("") == ""


def test_resolve_column_finds_alias():
    col_map = {"Posted Date": "posted date", "Memo": "memo"}
    assert (
        csv_trigger._resolve_column(col_map, csv_trigger._DATE_ALIASES)
        == "Posted Date"
    )
    assert (
        csv_trigger._resolve_column(col_map, csv_trigger._DESCRIPTION_ALIASES)
        == "Memo"
    )
    assert csv_trigger._resolve_column(col_map, ("nonexistent",)) is None


def test_parse_date_handles_common_formats():
    from datetime import date as _date
    assert csv_trigger._parse_date("2026-04-01") == _date(2026, 4, 1)
    assert csv_trigger._parse_date("04/01/2026") == _date(2026, 4, 1)
    assert csv_trigger._parse_date("2026/04/01") == _date(2026, 4, 1)
    assert csv_trigger._parse_date("2026-04-01T10:30:00Z") == _date(2026, 4, 1)


def test_parse_date_blank_raises():
    with pytest.raises(ValueError):
        csv_trigger._parse_date("")


def test_parse_date_unrecognisable_raises():
    with pytest.raises(ValueError):
        csv_trigger._parse_date("not-a-date")


def test_parse_date_none_raises():
    with pytest.raises(ValueError):
        csv_trigger._parse_date(None)


def test_to_decimal_strips_currency_and_commas():
    assert csv_trigger._to_decimal("$1,234.56") == Decimal("1234.56")
    assert csv_trigger._to_decimal("(125.00)") == Decimal("-125.00")
    assert csv_trigger._to_decimal("") == Decimal("0")
    assert csv_trigger._to_decimal("€100") == Decimal("100")
    assert csv_trigger._to_decimal("£50.00") == Decimal("50.00")
    assert csv_trigger._to_decimal("  -7.50  ") == Decimal("-7.50")


def test_parse_amount_prefers_amount_column():
    assert (
        csv_trigger._parse_amount(amount="-50.00", debit=None, credit=None)
        == Decimal("-50.00")
    )


def test_parse_amount_uses_credit_minus_debit():
    assert (
        csv_trigger._parse_amount(amount=None, debit="40.00", credit=None)
        == Decimal("-40.00")
    )
    assert (
        csv_trigger._parse_amount(amount=None, debit=None, credit="100.00")
        == Decimal("100.00")
    )
    assert (
        csv_trigger._parse_amount(amount="", debit="40.00", credit="50.00")
        == Decimal("10.00")
    )


def test_parse_amount_zero_row_raises():
    with pytest.raises(ValueError):
        csv_trigger._parse_amount(amount=None, debit="0", credit="0")


def test_parse_amount_blank_amount_falls_back_to_debit_credit():
    assert (
        csv_trigger._parse_amount(amount="   ", debit="10.00", credit=None)
        == Decimal("-10.00")
    )


def test_decode_text_strips_bom():
    text = csv_trigger._decode_text(b"\xef\xbb\xbfDate,Amount\n2026-01-01,10\n")
    assert text.startswith("Date,Amount")


def test_decode_text_falls_back_for_cp1252():
    # 0x92 is curly apostrophe in cp1252, invalid utf-8.
    text = csv_trigger._decode_text(b"Header\nIt\x92s,1\n")
    assert "Header" in text


def test_decode_text_handles_plain_utf8():
    assert csv_trigger._decode_text(b"hello\n") == "hello\n"


def test_default_csv_filename_has_extension():
    name = csv_trigger._default_csv_filename()
    assert name.endswith(".csv")
    assert "csv-upload-" in name


def test_build_blob_path_includes_year_month_and_hash():
    path = csv_trigger._build_blob_path("abc123", "stmt.csv")
    parts = path.split("/")
    assert len(parts) == 3  # year/month/filename
    assert parts[2] == "abc123_stmt.csv"
    # Year folder is 4 digits, month is 2 digits.
    assert len(parts[0]) == 4
    assert len(parts[1]) == 2


def test_env_int_invalid_returns_default():
    with patch.dict(os.environ, {"BOOKBOT_FAKE_VAR": "not-an-int"}):
        assert csv_trigger._env_int("BOOKBOT_FAKE_VAR", 42) == 42


def test_env_int_unset_returns_default():
    if "BOOKBOT_DEFINITELY_NOT_SET" in os.environ:
        del os.environ["BOOKBOT_DEFINITELY_NOT_SET"]
    assert csv_trigger._env_int("BOOKBOT_DEFINITELY_NOT_SET", 7) == 7


def test_env_int_valid():
    with patch.dict(os.environ, {"BOOKBOT_FAKE_INT": "123"}):
        assert csv_trigger._env_int("BOOKBOT_FAKE_INT", 0) == 123


def test_env_int_blank_returns_default():
    with patch.dict(os.environ, {"BOOKBOT_FAKE_INT_BLANK": "   "}):
        assert csv_trigger._env_int("BOOKBOT_FAKE_INT_BLANK", 9) == 9


def test_blob_account_url_format():
    """Trivial settings shim: account name → blob URL."""
    settings = MagicMock()
    settings.azure_storage_account_name = "stbookbottest"
    url = csv_trigger._blob_account_url(settings)
    assert url == "https://stbookbottest.blob.core.windows.net"


def test_json_response_returns_correct_status_and_body():
    resp = csv_trigger._json_response({"hello": "world"}, status=201)
    assert resp.status_code == 201
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    body_bytes = body if isinstance(body, (bytes, bytearray)) else body.encode()
    assert json.loads(body_bytes) == {"hello": "world"}


def test_csvupload_init_stores_attrs():
    """The slotted upload container retains its fields."""
    u = csv_trigger._CSVUpload(
        filename="x.csv",
        content=b"a,b\n1,2\n",
        sender="me@example.com",
        account_hint="Hint",
    )
    assert u.filename == "x.csv"
    assert u.content == b"a,b\n1,2\n"
    assert u.sender == "me@example.com"
    assert u.account_hint == "Hint"


def test_parsed_row_init_stores_attrs():
    from datetime import date as _date

    row = csv_trigger._ParsedRow(
        row_index=2,
        txn_date=_date(2026, 4, 1),
        description="Coffee",
        amount=Decimal("-4.50"),
        reference="REF",
    )
    assert row.row_index == 2
    assert row.amount == Decimal("-4.50")
    assert row.reference == "REF"
