"""
tests/unit/test_document_intelligence.py
Unit tests for DocumentIntelligenceParser: invoice/receipt parsing happy
paths, currency-shaped values, missing-field tolerance, empty results,
parse failures, and the _get_client fallback.
"""
from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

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

from bookbot_core.models import DocumentType  # noqa: E402

# ── Helpers / fakes ──────────────────────────────────────────────────────────


def _make_field(value):
    """Build a stand-in for an Azure Form Recognizer DocumentField."""
    f = MagicMock()
    f.value = value
    return f


def _make_currency_value(amount):
    """Mimic the CurrencyValue object that has an `.amount` attribute."""
    cv = MagicMock()
    cv.amount = amount
    return cv


def _make_doc(fields, confidence=0.95):
    doc = MagicMock()
    doc.fields = fields
    doc.confidence = confidence
    return doc


def _make_result(documents):
    result = MagicMock()
    result.documents = documents
    return result


def _make_poller(result):
    poller = MagicMock()
    poller.result = MagicMock(return_value=result)
    return poller


def _build_parser_with_client(client):
    """Construct a DocumentIntelligenceParser with a pre-built mock client."""
    # Patch _get_client so we never instantiate a real DocumentAnalysisClient.
    with patch(
        "bookbot_core.document_intelligence._get_client", return_value=client
    ):
        from bookbot_core.document_intelligence import DocumentIntelligenceParser
        return DocumentIntelligenceParser(endpoint="https://di.example")


# ── parse_invoice happy paths ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_parse_invoice_full_fields():
    fields = {
        "VendorName": _make_field("ACME Corp"),
        "CustomerName": _make_field("Globex"),
        "InvoiceId": _make_field("INV-001"),
        "InvoiceDate": _make_field("2026-04-01"),
        "DueDate": _make_field("2026-05-01"),
        "InvoiceTotal": _make_field(_make_currency_value(123.45)),
        "TotalTax": _make_field(_make_currency_value(10.0)),
        "Items": _make_field([
            MagicMock(value={
                "Description": _make_field("Widget"),
                "Quantity": _make_field(2),
                "UnitPrice": _make_field(_make_currency_value(50.0)),
                "Amount": _make_field(_make_currency_value(100.0)),
            }),
        ]),
    }
    doc = _make_doc(fields, confidence=0.99)
    result = _make_result([doc])
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(result)

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"%PDF-FAKE", source="outlook", raw_blob_path="raw/x.pdf")

    assert out.document_type == DocumentType.INVOICE
    assert out.source == "outlook"
    assert out.raw_blob_path == "raw/x.pdf"
    assert out.vendor_hint == "ACME Corp"
    assert out.customer_hint == "Globex"
    assert out.invoice_number == "INV-001"
    # NormalizedDocument types document_date / due_date as datetime.date,
    # so Pydantic coerces the YYYY-MM-DD strings into date objects.
    assert out.document_date == date(2026, 4, 1)
    assert out.due_date == date(2026, 5, 1)
    assert out.total_amount == Decimal("123.45")
    assert out.tax_amount == Decimal("10.0")
    assert out.parse_confidence == 0.99
    assert len(out.line_items) == 1
    li = out.line_items[0]
    assert li.description == "Widget"
    assert li.quantity == Decimal("2")
    assert li.unit_price == Decimal("50.0")
    assert li.total == Decimal("100.0")

    # First positional arg is the model id.
    assert client.begin_analyze_document.call_args.args[0] == "prebuilt-invoice"


@pytest.mark.asyncio
async def test_parse_invoice_with_plain_decimal_values():
    """Some invoice totals come back as raw numbers, not currency objects."""
    fields = {
        "VendorName": _make_field("Plain Vendor"),
        "InvoiceTotal": _make_field(99.99),  # no .amount attribute
        "TotalTax": _make_field(5.5),
    }
    doc = _make_doc(fields)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"FAKE", source="http", raw_blob_path="r/y.pdf")

    assert out.total_amount == Decimal("99.99")
    assert out.tax_amount == Decimal("5.5")


