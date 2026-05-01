"""
tests/unit/test_outlook_trigger.py

Unit tests for the Outlook ingestion Azure Function.

Covers:
    * happy path — new attachment is downloaded, hashed, uploaded to Blob,
      parsed by Document Intelligence, and published to Service Bus.
    * idempotency — when a blob with the same SHA-256 already exists the
      attachment is skipped (no upload, no parse, no publish).
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Settings come from BOOKBOT_* env vars; provide a minimal fake set so the
# module-level get_settings() doesn't fail when other tests import this file.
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

from bookbot_core.models import DocumentType, NormalizedDocument  # noqa: E402
from bookbot_ingestion import outlook_trigger  # noqa: E402

# ── Helpers / fakes ───────────────────────────────────────────────────────────

class FakeHttpRequest:
    """Stand-in for azure.functions.HttpRequest used in tests."""

    def __init__(self, params: dict[str, str] | None = None, body: Any = None):
        self.params = params or {}
        self._body = body

    def get_json(self) -> Any:
        if self._body is None:
            raise ValueError("no json body")
        return self._body


def _read_sb_body(msg) -> bytes:
    """Materialize a ServiceBusMessage body across SDK shapes.

    azure-servicebus 7.x returns a generator over bytes chunks; older / mocked
    paths may pass a single bytes/bytearray or a list of chunks. Normalize all
    three.
    """
    body = msg.body
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    return b"".join(bytes(chunk) for chunk in body)


def _attachment_payload() -> bytes:
    return b"%PDF-1.4 fake invoice bytes"


def _make_normalized_doc() -> NormalizedDocument:
    return NormalizedDocument(
        source="outlook",
        document_type=DocumentType.INVOICE,
        raw_blob_path="raw-docs/2026/04/abc_invoice.pdf",
        vendor_hint="ACME Corp",
        total_amount=Decimal("123.45"),
        parse_confidence=0.97,
    )


@asynccontextmanager
async def _async_cm(value):
    yield value


def _build_token_credential_mock() -> MagicMock:
    """A DefaultAzureCredential() async context manager returning a fake token."""
    cred = MagicMock()
    token = MagicMock()
    token.token = "fake-graph-token"
    cred.get_token = AsyncMock(return_value=token)
    cred.__aenter__ = AsyncMock(return_value=cred)
    cred.__aexit__ = AsyncMock(return_value=None)
    return cred


def _build_httpx_client_mock(
    attachments: list[dict],
    file_bytes: bytes,
    sender_email: str = "vendor@example.com",
    subject: str = "Invoice 42",
) -> MagicMock:
    """An httpx.AsyncClient async-context returning canned Graph responses."""
    list_resp = MagicMock()
    list_resp.status_code = 200
    list_resp.raise_for_status = MagicMock()
    list_resp.json = MagicMock(return_value={"value": attachments})

    raw_resp = MagicMock()
    raw_resp.status_code = 200
    raw_resp.content = file_bytes

    envelope_resp = MagicMock()
    envelope_resp.status_code = 200
    envelope_resp.raise_for_status = MagicMock()
    envelope_resp.json = MagicMock(
        return_value={
            "from": {"emailAddress": {"address": sender_email, "name": "Vendor"}},
            "subject": subject,
        }
    )

    async def _get(url: str, headers=None):
        if "$select=from" in url:
            return envelope_resp
        if url.endswith("/attachments"):
            return list_resp
        if url.endswith("/$value"):
            return raw_resp
        # JSON fallback path
        json_resp = MagicMock()
        json_resp.status_code = 200
        json_resp.raise_for_status = MagicMock()
        json_resp.json = MagicMock(return_value={"contentBytes": ""})
        return json_resp

    http = MagicMock()
    http.get = AsyncMock(side_effect=_get)
    http.__aenter__ = AsyncMock(return_value=http)
    http.__aexit__ = AsyncMock(return_value=None)
    return http


def _build_blob_client_mock(*, exists: bool, prefix_hits: list | None = None) -> tuple[MagicMock, MagicMock]:
    """
    Returns (blob_service_factory_mock, container_client_mock).

    The factory is what you patch BlobServiceClient with; the container_client
    is exposed so individual tests can assert on upload / list calls.
    """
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
async def test_kill_switch_short_circuits_before_processing():
    """BOOKBOT_OUTLOOK_ENABLED=false → 202 disabled, no SDK clients touched.

    Uses plain MagicMock factories rather than the full helper builders — the
    kill-switch path returns before any of those would be exercised, and
    bringing them in adds unnecessary import surface (azure.core.exceptions)
    that has nothing to do with what we're verifying.
    """
    notification_body = {
        "value": [
            {
                "subscriptionId": "sub-1",
                "clientState": "",
                "changeType": "created",
                "resource": "Users/123/Messages/AAMkAG",
            }
        ]
    }
    # Sentinel factories — if main() touches them at all, call_count goes >0.
    cred_factory = MagicMock()
    blob_factory = MagicMock()
    sb_factory = MagicMock()

    with patch.dict(os.environ, {"BOOKBOT_OUTLOOK_ENABLED": "false"}), \
         patch.object(outlook_trigger, "DefaultAzureCredential", new=cred_factory), \
         patch.object(outlook_trigger, "BlobServiceClient", new=blob_factory), \
         patch.object(outlook_trigger, "ServiceBusClient", new=sb_factory):
        req = FakeHttpRequest(body=notification_body)
        resp = await outlook_trigger.main(req)

    assert resp.status_code == 202
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    body_bytes = body if isinstance(body, (bytes, bytearray)) else body.encode()
    assert b"disabled" in body_bytes
    # No Azure clients should have been constructed.
    assert cred_factory.call_count == 0
    assert blob_factory.call_count == 0
    assert sb_factory.call_count == 0


@pytest.mark.asyncio
async def test_kill_switch_still_honours_validation_handshake():
    """Even when disabled, Graph validation handshake must succeed so the
    subscription isn't dropped on its next renewal."""
    with patch.dict(os.environ, {"BOOKBOT_OUTLOOK_ENABLED": "false"}):
        req = FakeHttpRequest(params={"validationToken": "renewal-123"})
        resp = await outlook_trigger.main(req)
    assert resp.status_code == 200
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    assert b"renewal-123" in (body if isinstance(body, (bytes, bytearray)) else body.encode())


