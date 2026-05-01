"""
tests/unit/test_http_trigger.py

Unit tests for the HTTP ingestion Azure Function.

Mirrors test_outlook_trigger.py:
    * kill-switch
    * shared-secret auth
    * sender allowlist
    * file size cap
    * happy path (PDF / receipt)
    * idempotency
    * dry-run
    * multipart parsing
    * attachment count cap
"""
from __future__ import annotations

import hashlib
import json
import os
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Settings come from BOOKBOT_* env vars; provide fakes so module imports succeed.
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

from bookbot_core.models import DocumentType, NormalizedDocument  # noqa: E402
from bookbot_ingestion import http_trigger  # noqa: E402

# ── Helpers / fakes ───────────────────────────────────────────────────────────


class FakeHttpRequest:
    def __init__(
        self,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        method: str = "POST",
        params: dict[str, str] | None = None,
    ):
        self._body = body
        self.headers = headers or {}
        self.method = method
        self.params = params or {}

    def get_body(self) -> bytes:
        return self._body


def _read_sb_body(msg) -> bytes:
    body = msg.body
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    return b"".join(bytes(chunk) for chunk in body)


def _pdf_bytes() -> bytes:
    return b"%PDF-1.4 fake invoice bytes\n/Type /Page\n"


def _make_normalized_doc(doc_type: DocumentType = DocumentType.INVOICE) -> NormalizedDocument:
    return NormalizedDocument(
        source="http",
        document_type=doc_type,
        raw_blob_path="raw-docs/2026/04/abc_invoice.pdf",
        vendor_hint="ACME Corp",
        total_amount=Decimal("123.45"),
        parse_confidence=0.97,
    )


def _build_blob_client_mock(*, exists: bool):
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
        if False:
            yield None  # empty async iterator

    container_client.list_blobs = MagicMock(side_effect=_list_blobs)

    svc = MagicMock()
    svc.get_container_client = MagicMock(return_value=container_client)
    svc.__aenter__ = AsyncMock(return_value=svc)
    svc.__aexit__ = AsyncMock(return_value=None)

    factory = MagicMock(return_value=svc)
    return factory, container_client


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


def _build_credential_mock():
    cred = MagicMock()
    cred.__aenter__ = AsyncMock(return_value=cred)
    cred.__aexit__ = AsyncMock(return_value=None)
    return cred


def _parser_mock(doc_type: DocumentType = DocumentType.INVOICE):
    parser = MagicMock()
    parser.parse_invoice = AsyncMock(return_value=_make_normalized_doc(doc_type))
    parser.parse_receipt = AsyncMock(return_value=_make_normalized_doc(DocumentType.RECEIPT))
    return parser


# ── Tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_method_not_allowed():
    req = FakeHttpRequest(method="GET")
    resp = await http_trigger.main(req)
    assert resp.status_code == 405


