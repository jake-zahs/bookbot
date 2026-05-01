"""
tests/unit/test_sharepoint_trigger.py

Unit tests for the SharePoint ingestion Azure Function.

Mirrors test_outlook_trigger.py structure:
    * Graph subscription validation handshake
    * kill-switch (per-integration + master)
    * clientState mismatch
    * delta-token load / save
    * sender allowlist (uploader)
    * file size cap
    * pdf page count cap
    * daily budget exceeded
    * happy path (PDF invoice / image receipt)
    * idempotency
    * dry-run
    * attachment count cap
    * unsupported content-type skip
    * empty / unparseable resource
    * empty notification body
    * invalid JSON body
"""
from __future__ import annotations

import hashlib
import json
import os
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
from bookbot_ingestion import sharepoint_trigger  # noqa: E402

# ── Helpers / fakes ───────────────────────────────────────────────────────────


class FakeHttpRequest:
    """Stand-in for azure.functions.HttpRequest."""

    def __init__(
        self,
        params: dict[str, str] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        method: str = "POST",
    ) -> None:
        self.params = params or {}
        self._body = body
        self.headers = headers or {}
        self.method = method

    def get_json(self) -> Any:
        if self._body is None:
            raise ValueError("no json body")
        if isinstance(self._body, (bytes, bytearray)):
            return json.loads(self._body)
        return self._body


def _read_sb_body(msg) -> bytes:
    """Materialize a ServiceBusMessage body across SDK shapes."""
    body = msg.body
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    return b"".join(bytes(chunk) for chunk in body)


def _pdf_bytes() -> bytes:
    return b"%PDF-1.4 fake invoice bytes\n/Type /Page\n"


def _make_normalized_doc(
    doc_type: DocumentType = DocumentType.INVOICE,
) -> NormalizedDocument:
    return NormalizedDocument(
        source="sharepoint",
        document_type=doc_type,
        raw_blob_path="raw-docs/2026/04/abc_invoice.pdf",
        vendor_hint="ACME Corp",
        total_amount=Decimal("123.45"),
        parse_confidence=0.97,
    )


def _build_token_credential_mock() -> MagicMock:
    cred = MagicMock()
    token = MagicMock()
    token.token = "fake-graph-token"
    cred.get_token = AsyncMock(return_value=token)
    cred.__aenter__ = AsyncMock(return_value=cred)
    cred.__aexit__ = AsyncMock(return_value=None)
    return cred


def _build_failing_token_credential_mock() -> MagicMock:
    cred = MagicMock()
    cred.get_token = AsyncMock(side_effect=RuntimeError("token acquisition failed"))
    cred.__aenter__ = AsyncMock(return_value=cred)
    cred.__aexit__ = AsyncMock(return_value=None)
    return cred


def _make_drive_item(
    *,
    item_id: str = "01ABCD",
    name: str = "invoice_april.pdf",
    mime: str = "application/pdf",
    uploader_email: str | None = "vendor@example.com",
    web_url: str = "https://forgepromo.sharepoint.com/sites/foo/file.pdf",
) -> dict[str, Any]:
    user: dict[str, Any] = {}
    if uploader_email:
        user["email"] = uploader_email
    return {
        "id": item_id,
        "name": name,
        "file": {"mimeType": mime},
        "createdBy": {"user": user},
        "webUrl": web_url,
    }


def _build_httpx_client_mock(
    *,
    delta_items: list[dict[str, Any]] | None = None,
    file_bytes: bytes = b"",
    delta_link: str = "https://graph.microsoft.com/v1.0/drives/D1/root/delta?token=NEXT",
) -> MagicMock:
    """An httpx.AsyncClient async-context returning canned Graph responses."""
    delta_resp = MagicMock()
    delta_resp.status_code = 200
    delta_resp.raise_for_status = MagicMock()
    delta_resp.json = MagicMock(
        return_value={
            "value": delta_items or [],
            "@odata.deltaLink": delta_link,
        }
    )

    content_resp = MagicMock()
    content_resp.status_code = 200
    content_resp.content = file_bytes

    async def _get(url: str, headers=None, follow_redirects=False):
        if "/content" in url:
            return content_resp
        return delta_resp

    http = MagicMock()
    http.get = AsyncMock(side_effect=_get)
    http.__aenter__ = AsyncMock(return_value=http)
    http.__aexit__ = AsyncMock(return_value=None)
    return http


