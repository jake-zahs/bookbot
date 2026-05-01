"""
bookbot_core/notifier.py
Teams (and optionally email) notification helper for BookBot.

Sends Adaptive Cards to a configured Microsoft Teams incoming webhook.
All methods are no-ops when teams_webhook_url is blank, so the notifier
is safe to instantiate in every environment without extra config.
"""
from __future__ import annotations

from typing import Any

import httpx

from bookbot_core.logging import get_logger
from bookbot_core.models import BookBotTask

logger = get_logger(__name__)

# Base URL used to build "View in Exception App" deep-links.
# Override via settings.exception_app_base_url if that field is added later;
# for now we fall back to the same constant used in ExceptionPublisher.
_EXCEPTION_APP_BASE_URL = "https://bookbot-exceptions.forgepromo.com"

# Confidence threshold below which we use a Warning (yellow) card colour
# rather than Attention (red).
_LOW_CONFIDENCE_THRESHOLD = 0.70


class BookBotNotifier:
    """
    Sends Adaptive Card notifications to a Microsoft Teams channel via an
    Incoming Webhook URL stored in settings.teams_webhook_url.

    If that setting is blank every method returns immediately (no-op).
    HTTP errors are logged as warnings and never re-raised so a Teams
    outage cannot impact the main processing pipeline.
    """

    def __init__(self, settings) -> None:
        self._webhook_url: str = getattr(settings, "teams_webhook_url", "") or ""
        self._http = httpx.AsyncClient(timeout=10.0)

    # ── Public API ────────────────────────────────────────────────────────────

    async def send_exception_alert(self, task: BookBotTask, reason: str) -> None:
        """
        Post an Adaptive Card alert for a task that has been routed to the
        exception queue.

        Card colour:
          - Yellow ("Warning") when confidence < _LOW_CONFIDENCE_THRESHOLD
          - Red ("Attention") for hard errors / routing exceptions
        """
        if not self._webhook_url:
            return

        confidence = task.action_plan.confidence_score if task.action_plan else 0.0
        doc = task.document
        exception_url = f"{_EXCEPTION_APP_BASE_URL}/exceptions/{task.task_id}"

        # Choose colour based on confidence level
        color = "Warning" if 0 < confidence < _LOW_CONFIDENCE_THRESHOLD else "Attention"

        vendor_or_customer = (
            doc.vendor_hint or doc.customer_hint or "Unknown"
        )
        amount_display = (
            f"${doc.total_amount:,.2f}" if doc.total_amount else "N/A"
        )

        card = self._build_message_card(
            body_blocks=[
                {
                    "type": "TextBlock",
                    "text": "BookBot Exception Requires Review",
                    "weight": "Bolder",
                    "size": "Medium",
                    "color": color,
                    "wrap": True,
                },
                {
                    "type": "FactSet",
                    "facts": [
                        {
                            "title": "Document Type",
                            "value": doc.document_type.value.title(),
                        },
                        {"title": "Vendor / Customer", "value": vendor_or_customer},
                        {"title": "Amount", "value": amount_display},
                        {"title": "Confidence", "value": f"{confidence:.0%}"},
                        {"title": "Task ID", "value": str(task.task_id)},
                        {"title": "Reason", "value": reason[:300]},
                    ],
                },
            ],
            actions=[
                {
                    "type": "Action.OpenUrl",
                    "title": "View in Exception App",
                    "url": exception_url,
                    "style": "positive",
                }
            ],
        )

        await self._post(card, context=f"exception_alert task_id={task.task_id}")

    async def send_cycle_summary(self, stats_dict: dict) -> None:
        """
        Post a compact cycle-summary card.

        Skips sending if no tasks were processed in this cycle (avoids
        spamming Teams on empty polling cycles).
        """
        if not self._webhook_url:
            return

        total_processed = (
            stats_dict.get("written", 0)
            + stats_dict.get("exceptioned", 0)
            + stats_dict.get("claude_failures", 0)
            + stats_dict.get("dead_lettered", 0)
        )
        if total_processed == 0:
            logger.debug("cycle_summary_skipped_empty_cycle")
            return

        written = stats_dict.get("written", 0)
        exceptioned = stats_dict.get("exceptioned", 0)
        failed = stats_dict.get("claude_failures", 0) + stats_dict.get(
            "dead_lettered", 0
        )
        cost = stats_dict.get("estimated_cost_usd", 0.0)
        duration = stats_dict.get("duration_seconds", 0.0)
        cycle_id = stats_dict.get("cycle_id", "unknown")

        # Pick a summary colour
        if failed > 0:
            summary_color = "Attention"
        elif exceptioned > 0:
            summary_color = "Warning"
        else:
            summary_color = "Good"

        minutes, seconds = divmod(int(duration), 60)
        duration_display = f"{minutes}m {seconds}s" if minutes else f"{seconds}s"

        card = self._build_message_card(
            body_blocks=[
                {
                    "type": "TextBlock",
                    "text": "BookBot Cycle Complete",
                    "weight": "Bolder",
                    "size": "Medium",
                    "color": summary_color,
                    "wrap": True,
                },
                {
                    "type": "FactSet",
                    "facts": [
                        {"title": "Cycle ID", "value": cycle_id},
                        {"title": "Written to QBO", "value": str(written)},
                        {"title": "Sent to Exceptions", "value": str(exceptioned)},
                        {"title": "Failed / Dead-lettered", "value": str(failed)},
                        {
                            "title": "Est. AI Cost",
                            "value": f"${cost:.4f}",
                        },
                        {"title": "Duration", "value": duration_display},
                    ],
                },
            ],
            actions=[],
        )

        await self._post(card, context=f"cycle_summary cycle_id={cycle_id}")

    # ── Card builder ──────────────────────────────────────────────────────────

    @staticmethod
    def _build_message_card(
        body_blocks: list[dict[str, Any]],
        actions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """
        Wrap body blocks + actions in a Teams-compatible Adaptive Card message
        envelope (application/vnd.microsoft.card.adaptive).
        """
        card_content: dict[str, Any] = {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard",
            "version": "1.4",
            "body": body_blocks,
        }
        if actions:
            card_content["actions"] = actions

        return {
            "type": "message",
            "attachments": [
                {
                    "contentType": "application/vnd.microsoft.card.adaptive",
                    "content": card_content,
                }
            ],
        }

    # ── HTTP helper ───────────────────────────────────────────────────────────

    async def _post(self, payload: dict[str, Any], context: str = "") -> None:
        """POST payload to the Teams webhook. Log warnings on failure; never raise."""
        try:
            resp = await self._http.post(self._webhook_url, json=payload)
            resp.raise_for_status()
            logger.info("teams_notification_sent", context=context)
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "teams_notification_http_error",
                context=context,
                status=exc.response.status_code,
                body=exc.response.text[:200],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "teams_notification_failed",
                context=context,
                error=str(exc),
            )