@pytest.mark.asyncio
async def test_kill_switch_short_circuits():
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()

    with patch.dict(os.environ, {"BOOKBOT_HTTP_ENABLED": "false"}), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory):
        req = FakeHttpRequest(
            body=_pdf_bytes(),
            headers={"Content-Type": "application/pdf"},
        )
        resp = await http_trigger.main(req)

    assert resp.status_code == 202
    assert blob_factory.call_count == 0
    assert sb_factory.call_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_shared_secret_missing_returns_401():
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, _ = _build_service_bus_mock()

    with patch.dict(os.environ, {"BOOKBOT_HTTP_INGEST_SHARED_SECRET": "letmein"}), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory):
        req = FakeHttpRequest(
            body=_pdf_bytes(),
            headers={"Content-Type": "application/pdf"},
        )
        resp = await http_trigger.main(req)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_shared_secret_present_authorises():
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_HTTP_INGEST_SHARED_SECRET": "letmein"}), \
         patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory), \
         patch.object(http_trigger, "DocumentIntelligenceParser", return_value=parser_inst), \
         patch.object(http_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_pdf_bytes(),
            headers={
                "Content-Type": "application/pdf",
                "X-Bookbot-Ingest-Token": "letmein",
                "X-Bookbot-Filename": "x.pdf",
            },
        )
        resp = await http_trigger.main(req)
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_no_files_returns_400():
    cred = _build_credential_mock()
    blob_factory, _ = _build_blob_client_mock(exists=False)
    sb_factory, _ = _build_service_bus_mock()

    with patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory):
        # No body at all.
        req = FakeHttpRequest(body=b"", headers={"Content-Type": "application/pdf"})
        resp = await http_trigger.main(req)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_unsupported_content_type_returns_400():
    req = FakeHttpRequest(
        body=b"some body",
        headers={"Content-Type": "text/plain"},
    )
    resp = await http_trigger.main(req)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_happy_path_pdf_invoice():
    file_bytes = _pdf_bytes()
    expected_hash = hashlib.sha256(file_bytes).hexdigest()

    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    parser_inst = _parser_mock()

    with patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory), \
         patch.object(http_trigger, "DocumentIntelligenceParser", return_value=parser_inst), \
         patch.object(http_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=file_bytes,
            headers={
                "Content-Type": "application/pdf",
                "X-Bookbot-Filename": "invoice.pdf",
                "X-Bookbot-Sender": "ap@vendor.com",
                "X-Bookbot-Subject": "April invoice",
            },
        )
        resp = await http_trigger.main(req)

    assert resp.status_code == 200
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    payload = json.loads(body)
    assert len(payload["results"]) == 1
    result = payload["results"][0]
    assert result["outcome"] == "ingested"
    assert result["sha256"] == expected_hash

    # Parser invoked once for invoice (PDF → invoice path).
    assert parser_inst.parse_invoice.await_count == 1
    assert parser_inst.parse_receipt.await_count == 0

    # Blob uploaded once.
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 1

    # Service Bus published exactly one task message.
    assert sender_mock.send_messages.await_count == 1
    sent_msg = sender_mock.send_messages.await_args.args[0]
    sent_payload = json.loads(_read_sb_body(sent_msg))
    assert sent_payload["document"]["source"] == "http"


@pytest.mark.asyncio
async def test_happy_path_image_treated_as_receipt():
    """An image that doesn't say 'invoice' goes to parse_receipt."""
    img_bytes = b"\xff\xd8\xff" + b"x" * 100

    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    parser_inst = _parser_mock()

    with patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory), \
         patch.object(http_trigger, "DocumentIntelligenceParser", return_value=parser_inst), \
         patch.object(http_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=img_bytes,
            headers={
                "Content-Type": "image/jpeg",
                "X-Bookbot-Filename": "receipt_starbucks.jpg",
            },
        )
        resp = await http_trigger.main(req)

    assert resp.status_code == 200
    assert parser_inst.parse_receipt.await_count == 1
    assert parser_inst.parse_invoice.await_count == 0


@pytest.mark.asyncio
async def test_idempotency_skip_when_blob_exists():
    blob_factory, container_mock = _build_blob_client_mock(exists=True)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    parser_inst = _parser_mock()

    with patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory), \
         patch.object(http_trigger, "DocumentIntelligenceParser", return_value=parser_inst), \
         patch.object(http_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_pdf_bytes(),
            headers={
                "Content-Type": "application/pdf",
                "X-Bookbot-Filename": "dup.pdf",
            },
        )
        resp = await http_trigger.main(req)

    assert resp.status_code == 200
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    payload = json.loads(body)
    assert payload["results"][0]["outcome"] == "duplicate"

    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0
    assert parser_inst.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_sender_blocked_routes_to_review():
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_SENDER_ALLOWLIST": "@trusted.com"}), \
         patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory), \
         patch.object(http_trigger, "DocumentIntelligenceParser", return_value=parser_inst), \
         patch.object(http_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_pdf_bytes(),
            headers={
                "Content-Type": "application/pdf",
                "X-Bookbot-Filename": "x.pdf",
                "X-Bookbot-Sender": "evil@untrusted.com",
            },
        )
        resp = await http_trigger.main(req)

    assert resp.status_code == 200
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    payload = json.loads(body)
    assert payload["results"][0]["outcome"] == "review"
    assert payload["results"][0]["reason"] == "sender_not_allowlisted"

    # No DI parse, no upload.
    assert parser_inst.parse_invoice.await_count == 0
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0

    # One review-queue publish.
    sent_msg = sender_mock.send_messages.await_args.args[0]
    rev_payload = json.loads(_read_sb_body(sent_msg))
    assert rev_payload["reason"] == "sender_not_allowlisted"