def _build_blob_client_mock(
    *,
    exists: bool = False,
    delta_token: str | None = None,
    delta_token_missing: bool = True,
    prefix_hits: list | None = None,
):
    """
    Returns (blob_factory_mock, container_client_mock, raw_docs_blob_client_mock).

    Two containers are used by the trigger: 'raw-docs' and 'ingest-state'. We
    return the same container for simplicity but track upload calls.
    """
    from azure.core.exceptions import ResourceNotFoundError

    raw_docs_blob_client = MagicMock()
    if exists:
        raw_docs_blob_client.get_blob_properties = AsyncMock(return_value=MagicMock())
    else:
        raw_docs_blob_client.get_blob_properties = AsyncMock(
            side_effect=ResourceNotFoundError("not found")
        )
    raw_docs_blob_client.upload_blob = AsyncMock(return_value=None)

    # Delta token blob client
    delta_blob_client = MagicMock()
    if delta_token_missing:
        delta_blob_client.download_blob = AsyncMock(
            side_effect=ResourceNotFoundError("no delta")
        )
    else:
        downloader = MagicMock()
        downloader.readall = AsyncMock(
            return_value=(delta_token or "").encode("utf-8")
        )
        delta_blob_client.download_blob = AsyncMock(return_value=downloader)
    delta_blob_client.upload_blob = AsyncMock(return_value=None)

    # Track which blob path is requested so the same container can serve both
    # raw-docs and ingest-state.
    def _get_blob_client(blob_path: str):
        if "delta-token" in blob_path:
            return delta_blob_client
        return raw_docs_blob_client

    container_client = MagicMock()
    container_client.get_blob_client = MagicMock(side_effect=_get_blob_client)
    container_client.create_container = AsyncMock(return_value=None)

    async def _list_blobs(name_starts_with=None):
        for hit in prefix_hits or []:
            yield hit

    container_client.list_blobs = MagicMock(side_effect=_list_blobs)

    svc = MagicMock()
    svc.get_container_client = MagicMock(return_value=container_client)
    svc.__aenter__ = AsyncMock(return_value=svc)
    svc.__aexit__ = AsyncMock(return_value=None)

    factory = MagicMock(return_value=svc)
    return factory, container_client, raw_docs_blob_client, delta_blob_client


def _build_service_bus_mock():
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


def _parser_mock(doc_type: DocumentType = DocumentType.INVOICE) -> MagicMock:
    parser = MagicMock()
    parser.parse_invoice = AsyncMock(return_value=_make_normalized_doc(doc_type))
    parser.parse_receipt = AsyncMock(
        return_value=_make_normalized_doc(DocumentType.RECEIPT)
    )
    return parser


def _make_notification_body(
    *,
    drive_id: str = "D1",
    client_state: str = "",
    subscription_id: str = "sub-1",
) -> dict[str, Any]:
    return {
        "value": [
            {
                "subscriptionId": subscription_id,
                "clientState": client_state,
                "changeType": "updated",
                "resource": f"drives/{drive_id}/root",
            }
        ]
    }


# ── Tests: validation handshake & basic request handling ─────────────────────


@pytest.mark.asyncio
async def test_validation_handshake_returns_token():
    """Graph subscription validation: GET ?validationToken=... echoes the value."""
    req = FakeHttpRequest(params={"validationToken": "abc-123"})
    resp = await sharepoint_trigger.main(req)
    assert resp.status_code == 200
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    body_bytes = body if isinstance(body, (bytes, bytearray)) else body.encode()
    assert b"abc-123" in body_bytes


@pytest.mark.asyncio
async def test_validation_handshake_works_when_disabled():
    """Even when integration is disabled, validation handshake must succeed
    so Graph keeps the subscription registered."""
    with patch.dict(os.environ, {"BOOKBOT_SHAREPOINT_ENABLED": "false"}):
        req = FakeHttpRequest(params={"validationToken": "renewal-xyz"})
        resp = await sharepoint_trigger.main(req)
    assert resp.status_code == 200
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    body_bytes = body if isinstance(body, (bytes, bytearray)) else body.encode()
    assert b"renewal-xyz" in body_bytes


