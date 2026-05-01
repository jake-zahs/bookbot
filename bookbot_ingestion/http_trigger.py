"""
bookbot_ingestion/http_trigger.py
Azure Function HTTP trigger for manual / browser / partner-system document
uploads.

Why this trigger exists
-----------------------
The Outlook trigger (outlook_trigger.py) handles the steady-state path: vendor
emails an invoice/receipt PDF to bookbot-inbox@forgepromo.com and Graph
notifies us. But there are several complementary scenarios where Outlook is
the wrong channel:

* A bookkeeper drops a stack of PDFs from a one-off vendor onto an internal
  upload form.
* A partner ERP system POSTs an invoice JSON+PDF directly (no email round-trip).
* QA / replay: re-run a single document through the pipeline without
  re-emailing it.

This trigger accepts the same byte payloads as Outlook (PDF / JPEG / PNG /
TIFF), applies the *exact same cost guard chain*, and publishes to the same
``bookbot-tasks`` Service Bus queue. The only differences from outlook_trigger
are the auth model and where the bytes/metadata come from.

Request shape
-------------
Two payloads are accepted on POST ``/api/ingest/http``:

1. multipart/form-data
       file=<binary>         (required — single file, repeated for batches)
       sender=<email>        (optional — passed through allowlist; defaults
                              to ``X-Bookbot-Sender`` header or
                              ``http-upload@forgepromo.com``)
       subject=<text>        (optional — surfaces in review-queue payloads)

2. Raw binary body
       Content-Type: application/pdf | image/jpeg | image/png | image/tiff
       X-Bookbot-Filename:  invoice.pdf      (recommended; defaults to the
                                              SHA-256 + extension)
       X-Bookbot-Sender:    person@vendor.com (optional; allowlist gate)
       X-Bookbot-Subject:   "April invoice"   (optional)

Either form works; multipart is convenient for browser forms, raw binary is
convenient for ERP/system-to-system callers.

Auth
----
Azure Functions ``authLevel: function`` — caller must pass the function key
either as ``?code=<key>`` or the ``x-functions-key`` header. The function key
lives in Key Vault (``bookbot-http-ingest-key``) and is rotated quarterly.

Defence in depth: if ``BOOKBOT_HTTP_INGEST_SHARED_SECRET`` is set, callers
must additionally send ``X-Bookbot-Ingest-Token: <secret>``. This lets us
distribute a per-partner token without rotating the function key.

A future upgrade to AAD bearer-token validation (against a known app
registration) is straightforward — see ``_authorise_request`` for the seam.

Response
--------
Always JSON. Status codes:

* 200 — at least one file processed (returned even when guards routed files
  to the review queue, since that is *also* a successful ingestion outcome).
* 400 — bad request (no file, unsupported content type, malformed multipart).
* 401 — missing / invalid shared-secret header (function key auth is handled
  by the Functions runtime before this code runs).
* 500 — unexpected exception (decorator surfaces details to App Insights).

Body:
    {
        "results": [
            {
                "filename": "invoice.pdf",
                "sha256": "…",
                "outcome": "ingested" | "duplicate" | "review" | "dry_run",
                "reason": "<guard reason if review/dry_run>",
                "estimated_cost_usd": 0.05
            },
            ...
        ]
    }
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from typing import Any

import azure.functions as func
from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential, ManagedIdentityCredential
from azure.servicebus import ServiceBusMessage
from azure.servicebus.aio import ServiceBusClient
from azure.storage.blob.aio import BlobServiceClient

from bookbot_core.config import get_settings
from bookbot_core.document_intelligence import (
    DocumentIntelligenceParser,
    compute_file_hash,
)
from bookbot_core.kill_switches import (
    integration_disabled_reason,
    is_http_enabled,
)
from bookbot_core.logging import (
    bind_task_context,
    clear_task_context,
    configure_logging,
    get_logger,
)
from bookbot_core.models import NormalizedDocument
from bookbot_ingestion.budget_counter import make_blob_counter
from bookbot_ingestion.cost_guards import (
    check_attachment_count,
    check_daily_budget,
    check_file_size,
    check_pdf_page_count,
    check_sender_allowlist,
    estimate_di_cost,
    is_dry_run,
    review_queue_name,
)

# Decorator (Task 1.6) — degrade gracefully if not yet implemented.
try:
    from bookbot_ingestion.error_handling import with_ingestion_error_handling
except ImportError:  # pragma: no cover - placeholder until Task 1.6
    def with_ingestion_error_handling(fn):  # type: ignore[no-redef]
        return fn


configure_logging("bookbot-ingestion-http")
logger = get_logger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────
RAW_DOCS_CONTAINER = "raw-docs"
SOURCE_NAME = "http"
DEFAULT_SENDER = "http-upload@forgepromo.com"

_RECEIPT_KEYWORDS = ("receipt", "rcpt")
_ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/tiff",
}

_SHARED_SECRET_ENV = "BOOKBOT_HTTP_INGEST_SHARED_SECRET"


def _get_credential():
    """Get credential targeting UAMI when AZURE_CLIENT_ID is set.
    Uses ManagedIdentityCredential directly (not DefaultAzureCredential chain)
    because DefaultAzureCredential is unreliable in Container Apps."""
    client_id = os.getenv("AZURE_CLIENT_ID")
    if client_id:
        return ManagedIdentityCredential(client_id=client_id)
    return DefaultAzureCredential()


# ── Entry point ───────────────────────────────────────────────────────────────

@with_ingestion_error_handling
async def main(req: func.HttpRequest) -> func.HttpResponse:
    """Azure Function HTTP entry point for manual / system uploads."""
    if req.method and req.method.upper() != "POST":
        return _json_response({"error": "method_not_allowed"}, status=405)

    # Kill-switch — short-circuit before auth/parsing/SDK clients spin up.
    if not is_http_enabled():
        reason = integration_disabled_reason("http")
        logger.info("http_ingestion_disabled", reason=reason)
        return _json_response({"status": "disabled", "reason": reason}, status=202)

    auth_error = _authorise_request(req)
    if auth_error is not None:
        return auth_error

    try:
        files = _extract_files(req)
    except _BadRequest as exc:
        logger.warning("http_ingest_bad_request", reason=str(exc))
        return _json_response({"error": str(exc)}, status=400)

    if not files:
        return _json_response({"error": "no_files_in_request"}, status=400)

    settings = get_settings()

    # Cap on attachments per request mirrors the per-message cap on Outlook.
    count_gate = check_attachment_count(len(files))
    if not count_gate.allow:
        logger.warning(
            "http_ingest_attachment_count_blocked",
            count=len(files),
            reason=count_gate.reason,
        )
        await _publish_to_review_queue(
            settings,
            reason=count_gate.reason,
            details={"file_count": len(files), **(count_gate.review_payload or {})},
        )
        return _json_response(
            {
                "error": count_gate.reason,
                "file_count": len(files),
            },
            status=200,  # routed to review queue — not a client error
        )

    parser = DocumentIntelligenceParser(
        endpoint=os.getenv("AZURE_FORM_RECOGNIZER_ENDPOINT", ""),
    )
    budget_counter = make_blob_counter(settings.azure_storage_account_name)

    # Process all files concurrently — they're independent of each other.
    results = await asyncio.gather(
        *(
            _process_upload(
                file=f,
                parser=parser,
                settings=settings,
                budget_counter=budget_counter,
            )
            for f in files
        ),
        return_exceptions=True,
    )

    payload_results: list[dict[str, Any]] = []
    for f, result in zip(files, results):
        if isinstance(result, Exception):
            logger.error(
                "http_ingest_file_failed",
                filename=f.filename,
                error=str(result),
            )
            payload_results.append(
                {
                    "filename": f.filename,
                    "outcome": "error",
                    "reason": str(result),
                }
            )
        else:
            payload_results.append(result)

    return _json_response({"results": payload_results}, status=200)


# ── Authorisation ─────────────────────────────────────────────────────────────

def _authorise_request(req: func.HttpRequest) -> func.HttpResponse | None:
    """
    Function-key auth is handled by the Functions runtime before this
    function runs. This adds an *optional* shared-secret check on top.

    Returns None if authorised; otherwise a 401 HttpResponse to short-circuit.
    """
    expected = os.getenv(_SHARED_SECRET_ENV, "").strip()
    if not expected:
        return None  # shared-secret check disabled

    presented = req.headers.get("X-Bookbot-Ingest-Token", "").strip()
    if presented != expected:
        logger.warning("http_ingest_shared_secret_mismatch")
        return _json_response({"error": "unauthorized"}, status=401)
    return None


# ── Request parsing ───────────────────────────────────────────────────────────

class _BadRequest(Exception):  # noqa: N818
    """Raised by _extract_files when the payload can't be decoded."""


