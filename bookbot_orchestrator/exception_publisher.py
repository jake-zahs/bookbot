"""
bookbot_orchestrator/exception_publisher.py
Publishes tasks to the exceptions Service Bus queue and sends Teams adaptive card.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime

import httpx
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
from azure.servicebus import ServiceBusMessage
from azure.servicebus.aio import ServiceBusClient

from bookbot_core.logging import get_logger
from bookbot_core.models import BookBotTask

logger = get_logger(__name__)

EXCEPTION_APP_BASE_URL = "https://bookbot-exceptions.forgepromo.com"  # configure per env


def _make_credential():
    """Return async ManagedIdentityCredential (UAMI) or DefaultAzureCredential for local dev."""
    client_id = os.getenv("AZURE_CLIENT_ID")
    if client_id:
        return ManagedIdentityCredential(client_id=client_id)
    return DefaultAzureCredential()


class ExceptionPublisher:
    def __init__(self, sb_client: ServiceBusClient, settings) -> None:
        self._sb = sb_client
        self._settings = settings
        self._http = httpx.AsyncClient(timeout=10.0)

    @classmethod
    async def create(cls, settings) -> ExceptionPublisher:
        credential = _make_credential()
        sb_client = ServiceBusClient(
            fully_qualified_namespace=settings.azure_service_bus_namespace,
            credential=credential,
        )
        return cls(sb_client, settings)

    async def publish(self, task: BookBotTask, reason: str) -> None:
        """Publish to exceptions queue AND send Teams notification concurrently."""
        import asyncio
        await asyncio.gather(
            self._publish_to_queue(task, reason),
            self._send_teams_notification(task, reason),
            return_exceptions=True,  # don't let Teams failure block queue publish
        )

    async def _publish_to_queue(self, task: BookBotTask, reason: str) -> None:
        payload = {
            "task_id": str(task.task_id),
            "document_id": str(task.document_id),
            "exception_reason": reason,
            "routing_reason": task.routing.reason if task.routing else reason,
            "confidence_score": task.action_plan.confidence_score if task.action_plan else 0.0,
            "proposed_action": task.action_plan.model_dump(mode="json") if task.action_plan else {},
            "document_preview": {
                "type": task.document.document_type.value,
                "vendor": task.document.vendor_hint,
                "amount": str(task.document.total_amount) if task.document.total_amount else None,
                "date": str(task.document.document_date) if task.document.document_date else None,
                "invoice_number": task.document.invoice_number,
            },
            "exception_url": f"{EXCEPTION_APP_BASE_URL}/exceptions/{task.task_id}",
            "created_at": datetime.now(UTC).isoformat(),
        }
        try:
            sender = self._sb.get_queue_sender(self._settings.exceptions_queue_name)
            async with sender:
                await sender.send_messages(
                    ServiceBusMessage(
                        json.dumps(payload),
                        subject=f"exception:{task.document.document_type.value}",
                    )
                )
            logger.info("exception_queued", task_id=str(task.task_id))
        except Exception as exc:
            logger.error("exception_queue_publish_failed", error=str(exc))
            raise

    async def _send_teams_notification(self, task: BookBotTask, reason: str) -> None:
        webhook_url = self._settings.teams_webhook_url
        if not webhook_url:
            return

        confidence = task.action_plan.confidence_score if task.action_plan else 0.0
        doc = task.document
        exception_url = f"{EXCEPTION_APP_BASE_URL}/exceptions/{task.task_id}"

        # Teams Adaptive Card payload
        card = {
            "type": "message",
            "attachments": [{
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": [
                        {
                            "type": "TextBlock",
                            "text": "📋 BookBot Exception Requires Review",
                            "weight": "Bolder",
                            "size": "Medium",
                            "color": "Attention",
                        },
                        {
                            "type": "FactSet",
                            "facts": [
                                {"title": "Type", "value": doc.document_type.value.title()},
                                {"title": "Vendor/Customer",
                                 "value": doc.vendor_hint or doc.customer_hint or "Unknown"},
                                {"title": "Amount",
                                 "value": f"${doc.total_amount:,.2f}" if doc.total_amount else "N/A"},
                                {"title": "Confidence", "value": f"{confidence:.0%}"},
                                {"title": "Reason", "value": reason[:200]},
                            ],
                        },
                    ],
                    "actions": [{
                        "type": "Action.OpenUrl",
                        "title": "Review Exception →",
                        "url": exception_url,
                        "style": "positive",
                    }],
                },
            }],
        }

        try:
            resp = await self._http.post(webhook_url, json=card)
            resp.raise_for_status()
            logger.info("teams_notification_sent", task_id=str(task.task_id))
        except Exception as exc:
            logger.warning("teams_notification_failed", error=str(exc))
            # Non-fatal — exception is already queued