@pytest.mark.asyncio
async def test_oversized_file_routes_to_review():
    huge = b"%PDF-1.4\n" + (b"x" * (2 * 1024 * 1024))

    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_MAX_FILE_BYTES": str(1024 * 1024)}), \
         patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory), \
         patch.object(http_trigger, "DocumentIntelligenceParser", return_value=parser_inst), \
         patch.object(http_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=huge,
            headers={
                "Content-Type": "application/pdf",
                "X-Bookbot-Filename": "big.pdf",
            },
        )
        resp = await http_trigger.main(req)

    assert resp.status_code == 200
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    payload = json.loads(body)
    assert payload["results"][0]["outcome"] == "review"
    assert payload["results"][0]["reason"] == "file_too_large"

    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0
    assert parser_inst.parse_invoice.await_count == 0


@pytest.mark.asyncio
async def test_dry_run_uploads_blob_but_skips_parse_and_publish():
    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_DRY_RUN": "true"}), \
         patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory), \
         patch.object(http_trigger, "DocumentIntelligenceParser", return_value=parser_inst), \
         patch.object(http_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=_pdf_bytes(),
            headers={
                "Content-Type": "application/pdf",
                "X-Bookbot-Filename": "dry.pdf",
            },
        )
        resp = await http_trigger.main(req)

    assert resp.status_code == 200
    body = resp.get_body() if hasattr(resp, "get_body") else resp._body
    payload = json.loads(body)
    assert payload["results"][0]["outcome"] == "dry_run"

    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 1
    assert parser_inst.parse_invoice.await_count == 0
    assert sender_mock.send_messages.await_count == 0