@pytest.mark.asyncio
async def test_parse_invoice_missing_optional_fields():
    """When no fields are present, optionals are None / empty list."""
    doc = _make_doc(fields={}, confidence=0.5)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"FAKE", source="csv", raw_blob_path="r/z.pdf")

    assert out.vendor_hint is None
    assert out.customer_hint is None
    assert out.invoice_number is None
    assert out.document_date is None
    assert out.due_date is None
    assert out.total_amount is None
    assert out.tax_amount is None
    assert out.line_items == []
    assert out.parse_confidence == 0.5


@pytest.mark.asyncio
async def test_parse_invoice_fields_attribute_none():
    """If doc.fields is None the helpers must not crash."""
    doc = MagicMock()
    doc.fields = None
    doc.confidence = 0.7
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"FAKE", source="x", raw_blob_path="b")

    assert out.vendor_hint is None
    assert out.line_items == []


@pytest.mark.asyncio
async def test_parse_invoice_decimal_conversion_failure_returns_none():
    """If Decimal(...) raises (e.g. value=object()) we get None back, not a crash."""
    bad_currency = MagicMock()
    bad_currency.amount = object()  # str(object()) -> 'object at ...' -> InvalidOperation
    fields = {
        "InvoiceTotal": _make_field(bad_currency),
    }
    doc = _make_doc(fields)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"FAKE", source="x", raw_blob_path="b")

    assert out.total_amount is None


@pytest.mark.asyncio
async def test_parse_invoice_value_is_none_returns_none_decimal():
    """A field whose .value is None should yield None, not raise."""
    null_field = MagicMock()
    null_field.value = None
    fields = {"InvoiceTotal": null_field}
    doc = _make_doc(fields)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"FAKE", source="x", raw_blob_path="b")

    assert out.total_amount is None


@pytest.mark.asyncio
async def test_parse_invoice_line_item_fallbacks():
    """Line items missing all sub-fields should fall back to defaults."""
    items_field = _make_field([MagicMock(value={})])  # empty item dict
    fields = {"Items": items_field}
    doc = _make_doc(fields)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"FAKE", source="x", raw_blob_path="b")

    assert len(out.line_items) == 1
    li = out.line_items[0]
    assert li.description == "See document"
    assert li.quantity == Decimal("1")
    assert li.unit_price == Decimal("0")
    assert li.total == Decimal("0")


@pytest.mark.asyncio
async def test_parse_invoice_line_item_with_none_value_attribute():
    """An Items entry whose .value is None falls back to {} for sub-field lookup."""
    item = MagicMock()
    item.value = None
    items_field = _make_field([item])
    fields = {"Items": items_field}
    doc = _make_doc(fields)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"FAKE", source="x", raw_blob_path="b")

    assert len(out.line_items) == 1
    assert out.line_items[0].description == "See document"


@pytest.mark.asyncio
async def test_parse_invoice_items_field_value_falsy_skipped():
    """When Items.value is an empty list, no line items are produced."""
    fields = {"Items": _make_field([])}
    doc = _make_doc(fields)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"FAKE", source="x", raw_blob_path="b")

    assert out.line_items == []


@pytest.mark.asyncio
async def test_parse_invoice_no_documents_returns_empty():
    """When DI returns no documents, an empty NormalizedDocument is produced."""
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_invoice(b"FAKE", source="outlook", raw_blob_path="raw/empty.pdf")

    assert out.document_type == DocumentType.INVOICE
    assert out.source == "outlook"
    assert out.raw_blob_path == "raw/empty.pdf"
    assert out.parse_confidence == 0.0
    assert out.vendor_hint is None
    assert out.line_items == []


@pytest.mark.asyncio
async def test_parse_invoice_propagates_analyze_failure():
    """If begin_analyze_document raises, the error should bubble up."""
    client = MagicMock()
    client.begin_analyze_document.side_effect = RuntimeError("DI down")

    parser = _build_parser_with_client(client)

    with pytest.raises(RuntimeError, match="DI down"):
        await parser.parse_invoice(b"FAKE", source="x", raw_blob_path="b")


