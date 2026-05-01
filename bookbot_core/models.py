"""
bookbot_core/models.py
Canonical data models shared across all BookBot services.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

# ── Enums ─────────────────────────────────────────────────────────────────────

class DocumentType(StrEnum):
    INVOICE = "invoice"
    BILL = "bill"
    RECEIPT = "receipt"
    EXPENSE = "expense"
    BANK_TRANSACTION = "bank_transaction"
    PAYMENT = "payment"
    DEPOSIT = "deposit"
    UNKNOWN = "unknown"


class QBOEntityType(StrEnum):
    INVOICE = "Invoice"
    BILL = "Bill"
    PAYMENT = "Payment"
    VENDOR_PAYMENT = "BillPayment"
    EXPENSE = "Purchase"
    DEPOSIT = "Deposit"
    CUSTOMER = "Customer"
    VENDOR = "Vendor"
    PRODUCT = "Item"
    PROJECT = "Project"
    JOURNAL_ENTRY = "JournalEntry"
    ACCOUNT = "Account"


class QBOAction(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    VOID = "void"
    DELETE = "delete"
    MATCH = "match"


class RoutingDecision(StrEnum):
    WRITE = "write"
    EXCEPTION = "exception"


class TaskStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    WRITTEN = "written"
    EXCEPTION = "exception"
    FAILED = "failed"
    DEAD_LETTERED = "dead_lettered"


class ExceptionResolution(StrEnum):
    APPROVED = "approved"
    CORRECTED = "corrected"
    REJECTED = "rejected"
    PENDING = "pending"


# ── Document models ───────────────────────────────────────────────────────────

class LineItem(BaseModel):
    description: str
    quantity: Decimal = Decimal("1")
    unit_price: Decimal
    total: Decimal
    account_hint: str | None = None
    product_hint: str | None = None
    project_hint: str | None = None


class NormalizedDocument(BaseModel):
    document_id: UUID = Field(default_factory=uuid4)
    source: str                      # "outlook" | "sharepoint" | "http" | "csv"
    document_type: DocumentType
    raw_blob_path: str               # Azure Blob path to original file
    parsed_blob_path: str | None = None
    vendor_hint: str | None = None
    customer_hint: str | None = None
    invoice_number: str | None = None
    document_date: date | None = None
    due_date: date | None = None
    total_amount: Decimal | None = None
    tax_amount: Decimal | None = None
    line_items: list[LineItem] = Field(default_factory=list)
    raw_text: str | None = None
    parse_confidence: float | None = None
    ingested_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] = Field(default_factory=dict)


class BankTransaction(BaseModel):
    transaction_id: UUID = Field(default_factory=uuid4)
    source_file: str
    transaction_date: date
    description: str
    amount: Decimal                  # positive = credit, negative = debit
    bank_reference: str | None = None
    account_hint: str | None = None


# ── Action plan (Claude output) ───────────────────────────────────────────────

class QBOActionPlan(BaseModel):
    """Structured output produced by Claude for a given document."""
    task_id: UUID
    action_type: QBOAction
    entity_type: QBOEntityType
    payload: dict[str, Any]          # QBO API-ready JSON payload
    confidence_score: float = Field(ge=0.0, le=1.0)
    reasoning: str
    amount: Decimal | None = None    # extracted for threshold checks
    related_entity_id: str | None = None  # e.g., existing customer/vendor ID
    requires_lookup: list[str] = Field(default_factory=list)


class RoutingResult(BaseModel):
    route: RoutingDecision
    reason: str
    override_applied: bool = False
    override_reason: str | None = None


# ── Task lifecycle ────────────────────────────────────────────────────────────

class BookBotTask(BaseModel):
    task_id: UUID = Field(default_factory=uuid4)
    document_id: UUID
    document: NormalizedDocument
    action_plan: QBOActionPlan | None = None
    routing: RoutingResult | None = None
    status: TaskStatus = TaskStatus.PENDING
    qbo_entity_id: str | None = None
    error_message: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    processed_at: datetime | None = None
    input_tokens_used: int = 0
    output_tokens_used: int = 0


# ── Memory ────────────────────────────────────────────────────────────────────

class MemoryExample(BaseModel):
    task_id: UUID
    task_description: str
    action_taken: str
    entity_type: QBOEntityType
    outcome_score: float
    confirmed_at: datetime | None = None
    similarity: float | None = None   # filled during retrieval