@pytest.mark.asyncio
async def test_kill_switch_short_circuits():
    """BOOKBOT_SHAREPOINT_ENABLED=false → 202 disabled, no SDK clients touched."""
    cred = _build_token_credential_mock()
    blob_factory, _, _, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()

    with patch.dict(os.environ, {"BOOKBOT_SHAREPOINT_ENABLED": "false"}), \
         patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    body_bytes = body if isinstance(body, (bytes, bytearray)) else body.encode()
    assert b"disabled" in body_bytes
    assert blob_factory.call_count == 0
    assert sb_factory.call_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_master_kill_switch_short_circuits():
    """BOOKBOT_ENABLED=false → master switch off, integration disabled."""
    cred = _build_token_credential_mock()
    blob_factory, _, _, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()

    with patch.dict(os.environ, {"BOOKBOT_ENABLED": "false"}), \
         patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert blob_factory.call_count == 0
    assert sb_factory.call_count == 0


@pytest.mark.asyncio
async def test_invalid_json_body_returns_400():
    """A request whose body can't be JSON-parsed → 400."""
    req = FakeHttpRequest(body=None)  # get_json raises ValueError
    resp = await sharepoint_trigger.main(req)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_empty_notifications_list_returns_202():
    """A well-formed notification with no values → 202, nothing processed."""
    cred = _build_token_credential_mock()
    blob_factory, _, _, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory):
        req = FakeHttpRequest(body={"value": []})
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert blob_factory.call_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_non_dict_body_returns_202_no_processing():
    """A body that isn't a dict → no notifications processed, 202 returned."""
    cred = _build_token_credential_mock()
    blob_factory, _, _, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory):
        req = FakeHttpRequest(body=["not", "a", "dict"])
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202


# ── Tests: notification routing & clientState ────────────────────────────────


@pytest.mark.asyncio
async def test_clientstate_mismatch_drops_notification():
    """When BOOKBOT_GRAPH_CLIENT_STATE is set, mismatches are silently dropped."""
    cred = _build_token_credential_mock()
    blob_factory, _, _, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    body = _make_notification_body(client_state="wrong")

    with patch.dict(os.environ, {"BOOKBOT_GRAPH_CLIENT_STATE": "expected"}), \
         patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ):
        req = FakeHttpRequest(body=body)
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_unparseable_resource_drops_notification():
    """A resource string that doesn't parse to a drive id is dropped."""
    cred = _build_token_credential_mock()
    blob_factory, _, _, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    body = {
        "value": [
            {
                "subscriptionId": "sub-x",
                "clientState": "",
                "resource": "groups/abc/conversations",
            }
        ]
    }

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ):
        req = FakeHttpRequest(body=body)
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0


# ── Tests: happy paths ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_happy_path_pdf_invoice():
    """A new PDF item is downloaded, hashed, uploaded, parsed, and published."""
    file_bytes = _pdf_bytes()
    expected_hash = hashlib.sha256(file_bytes).hexdigest()

    cred = _build_token_credential_mock()
    item = _make_drive_item(name="invoice_april.pdf", mime="application/pdf")
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=file_bytes)
    blob_factory, container_mock, raw_blob_mock, delta_blob_mock = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202

    # Parser called for invoice (PDF default).
    assert parser_inst.parse_invoice.await_count == 1
    assert parser_inst.parse_receipt.await_count == 0

    parse_kwargs = parser_inst.parse_invoice.await_args.kwargs
    assert parse_kwargs["source"] == "sharepoint"
    assert expected_hash in parse_kwargs["raw_blob_path"]
    assert "invoice_april.pdf" in parse_kwargs["raw_blob_path"]

    # Raw-docs blob upload exactly once with overwrite=False.
    assert raw_blob_mock.upload_blob.await_count == 1
    upload_args = raw_blob_mock.upload_blob.await_args
    assert upload_args.args[0] == file_bytes
    assert upload_args.kwargs.get("overwrite") is False

    # Delta token persisted (upload to ingest-state container).
    assert delta_blob_mock.upload_blob.await_count == 1

    # Service Bus published exactly one task message.
    assert sender_mock.send_messages.await_count == 1
    sent_msg = sender_mock.send_messages.await_args.args[0]
    payload = json.loads(_read_sb_body(sent_msg))
    assert payload["document"]["source"] == "sharepoint"


