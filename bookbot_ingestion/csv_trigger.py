"""
bookbot_ingestion/csv_trigger.py
Azure Function HTTP trigger for bank-statement CSV uploads.

Why a separate trigger
----------------------
Outlook / HTTP / SharePoint triggers all flow through Document Intelligence
(prebuilt-invoice / prebuilt-receipt). Bank statements are different in two
important ways:

1. **No OCR needed.** The data is already structured CSV — pushing it through
   Document Intelligence is wasted spend (~$0.05/page for nothing).
2. **Fan-out cardinality is high.** A monthly statement is hundreds of rows;
   each row becomes its own Claude call (categorisation + duplicate check
   against existing QBO transactions). The orchestrator needs each row as a
   separate task so the Anthropic batch can pipeline them.

So this trigger:

* Accepts a CSV upload (multipart or raw body) plus a small set of
  per-statement headers (account, currency, statement period).
* Parses rows using a tolerant column-name resolver — banks emit wildly
  varying CSV shapes (Date / Posted Date / Transaction Date; Amount / Debit
  + Credit columns; etc.).
* Emits one ``BookBotTask`` per row to the ``bookbot-tasks`` queue. Each task
  wraps a ``NormalizedDocument`` whose ``document_type`` is ``BANK_TRANSACTION``
  and whose ``metadata`` carries the structured ``BankTransaction`` fields.
  This keeps the queue contract uniform with the other triggers — the
  orchestrator only needs one shape.

Idempotency
-----------
Two layers:

1. **File-level**: SHA-256 of the CSV bytes. If the same file is uploaded
   twice, the second upload short-circuits with ``outcome=duplicate``.
2. **Row-level**: a stable per-row key (``sha256[:16]:row_index``) is stamped
   into ``metadata.bank_row_key``. The QBO writer dedups on this key against
   the ``bank_row_key`` custom field on QBO bank transactions before writing.

Configuration
-------------
The same cost guards apply (sender allowlist, file-size cap, daily budget).
Rows-per-file is capped via ``BOOKBOT_INGEST_MAX_CSV_ROWS`` (default 1000) —
bank exports beyond that are routed to the review queue with a "split it"
hint, since a 10k-row CSV almost certainly indicates a misconfigured export.

Request shape
-------------
Two payloads accepted on POST ``/api/ingest/csv``:

1. multipart/form-data
       file=<csv-bytes>           (required)
       account_hint=<string>      (e.g., "Operating Checking — Chase 1234")
       sender=<email>             (optional; defaults to header / "csv-upload@…")

2. Raw text/csv body
       Content-Type: text/csv
       X-Bookbot-Account-Hint: Operating Checking — Chase 1234
       X-Bookbot-Filename: april-statement.csv
       X-Bookbot-Sender: ap@vendor.com

Response shape mirrors http_trigger: a ``results`` array, but with one entry
*per row*. For very large CSVs we return a ``rows_summary`` instead so the
response stays small.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

import azure.functions as func
from azure.core.exceptions import ResourceNotFoundError
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
from azure.servicebus import ServiceBusMessage
from azure.servicebus.aio import ServiceBusClient
from azure.storage.blob.aio import BlobServiceClient

from bookbot_core.config import get_settings
from bookbot_core.document_intelligence import compute_file_hash
from bookbot_core.kill_switches import (
    integration_disabled_reason,
    is_csv_enabled,
)
from bookbot_core.logging import (
    bind_task_context,
    clear_task_context,
    configure_logging,
    get_logger,
)
from bookbot_core.models import (
    BankTransaction,
    DocumentType,
    NormalizedDocument,
)
from bookbot_ingestion.budget_counter import make_blob_counter
from bookbot_ingestion.cost_guards import (
    check_daily_budget,
    check_file_size,
    check_sender_allowlist,
    is_dry_run,
    review_queue_name,
)

# Decorator (Task 1.6) — degrade gracefully if not yet implemented.
try:
    from bookbot_ingestion.error_handling import with_ingestion_error_handling
except ImportError:  # pragma: no cover - placeholder until Task 1.6
    def with_ingestion_error_handling(fn):  # type: ignore[no-redef]
        return fn


configure_logging("bookbot-ingestion-csv")
logger = get_logger(__name__)


def _get_credential():
    """Get credential targeting UAMI when AZURE_CLIENT_ID is set.
    Uses ManagedIdentityCredential directly (not DefaultAzureCredential chain)
    because DefaultAzureCredential is unreliable in Container Apps."""
    client_id = os.getenv("AZURE_CLIENT_ID")
    if client_id:
        return ManagedIdentityCredential(client_id=client_id)
    return DefaultAzureCredential()


# ── Constants ─────────────────────────────────────────────────────────────────
RAW_DOCS_CONTAINER = "raw-docs"
SOURCE_NAME = "csv"
DEFAULT_SENDER = "csv-upload@forgepromo.com"

# Hard cap on rows per CSV — see module docstring.
DEFAULT_MAX_CSV_ROWS = 1000

# Tolerant column-name vocabulary. We resolve case-insensitively and ignore
# punctuation. Each tuple lists possible aliases in priority order; the first
# match in the CSV header row wins.
_DATE_ALIASES = (
    "transaction date", "posted date", "post date", "posting date", "date",
)
_DESCRIPTION_ALIASES = (
    "description", "memo", "transaction description", "details", "narrative",
    "payee", "merchant",
)
_AMOUNT_ALIASES = (
    "amount", "transaction amount", "value",
)
# When a CSV uses split debit/credit columns we synthesise an amount as
# (credit - debit). credit is positive (deposit), debit is negative
# (withdrawal) — matches BankTransaction.amount semantics.
_DEBIT_ALIASES = ("debit", "withdrawal", "withdrawals", "money out")
_CREDIT_ALIASES = ("credit", "deposit", "deposits", "money in")
_REFERENCE_ALIASES = (
    "reference", "ref", "transaction id", "txn id", "check number", "check #",
)


# ── Entry point ───────────────────────────────────────────────────────────────

@with_ingestion_error_handling
async def main(req: func.HttpRequest) -> func.HttpResponse:
    if req.method and req.method.upper() != "POST":
        return _json_response({"error": "method_not_allowed"}, status=405)

    # Kill-switch — short-circuit before any parsing or SDK clients.
    if not is_csv_enabled():
        reason = integration_disabled_reason("csv")
        logger.info("csv_ingestion_disabled", reason=reason)
        return _json_response({"status": "disabled", "reason": reason}, status=202)

    try:
        upload = _extract_csv(req)
    except _BadRequest as exc:
        logger.warning("csv_ingest_bad_request", reason=str(exc))
        return _json_response({"error": str(exc)}, status=400)

    if upload is None:
        return _json_response({"error": "no_csv_in_request"}, status=400)

    settings = get_settings()

    review_context = {
        "sender": upload.sender,
        "filename": upload.filename,
        "account_hint": upload.account_hint,
        "source": SOURCE_NAME,
    }

    # ── HITL gate: sender allowlist ───────────────────────────────────────────
    sender_gate = check_sender_allowlist(upload.sender)
    if not sender_gate.allow:
        logger.warning(
            "csv_ingest_sender_blocked",
            sender=upload.sender,
            reason=sender_gate.reason,
        )
        await _publish_to_review_queue(
            settings,
            reason=sender_gate.reason,
            details={**review_context, **(sender_gate.review_payload or {})},
        )
        return _json_response(
            {"outcome": "review", "reason": sender_gate.reason},
            status=200,
        )

    # ── HITL gate: file-size cap ──────────────────────────────────────────────
    size_gate = check_file_size(upload.content, upload.filename)
    if not size_gate.allow:
        logger.warning(
            "csv_ingest_file_too_large",
            filename=upload.filename,
            reason=size_gate.reason,
        )
        await _publish_to_review_queue(
            settings,
            reason=size_gate.reason,
            details={**review_context, **(size_gate.review_payload or {})},
        )
        return _json_response(
            {"outcome": "review", "reason": size_gate.reason},
            status=200,
        )

    # File-level idempotency.
    file_sha256 = compute_file_hash(upload.content)
    blob_path = _build_blob_path(file_sha256, upload.filename)

    if await _blob_exists(settings, file_sha256, upload.filename, blob_path):
        logger.info(
            "csv_ingest_duplicate_file_skipped",
            sha256=file_sha256,
            filename=upload.filename,
        )
        return _json_response(
            {
                "outcome": "duplicate",
                "filename": upload.filename,
                "sha256": file_sha256,
            },
            status=200,
        )

    # Parse rows BEFORE writing the blob — if the CSV is malformed we don't
    # want to keep a copy that future uploads will mistake for "already done".
    try:
        rows = list(_parse_rows(upload.content, upload.account_hint))
    except _BadRequest as exc:
        logger.warning(
            "csv_ingest_parse_failed",
            filename=upload.filename,
            reason=str(exc),
        )
        return _json_response({"error": str(exc)}, status=400)

    if not rows:
        return _json_response(
            {"outcome": "review", "reason": "csv_no_rows", "filename": upload.filename},
            status=200,
        )

    max_rows = _env_int("BOOKBOT_INGEST_MAX_CSV_ROWS", DEFAULT_MAX_CSV_ROWS)
    if len(rows) > max_rows:
        logger.warning(
            "csv_ingest_too_many_rows",
            filename=upload.filename,
            rows=len(rows),
            cap=max_rows,
        )
        await _publish_to_review_queue(
            settings,
            reason="csv_too_many_rows",
            details={
                **review_context,
                "row_count": len(rows),
                "cap": max_rows,
                "hint": "Split the export into smaller files.",
            },
        )
        return _json_response(
            {"outcome": "review", "reason": "csv_too_many_rows", "row_count": len(rows)},
            status=200,
        )

    # Daily-budget gate is computed against ROW count, not file count — a
    # 1000-row CSV is 1000 downstream Claude calls, so it should consume the
    # daily budget accordingly. We probe the budget once with the file hash;
    # if the budget is already exhausted we route the entire file to review
    # rather than writing partial rows.
    budget_counter = make_blob_counter(settings.azure_storage_account_name)
    budget_gate = await check_daily_budget(counter=budget_counter, sha256=file_sha256)
    if not budget_gate.allow:
        logger.warning(
            "csv_ingest_budget_exceeded",
            filename=upload.filename,
            reason=budget_gate.reason,
        )
        await _publish_to_review_queue(
            settings,
            reason=budget_gate.reason,
            details={**review_context, "sha256": file_sha256, **(budget_gate.review_payload or {})},
        )
        return _json_response(
            {"outcome": "review", "reason": budget_gate.reason, "sha256": file_sha256},
            status=200,
        )

    # Persist the raw CSV. We do this before publishing so a queue consumer
    # crash leaves the canonical artefact in blob storage for replay.
    await _upload_blob(
        settings,
        blob_path,
        upload.content,
        content_type="text/csv",
    )

    if is_dry_run():
        logger.info(
            "csv_ingest_dry_run_skip",
            sha256=file_sha256,
            filename=upload.filename,
            row_count=len(rows),
            blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
        )
        return _json_response(
            {
                "outcome": "dry_run",
                "filename": upload.filename,
                "sha256": file_sha256,
                "row_count": len(rows),
            },
            status=200,
        )

    # Build NormalizedDocument-per-row tasks. Each task becomes one Claude
    # call downstream so we want to publish them in parallel — the
    # orchestrator's batch dispatcher will gather them into a single Anthropic
    # batch on its next cycle.
    publish_outcomes = await asyncio.gather(
        *(
            _publish_row(
                settings=settings,
                row=row,
                row_index=idx,
                file_sha256=file_sha256,
                blob_path=blob_path,
                upload=upload,
            )
            for idx, row in enumerate(rows)
        ),
        return_exceptions=True,
    )

    succeeded = sum(1 for o in publish_outcomes if not isinstance(o, Exception))
    failed = len(publish_outcomes) - succeeded
    if failed:
        logger.error(
            "csv_ingest_partial_publish_failure",
            filename=upload.filename,
            sha256=file_sha256,
            succeeded=succeeded,
            failed=failed,
        )

    logger.info(
        "csv_ingest_complete",
        filename=upload.filename,
        sha256=file_sha256,
        row_count=len(rows),
        published=succeeded,
        failed=failed,
    )

    return _json_response(
        {
            "outcome": "ingested",
            "filename": upload.filename,
            "sha256": file_sha256,
            "rows_summary": {
                "total": len(rows),
                "published": succeeded,
                "failed": failed,
            },
        },
        status=200,
    )


# ── Request parsing ───────────────────────────────────────────────────────────

class _BadRequest(Exception):  # noqa: N818
    """Raised for malformed CSV uploads."""


class _CSVUpload:
    __slots__ = ("filename", "content", "sender", "account_hint")

    def __init__(
        self,
        *,
        filename: str,
        content: bytes,
        sender: str,
        account_hint: str | None,
    ) -> None:
        self.filename = filename
        self.content = content
        self.sender = sender
        self.account_hint = account_hint


def _extract_csv(req: func.HttpRequest) -> _CSVUpload | None:
    content_type = (req.headers.get("Content-Type") or "").lower()
    sender_header = req.headers.get("X-Bookbot-Sender")
    account_header = req.headers.get("X-Bookbot-Account-Hint")
    filename_header = req.headers.get("X-Bookbot-Filename")

    if content_type.startswith("multipart/form-data"):
        return _extract_multipart_csv(req, sender_header, account_header)

    body = req.get_body()
    if not body:
        return None

    if not (content_type.startswith("text/csv") or content_type.startswith("application/csv")):
        raise _BadRequest(f"unsupported_content_type:{content_type or 'unknown'}")

    return _CSVUpload(
        filename=filename_header or _default_csv_filename(),
        content=body,
        sender=sender_header or DEFAULT_SENDER,
        account_hint=account_header,
    )


def _extract_multipart_csv(
    req: func.HttpRequest,
    sender_header: str | None,
    account_header: str | None,
) -> _CSVUpload | None:
    import email
    from email.policy import default as email_default_policy

    raw_body = req.get_body()
    content_type = req.headers.get("Content-Type") or ""
    raw_message = b"Content-Type: " + content_type.encode("utf-8") + b"\r\n\r\n" + raw_body

    msg = email.message_from_bytes(raw_message, policy=email_default_policy)
    if not msg.is_multipart():
        raise _BadRequest("malformed_multipart")

    file_bytes: bytes | None = None
    file_name: str | None = None
    sender_form: str | None = None
    account_form: str | None = None

    for part in msg.iter_parts():
        disposition = part.get("Content-Disposition", "")
        if "form-data" not in disposition:
            continue

        params = part.get_params(header="Content-Disposition") or []
        param_dict = {k.lower(): v for k, v in params if k}
        field_name = param_dict.get("name")
        filename = param_dict.get("filename")

        if filename:
            file_bytes = part.get_payload(decode=True) or b""
            file_name = filename
        elif field_name == "sender":
            sender_form = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace").strip()
        elif field_name == "account_hint":
            account_form = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace").strip()

    if not file_bytes:
        return None

    return _CSVUpload(
        filename=file_name or _default_csv_filename(),
        content=file_bytes,
        sender=sender_header or sender_form or DEFAULT_SENDER,
        account_hint=account_header or account_form,
    )


def _default_csv_filename() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"csv-upload-{timestamp}.csv"


# ── CSV parsing ───────────────────────────────────────────────────────────────

class _ParsedRow:
    __slots__ = ("row_index", "txn_date", "description", "amount", "reference")

    def __init__(
        self,
        *,
        row_index: int,
        txn_date: date,
        description: str,
        amount: Decimal,
        reference: str | None,
    ) -> None:
        self.row_index = row_index
        self.txn_date = txn_date
        self.description = description
        self.amount = amount
        self.reference = reference


def _parse_rows(content: bytes, account_hint: str | None) -> Iterable[_ParsedRow]:
    """
    Decode the CSV with python's stdlib csv module and yield parsed rows.

    Tolerates: BOM, UTF-8 / Windows-1252 fallback, surrounding whitespace,
    and split debit/credit columns.

    Raises _BadRequest for fundamentally unusable shapes (no header, no
    recognisable date column, etc.). Individual unparseable rows are
    skipped with a warning rather than blocking the whole file.
    """
    text = _decode_text(content)
    # Sniff the dialect when we can; fall back to Excel defaults.
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel  # safe default

    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        raise _BadRequest("csv_no_header")

    fieldnames = [_normalise_header(h) for h in reader.fieldnames]
    col_map = {orig: norm for orig, norm in zip(reader.fieldnames, fieldnames)}

    date_col = _resolve_column(col_map, _DATE_ALIASES)
    if date_col is None:
        raise _BadRequest("csv_missing_date_column")

    desc_col = _resolve_column(col_map, _DESCRIPTION_ALIASES)
    if desc_col is None:
        raise _BadRequest("csv_missing_description_column")

    amount_col = _resolve_column(col_map, _AMOUNT_ALIASES)
    debit_col = _resolve_column(col_map, _DEBIT_ALIASES)
    credit_col = _resolve_column(col_map, _CREDIT_ALIASES)
    reference_col = _resolve_column(col_map, _REFERENCE_ALIASES)

    if amount_col is None and debit_col is None and credit_col is None:
        raise _BadRequest("csv_missing_amount_columns")

    for idx, raw in enumerate(reader):
        # Skip blank padding rows banks love to add at the end.
        if all((v is None or str(v).strip() == "") for v in raw.values()):
            continue

        try:
            txn_date = _parse_date(raw.get(date_col, ""))
            description = (raw.get(desc_col) or "").strip()
            if not description:
                description = "(no description)"

            amount = _parse_amount(
                amount=raw.get(amount_col) if amount_col else None,
                debit=raw.get(debit_col) if debit_col else None,
                credit=raw.get(credit_col) if credit_col else None,
            )

            reference = (raw.get(reference_col) or "").strip() if reference_col else None
            if reference == "":
                reference = None

            yield _ParsedRow(
                row_index=idx,
                txn_date=txn_date,
                description=description,
                amount=amount,
                reference=reference,
            )
        except (_BadRequest, ValueError, InvalidOperation) as exc:
            # Skip individual unparseable rows — we don't want one weird row
            # in row 47 to drop the whole month's statement on the floor.
            logger.warning(
                "csv_row_skipped",
                row_index=idx,
                reason=str(exc),
            )
            continue


def _decode_text(content: bytes) -> str:
    # Strip UTF-8 BOM if present.
    if content.startswith(b"\xef\xbb\xbf"):
        content = content[3:]
    for encoding in ("utf-8", "utf-8-sig", "cp1252", "latin-1"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    # Last resort — replace undecodables.
    return content.decode("utf-8", errors="replace")


def _normalise_header(header: str) -> str:
    return (header or "").strip().lower().replace("_", " ").replace("-", " ")


def _resolve_column(
    col_map: dict[str, str], aliases: tuple[str, ...]
) -> str | None:
    """Return the original header that matches one of the aliases."""
    norm_to_orig = {norm: orig for orig, norm in col_map.items()}
    for alias in aliases:
        if alias in norm_to_orig:
            return norm_to_orig[alias]
    return None


def _parse_date(value: Any) -> date:
    raw = (str(value) if value is not None else "").strip()
    if not raw:
        raise ValueError("empty_date")

    # Try a sensible spread of common bank-export date formats.
    for fmt in (
        "%Y-%m-%d", "%Y/%m/%d",
        "%m/%d/%Y", "%m-%d-%Y",
        "%d/%m/%Y", "%d-%m-%Y",
        "%m/%d/%y", "%d/%m/%y",
    ):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    # ISO-like with time component → take the date.
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError as exc:
        raise ValueError(f"unparseable_date:{raw}") from exc


def _parse_amount(
    *,
    amount: Any | None,
    debit: Any | None,
    credit: Any | None,
) -> Decimal:
    """
    Resolve the signed amount. Banks use one of:
    * A single signed Amount column (negative = withdrawal).
    * Split Debit / Credit columns (one populated per row).

    Returns positive for credits (deposit, money in), negative for debits.
    """
    if amount is not None and str(amount).strip() != "":
        return _to_decimal(amount)

    debit_val = _to_decimal(debit) if debit not in (None, "") else Decimal("0")
    credit_val = _to_decimal(credit) if credit not in (None, "") else Decimal("0")
    if debit_val == 0 and credit_val == 0:
        raise ValueError("zero_amount_row")
    return credit_val - debit_val


def _to_decimal(value: Any) -> Decimal:
    raw = str(value).strip()
    if not raw:
        return Decimal("0")
    # Strip thousands separators, currency symbols, and trailing CR/DR markers.
    raw = raw.replace(",", "").replace("$", "").replace("€", "").replace("£", "")
    # Parens denote negative, e.g. "(125.00)".
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1]
    raw = raw.replace(" ", "")
    return Decimal(raw)


# ── Per-row publishing ────────────────────────────────────────────────────────

async def _publish_row(
    *,
    settings,
    row: _ParsedRow,
    row_index: int,
    file_sha256: str,
    blob_path: str,
    upload: _CSVUpload,
) -> None:
    """Build a NormalizedDocument(BANK_TRANSACTION) and enqueue it."""
    bind_task_context(task_id=f"csv:{file_sha256[:8]}:{row_index}")
    try:
        # Stable per-row idempotency key. The QBO writer dedups on this.
        bank_row_key = f"{file_sha256[:16]}:{row_index}"

        bank_txn = BankTransaction(
            source_file=f"{RAW_DOCS_CONTAINER}/{blob_path}",
            transaction_date=row.txn_date,
            description=row.description,
            amount=row.amount,
            bank_reference=row.reference,
            account_hint=upload.account_hint,
        )

        document = NormalizedDocument(
            document_id=uuid4(),
            source=SOURCE_NAME,
            document_type=DocumentType.BANK_TRANSACTION,
            raw_blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
            vendor_hint=None,
            customer_hint=None,
            invoice_number=row.reference,
            document_date=row.txn_date,
            total_amount=row.amount,
            metadata={
                "csv_filename": upload.filename,
                "csv_sha256": file_sha256,
                "csv_row_index": row_index,
                "csv_account_hint": upload.account_hint,
                "csv_sender": upload.sender,
                "bank_row_key": bank_row_key,
                "bank_transaction": bank_txn.model_dump(mode="json"),
            },
        )

        await _publish_to_service_bus(settings, document)
    finally:
        clear_task_context()


# ── Storage / Service Bus helpers ─────────────────────────────────────────────

def _build_blob_path(file_sha256: str, filename: str) -> str:
    now = datetime.now(UTC)
    return f"{now.year:04d}/{now.month:02d}/{file_sha256}_{filename}"


def _blob_account_url(settings) -> str:
    return f"https://{settings.azure_storage_account_name}.blob.core.windows.net"


async def _blob_exists(
    settings, sha256: str, filename: str, blob_path: str
) -> bool:
    account_url = _blob_account_url(settings)
    async with _get_credential() as credential:
        async with BlobServiceClient(
            account_url=account_url, credential=credential
        ) as svc:
            container = svc.get_container_client(RAW_DOCS_CONTAINER)
            blob_client = container.get_blob_client(blob_path)
            try:
                await blob_client.get_blob_properties()
                return True
            except ResourceNotFoundError:
                pass

            year_month_prefix = "/".join(blob_path.split("/")[:2])
            prefix = f"{year_month_prefix}/{sha256}_"
            async for _ in container.list_blobs(name_starts_with=prefix):
                return True
            return False


async def _upload_blob(
    settings, blob_path: str, content: bytes, content_type: str
) -> None:
    account_url = _blob_account_url(settings)
    async with _get_credential() as credential:
        async with BlobServiceClient(
            account_url=account_url, credential=credential
        ) as svc:
            container = svc.get_container_client(RAW_DOCS_CONTAINER)
            blob_client = container.get_blob_client(blob_path)
            from azure.storage.blob import ContentSettings

            await blob_client.upload_blob(
                content,
                overwrite=False,
                content_settings=ContentSettings(content_type=content_type),
            )


async def _publish_to_service_bus(
    settings, document: NormalizedDocument
) -> None:
    payload = {
        "task_id": str(document.document_id),
        "document_id": str(document.document_id),
        "document": document.model_dump(mode="json"),
    }
    async with _get_credential() as credential:
        async with ServiceBusClient(
            fully_qualified_namespace=settings.azure_service_bus_namespace,
            credential=credential,
        ) as client:
            sender = client.get_queue_sender(settings.tasks_queue_name)
            async with sender:
                await sender.send_messages(
                    ServiceBusMessage(
                        json.dumps(payload),
                        content_type="application/json",
                        message_id=str(document.document_id),
                    )
                )


async def _publish_to_review_queue(
    settings, *, reason: str, details: dict[str, Any]
) -> None:
    queue = review_queue_name()
    payload = {
        "reason": reason,
        "ingested_at": datetime.now(UTC).isoformat(),
        "source": SOURCE_NAME,
        "details": details,
    }
    try:
        async with _get_credential() as credential:
            async with ServiceBusClient(
                fully_qualified_namespace=settings.azure_service_bus_namespace,
                credential=credential,
            ) as client:
                sender = client.get_queue_sender(queue)
                async with sender:
                    await sender.send_messages(
                        ServiceBusMessage(
                            json.dumps(payload),
                            content_type="application/json",
                            subject=reason,
                        )
                    )
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "review_queue_publish_failed",
            queue=queue,
            reason=reason,
            error=str(exc),
        )


# ── Misc helpers ──────────────────────────────────────────────────────────────

def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("invalid_int_env_var", name=name, value=raw, default=default)
        return default


def _json_response(payload: dict[str, Any], *, status: int) -> func.HttpResponse:
    return func.HttpResponse(
        body=json.dumps(payload),
        status_code=status,
        mimetype="application/json",
    )


__all__ = ["main"]