@pytest.mark.asyncio
async def test_attachment_count_cap_routes_to_review():
    """Multipart with > cap files → review queue, no per-file processing."""
    boundary = "----b"
    parts: list[bytes] = []
    # Build 5 small PDF parts; cap will be set to 2.
    for i in range(5):
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="f{i}.pdf"\r\n'
                "Content-Type: application/pdf\r\n\r\n"
            ).encode()
            + _pdf_bytes()
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)

    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    parser_inst = _parser_mock()

    with patch.dict(os.environ, {"BOOKBOT_INGEST_MAX_ATTACHMENTS_PER_MESSAGE": "2"}), \
         patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory), \
         patch.object(http_trigger, "DocumentIntelligenceParser", return_value=parser_inst), \
         patch.object(http_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        resp = await http_trigger.main(req)

    assert resp.status_code == 200
    body_resp = resp.get_body() if hasattr(resp, "get_body") else resp._body
    payload = json.loads(body_resp)
    assert payload["error"] == "too_many_attachments"
    assert payload["file_count"] == 5

    # No per-file parse / upload.
    assert parser_inst.parse_invoice.await_count == 0
    blob_client = container_mock.get_blob_client.return_value
    assert blob_client.upload_blob.await_count == 0
    # One review-queue publish.
    assert sender_mock.send_messages.await_count == 1


@pytest.mark.asyncio
async def test_multipart_happy_path():
    boundary = "----b"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="m.pdf"\r\n'
        "Content-Type: application/pdf\r\n\r\n"
    ).encode() + _pdf_bytes() + (
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="sender"\r\n\r\n'
        "ap@vendor.com\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="subject"\r\n\r\n'
        "Test subject\r\n"
        f"--{boundary}--\r\n"
    ).encode()

    blob_factory, container_mock = _build_blob_client_mock(exists=False)
    sb_factory, sender_mock = _build_service_bus_mock()
    cred = _build_credential_mock()
    parser_inst = _parser_mock()

    with patch.object(http_trigger, "DefaultAzureCredential", return_value=cred), \
         patch.object(http_trigger, "BlobServiceClient", blob_factory), \
         patch.object(http_trigger, "ServiceBusClient", sb_factory), \
         patch.object(http_trigger, "DocumentIntelligenceParser", return_value=parser_inst), \
         patch.object(http_trigger, "make_blob_counter", return_value=None):
        req = FakeHttpRequest(
            body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        resp = await http_trigger.main(req)

    assert resp.status_code == 200
    body_resp = resp.get_body() if hasattr(resp, "get_body") else resp._body
    payload = json.loads(body_resp)
    assert len(payload["results"]) == 1
    assert payload["results"][0]["outcome"] == "ingested"


@pytest.mark.asyncio
async def test_multipart_malformed_returns_400():
    req = FakeHttpRequest(
        body=b"not actually multipart",
        headers={"Content-Type": "multipart/form-data; boundary=xxx"},
    )
    resp = await http_trigger.main(req)
    assert resp.status_code == 400


# ── Pure helpers ──────────────────────────────────────────────────────────────


def test_looks_like_receipt_keyword():
    assert http_trigger._looks_like_receipt("Receipt_starbucks.jpg", "image/jpeg") is True
    assert http_trigger._looks_like_receipt("rcpt.jpg", "image/jpeg") is True


def test_looks_like_receipt_image_default():
    assert http_trigger._looks_like_receipt("photo.jpg", "image/jpeg") is True
    # Image whose name says invoice → not a receipt.
    assert http_trigger._looks_like_receipt("invoice_scan.jpg", "image/jpeg") is False


def test_looks_like_receipt_pdf_default():
    assert http_trigger._looks_like_receipt("Invoice_42.pdf", "application/pdf") is False


def test_guess_content_type_pdf():
    assert http_trigger._guess_content_type("foo.pdf") == "application/pdf"
    assert http_trigger._guess_content_type("foo.jpg") == "image/jpeg"
    assert http_trigger._guess_content_type("foo.jpeg") == "image/jpeg"
    assert http_trigger._guess_content_type("foo.png") == "image/png"
    assert http_trigger._guess_content_type("foo.tiff") == "image/tiff"
    assert http_trigger._guess_content_type("foo.tif") == "image/tiff"
    assert http_trigger._guess_content_type("foo.unknown") == "application/octet-stream"


def test_default_filename_uses_extension():
    assert http_trigger._default_filename("application/pdf").endswith(".pdf")
    assert http_trigger._default_filename("image/jpeg").endswith(".jpg")
    assert http_trigger._default_filename("image/png").endswith(".png")
    assert http_trigger._default_filename("image/tiff").endswith(".tiff")
    assert http_trigger._default_filename("application/x-weird").endswith(".bin")


def test_authorise_request_no_secret_returns_none():
    """When BOOKBOT_HTTP_INGEST_SHARED_SECRET is unset, _authorise_request returns None."""
    if "BOOKBOT_HTTP_INGEST_SHARED_SECRET" in os.environ:
        del os.environ["BOOKBOT_HTTP_INGEST_SHARED_SECRET"]
    req = FakeHttpRequest()
    assert http_trigger._authorise_request(req) is None


def test_authorise_request_correct_secret():
    with patch.dict(os.environ, {"BOOKBOT_HTTP_INGEST_SHARED_SECRET": "letmein"}):
        req = FakeHttpRequest(headers={"X-Bookbot-Ingest-Token": "letmein"})
        assert http_trigger._authorise_request(req) is None


def test_authorise_request_wrong_secret_returns_401():
    with patch.dict(os.environ, {"BOOKBOT_HTTP_INGEST_SHARED_SECRET": "letmein"}):
        req = FakeHttpRequest(headers={"X-Bookbot-Ingest-Token": "wrong"})
        resp = http_trigger._authorise_request(req)
        assert resp is not None
        assert resp.status_code == 401