@pytest.mark.asyncio
async def test_happy_path_image_treated_as_receipt():
    """An image whose name doesn't say 'invoice' goes to parse_receipt."""
    img_bytes = b"\xff\xd8\xff" + b"x" * 100

    cred = _build_token_credential_mock()
    item = _make_drive_item(
        name="receipt_starbucks.jpg", mime="image/jpeg"
    )
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=img_bytes)
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock(doc_type=DocumentType.RECEIPT)

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_receipt.await_count == 1
    assert parser_inst.parse_invoice.await_count == 0


@pytest.mark.asyncio
async def test_happy_path_with_existing_delta_token():
    """When a delta token already exists, it's used as the next URL."""
    file_bytes = _pdf_bytes()
    cred = _build_token_credential_mock()
    item = _make_drive_item()
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=file_bytes)
    existing_token = (
        "https://graph.microsoft.com/v1.0/drives/D1/root/delta?token=PRIOR"
    )
    blob_factory, _, raw_blob_mock, delta_blob_mock = _build_blob_client_mock(
        delta_token=existing_token, delta_token_missing=False
    )
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    # First http.get call should have used the existing delta token URL.
    first_get_url = http_mock.get.await_args_list[0].args[0]
    assert first_get_url == existing_token


# ── Tests: idempotency, dry-run, no items ────────────────────────────────────


@pytest.mark.asyncio
async def test_idempotency_skip_when_blob_exists():
    """When a blob with the same hash exists, no upload, no parse, no publish."""
    file_bytes = _pdf_bytes()
    cred = _build_token_credential_mock()
    item = _make_drive_item(name="invoice_dup.pdf")
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=file_bytes)
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock(exists=True)
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert raw_blob_mock.upload_blob.await_count == 0
    assert parser_inst.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_dry_run_uploads_blob_but_skips_parse_and_publish():
    """Dry-run: blob is stored for audit, but no DI call and no SB task publish."""
    file_bytes = _pdf_bytes()
    cred = _build_token_credential_mock()
    item = _make_drive_item()
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=file_bytes)
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_DRY_RUN": "true"}), \
         patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    # Blob WAS uploaded (audit trail in dry-run).
    assert raw_blob_mock.upload_blob.await_count == 1
    # But DI never called and no Service Bus task message published.
    assert parser_inst.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_no_changed_items_short_circuits():
    """When delta returns no items, processing stops with no parse / no publish."""
    cred = _build_token_credential_mock()
    http_mock = _build_httpx_client_mock(delta_items=[])  # empty
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert raw_blob_mock.upload_blob.await_count == 0
    assert parser_inst.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0


# ── Tests: filtering — folders, deletes, non-files in delta ──────────────────


@pytest.mark.asyncio
async def test_delta_skips_folders_and_deletes():
    """Folder, deleted, and non-file entries are filtered out by delta walk."""
    file_bytes = _pdf_bytes()
    cred = _build_token_credential_mock()

    # Mix of: folder, deleted, non-file, real file
    folder_entry = {"id": "f1", "name": "Folder", "folder": {"childCount": 1}}
    deleted_entry = {"id": "d1", "name": "Gone", "deleted": {"state": "deleted"}}
    non_file_entry = {"id": "n1", "name": "package"}  # no 'file' key
    file_entry = _make_drive_item(item_id="x1", name="real_invoice.pdf")
    items = [folder_entry, deleted_entry, non_file_entry, file_entry]

    http_mock = _build_httpx_client_mock(delta_items=items, file_bytes=file_bytes)
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    # Only the real file got parsed.
    assert parser_inst.parse_invoice.await_count == 1
    assert raw_blob_mock.upload_blob.await_count == 1


@pytest.mark.asyncio
async def test_unsupported_content_type_skipped():
    """A drive item with a non-allowlisted content type is silently skipped."""
    cred = _build_token_credential_mock()
    item = _make_drive_item(
        name="strange.docx",
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=b"x")
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert raw_blob_mock.upload_blob.await_count == 0
    assert sender_mock.send_messages.await_count == 0


