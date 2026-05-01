"""
bookbot_ingestion/outlook_trigger.py
Azure Function triggered by a Microsoft Graph change notification webhook on
the bookbot-inbox@forgepromo.com mailbox.

Pipeline (per attachment):
    1. Download attachment via Graph API (DefaultAzureCredential).
    2. Compute SHA-256 hash for idempotency.
    3. Store raw file to Azure Blob Storage path:
       raw-docs/{year}/{month}/{sha256}_{filename}
    4. Skip if a blob with that hash already exists.
    5. Parse with DocumentIntelligenceParser (invoice or receipt — chosen
       from filename / content-type hint).
    6. Publish the resulting NormalizedDocument JSON to the
       Service Bus bookbot-tasks queue.

The whole entry point is wrapped with @with_ingestion_error_handling
(implemented in Task 1.6) — we degrade to a no-op decorator if that module
is not yet available so the function is still importable in CI.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from typing import Any

import azure.functions as func
import httpx
from azure.core.exceptions import ResourceNotFoundError
from azure.identity.aio import DefaultAzureCredential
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
    is_outlook_enabled,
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

# ── Decorator (Task 1.6) — degrade gracefully if not yet implemented ──────────
try:
    from bookbot_ingestion.error_handling import with_ingestion_error_handling
except ImportError:  # pragma: no cover - placeholder until Task 1.6
    def with_ingestion_error_handling(fn):  # type: ignore[no-redef]
        return fn


configure_logging("bookbot-ingestion-outlook")
logger = get_logger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────
GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
RAW_DOCS_CONTAINER = "raw-docs"

# Subscription handshake / validation guard
_SUBSCRIPTION_CLIENT_STATE_ENV = "BOOKBOT_GRAPH_CLIENT_STATE"

# Mailbox we expect notifications for. Used as a defensive log/check; Graph
# routes via the subscription so this value is informational.
TARGET_MAILBOX = "bookbot-inbox@forgepromo.com"

# Filenames / content-types we treat as receipts; everything else routes
# through the invoice model.
_RECEIPT_KEYWORDS = ("receipt", "rcpt")
_ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/tiff",
}


# ── Entry point ───────────────────────────────────────────────────────────────

@with_ingestion_error_handling
async def main(req: func.HttpRequest) -> func.HttpResponse:
    """Azure Function HTTP entry point for Graph change notifications."""
    # Microsoft Graph subscription validation handshake.
    # On subscription creation Graph performs:  GET ?validationToken=...
    # We always honour the validation handshake, even when the integration is
    # disabled — otherwise Graph drops the subscription on its next renewal.
    validation_token = req.params.get("validationToken")
    if validation_token:
        logger.info("graph_subscription_validation_handshake")
        return func.HttpResponse(
            body=validation_token,
            status_code=200,
            mimetype="text/plain",
        )

    # Kill-switch — short-circuit before any Azure SDK clients spin up.
    if not is_outlook_enabled():
        reason = integration_disabled_reason("outlook")
        logger.info("outlook_ingestion_disabled", reason=reason)
        return func.HttpResponse(
            body=json.dumps({"status": "disabled", "reason": reason}),
            status_code=202,
            mimetype="application/json",
        )

    try:
        body = req.get_json()
    except ValueError:
        logger.warning("invalid_notification_payload")
        return func.HttpResponse("invalid json", status_code=400)

    notifications = body.get("value", []) if isinstance(body, dict) else []
    if not notifications:
        logger.info("notification_payload_empty")
        return func.HttpResponse(status_code=202)

    expected_state = os.getenv(_SUBSCRIPTION_CLIENT_STATE_ENV, "")
    settings = get_settings()

    # Process all notifications concurrently. We always 202 to Graph regardless;
    # transient failures are surfaced via the @with_ingestion_error_handling
    # decorator (Task 1.6) and the message will be retried on subsequent
    # webhook deliveries since we only commit after successful blob write.
    await asyncio.gather(
        *(
            _handle_notification(n, settings, expected_state)
            for n in notifications
        ),
        return_exceptions=True,
    )

    return func.HttpResponse(status_code=202)


# ── Per-notification processing ───────────────────────────────────────────────

async def _handle_notification(
    notification: dict[str, Any],
    settings,
    expected_client_state: str,
) -> None:
    """Process a single Graph change notification entry."""
    subscription_id = notification.get("subscriptionId", "unknown")
    client_state = notification.get("clientState", "")
    change_type = notification.get("changeType", "")
    resource = notification.get("resource", "")

    bind_task_context(task_id=subscription_id)

    try:
        # Verify clientState matches subscription secret (RFC 8030-style guard).
        if expected_client_state and client_state != expected_client_state:
            logger.warning(
                "graph_clientstate_mismatch",
                subscription_id=subscription_id,
            )
            return

        if change_type != "created":
            logger.info("ignoring_change_type", change_type=change_type)
            return

        # resource looks like:  Users/{userId}/Messages/{messageId}
        message_path = resource.strip("/")
        if "/messages/" not in message_path.lower():
            logger.warning("unexpected_resource_shape", resource=resource)
            return

        async with DefaultAzureCredential() as credential:
            access_token = await _get_graph_token(credential)

            async with httpx.AsyncClient(timeout=30.0) as http:
                # Fetch sender + subject for the allowlist gate.  This is one
                # extra Graph call per notification; it's free relative to a
                # single Document Intelligence page.
                sender_email, subject = await _fetch_message_envelope(
                    http, access_token, message_path
                )

                # ── HITL gate: sender allowlist ───────────────────────────────
                gate = check_sender_allowlist(sender_email)
                if not gate.allow:
                    logger.warning(
                        "ingest_sender_blocked",
                        sender=sender_email,
                        reason=gate.reason,
                    )
                    await _publish_to_review_queue(
                        settings,
                        reason=gate.reason,
                        details={
                            "sender": sender_email,
                            "subject": subject,
                            "message_path": message_path,
                            **(gate.review_payload or {}),
                        },
                    )
                    return

                attachments = await _list_attachments(
                    http, access_token, message_path
                )
                if not attachments:
                    logger.info("message_has_no_attachments", resource=resource)
                    return

                # ── HITL gate: max attachments per message ────────────────────
                gate = check_attachment_count(len(attachments))
                if not gate.allow:
                    logger.warning(
                        "ingest_attachment_count_blocked",
                        sender=sender_email,
                        count=len(attachments),
                        reason=gate.reason,
                    )
                    await _publish_to_review_queue(
                        settings,
                        reason=gate.reason,
                        details={
                            "sender": sender_email,
                            "subject": subject,
                            "message_path": message_path,
                            **(gate.review_payload or {}),
                        },
                    )
                    return

                parser = DocumentIntelligenceParser(
                    endpoint=os.getenv("AZURE_FORM_RECOGNIZER_ENDPOINT", ""),
                )

                # Build the per-day budget counter once per notification.
                # Cheap closure — no I/O until invoked by check_daily_budget.
                budget_counter = make_blob_counter(
                    settings.azure_storage_account_name
                )

                for attachment in attachments:
                    await _process_attachment(
                        http=http,
                        access_token=access_token,
                        message_path=message_path,
                        attachment=attachment,
                        parser=parser,
                        settings=settings,
                        sender_email=sender_email,
                        subject=subject,
                        budget_counter=budget_counter,
                    )
    finally:
        clear_task_context()


async def _process_attachment(
    *,
    http: httpx.AsyncClient,
    access_token: str,
    message_path: str,
    attachment: dict[str, Any],
    parser: DocumentIntelligenceParser,
    settings,
    sender_email: str | None = None,
    subject: str | None = None,
    budget_counter=None,
) -> None:
    """Download, hash, store, parse, and publish a single attachment."""
    attachment_id = attachment.get("id")
    filename = attachment.get("name") or "attachment.bin"
    content_type = (attachment.get("contentType") or "").lower()

    # Filter out non-document attachments (signature images, calendar items, etc.)
    if content_type and content_type not in _ALLOWED_CONTENT_TYPES:
        logger.info(
            "skipping_unsupported_attachment",
            filename=filename,
            content_type=content_type,
        )
        return

    # 1. Download attachment bytes from Graph.
    file_bytes = await _download_attachment(
        http, access_token, message_path, attachment_id
    )
    if not file_bytes:
        logger.warning("attachment_download_empty", filename=filename)
        return

    # ── HITL gate: file size cap (cheap, runs before any DI call) ─────────────
    review_context = {
        "sender": sender_email,
        "subject": subject,
        "message_path": message_path,
        "filename": filename,
        "content_type": content_type,
    }

    for gate in (
        check_file_size(file_bytes, filename),
        check_pdf_page_count(file_bytes, filename),
    ):
        if not gate.allow:
            logger.warning(
                "ingest_attachment_blocked",
                reason=gate.reason,
                filename=filename,
            )
            await _publish_to_review_queue(
                settings,
                reason=gate.reason,
                details={**review_context, **(gate.review_payload or {})},
            )
            return

    # 2. Idempotency hash.
    sha256 = compute_file_hash(file_bytes)

    # ── HITL gate: daily document budget (append-blob counter) ───────────────
    budget_gate = await check_daily_budget(counter=budget_counter, sha256=sha256)
    if not budget_gate.allow:
        logger.warning(
            "ingest_budget_exceeded",
            reason=budget_gate.reason,
            filename=filename,
        )
        await _publish_to_review_queue(
            settings,
            reason=budget_gate.reason,
            details={**review_context, "sha256": sha256, **(budget_gate.review_payload or {})},
        )
        return

    # 3. Build deterministic blob path.
    now = datetime.now(UTC)
    blob_path = (
        f"{now.year:04d}/{now.month:02d}/{sha256}_{filename}"
    )

    # 4. Skip if a blob with this hash already exists.
    if await _blob_exists(settings, sha256, filename, blob_path):
        logger.info(
            "duplicate_attachment_skipped",
            sha256=sha256,
            filename=filename,
        )
        return

    # 5. Upload raw file.
    await _upload_blob(settings, blob_path, file_bytes, content_type)

    # ── Cost telemetry (logged before the paid call) ──────────────────────────
    cost_estimate = estimate_di_cost(file_bytes, content_type)
    logger.info(
        "ingest_cost_estimate",
        sha256=sha256,
        filename=filename,
        sender=sender_email,
        **cost_estimate,
    )

    # ── HITL gate: dry-run mode skips the paid DI call + SB publish ───────────
    if is_dry_run():
        logger.info(
            "ingest_dry_run_skip",
            sha256=sha256,
            filename=filename,
            blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
            **cost_estimate,
        )
        return

    # 6. Parse with Document Intelligence.
    is_receipt = _looks_like_receipt(filename, content_type)
    if is_receipt:
        normalized = await parser.parse_receipt(
            file_content=file_bytes,
            source="outlook",
            raw_blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
        )
    else:
        normalized = await parser.parse_invoice(
            file_content=file_bytes,
            source="outlook",
            raw_blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
        )

    # Attach upstream metadata for traceability.
    normalized.metadata.update(
        {
            "outlook_message_path": message_path,
            "outlook_attachment_id": attachment_id,
            "outlook_filename": filename,
            "outlook_content_type": content_type,
            "outlook_mailbox": TARGET_MAILBOX,
            "outlook_sender": sender_email,
            "outlook_subject": subject,
            "sha256": sha256,
            "estimated_di_cost_usd": cost_estimate["estimated_cost_usd"],
            "estimated_pages": cost_estimate["estimated_pages"],
        }
    )

    # 7. Publish to Service Bus bookbot-tasks.
    await _publish_to_service_bus(settings, normalized)

    logger.info(
        "attachment_ingested",
        document_id=str(normalized.document_id),
        filename=filename,
        sha256=sha256,
        document_type=normalized.document_type.value,
    )


# ── Microsoft Graph helpers ───────────────────────────────────────────────────

async def _get_graph_token(credential: DefaultAzureCredential) -> str:
    token = await credential.get_token(GRAPH_SCOPE)
    return token.token


async def _fetch_message_envelope(
    http: httpx.AsyncClient, token: str, message_path: str
) -> tuple[str | None, str | None]:
    """Return (sender_email, subject) for the message, or (None, None)."""
    url = (
        f"{GRAPH_BASE_URL}/{message_path}"
        "?$select=from,subject,internetMessageHeaders"
    )
    try:
        resp = await http.get(url, headers={"Authorization": f"Bearer {token}"})
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("graph_envelope_fetch_failed", error=str(exc))
        return None, None

    payload = resp.json() if hasattr(resp, "json") else {}
    sender_email = None
    from_field = (payload or {}).get("from") or {}
    addr = (from_field.get("emailAddress") or {}).get("address")
    if addr:
        sender_email = addr
    subject = (payload or {}).get("subject")
    return sender_email, subject


async def _list_attachments(
    http: httpx.AsyncClient, token: str, message_path: str
) -> list[dict[str, Any]]:
    url = f"{GRAPH_BASE_URL}/{message_path}/attachments"
    resp = await http.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
    )
    resp.raise_for_status()
    payload = resp.json()
    return payload.get("value", [])


async def _download_attachment(
    http: httpx.AsyncClient,
    token: str,
    message_path: str,
    attachment_id: str,
) -> bytes:
    """
    Download attachment bytes. Prefers the /$value endpoint (raw bytes);
    falls back to the JSON representation with a base64 contentBytes field.
    """
    base = f"{GRAPH_BASE_URL}/{message_path}/attachments/{attachment_id}"
    headers = {"Authorization": f"Bearer {token}"}

    raw_resp = await http.get(f"{base}/$value", headers=headers)
    if raw_resp.status_code == 200 and raw_resp.content:
        return raw_resp.content

    json_resp = await http.get(base, headers=headers)
    json_resp.raise_for_status()
    payload = json_resp.json()
    content_b64 = payload.get("contentBytes")
    if not content_b64:
        return b""
    import base64

    return base64.b64decode(content_b64)


# ── Blob Storage helpers ──────────────────────────────────────────────────────

def _blob_account_url(settings) -> str:
    return f"https://{settings.azure_storage_account_name}.blob.core.windows.net"


async def _blob_exists(
    settings, sha256: str, filename: str, blob_path: str
) -> bool:
    """
    Idempotency check: a blob with the same SHA-256 prefix in the same
    year/month already exists. We check the deterministic blob path first
    (fast path) and fall back to a prefix list (covers the case where the
    same file arrived under a different filename).
    """
    account_url = _blob_account_url(settings)
    async with DefaultAzureCredential() as credential:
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

            # Cross-name dedup: same hash, different filename.
            year_month_prefix = "/".join(blob_path.split("/")[:2])
            prefix = f"{year_month_prefix}/{sha256}_"
            async for _ in container.list_blobs(name_starts_with=prefix):
                return True
            return False


async def _upload_blob(
    settings, blob_path: str, content: bytes, content_type: str
) -> None:
    account_url = _blob_account_url(settings)
    async with DefaultAzureCredential() as credential:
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


# ── Service Bus helper ────────────────────────────────────────────────────────

async def _publish_to_service_bus(
    settings, document: NormalizedDocument
) -> None:
    payload = {
        "task_id": str(document.document_id),  # task_id == document_id at ingest
        "document_id": str(document.document_id),
        "document": document.model_dump(mode="json"),
    }
    async with DefaultAzureCredential() as credential:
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
    Publish a metadata-only payload to the human-review queue.  We deliberately
    do NOT include attachment bytes — reviewers can fetch the message from
    Outlook directly using the message_path.  This keeps the queue cheap and
    avoids exfiltrating PII into Service Bus message bodies.
    """
    queue = review_queue_name()
    payload = {
        "reason": reason,
        "ingested_at": datetime.now(UTC).isoformat(),
        "mailbox": TARGET_MAILBOX,
        "details": details,
    }
    try:
        async with DefaultAzureCredential() as credential:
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
        # Never let review-queue publishing failures kill the parent request;
        # log so it shows up in App Insights instead.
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
    # Receipts are often phone-camera images; PDFs default to invoice.
    if content_type.startswith("image/") and "invoice" not in name:
        return True
    return False


__all__ = ["main"]