@pytest.mark.asyncio
async def test_parse_invoice_propagates_poller_failure():
    """If poller.result() raises, the error should bubble up."""
    poller = MagicMock()
    poller.result.side_effect = RuntimeError("polling failed")
    client = MagicMock()
    client.begin_analyze_document.return_value = poller

    parser = _build_parser_with_client(client)

    with pytest.raises(RuntimeError, match="polling failed"):
        await parser.parse_invoice(b"FAKE", source="x", raw_blob_path="b")


# ── parse_receipt ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_parse_receipt_full_fields():
    fields = {
        "MerchantName": _make_field("Coffee Co"),
        "Total": _make_field(_make_currency_value(12.34)),
        "TotalTax": _make_field(_make_currency_value(1.0)),
        "TransactionDate": _make_field("2026-04-15"),
    }
    doc = _make_doc(fields, confidence=0.88)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_receipt(b"FAKE", source="outlook", raw_blob_path="r/r.jpg")

    assert out.document_type == DocumentType.RECEIPT
    assert out.vendor_hint == "Coffee Co"
    assert out.total_amount == Decimal("12.34")
    assert out.tax_amount == Decimal("1.0")
    # See note in test_parse_invoice_full_fields — string is coerced to date.
    assert out.document_date == date(2026, 4, 15)
    assert out.parse_confidence == 0.88
    assert client.begin_analyze_document.call_args.args[0] == "prebuilt-receipt"


@pytest.mark.asyncio
async def test_parse_receipt_with_plain_numbers():
    fields = {
        "MerchantName": _make_field("Diner"),
        "Total": _make_field(7.5),
        "TotalTax": _make_field(0.5),
        "TransactionDate": _make_field("2026-04-20"),
    }
    doc = _make_doc(fields)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_receipt(b"FAKE", source="outlook", raw_blob_path="r/r.jpg")

    assert out.total_amount == Decimal("7.5")
    assert out.tax_amount == Decimal("0.5")


@pytest.mark.asyncio
async def test_parse_receipt_missing_fields():
    doc = _make_doc(fields={}, confidence=0.4)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_receipt(b"FAKE", source="x", raw_blob_path="r/x.jpg")

    assert out.vendor_hint is None
    assert out.total_amount is None
    assert out.tax_amount is None
    assert out.document_date is None
    assert out.parse_confidence == 0.4


@pytest.mark.asyncio
async def test_parse_receipt_fields_none():
    doc = MagicMock()
    doc.fields = None
    doc.confidence = 0.3
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_receipt(b"FAKE", source="x", raw_blob_path="r/x.jpg")

    assert out.vendor_hint is None
    assert out.total_amount is None


@pytest.mark.asyncio
async def test_parse_receipt_no_documents_returns_empty():
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_receipt(b"FAKE", source="outlook", raw_blob_path="r/empty.jpg")

    assert out.document_type == DocumentType.RECEIPT
    assert out.parse_confidence == 0.0
    assert out.vendor_hint is None


@pytest.mark.asyncio
async def test_parse_receipt_propagates_failure():
    client = MagicMock()
    client.begin_analyze_document.side_effect = ValueError("bad receipt")

    parser = _build_parser_with_client(client)

    with pytest.raises(ValueError, match="bad receipt"):
        await parser.parse_receipt(b"FAKE", source="x", raw_blob_path="b")


@pytest.mark.asyncio
async def test_parse_receipt_decimal_conversion_failure_returns_none():
    bad = MagicMock()
    bad.amount = object()
    fields = {"Total": _make_field(bad)}
    doc = _make_doc(fields)
    client = MagicMock()
    client.begin_analyze_document.return_value = _make_poller(_make_result([doc]))

    parser = _build_parser_with_client(client)
    out = await parser.parse_receipt(b"FAKE", source="x", raw_blob_path="b")

    assert out.total_amount is None