# ── Tests: cost guards ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sender_blocked_routes_to_review_queue():
    """Uploader email outside allowlist → review queue, no parse, no upload."""
    file_bytes = _pdf_bytes()
    cred = _build_token_credential_mock()
    item = _make_drive_item(uploader_email="evil@untrusted.com")
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=file_bytes)
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_SENDER_ALLOWLIST": "@trusted.com"}), \
         patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert raw_blob_mock.upload_blob.await_count == 0

    # One review-queue publish carrying the reason.
    assert sender_mock.send_messages.await_count == 1
    sent_msg = sender_mock.send_messages.await_args.args[0]
    payload = json.loads(_read_sb_body(sent_msg))
    assert payload["reason"] == "sender_not_allowlisted"
    assert payload["source"] == "sharepoint"


@pytest.mark.asyncio
async def test_oversized_file_routes_to_review():
    """File over the configured byte cap → review queue, no parse, no upload."""
    huge_bytes = b"%PDF-1.4\n" + (b"x" * (2 * 1024 * 1024))  # ~2 MB
    cred = _build_token_credential_mock()
    item = _make_drive_item(name="huge.pdf")
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=huge_bytes)
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_MAX_FILE_BYTES": str(1024 * 1024)}), \
         patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert raw_blob_mock.upload_blob.await_count == 0

    sent_msg = sender_mock.send_messages.await_args.args[0]
    payload = json.loads(_read_sb_body(sent_msg))
    assert payload["reason"] == "file_too_large"


@pytest.mark.asyncio
async def test_pdf_too_many_pages_routes_to_review():
    """A PDF whose page-marker count exceeds the cap → review queue."""
    bad_pdf = b"%PDF-1.4\n" + (b"/Type /Page\n" * 5)
    cred = _build_token_credential_mock()
    item = _make_drive_item(name="big.pdf")
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=bad_pdf)
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_MAX_PAGES_PER_DOC": "3"}), \
         patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert raw_blob_mock.upload_blob.await_count == 0

    sent_msg = sender_mock.send_messages.await_args.args[0]
    payload = json.loads(_read_sb_body(sent_msg))
    assert payload["reason"] == "pdf_too_many_pages"


@pytest.mark.asyncio
async def test_daily_budget_exceeded_routes_to_review():
    """Budget counter at >budget → review queue, no parse, no upload."""
    file_bytes = _pdf_bytes()
    cred = _build_token_credential_mock()
    item = _make_drive_item()
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=file_bytes)
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    over_counter = AsyncMock(return_value=999)

    with patch.dict(os.environ, {"BOOKBOT_INGEST_DAILY_BUDGET": "10"}), \
         patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=over_counter):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert raw_blob_mock.upload_blob.await_count == 0

    sent_msg = sender_mock.send_messages.await_args.args[0]
    payload = json.loads(_read_sb_body(sent_msg))
    assert payload["reason"] == "daily_budget_exceeded"


@pytest.mark.asyncio
async def test_attachment_count_cap_routes_to_review():
    """Delta returns more items than the per-message cap → single review msg."""
    file_bytes = _pdf_bytes()
    cred = _build_token_credential_mock()
    items = [_make_drive_item(item_id=f"i{i}", name=f"f{i}.pdf") for i in range(5)]
    http_mock = _build_httpx_client_mock(delta_items=items, file_bytes=file_bytes)
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_MAX_ATTACHMENTS_PER_MESSAGE": "2"}), \
         patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert raw_blob_mock.upload_blob.await_count == 0
    # Exactly one review-queue publish describing the count breach.
    assert sender_mock.send_messages.await_count == 1
    sent_msg = sender_mock.send_messages.await_args.args[0]
    payload = json.loads(_read_sb_body(sent_msg))
    assert payload["reason"] == "too_many_attachments"


