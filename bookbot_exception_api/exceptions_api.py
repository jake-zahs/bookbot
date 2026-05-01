"""
bookbot_exception_api/exceptions_api.py
Azure Functions entry points for all three BookBot exception-review triggers.

Functions registered here
-------------------------
receive_exception_sb  — Service Bus trigger on ``bookbot-exceptions`` queue.
                        Persists the payload to Postgres so the HTTP API can
                        serve it.  Completes the SB message on success;
                        abandons it (SB retry) on transient DB errors.

list_exceptions_http  — HTTP GET /api/exceptions
                        Returns all pending exceptions as JSON, shaped for
                        the React review UI in bookbot_exception_app/index.html.

resolve_exception_http — HTTP POST /api/exceptions/{exception_id}/resolve
                         Accepts { resolution, resolved_by, correction_notes,
                         corrected_payload }.  Marks the exception resolved in
                         Postgres.  For approved/corrected resolutions, publishes
                         the action plan to the ``bookbot-qbo-actions`` Service
                         Bus queue so the QBO writer can execute it.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import azure.functions as func
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
from azure.servicebus import ServiceBusMessage
from azure.servicebus.aio import ServiceBusClient

from bookbot_core.logging import configure_logging, get_logger
from bookbot_exception_api.exception_store import (
    get_pool,
    list_pending_exceptions,
    resolve_exception,
    upsert_exception,
)

configure_logging("bookbot-exception-api")
logger = get_logger(__name__)

_QBO_ACTIONS_QUEUE = "bookbot-qbo-actions"


def _get_credential():
    """Get credential targeting UAMI when AZURE_CLIENT_ID is set.
    Uses ManagedIdentityCredential directly (not DefaultAzureCredential chain)
    because DefaultAzureCredential is unreliable in Container Apps."""
    client_id = os.getenv("AZURE_CLIENT_ID")
    if client_id:
        return ManagedIdentityCredential(client_id=client_id)
    return DefaultAzureCredential()


# ── 1. Service Bus trigger ─────────────────────────────────────────────────────

async def receive_exception_sb(msg: func.ServiceBusMessage) -> None:
    """
    Triggered by each new message on the ``bookbot-exceptions`` queue.
    Parses the JSON payload and persists it to the Postgres ``exceptions`` table.
    """
    body = msg.get_body().decode("utf-8")
    logger.info("exception_sb_received", message_id=msg.message_id)

    try:
        payload: dict[str, Any] = json.loads(body)
    except json.JSONDecodeError as exc:
        # Poison message — complete it to avoid DLQ spam.
        logger.error("exception_sb_invalid_json", error=str(exc), body_preview=body[:200])
        return

    try:
        pool = await get_pool()
        await upsert_exception(pool, payload)
    except Exception as exc:  # noqa: BLE001
        # Log but re-raise so the Functions runtime marks the message as
        # abandoned and it re-enters the queue for retry.
        logger.error("exception_sb_persist_failed", error=str(exc), exc_info=True)
        raise


# ── 2. List exceptions (GET /api/exceptions) ──────────────────────────────────

async def list_exceptions_http(req: func.HttpRequest) -> func.HttpResponse:
    """
    Return all pending exceptions as a JSON array.

    Optional query params:
        limit   — max rows (default 100, max 200)
    """
    if req.method and req.method.upper() != "GET":
        return _json({"error": "method_not_allowed"}, 405)

    try:
        pool = await get_pool()
        exceptions = await list_pending_exceptions(pool)
    except Exception as exc:  # noqa: BLE001
        logger.error("list_exceptions_failed", error=str(exc), exc_info=True)
        return _json({"error": "database_error", "detail": str(exc)}, 500)

    # Optional client-side limit
    try:
        limit = min(int(req.params.get("limit", "100")), 200)
    except ValueError:
        limit = 100
    exceptions = exceptions[:limit]

    return _json({"exceptions": exceptions, "count": len(exceptions)}, 200)


# ── 3. Resolve exception (POST /api/exceptions/{exception_id}/resolve) ─────────

async def resolve_exception_http(req: func.HttpRequest) -> func.HttpResponse:
    """
    Record a human resolution decision and optionally trigger QBO write.

    Request body (JSON):
        {
            "resolution":        "approved" | "corrected" | "rejected",
            "resolved_by":       "user@forgepromo.com",           (optional)
            "correction_notes":  "Correct vendor is ...",         (optional)
            "corrected_payload": { ... }                          (optional)
        }

    Behaviour by resolution:
        approved   — writes original action plan to bookbot-qbo-actions queue
        corrected  — writes corrected_payload (or original if absent) to queue
        rejected   — no queue publish; exception is simply closed
    """
    if req.method and req.method.upper() != "POST":
        return _json({"error": "method_not_allowed"}, 405)

    exception_id: str = req.route_params.get("exception_id", "")
    if not exception_id:
        return _json({"error": "missing_exception_id"}, 400)

    try:
        body: dict[str, Any] = req.get_json()
    except ValueError:
        return _json({"error": "invalid_json_body"}, 400)

    resolution = str(body.get("resolution", "")).strip().lower()
    if resolution not in {"approved", "corrected", "rejected"}:
        return _json(
            {"error": "invalid_resolution", "allowed": ["approved", "corrected", "rejected"]},
            400,
        )

    resolved_by = str(body.get("resolved_by", "unknown")).strip() or "unknown"
    correction_notes = body.get("correction_notes") or None
    corrected_payload: dict[str, Any] | None = body.get("corrected_payload") or None

    if resolution == "corrected" and not correction_notes and not corrected_payload:
        return _json(
            {"error": "correction_required", "detail": "correction_notes or corrected_payload must be provided"},
            400,
        )

    try:
        pool = await get_pool()
        updated = await resolve_exception(
            pool,
            exception_id=exception_id,
            resolution=resolution,
            resolved_by=resolved_by,
            correction_notes=correction_notes,
            corrected_payload=corrected_payload,
        )
    except ValueError as exc:
        return _json({"error": "validation_error", "detail": str(exc)}, 400)
    except Exception as exc:  # noqa: BLE001
        logger.error("resolve_exception_db_failed", error=str(exc), exc_info=True)
        return _json({"error": "database_error", "detail": str(exc)}, 500)

    if updated is None:
        return _json(
            {"error": "not_found_or_already_resolved", "exception_id": exception_id},
            404,
        )

    # For approved / corrected: publish action plan to QBO writer queue.
    qbo_published = False
    if resolution in {"approved", "corrected"}:
        try:
            action_plan = updated.get("proposed_action") or {}
            if resolution == "corrected" and corrected_payload:
                # Reviewer supplied a hand-corrected payload — use it.
                action_plan = dict(action_plan)
                action_plan["payload"] = corrected_payload
                action_plan["correction_notes"] = correction_notes

            await _publish_to_qbo_actions(
                task_id=updated["task_id"],
                document_id=updated["document_id"],
                action_plan=action_plan,
                resolution=resolution,
                resolved_by=resolved_by,
            )
            qbo_published = True
        except Exception as exc:  # noqa: BLE001
            # Non-fatal: exception is already resolved in Postgres.
            # Log loudly so ops can manually re-queue if needed.
            logger.error(
                "qbo_actions_publish_failed",
                exception_id=exception_id,
                error=str(exc),
                exc_info=True,
            )

    return _json(
        {
            "ok": True,
            "exception_id": exception_id,
            "resolution": resolution,
            "qbo_queued": qbo_published,
        },
        200,
    )


# ── Helpers ────────────────────────────────────────────────────────────────────

async def _publish_to_qbo_actions(
    *,
    task_id: str,
    document_id: str,
    action_plan: dict[str, Any],
    resolution: str,
    resolved_by: str,
) -> None:
    """Publish an approved/corrected action plan to the bookbot-qbo-actions queue."""
    namespace = os.environ["BOOKBOT_AZURE_SERVICE_BUS_NAMESPACE"]
    payload = json.dumps(
        {
            "task_id": task_id,
            "document_id": document_id,
            "action_plan": action_plan,
            "resolution": resolution,
            "resolved_by": resolved_by,
            "resolved_at": datetime.now(UTC).isoformat(),
            "source": "exception_review",
        }
    )
    credential = _get_credential()
    try:
        async with ServiceBusClient(
            fully_qualified_namespace=namespace, credential=credential
        ) as client:
            sender = client.get_queue_sender(_QBO_ACTIONS_QUEUE)
            async with sender:
                await sender.send_messages(
                    ServiceBusMessage(
                        payload,
                        content_type="application/json",
                        message_id=task_id,
                        subject=f"resolution:{resolution}",
                    )
                )
        logger.info(
            "qbo_action_queued",
            task_id=task_id,
            resolution=resolution,
        )
    finally:
        await credential.close()


def _json(payload: dict[str, Any], status: int) -> func.HttpResponse:
    return func.HttpResponse(
        body=json.dumps(payload, default=str),
        status_code=status,
        mimetype="application/json",
        headers={"Access-Control-Allow-Origin": "*"},
    )