# ── _empty_document ──────────────────────────────────────────────────────────


def test_empty_document_helper_for_invoice():
    client = MagicMock()
    parser = _build_parser_with_client(client)
    out = parser._empty_document("outlook", "raw/x.pdf", DocumentType.INVOICE)

    assert out.source == "outlook"
    assert out.raw_blob_path == "raw/x.pdf"
    assert out.document_type == DocumentType.INVOICE
    assert out.parse_confidence == 0.0


def test_empty_document_helper_for_receipt():
    client = MagicMock()
    parser = _build_parser_with_client(client)
    out = parser._empty_document("sharepoint", "raw/y.jpg", DocumentType.RECEIPT)

    assert out.document_type == DocumentType.RECEIPT
    assert out.parse_confidence == 0.0


# ── _get_client ──────────────────────────────────────────────────────────────


def test_get_client_uses_default_credential_in_happy_path():
    """_get_client should construct a DocumentAnalysisClient with managed identity."""
    fake_client = MagicMock()
    with patch(
        "bookbot_core.document_intelligence.DefaultAzureCredential",
        return_value=MagicMock(),
    ), patch(
        "bookbot_core.document_intelligence.DocumentAnalysisClient",
        return_value=fake_client,
    ) as mock_dac:
        from bookbot_core.document_intelligence import _get_client
        client = _get_client("https://di.example/")

    assert client is fake_client
    assert mock_dac.called


def test_get_client_falls_back_to_key_credential_on_exception():
    """If DefaultAzureCredential / first DocumentAnalysisClient fails, key fallback used."""
    fake_fallback = MagicMock()

    # First DocumentAnalysisClient call raises; second succeeds.
    call_count = {"n": 0}

    def _dac(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("MI not available")
        return fake_fallback

    with patch(
        "bookbot_core.document_intelligence.DefaultAzureCredential",
        return_value=MagicMock(),
    ), patch(
        "bookbot_core.document_intelligence.DocumentAnalysisClient",
        side_effect=_dac,
    ), patch.dict(os.environ, {"AZURE_FORM_RECOGNIZER_KEY": "fake-key"}):
        from bookbot_core.document_intelligence import _get_client
        client = _get_client("https://di.example/")

    assert client is fake_fallback
    assert call_count["n"] == 2


def test_get_client_fallback_with_missing_key_uses_empty_string():
    """When AZURE_FORM_RECOGNIZER_KEY is unset, the fallback still constructs."""
    fake_fallback = MagicMock()

    def _dac_first_fails(*args, **kwargs):
        if not getattr(_dac_first_fails, "called", False):
            _dac_first_fails.called = True
            raise RuntimeError("no MI")
        return fake_fallback

    # Ensure key is absent.
    env = {k: v for k, v in os.environ.items() if k != "AZURE_FORM_RECOGNIZER_KEY"}
    with patch.dict(os.environ, env, clear=True), patch(
        "bookbot_core.document_intelligence.DefaultAzureCredential",
        return_value=MagicMock(),
    ), patch(
        "bookbot_core.document_intelligence.DocumentAnalysisClient",
        side_effect=_dac_first_fails,
    ):
        from bookbot_core.document_intelligence import _get_client
        client = _get_client("https://di.example/")

    assert client is fake_fallback


# ── compute_file_hash ────────────────────────────────────────────────────────


def test_compute_file_hash_deterministic():
    from bookbot_core.document_intelligence import compute_file_hash

    h1 = compute_file_hash(b"hello world")
    h2 = compute_file_hash(b"hello world")
    assert h1 == h2
    # SHA-256 hex digest is 64 chars.
    assert len(h1) == 64


def test_compute_file_hash_changes_with_content():
    from bookbot_core.document_intelligence import compute_file_hash

    assert compute_file_hash(b"a") != compute_file_hash(b"b")


def test_compute_file_hash_empty_input():
    from bookbot_core.document_intelligence import compute_file_hash

    # Known SHA-256 of empty bytes
    expected = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    assert compute_file_hash(b"") == expected