@pytest.mark.asyncio
async def test_download_empty_skips_processing():
    """Graph returns empty bytes for content → log warning and bail."""
    cred = _build_token_credential_mock()
    item = _make_drive_item()
    http_mock = _build_httpx_client_mock(delta_items=[item], file_bytes=b"")
    blob_factory, _, raw_blob_mock, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger.httpx, "AsyncClient", return_value=http_mock), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ), \
         patch.object(sharepoint_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(body=_make_notification_body())
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert raw_blob_mock.upload_blob.await_count == 0
    assert sender_mock.send_messages.await_count == 0


# ── Tests: error tolerance ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_graph_token_acquisition_failure_does_not_propagate():
    """A failure inside one notification handler is swallowed by gather()."""
    cred = _build_failing_token_credential_mock()
    blob_factory, _, _, _ = _build_blob_client_mock()
    sb_factory, sender_mock = _build_service_bus_mock()
    parser_inst = _parser_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger, "BlobServiceClient", blob_factory), \
         patch.object(sharepoint_trigger, "ServiceBusClient", sb_factory), \
         patch.object(
             sharepoint_trigger,
             "DocumentIntelligenceParser",
             return_value=parser_inst,
         ):
        req = FakeHttpRequest(body=_make_notification_body())
        # gather(return_exceptions=True) swallows the RuntimeError, response is still 202.
        resp = await sharepoint_trigger.main(req)

    assert resp.status_code == 202
    assert parser_inst.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0


# ── Pure helpers ─────────────────────────────────────────────────────────────


def test_drive_id_from_resource_root():
    assert sharepoint_trigger._drive_id_from_resource("drives/D1/root") == "D1"


def test_drive_id_from_resource_with_leading_slash():
    assert sharepoint_trigger._drive_id_from_resource("/drives/D1/root") == "D1"


def test_drive_id_from_resource_items_path():
    assert (
        sharepoint_trigger._drive_id_from_resource("drives/abc/items/xyz") == "abc"
    )


def test_drive_id_from_resource_unparseable():
    assert sharepoint_trigger._drive_id_from_resource("groups/g1/conversations") is None
    assert sharepoint_trigger._drive_id_from_resource("") is None
    assert sharepoint_trigger._drive_id_from_resource("/") is None


def test_looks_like_receipt_keyword():
    assert (
        sharepoint_trigger._looks_like_receipt(
            "Receipt_starbucks.jpg", "image/jpeg"
        )
        is True
    )
    assert sharepoint_trigger._looks_like_receipt("rcpt.jpg", "image/jpeg") is True


def test_looks_like_receipt_image_default():
    # Generic image → treated as receipt.
    assert sharepoint_trigger._looks_like_receipt("photo.jpg", "image/jpeg") is True
    # Image with 'invoice' in the name overrides → invoice.
    assert (
        sharepoint_trigger._looks_like_receipt("invoice_scan.jpg", "image/jpeg")
        is False
    )


def test_looks_like_receipt_pdf_default():
    assert (
        sharepoint_trigger._looks_like_receipt("Invoice_42.pdf", "application/pdf")
        is False
    )


def test_blob_account_url_format():
    settings = MagicMock()
    settings.azure_storage_account_name = "stbookbottest"
    assert (
        sharepoint_trigger._blob_account_url(settings)
        == "https://stbookbottest.blob.core.windows.net"
    )


# ── Tests: review-queue publish error handling ───────────────────────────────


@pytest.mark.asyncio
async def test_review_queue_publish_swallows_exceptions():
    """A failure in the review-queue publish path is caught and logged."""
    settings = MagicMock()
    settings.azure_service_bus_namespace = "sb-x.servicebus.windows.net"

    # Force ServiceBusClient construction to raise.
    failing_factory = MagicMock(side_effect=RuntimeError("sb construction failed"))
    cred = _build_token_credential_mock()

    with patch.object(sharepoint_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(sharepoint_trigger, "ServiceBusClient", failing_factory):
        # Should not raise.
        await sharepoint_trigger._publish_to_review_queue(
            settings,
            reason="test_reason",
            details={"k": "v"},
        )


# ── Tests: get_graph_token helper ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_graph_token_returns_token_string():
    cred = _build_token_credential_mock()
    token = await sharepoint_trigger._get_graph_token(cred)
    assert token == "fake-graph-token"
    cred.get_token.assert_awaited_once_with(sharepoint_trigger.GRAPH_SCOPE)


# ── Tests: download_drive_item failure ───────────────────────────────────────


@pytest.mark.asyncio
async def test_download_drive_item_failure_returns_empty():
    """Non-200 response from /content → return b'' and continue."""
    bad_resp = MagicMock()
    bad_resp.status_code = 404
    bad_resp.content = b""

    http = MagicMock()
    http.get = AsyncMock(return_value=bad_resp)

    result = await sharepoint_trigger._download_drive_item(
        http=http, token="t", drive_id="D1", item_id="i1"
    )
    assert result == b""