@pytest.mark.asyncio
async def test_validation_handshake_returns_token():
    """Graph subscription validation: GET ?validationToken=... → echo back."""
    req = FakeHttpRequest(params={"validationToken": "abc-123"})
    resp = await outlook_trigger.main(req)
    assert resp.status_code == 200
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    assert b"abc-123" in (body if isinstance(body, (bytes, bytearray)) else body.encode())


@pytest.mark.asyncio
async def test_happy_path_new_attachment_is_processed():
    """A new attachment flows through the entire pipeline exactly once."""
    file_bytes = _attachment_payload()
    expected_hash = hashlib.sha256(file_bytes).hexdigest()

    notification_body = {
        "value": [
            {
                "subscriptionId": "sub-1",
                "clientState": "",
                "changeType": "created",
                "resource": "Users/123/Messages/AAMkAG",
            }
        ]
    }

    attachments = [
        {
            "id": "att-1",
            "name": "invoice_april.pdf",
            "contentType": "application/pdf",
        }
    ]

    cred = _build_token_credential_mock()
    http_mock = _build_httpx_client_mock(attachments, file_bytes)
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()

    parser_instance = MagicMock()
    parser_instance.parse_invoice = AsyncMock(return_value=_make_normalized_doc())
    parser_instance.parse_receipt = AsyncMock(return_value=_make_normalized_doc())
    parser_factory = MagicMock(return_value=parser_instance)

    with patch.object(outlook_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(outlook_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(outlook_trigger, "BlobServiceClient", blob_factory), \
         patch.object(outlook_trigger, "ServiceBusClient", sb_factory), \
         patch.object(outlook_trigger, "DocumentIntelligenceParser", parser_factory):
        req = FakeHttpRequest(body=notification_body)
        resp = await outlook_trigger.main(req)

    assert resp.status_code == 202

    # Parser called for invoice (PDF is treated as invoice by default)
    assert parser_instance.parse_invoice.await_count == 1
    assert parser_instance.parse_receipt.await_count == 0

    # The raw_blob_path passed into the parser must contain the SHA-256.
    parse_kwargs = parser_instance.parse_invoice.await_args.kwargs
    assert parse_kwargs["source"] == "outlook"
    assert expected_hash in parse_kwargs["raw_blob_path"]
    assert "invoice_april.pdf" in parse_kwargs["raw_blob_path"]

    # Blob was uploaded exactly once with overwrite=False.
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 1
    upload_args = blob_client.upload_blob.await_args
    assert upload_args.args[0] == file_bytes
    assert upload_args.kwargs.get("overwrite") is False

    # Service Bus published exactly one message containing the document JSON.
    assert sender_mock.send_messages.await_count == 1
    sent_msg = sender_mock.send_messages.await_args.args[0]
    payload = json.loads(_read_sb_body(sent_msg))
    assert payload["document"]["source"] == "outlook"
    assert payload["document"]["document_type"] == "invoice"


@pytest.mark.asyncio
async def test_idempotency_skip_when_blob_exists():
    """When a blob with the same hash exists, no parse and no SB publish."""
    file_bytes = _attachment_payload()

    notification_body = {
        "value": [
            {
                "subscriptionId": "sub-1",
                "clientState": "",
                "changeType": "created",
                "resource": "Users/123/Messages/AAMkAG",
            }
        ]
    }

    attachments = [
        {
            "id": "att-1",
            "name": "invoice_dup.pdf",
            "contentType": "application/pdf",
        }
    ]

    cred = _build_token_credential_mock()
    http_mock = _build_httpx_client_mock(attachments, file_bytes)
    blob_factory, container_mock = _build_blob_client_mock(exists=True)
    sb_factory, sender_mock = _build_service_bus_mock()

    parser_instance = MagicMock()
    parser_instance.parse_invoice = AsyncMock(return_value=_make_normalized_doc())
    parser_instance.parse_receipt = AsyncMock(return_value=_make_normalized_doc())
    parser_factory = MagicMock(return_value=parser_instance)

    with patch.object(outlook_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(outlook_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(outlook_trigger, "BlobServiceClient", blob_factory), \
         patch.object(outlook_trigger, "ServiceBusClient", sb_factory), \
         patch.object(outlook_trigger, "DocumentIntelligenceParser", parser_factory):
        req = FakeHttpRequest(body=notification_body)
        resp = await outlook_trigger.main(req)

    assert resp.status_code == 202

    # No upload happened.
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0

    # No parsing happened.
    assert parser_instance.parse_invoice.await_count == 0
    assert parser_instance.parse_receipt.await_count == 0

    # No Service Bus message published.
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_clientstate_mismatch_rejects_notification():
    """When BOOKBOT_GRAPH_CLIENT_STATE is set, mismatched notifications are dropped."""
    cred = _build_token_credential_mock()
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()

    parser_instance = MagicMock()
    parser_instance.parse_invoice = AsyncMock(return_value=_make_normalized_doc())
    parser_factory = MagicMock(return_value=parser_instance)

    notification_body = {
        "value": [
            {
                "subscriptionId": "sub-1",
                "clientState": "wrong",
                "changeType": "created",
                "resource": "Users/123/Messages/AAMkAG",
            }
        ]
    }

    with patch.dict(os.environ, {"BOOKBOT_GRAPH_CLIENT_STATE": "expected"}), \
         patch.object(outlook_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(outlook_trigger, "BlobServiceClient", blob_factory), \
         patch.object(outlook_trigger, "ServiceBusClient", sb_factory), \
         patch.object(outlook_trigger, "DocumentIntelligenceParser", parser_factory):
        req = FakeHttpRequest(body=notification_body)
        resp = await outlook_trigger.main(req)

    assert resp.status_code == 202
    assert parser_instance.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0


def test_looks_like_receipt_heuristic():
    assert outlook_trigger._looks_like_receipt("Receipt_starbucks.jpg", "image/jpeg") is True
    assert outlook_trigger._looks_like_receipt("Invoice_42.pdf", "application/pdf") is False
    assert outlook_trigger._looks_like_receipt("photo.jpg", "image/jpeg") is True
    # Image whose name says "invoice" should NOT be treated as a receipt.
    assert outlook_trigger._looks_like_receipt("invoice_scan.jpg", "image/jpeg") is False


# ── Cost-guard / HITL tests ──────────────────────────────────────────────────

from bookbot_ingestion import cost_guards  # noqa: E402


def test_cost_guard_sender_allowlist_email_match():
    with patch.dict(os.environ, {"BOOKBOT_INGEST_SENDER_ALLOWLIST": "ok@vendor.com,@partners.com"}):
        assert cost_guards.check_sender_allowlist("ok@vendor.com").allow is True
        assert cost_guards.check_sender_allowlist("anyone@partners.com").allow is True
        gate = cost_guards.check_sender_allowlist("attacker@evil.com")
        assert gate.allow is False
        assert gate.reason == "sender_not_allowlisted"


def test_cost_guard_sender_allowlist_empty_means_open():
    with patch.dict(os.environ, {"BOOKBOT_INGEST_SENDER_ALLOWLIST": ""}):
        assert cost_guards.check_sender_allowlist("anyone@anywhere.com").allow is True


def test_cost_guard_file_size_caps():
    # Default cap is 25 MB.  Build a 1-byte file → fine; 30 MB → blocked.
    assert cost_guards.check_file_size(b"x", "tiny.pdf").allow is True
    huge = b"x" * (26 * 1024 * 1024)
    gate = cost_guards.check_file_size(huge, "huge.pdf")
    assert gate.allow is False
    assert gate.reason == "file_too_large"


def test_cost_guard_pdf_page_count():
    """A PDF whose page-marker count exceeds the cap is blocked."""
    with patch.dict(os.environ, {"BOOKBOT_INGEST_MAX_PAGES_PER_DOC": "3"}):
        # 5 pages → blocked
        pdf = b"%PDF-1.4\n" + (b"/Type /Page\n" * 5)
        gate = cost_guards.check_pdf_page_count(pdf, "big.pdf")
        assert gate.allow is False
        assert gate.review_payload["estimated_pages"] == 5

        # 2 pages → ok
        ok_pdf = b"%PDF-1.4\n" + (b"/Type /Page\n" * 2)
        assert cost_guards.check_pdf_page_count(ok_pdf, "ok.pdf").allow is True

        # Non-PDF → always ok
        assert cost_guards.check_pdf_page_count(b"\xff\xd8\xff", "x.jpg").allow is True


def test_cost_guard_estimate():
    pdf = b"%PDF-1.4\n" + (b"/Type /Page\n" * 4)
    est = cost_guards.estimate_di_cost(pdf, "application/pdf")
    assert est["estimated_pages"] == 4
    assert est["estimated_cost_usd"] == round(4 * cost_guards.DI_COST_PER_PAGE_USD, 4)


def test_cost_guard_dry_run_flag():
    with patch.dict(os.environ, {"BOOKBOT_INGEST_DRY_RUN": "true"}):
        assert cost_guards.is_dry_run() is True
    with patch.dict(os.environ, {"BOOKBOT_INGEST_DRY_RUN": "false"}):
        assert cost_guards.is_dry_run() is False


# ── Daily budget gate ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_daily_budget_disabled_when_budget_zero():
    """BOOKBOT_INGEST_DAILY_BUDGET=0 → gate is a no-op even with a counter."""
    counter = AsyncMock(return_value=999)
    with patch.dict(os.environ, {"BOOKBOT_INGEST_DAILY_BUDGET": "0"}):
        decision = await cost_guards.check_daily_budget(counter, "sha-zzz")
    assert decision.allow is True
    counter.assert_not_called()


@pytest.mark.asyncio
async def test_daily_budget_disabled_when_counter_none():
    """counter=None → gate skips even when budget is set."""
    with patch.dict(os.environ, {"BOOKBOT_INGEST_DAILY_BUDGET": "200"}):
        decision = await cost_guards.check_daily_budget(None, "sha-zzz")
    assert decision.allow is True


@pytest.mark.asyncio
async def test_daily_budget_allows_below_cap():
    """At count=199 with budget=200 we're still under — allow."""
    counter = AsyncMock(return_value=199)
    with patch.dict(os.environ, {"BOOKBOT_INGEST_DAILY_BUDGET": "200"}):
        decision = await cost_guards.check_daily_budget(counter, "sha-aaa")
    assert decision.allow is True
    counter.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_budget_blocks_above_cap():
    """At count=201 with budget=200 → block with daily_budget_exceeded reason."""
    counter = AsyncMock(return_value=201)
    with patch.dict(os.environ, {"BOOKBOT_INGEST_DAILY_BUDGET": "200"}):
        decision = await cost_guards.check_daily_budget(counter, "sha-bbb")
    assert decision.allow is False
    assert decision.reason == "daily_budget_exceeded"
    assert decision.review_payload["budget"] == 200
    assert decision.review_payload["consumed"] == 201
    assert decision.review_payload["sha256"] == "sha-bbb"
    assert "date" in decision.review_payload


@pytest.mark.asyncio
async def test_daily_budget_fails_open_on_counter_exception():
    """Counter raises → log warning and allow (we'd rather process than drop)."""
    counter = AsyncMock(side_effect=RuntimeError("storage unreachable"))
    with patch.dict(os.environ, {"BOOKBOT_INGEST_DAILY_BUDGET": "200"}):
        decision = await cost_guards.check_daily_budget(counter, "sha-ccc")
    assert decision.allow is True


@pytest.mark.asyncio
async def test_daily_budget_blocks_at_exact_cap_plus_one():
    """Boundary: 200 should pass (it's the 200th doc), 201 should block."""
    with patch.dict(os.environ, {"BOOKBOT_INGEST_DAILY_BUDGET": "200"}):
        c200 = AsyncMock(return_value=200)
        d200 = await cost_guards.check_daily_budget(c200, "sha-200")
        assert d200.allow is True

        c201 = AsyncMock(return_value=201)
        d201 = await cost_guards.check_daily_budget(c201, "sha-201")
        assert d201.allow is False


@pytest.mark.asyncio
async def test_sender_blocked_routes_to_review_queue_and_skips_parse():
    """Allowlist mismatch → review queue published, no DI parse, no tasks publish."""
    file_bytes = _attachment_payload()
    notification_body = {
        "value": [
            {
                "subscriptionId": "sub-1",
                "clientState": "",
                "changeType": "created",
                "resource": "Users/123/Messages/AAMkAG",
            }
        ]
    }
    attachments = [{"id": "att-1", "name": "x.pdf", "contentType": "application/pdf"}]

    cred = _build_token_credential_mock()
    http_mock = _build_httpx_client_mock(
        attachments, file_bytes, sender_email="not-allowed@evil.com"
    )
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()

    parser_instance = MagicMock()
    parser_instance.parse_invoice = AsyncMock(return_value=_make_normalized_doc())
    parser_factory = MagicMock(return_value=parser_instance)

    with patch.dict(os.environ, {"BOOKBOT_INGEST_SENDER_ALLOWLIST": "@trusted.com"}), \
         patch.object(outlook_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(outlook_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(outlook_trigger, "BlobServiceClient", blob_factory), \
         patch.object(outlook_trigger, "ServiceBusClient", sb_factory), \
         patch.object(outlook_trigger, "DocumentIntelligenceParser", parser_factory):
        req = FakeHttpRequest(body=notification_body)
        resp = await outlook_trigger.main(req)

    assert resp.status_code == 202
    # No parse, no tasks-queue publish.
    assert parser_instance.parse_invoice.await_count == 0
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0

    # Exactly one Service Bus publish — to the review queue, not the tasks queue.
    sb_factory.return_value.get_queue_sender.assert_called_once()
    queue_used = sb_factory.return_value.get_queue_sender.call_args.args[0]
    assert queue_used == cost_guards.DEFAULT_REVIEW_QUEUE_NAME

    sent_msg = sender_mock.send_messages.await_args.args[0]
    payload = json.loads(_read_sb_body(sent_msg))
    assert payload["reason"] == "sender_not_allowlisted"
    assert payload["details"]["sender"] == "not-allowed@evil.com"


@pytest.mark.asyncio
async def test_oversized_file_routes_to_review_and_skips_parse():
    """Attachment over the size cap → review queue, no DI call, no tasks publish."""
    huge_bytes = b"x" * (2 * 1024 * 1024)  # 2 MB
    notification_body = {
        "value": [
            {
                "subscriptionId": "sub-1",
                "clientState": "",
                "changeType": "created",
                "resource": "Users/123/Messages/AAMkAG",
            }
        ]
    }
    attachments = [{"id": "att-1", "name": "big.pdf", "contentType": "application/pdf"}]

    cred = _build_token_credential_mock()
    http_mock = _build_httpx_client_mock(attachments, huge_bytes)
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()

    parser_instance = MagicMock()
    parser_instance.parse_invoice = AsyncMock(return_value=_make_normalized_doc())
    parser_factory = MagicMock(return_value=parser_instance)

    # Cap at 1 MB to force a block.
    with patch.dict(os.environ, {"BOOKBOT_INGEST_MAX_FILE_BYTES": str(1024 * 1024)}), \
         patch.object(outlook_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(outlook_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(outlook_trigger, "BlobServiceClient", blob_factory), \
         patch.object(outlook_trigger, "ServiceBusClient", sb_factory), \
         patch.object(outlook_trigger, "DocumentIntelligenceParser", parser_factory):
        req = FakeHttpRequest(body=notification_body)
        resp = await outlook_trigger.main(req)

    assert resp.status_code == 202
    assert parser_instance.parse_invoice.await_count == 0
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0

    # Review-queue message includes the sizing details.
    sent_msg = sender_mock.send_messages.await_args.args[0]
    payload = json.loads(_read_sb_body(sent_msg))
    assert payload["reason"] == "file_too_large"
    assert payload["details"]["size_bytes"] == len(huge_bytes)


@pytest.mark.asyncio
async def test_dry_run_uploads_blob_but_skips_parse_and_tasks_publish():
    """Dry-run mode: blob is stored, but no DI call and no tasks-queue message."""
    file_bytes = _attachment_payload()
    notification_body = {
        "value": [
            {
                "subscriptionId": "sub-1",
                "clientState": "",
                "changeType": "created",
                "resource": "Users/123/Messages/AAMkAG",
            }
        ]
    }
    attachments = [{"id": "att-1", "name": "invoice.pdf", "contentType": "application/pdf"}]

    cred = _build_token_credential_mock()
    http_mock = _build_httpx_client_mock(attachments, file_bytes)
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()

    parser_instance = MagicMock()
    parser_instance.parse_invoice = AsyncMock(return_value=_make_normalized_doc())
    parser_factory = MagicMock(return_value=parser_instance)

    with patch.dict(os.environ, {"BOOKBOT_INGEST_DRY_RUN": "true"}), \
         patch.object(outlook_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(outlook_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(outlook_trigger, "BlobServiceClient", blob_factory), \
         patch.object(outlook_trigger, "ServiceBusClient", sb_factory), \
         patch.object(outlook_trigger, "DocumentIntelligenceParser", parser_factory):
        req = FakeHttpRequest(body=notification_body)
        resp = await outlook_trigger.main(req)

    assert resp.status_code == 202
    # Blob WAS uploaded (audit trail in dry-run).
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 1
    # But DI never called and no Service Bus message published anywhere.
    assert parser_instance.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0