class _UploadedFile:
    """Lightweight container for one file extracted from the request."""

    __slots__ = ("filename", "content", "content_type", "sender", "subject")

    def __init__(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str,
        sender: str | None,
        subject: str | None,
    ) -> None:
        self.filename = filename
        self.content = content
        self.content_type = content_type
        self.sender = sender
        self.subject = subject


def _extract_files(req: func.HttpRequest) -> list[_UploadedFile]:
    """
    Pull files out of either a multipart/form-data POST or a raw-binary POST.
    Raises _BadRequest with a stable string code for the response body.
    """
    content_type = (req.headers.get("Content-Type") or "").lower()
    sender_header = req.headers.get("X-Bookbot-Sender")
    subject_header = req.headers.get("X-Bookbot-Subject")
    filename_header = req.headers.get("X-Bookbot-Filename")

    if content_type.startswith("multipart/form-data"):
        return _extract_multipart(req, sender_header, subject_header)

    body = req.get_body()
    if not body:
        return []

    if content_type not in _ALLOWED_CONTENT_TYPES:
        raise _BadRequest(f"unsupported_content_type:{content_type or 'unknown'}")

    filename = filename_header or _default_filename(content_type)
    return [
        _UploadedFile(
            filename=filename,
            content=body,
            content_type=content_type,
            sender=sender_header or DEFAULT_SENDER,
            subject=subject_header,
        )
    ]


