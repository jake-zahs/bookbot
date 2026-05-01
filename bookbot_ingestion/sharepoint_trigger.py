"""
bookbot_ingestion/sharepoint_trigger.py
Azure Function HTTP trigger for SharePoint document-library uploads, driven
by a Microsoft Graph change-notification subscription on a Drive resource.

Why this trigger exists
-----------------------
Some workflows can't (or shouldn't) route through email:

* Vendors who upload directly to a Teams channel "Files" tab — that lives
  in a SharePoint document library.
* Internal staff who scan paper invoices into a watched OneDrive / SharePoint
  folder.
* Bulk back-fill jobs that copy historic PDFs into a library by drag-drop
  rather than re-emailing them.

A Graph subscription on the relevant Drive (or a specific folder via
``/drives/{id}/root:/path:/``) fires this function whenever an item is
created or modified. We then fetch the file via Graph and run the same
ingestion pipeline as outlook_trigger and http_trigger.

Subscription model
------------------
Graph drive subscriptions only support change notifications on the *root*
of a drive (or a specific folder when used with delta queries). Each
notification carries a ``resource`` string like:

    drives/{driveId}/root        — drive-wide subscription
    drives/{driveId}/items/{id}  — single-item subscription (rare for ours)

For drive-wide subscriptions the payload only tells us *something* changed —
we have to delta-query to find the new items. To keep this trigger
self-contained we use ``/drives/{driveId}/root/delta`` and persist the
delta token in Azure Blob Storage at
``ingest-state/sharepoint/{driveId}.delta-token`` so subsequent runs only
process new/updated items.

If the delta token is missing (first run, or storage was wiped) we walk
the drive once with a depth-1 listing and seed the token from the response.
This is the only "expensive" path; steady-state runs only see incremental
changes.

Cost guards
-----------
Identical to outlook_trigger and http_trigger. Sender allowlist is satisfied
by the SharePoint user who uploaded the file (``createdBy.user.email``).
File size and PDF page-count guards apply per attachment. Daily budget gate
applies in aggregate.

Auth
----
Graph subscription validation handshake is identical to outlook_trigger
(``GET ?validationToken=…``). Notifications carry a ``clientState`` we
match against ``BOOKBOT_GRAPH_CLIENT_STATE``. The function key auth and
optional ``X-Bookbot-Ingest-Token`` shared secret are not needed here —
Graph signs the notifications via clientState.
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
    is_sharepoint_enabled,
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


configure_logging("bookbot-ingestion-sharepoint")
logger = get_logger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────
GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
RAW_DOCS_CONTAINER = "raw-docs"
DELTA_STATE_CONTAINER = "ingest-state"
SOURCE_NAME = "sharepoint"

_SUBSCRIPTION_CLIENT_STATE_ENV = "BOOKBOT_GRAPH_CLIENT_STATE"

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
    """Azure Function HTTP entry point for Graph drive change notifications."""
    # Subscription validation handshake — always honoured so Graph keeps the
    # subscription registered even while the integration is paused.
    validation_token = req.params.get("validationToken")
    if validation_token:
        logger.info("graph_subscription_validation_handshake")
        return func.HttpResponse(
            body=validation_token,
            status_code=200,
            mimetype="text/plain",
        )

    # Kill-switch — short-circuit before any Azure SDK clients spin up.
    if not is_sharepoint_enabled():
        reason = integration_disabled_reason("sharepoint")
        logger.info("sharepoint_ingestion_disabled", reason=reason)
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
    subscription_id = notification.get("subscriptionId", "unknown")
    client_state = notification.get("clientState", "")
    resource = notification.get("resource", "")

    bind_task_context(task_id=subscription_id)

    try:
        if expected_client_state and client_state != expected_client_state:
            logger.warning(
                "graph_clientstate_mismatch",
                subscription_id=subscription_id,
            )
            return

        drive_id = _drive_id_from_resource(resource)
        if not drive_id:
            logger.warning("sharepoint_unparseable_resource", resource=resource)
            return

        async with DefaultAzureCredential() as credential:
            access_token = await _get_graph_token(credential)
            async with httpx.AsyncClient(timeout=60.0) as http:
                items = await _delta_changed_items(
                    http=http,
                    settings=settings,
                    drive_id=drive_id,
                    access_token=access_token,
                )

                if not items:
                    logger.info(
                        "sharepoint_no_changed_items",
                        drive_id=drive_id,
                    )
                    return

                # Same per-message attachment cap as outlook_trigger — protects
                # against a notification that fires after a bulk drag-drop of
                # 10k files.
                count_gate = check_attachment_count(len(items))
                if not count_gate.allow:
                    logger.warning(
                        "sharepoint_changed_count_blocked",
                        drive_id=drive_id,
                        count=len(items),
                        reason=count_gate.reason,
                    )
                    await _publish_to_review_queue(
                        settings,
                        reason=count_gate.reason,
                        details={
                            "drive_id": drive_id,
                            "changed_count": len(items),
                            **(count_gate.review_payload or {}),
                        },
                    )
                    return

                parser = DocumentIntelligenceParser(
                    endpoint=os.getenv("AZURE_FORM_RECOGNIZER_ENDPOINT", ""),
                )
                budget_counter = make_blob_counter(settings.azure_storage_account_name)

                for item in items:
                    await _process_drive_item(
                        http=http,
                        access_token=access_token,
                        drive_id=drive_id,
                        item=item,
                        parser=parser,
                        settings=settings,
                        budget_counter=budget_counter,
                    )
    finally:
        clear_task_context()


def _drive_id_from_resource(resource: str) -> str | None:
    """
    Extract the drive ID from a notification resource string.

    Graph emits formats like:
        drives/{driveId}/root
        /drives/{driveId}/root
        drives/{driveId}/items/{itemId}
    """
    parts = (resource or "").strip("/").split("/")
    if len(parts) >= 2 and parts[0].lower() == "drives":
        return parts[1]
    return None


# ── Delta query (only-fetch-what-changed) ─────────────────────────────────────

async def _delta_changed_items(
    *,
    http: httpx.AsyncClient,
    settings,
    drive_id: str,
    access_token: str,
) -> list[dict[str, Any]]:
    """
    Use Graph's delta endpoint to fetch only items changed since the last
    successful run. Returns the list of file items (folders are skipped).

    The delta token is persisted per drive in Azure Blob Storage so multiple
    function invocations don't reprocess the same items.
    """
    token = await _load_delta_token(settings, drive_id)
    if token:
        url = token  # the delta link is itself a fully-qualified URL
    else:
        url = f"{GRAPH_BASE_URL}/drives/{drive_id}/root/delta"

    items: list[dict[str, Any]] = []
    next_link: str | None = url
    final_delta_link: str | None = None

    headers = {"Authorization": f"Bearer {access_token}"}
    while next_link:
        resp = await http.get(next_link, headers=headers)
        resp.raise_for_status()
        payload = resp.json() or {}
        for entry in payload.get("value", []):
            # Skip folders, deletes, and items without download URLs.
            if entry.get("folder") is not None:
                continue
            if entry.get("deleted") is not None:
                continue
            if "file" not in entry:
                continue
            items.append(entry)
        next_link = payload.get("@odata.nextLink")
        if "@odata.deltaLink" in payload:
            final_delta_link = payload["@odata.deltaLink"]

    if final_delta_link:
        await _save_delta_token(settings, drive_id, final_delta_link)

    return items


async def _load_delta_token(settings, drive_id: str) -> str | None:
    blob_path = f"sharepoint/{drive_id}.delta-token"
    account_url = _blob_account_url(settings)
    async with DefaultAzureCredential() as credential:
        async with BlobServiceClient(
            account_url=account_url, credential=credential
        ) as svc:
            container = svc.get_container_client(DELTA_STATE_CONTAINER)
            blob_client = container.get_blob_client(blob_path)
            try:
                downloader = await blob_client.download_blob()
                data = await downloader.readall()
                return data.decode("utf-8").strip() or None
            except ResourceNotFoundError:
                return None


async def _save_delta_token(settings, drive_id: str, token: str) -> None:
    blob_path = f"sharepoint/{drive_id}.delta-token"
    account_url = _blob_account_url(settings)
    async with DefaultAzureCredential() as credential:
        async with BlobServiceClient(
            account_url=account_url, credential=credential
        ) as svc:
            container = svc.get_container_client(DELTA_STATE_CONTAINER)
            # Ensure the container exists; idempotent.
            try:
                await container.create_container()
            except Exception:  # noqa: BLE001
                pass
            blob_client = container.get_blob_client(blob_path)
            await blob_client.upload_blob(token.encode("utf-8"), overwrite=True)


# ── Per-item processing ───────────────────────────────────────────────────────

async def _process_drive_item(
    *,
    http: httpx.AsyncClient,
    access_token: str,
    drive_id: str,
    item: dict[str, Any],
    parser: DocumentIntelligenceParser,
    settings,
    budget_counter,
) -> None:
    """Mirrors outlook_trigger._process_attachment for a SharePoint drive item."""
    item_id = item.get("id") or ""
    filename = item.get("name") or "drive-item.bin"
    file_info = item.get("file") or {}
    content_type = (file_info.get("mimeType") or "").lower()

    # Identify the uploader for the allowlist gate.
    created_by = (item.get("createdBy") or {}).get("user") or {}
    uploader_email = created_by.get("email") or created_by.get("displayName")

    review_context = {
        "drive_id": drive_id,
        "item_id": item_id,
        "filename": filename,
        "content_type": content_type,
        "uploader": uploader_email,
        "source": SOURCE_NAME,
    }

    if content_type and content_type not in _ALLOWED_CONTENT_TYPES:
        logger.info(
            "sharepoint_skipping_unsupported",
            filename=filename,
            content_type=content_type,
        )
        return

    sender_gate = check_sender_allowlist(uploader_email)
    if not sender_gate.allow:
        logger.warning(
            "sharepoint_sender_blocked",
            uploader=uploader_email,
            reason=sender_gate.reason,
        )
        await _publish_to_review_queue(
            settings,
            reason=sender_gate.reason,
            details={**review_context, **(sender_gate.review_payload or {})},
        )
        return

    file_bytes = await _download_drive_item(http, access_token, drive_id, item_id)
    if not file_bytes:
        logger.warning("sharepoint_download_empty", filename=filename)
        return

    for byte_gate in (
        check_file_size(file_bytes, filename),
        check_pdf_page_count(file_bytes, filename),
    ):
        if not byte_gate.allow:
            logger.warning(
                "sharepoint_attachment_blocked",
                reason=byte_gate.reason,
                filename=filename,
            )
            await _publish_to_review_queue(
                settings,
                reason=byte_gate.reason,
                details={**review_context, **(byte_gate.review_payload or {})},
            )
            return

    sha256 = compute_file_hash(file_bytes)

    budget_gate = await check_daily_budget(counter=budget_counter, sha256=sha256)
    if not budget_gate.allow:
        logger.warning(
            "sharepoint_budget_exceeded",
            reason=budget_gate.reason,
            filename=filename,
        )
        await _publish_to_review_queue(
            settings,
            reason=budget_gate.reason,
            details={**review_context, "sha256": sha256, **(budget_gate.review_payload or {})},
        )
        return

    now = datetime.now(UTC)
    blob_path = f"{now.year:04d}/{now.month:02d}/{sha256}_{filename}"

    if await _blob_exists(settings, sha256, filename, blob_path):
        logger.info(
            "sharepoint_duplicate_skipped",
            sha256=sha256,
            filename=filename,
        )
        return

    await _upload_blob(settings, blob_path, file_bytes, content_type)

    cost_estimate = estimate_di_cost(file_bytes, content_type)
    logger.info(
        "sharepoint_cost_estimate",
        sha256=sha256,
        filename=filename,
        uploader=uploader_email,
        **cost_estimate,
    )

    if is_dry_run():
        logger.info(
            "sharepoint_dry_run_skip",
            sha256=sha256,
            filename=filename,
            blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
            **cost_estimate,
        )
        return

    is_receipt = _looks_like_receipt(filename, content_type)
    if is_receipt:
        normalized = await parser.parse_receipt(
            file_content=file_bytes,
            source=SOURCE_NAME,
            raw_blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
        )
    else:
        normalized = await parser.parse_invoice(
            file_content=file_bytes,
            source=SOURCE_NAME,
            raw_blob_path=f"{RAW_DOCS_CONTAINER}/{blob_path}",
        )

    normalized.metadata.update(
        {
            "sharepoint_drive_id": drive_id,
            "sharepoint_item_id": item_id,
            "sharepoint_filename": filename,
            "sharepoint_content_type": content_type,
            "sharepoint_uploader": uploader_email,
            "sharepoint_web_url": item.get("webUrl"),
            "sha256": sha256,
            "estimated_di_cost_usd": cost_estimate["estimated_cost_usd"],
            "estimated_pages": cost_estimate["estimated_pages"],
        }
    )

    await _publish_to_service_bus(settings, normalized)

    logger.info(
        "sharepoint_attachment_ingested",
        document_id=str(normalized.document_id),
        filename=filename,
        sha256=sha256,
        document_type=normalized.document_type.value,
    )


# ── Microsoft Graph helpers ───────────────────────────────────────────────────

async def _get_graph_token(credential: DefaultAzureCredential) -> str:
    token = await credential.get_token(GRAPH_SCOPE)
    return token.token


async def _download_drive_item(
    http: httpx.AsyncClient,
    token: str,
    drive_id: str,
    item_id: str,
) -> bytes:
    """
    Download the drive item bytes. Graph 302-redirects /content to a
    short-lived download URL; httpx follows redirects by default.
    """
    url = f"{GRAPH_BASE_URL}/drives/{drive_id}/items/{item_id}/content"
    resp = await http.get(url, headers={"Authorization": f"Bearer {token}"}, follow_redirects=True)
    if resp.status_code == 200 and resp.content:
        return resp.content
    logger.warning(
        "sharepoint_download_failed",
        status=resp.status_code,
        item_id=item_id,
    )
    return b""


# ── Storage / Service Bus helpers (parallel to outlook_trigger) ───────────────

def _blob_account_url(settings) -> str:
    return f"https://{settings.azure_storage_account_name}.blob.core.windows.net"


async def _blob_exists(
    settings, sha256: str, filename: str, blob_path: str
) -> bool:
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


async def _publish_to_service_bus(
    settings, document: NormalizedDocument
) -> None:
    payload = {
        "task_id": str(document.document_id),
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
    queue = review_queue_name()
    payload = {
        "reason": reason,
        "ingested_at": datetime.now(UTC).isoformat(),
        "source": SOURCE_NAME,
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


__all__ = ["main"]
