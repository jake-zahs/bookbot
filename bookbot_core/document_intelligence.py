"""
bookbot_core/document_intelligence.py
Azure Document Intelligence (Form Recognizer) wrapper.
Supports prebuilt-invoice and prebuilt-receipt models.
Returns normalised InvoiceDocument / ReceiptDocument dataclasses.
"""
from __future__ import annotations

import hashlib
from decimal import Decimal

import os

from azure.ai.formrecognizer import DocumentAnalysisClient
from azure.core.credentials import AzureKeyCredential
from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

from bookbot_core.logging import get_logger
from bookbot_core.models import DocumentType, LineItem, NormalizedDocument

logger = get_logger(__name__)

# Azure Document Intelligence endpoint is read from env/config
_DI_ENDPOINT_ENV = "AZURE_FORM_RECOGNIZER_ENDPOINT"


def _get_credential():
    """Get credential targeting UAMI when AZURE_CLIENT_ID is set.
    Uses ManagedIdentityCredential directly (not DefaultAzureCredential chain)
    because DefaultAzureCredential is unreliable in Container Apps."""
    client_id = os.getenv("AZURE_CLIENT_ID")
    if client_id:
        return ManagedIdentityCredential(client_id=client_id)
    return DefaultAzureCredential()


def _get_client(endpoint: str) -> DocumentAnalysisClient:
    """Use Managed Identity in production; fallback to key credential for local dev."""
    try:
        credential = _get_credential()
        return DocumentAnalysisClient(endpoint=endpoint, credential=credential)
    except Exception:
        key = os.getenv("AZURE_FORM_RECOGNIZER_KEY", "")
        return DocumentAnalysisClient(
            endpoint=endpoint, credential=AzureKeyCredential(key)
        )


class DocumentIntelligenceParser:
    def __init__(self, endpoint: str) -> None:
        self._client = _get_client(endpoint)

    async def parse_invoice(
        self,
        file_content: bytes,
        source: str,
        raw_blob_path: str,
    ) -> NormalizedDocument:
        """Parse a PDF/image invoice using prebuilt-invoice model."""
        logger.info("parsing_invoice", source=source, blob=raw_blob_path)
        try:
            poller = self._client.begin_analyze_document(
                "prebuilt-invoice", document=file_content
            )
            result = poller.result()
        except Exception as exc:
            logger.error("document_intelligence_failed", error=str(exc), source=source)
            raise

        if not result.documents:
            logger.warning("no_documents_extracted", source=source)
            return self._empty_document(source, raw_blob_path, DocumentType.INVOICE)

        doc = result.documents[0]
        fields = doc.fields or {}

        def _get_str(name: str) -> str | None:
            f = fields.get(name)
            return f.value if f else None

        def _get_decimal(name: str) -> Decimal | None:
            f = fields.get(name)
            if f and f.value is not None:
                try:
                    return Decimal(str(f.value.amount if hasattr(f.value, "amount") else f.value))
                except Exception:
                    return None
            return None

        def _get_date(name: str):
            f = fields.get(name)
            return f.value if f else None

        # Extract line items
        line_items: list[LineItem] = []
        items_field = fields.get("Items")
        if items_field and items_field.value:
            for item in items_field.value:
                item_fields = item.value or {}
                desc_f = item_fields.get("Description")
                qty_f = item_fields.get("Quantity")
                price_f = item_fields.get("UnitPrice")
                total_f = item_fields.get("Amount")
                line_items.append(LineItem(
                    description=desc_f.value if desc_f else "See document",
                    quantity=Decimal(str(qty_f.value)) if qty_f and qty_f.value else Decimal("1"),
                    unit_price=(
                        Decimal(str(price_f.value.amount if hasattr(price_f.value, "amount") else price_f.value))
                        if price_f and price_f.value else Decimal("0")
                    ),
                    total=(
                        Decimal(str(total_f.value.amount if hasattr(total_f.value, "amount") else total_f.value))
                        if total_f and total_f.value else Decimal("0")
                    ),
                ))

        return NormalizedDocument(
            source=source,
            document_type=DocumentType.INVOICE,
            raw_blob_path=raw_blob_path,
            vendor_hint=_get_str("VendorName"),
            customer_hint=_get_str("CustomerName"),
            invoice_number=_get_str("InvoiceId"),
            document_date=_get_date("InvoiceDate"),
            due_date=_get_date("DueDate"),
            total_amount=_get_decimal("InvoiceTotal"),
            tax_amount=_get_decimal("TotalTax"),
            line_items=line_items,
            parse_confidence=doc.confidence,
        )

    async def parse_receipt(
        self,
        file_content: bytes,
        source: str,
        raw_blob_path: str,
    ) -> NormalizedDocument:
        """Parse a receipt using prebuilt-receipt model."""
        logger.info("parsing_receipt", source=source)
        try:
            poller = self._client.begin_analyze_document(
                "prebuilt-receipt", document=file_content
            )
            result = poller.result()
        except Exception as exc:
            logger.error("receipt_parse_failed", error=str(exc))
            raise

        if not result.documents:
            return self._empty_document(source, raw_blob_path, DocumentType.RECEIPT)

        doc = result.documents[0]
        fields = doc.fields or {}

        def _get_decimal(name: str) -> Decimal | None:
            f = fields.get(name)
            if f and f.value is not None:
                try:
                    return Decimal(str(f.value.amount if hasattr(f.value, "amount") else f.value))
                except Exception:
                    return None
            return None

        vendor_name_f = fields.get("MerchantName")
        date_f = fields.get("TransactionDate")

        return NormalizedDocument(
            source=source,
            document_type=DocumentType.RECEIPT,
            raw_blob_path=raw_blob_path,
            vendor_hint=vendor_name_f.value if vendor_name_f else None,
            document_date=date_f.value if date_f else None,
            total_amount=_get_decimal("Total"),
            tax_amount=_get_decimal("TotalTax"),
            parse_confidence=doc.confidence,
        )

    def _empty_document(
        self, source: str, blob_path: str, doc_type: DocumentType
    ) -> NormalizedDocument:
        return NormalizedDocument(
            source=source,
            document_type=doc_type,
            raw_blob_path=blob_path,
            parse_confidence=0.0,
        )


def compute_file_hash(content: bytes) -> str:
    """SHA-256 hash for idempotency checks."""
    return hashlib.sha256(content).hexdigest()