def _extract_multipart(
    req: func.HttpRequest,
    sender_header: str | None,
    subject_header: str | None,
) -> list[_UploadedFile]:
    """
    Parse multipart bodies via the email parser in the standard library.

    Why not python-multipart? It's a fine library, but pulling in another
    dependency for one function is overkill — email.parser handles RFC 7578
    multipart fine when fed the headers and body directly.
    """
    import email
    from email.policy import default as email_default_policy

    raw_body = req.get_body()
    content_type = req.headers.get("Content-Type") or ""
    # email.parser needs the Content-Type header to find the boundary.
    raw_message = b"Content-Type: " + content_type.encode("utf-8") + b"\r\n\r\n" + raw_body

    msg = email.message_from_bytes(raw_message, policy=email_default_policy)
    if not msg.is_multipart():
        raise _BadRequest("malformed_multipart")

    files: list[_UploadedFile] = []
    sender_form: str | None = None
    subject_form: str | None = None

    for part in msg.iter_parts():
        disposition = part.get("Content-Disposition", "")
        if "form-data" not in disposition:
            continue

        params = part.get_params(header="Content-Disposition") or []
        param_dict = {k.lower(): v for k, v in params if k}
        field_name = param_dict.get("name")
        filename = param_dict.get("filename")
        part_content_type = (part.get_content_type() or "").lower()

        if filename:
            content = part.get_payload(decode=True) or b""
            if not content:
                continue
            if part_content_type and part_content_type not in _ALLOWED_CONTENT_TYPES:
                logger.info(
                    "http_ingest_multipart_skip_unsupported",
                    filename=filename,
                    content_type=part_content_type,
                )
                continue
            files.append(
                _UploadedFile(
                    filename=filename,
                    content=content,
                    content_type=part_content_type or _guess_content_type(filename),
                    sender=None,         # filled in after we've seen all parts
                    subject=None,
                )
            )
        elif field_name == "sender":
            sender_form = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace").strip()
        elif field_name == "subject":
            subject_form = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace").strip()

    # Header values win over form values only when no form value was provided —
    # this lets a partner system pin the sender via header without callers
    # being able to override allowlist scope from the form.
    effective_sender = sender_header or sender_form or DEFAULT_SENDER
    effective_subject = subject_header or subject_form

    for f in files:
        f.sender = effective_sender
        f.subject = effective_subject

    return files


def _default_filename(content_type: str) -> str:
    ext = {
        "application/pdf": "pdf",
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/tiff": "tiff",
    }.get(content_type, "bin")
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"http-upload-{timestamp}.{ext}"


def _guess_content_type(filename: str) -> str:
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        return "application/pdf"
    if name.endswith(".jpg") or name.endswith(".jpeg"):
        return "image/jpeg"
    if name.endswith(".png"):
        return "image/png"
    if name.endswith((".tif", ".tiff")):
        return "image/tiff"
    return "application/octet-stream"


# ── Per-file processing ───────────────────────────────────────────────────────

async def _process_upload(
    *,
    file: _UploadedFile,
    parser: DocumentIntelligenceParser,
    settings,
    budget_counter,
) -> dict[str, Any]:
    """Mirrors outlook_trigger._process_attachment but with HTTP-shaped metadata."""
    bind_task_context(task_id=f"http:{file.filename}")
    try:
        # Filter out unsupported MIME types early. This is technically already
        # enforced in _extract_files for raw binary requests, but multipart
        # parts can sneak through with no Content-Type header.
        if file.content_type and file.content_type not in _ALLOWED_CONTENT_TYPES:
            logger.info(
                "http_ingest_unsupported_skip",
                filename=file.filename,
                content_type=file.content_type,
            )
            return {
                "filename": file.filename,
                "outcome": "review",
                "reason": "unsupported_content_type",
            }

        review_context = {
            "sender": file.sender,
            "subject": file.subject,
            "filename": file.filename,
            "content_type": file.content_type,
            "source": SOURCE_NAME,
        }

        # ── HITL gate: sender allowlist ───────────────────────────────────────
        gate = check_sender_allowlist(file.sender)
        if not gate.allow:
            logger.warning(
                "http_ingest_sender_blocked",
                sender=file.sender,
                reason=gate.reason,
            )
            await _publish_to_review_queue(
                settings,
                reason=gate.reason,
                details={**review_context, **(gate.review_payload or {})},
            )
            return {
                "filename": file.filename,
                "outcome": "review",
                "reason": gate.reason,
            }

        # ── Cheap byte-level gates (size, PDF page count) ─────────────────────
        for byte_gate in (
            check_file_size(file.content, file.filename),
            check_pdf_page_count(file.content, file.filename),
        ):
            if not byte_gate.allow:
                logger.warning(
                    "http_ingest_attachment_blocked",
                    reason=byte_gate.reason,
                    filename=file.filename,
                )
                await _publish_to_review_queue(
                    settings,
                    reason=byte_gate.reason,
                    details={**review_context, **(byte_gate.review_payload or {})},
                )
                return {
                    "filename": file.filename,
                    "outcome": "review",
                    "reason": byte_gate.reason,
                }

        # Idempotency hash.
        sha256 = compute_file_hash(file.content)

        # ── HITL gate: daily document budget ──────────────────────────────────
        budget_gate = await check_daily_budget(counter=budget_counter, sha256=sha256)
        if not budget_gate.allow:
            logger.warning(
                "http_ingest_budget_exceeded",
                reason=budget_gate.reason,
                filename=file.filename,
            )
            await _publish_to_review_queue(
                settings,
                reason=budget_gate.reason,
                details={**review_context, "sha256": sha256, **(budget_gate.review_payload or {})},
            )
            return {
                "filename": file.filename,
                "sha256": sha256,
                "outcome": "review",
                "reason": budget_gate.reason,
            }

        # Deterministic blob path; matches outlook_trigger so cross-source
        # dedup on hash works automatically.
        now = datetime.now(UTC)
        blob_path = f"{now.year:04d}/{now.month:02d}/{sha256}_{file.filename}"

        if await _blob_exists(settings, sha256, file.filename, blob_path):
            logger.info(
                "http_ingest_duplicate_skipped",
                sha256=sha256,
                filename=file.filename,
            )
            return {
                "filename": file.filename,
                "sha256": sha256,
                "outcome": "duplicate",
            }

        await _upload_blob(settings, blob_path, file.content, file.content_type)

        cost_estimate = estimate_di_cost(file.content, file.content_type)
        logger.info(
            "http_ingest_cost_estimate",
            sha256=sha256,
            filename=file.filename,
            sender=file.sender,
            **cost_estimate,
        )

        if is_dry_run():
            logger.info(
                "http_ingest_dry_run_skip",
                sha256=sha256,
                filename=file.filename,
                blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
                **cost_estimate,
            )
            return {
                "filename": file.filename,
                "sha256": sha256,
                "outcome": "dry_run",
                "estimated_cost_usd": cost_estimate["estimated_cost_usd"],
            }

        # Parse with Document Intelligence.
        is_receipt = _looks_like_receipt(file.filename, file.content_type)
        if is_receipt:
            normalized = await parser.parse_receipt(
                file_content=file.content,
                source=SOURCE_NAME,
                raw_blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
            )
        else:
            normalized = await parser.parse_invoice(
                file_content=file.content,
                source=SOURCE_NAME,
                raw_blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
            )

        normalized.metadata.update(
            {
                "http_filename": file.filename,
                "http_content_type": file.content_type,
                "http_sender": file.sender,
                "http_subject": file.subject,
                "sha256": sha256,
                "estimated_di_cost_usd": cost_estimate["estimated_cost_usd"],
                "estimated_pages": cost_estimate["estimated_pages"],
            }
        )

        await _publish_to_service_bus(settings, normalized)

        logger.info(
            "http_attachment_ingested",
            document_id=str(normalized.document_id),
            filename=file.filename,
            sha256=sha256,
            document_type=normalized.document_type.value,
        )
        return {
            "filename": file.filename,
            "sha256": sha256,
            "outcome": "ingested",
            "document_id": str(normalized.document_id),
            "estimated_cost_usd": cost_estimate["estimated_cost_usd"],
        }
    finally:
        clear_task_context()


# ── Storage helpers (parallel to outlook_trigger; kept local to make the ──────
# trigger file standalone for Functions deployment) ───────────────────────────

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
                content_settings=ContentSettings(
                    content_type=content_type or "application/octet-stream"
                ),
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
    """
    Metadata-only review-queue publish. Same contract as outlook_trigger so
    reviewers see a uniform shape regardless of source.
    """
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

def _looks_like_receipt(filename: str, content_type: str) -> bool:
    name = (filename or "").lower()
    if any(kw in name for kw in _RECEIPT_KEYWORDS):
        return True
    if (content_type or "").startswith("image/") and "invoice" not in name:
        return True
    return False


def _json_response(payload: dict[str, Any], *, status: int) -> func.HttpResponse:
    return func.HttpResponse(
        body=json.dumps(payload),
        status_code=status,
        mimetype="application/json",
    )


__all__ = ["main"]
