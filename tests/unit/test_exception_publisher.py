"""
tests/unit/test_exception_publisher.py
Unit tests for ExceptionPublisher: Service Bus publish + Teams notification.
"""
from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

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

from bookbot_core.models import (  # noqa: E402
    BookBotTask,
    DocumentType,
    NormalizedDocument,
    QBOAction,
    QBOActionPlan,
    QBOEntityType,
    RoutingDecision,
    RoutingResult,
)
from bookbot_orchestrator.exception_publisher import (  # noqa: E402
    EXCEPTION_APP_BASE_URL,
    ExceptionPublisher,
)

# ── Fixtures ─────────────────────────────────────────────────────────────────


def _make_settings(
    exceptions_queue_name="bookbot-exceptions",
    teams_webhook_url="",
    azure_service_bus_namespace="sb-test.servicebus.windows.net",
):
    s = MagicMock()
    s.exceptions_queue_name = exceptions_queue_name
    s.teams_webhook_url = teams_webhook_url
    s.azure_service_bus_namespace = azure_service_bus_namespace
    return s


def _make_task(
    *,
    with_action_plan=True,
    with_routing=True,
    document_type=DocumentType.INVOICE,
    total_amount=Decimal("123.45"),
    vendor_hint="ACME Corp",
    customer_hint=None,
):
    doc = NormalizedDocument(
        source="outlook",
        document_type=document_type,
        raw_blob_path="blob/path.pdf",
        vendor_hint=vendor_hint,
        customer_hint=customer_hint,
        invoice_number="INV-001",
        document_date=date(2026, 4, 1),
        total_amount=total_amount,
    )
    plan = None
    if with_action_plan:
        plan = QBOActionPlan(
            task_id=uuid4(),
            action_type=QBOAction.CREATE,
            entity_type=QBOEntityType.INVOICE,
            payload={"foo": "bar"},
            confidence_score=0.42,
            reasoning="because",
        )
    routing = None
    if with_routing:
        routing = RoutingResult(
            route=RoutingDecision.EXCEPTION,
            reason="low confidence",
        )
    return BookBotTask(
        document_id=doc.document_id,
        document=doc,
        action_plan=plan,
        routing=routing,
    )


def _make_publisher(settings=None, sb_client=None):
    settings = settings or _make_settings()
    sb_client = sb_client or _make_sb_client()
    return ExceptionPublisher(sb_client, settings)


def _make_sb_client():
    """Build a ServiceBusClient mock that supports `async with` and get_queue_sender."""
    sender = MagicMock()
    sender.send_messages = AsyncMock()
    sender.__aenter__ = AsyncMock(return_value=sender)
    sender.__aexit__ = AsyncMock(return_value=None)

    sb = MagicMock()
    sb.__aenter__ = AsyncMock(return_value=sb)
    sb.__aexit__ = AsyncMock(return_value=None)
    sb.get_queue_sender = MagicMock(return_value=sender)
    sb._sender = sender  # for assertions
    return sb


# ── _publish_to_queue ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_publish_to_queue_sends_message():
    sb = _make_sb_client()
    pub = _make_publisher(sb_client=sb)
    task = _make_task()

    await pub._publish_to_queue(task, "low confidence")

    sb.get_queue_sender.assert_called_once_with("bookbot-exceptions")
    sb._sender.send_messages.assert_awaited_once()
    msg = sb._sender.send_messages.await_args.args[0]
    # Subject reflects document type
    assert msg.subject == "exception:invoice"

    # Decode body to assert payload structure
    body_bytes = msg.body if isinstance(msg.body, (bytes, str)) else b"".join(msg.body)
    body_str = body_bytes.decode() if isinstance(body_bytes, bytes) else body_bytes
    payload = json.loads(body_str)
    assert payload["task_id"] == str(task.task_id)
    assert payload["document_id"] == str(task.document_id)
    assert payload["exception_reason"] == "low confidence"
    assert payload["confidence_score"] == 0.42
    assert payload["routing_reason"] == "low confidence"
    assert payload["document_preview"]["type"] == "invoice"
    assert payload["document_preview"]["vendor"] == "ACME Corp"
    assert payload["document_preview"]["amount"] == "123.45"
    assert payload["document_preview"]["date"] == "2026-04-01"
    assert payload["document_preview"]["invoice_number"] == "INV-001"
    assert payload["exception_url"] == f"{EXCEPTION_APP_BASE_URL}/exceptions/{task.task_id}"
    assert "created_at" in payload


@pytest.mark.asyncio
async def test_publish_to_queue_handles_missing_action_plan():
    """confidence_score and proposed_action default cleanly when action_plan is None."""
    sb = _make_sb_client()
    pub = _make_publisher(sb_client=sb)
    task = _make_task(with_action_plan=False)

    await pub._publish_to_queue(task, "no plan")

    msg = sb._sender.send_messages.await_args.args[0]
    body_bytes = msg.body if isinstance(msg.body, (bytes, str)) else b"".join(msg.body)
    body_str = body_bytes.decode() if isinstance(body_bytes, bytes) else body_bytes
    payload = json.loads(body_str)
    assert payload["confidence_score"] == 0.0
    assert payload["proposed_action"] == {}


@pytest.mark.asyncio
async def test_publish_to_queue_handles_missing_routing():
    """When task.routing is None, routing_reason falls back to the supplied reason."""
    sb = _make_sb_client()
    pub = _make_publisher(sb_client=sb)
    task = _make_task(with_routing=False)

    await pub._publish_to_queue(task, "fallback-reason")

    msg = sb._sender.send_messages.await_args.args[0]
    body_bytes = msg.body if isinstance(msg.body, (bytes, str)) else b"".join(msg.body)
    body_str = body_bytes.decode() if isinstance(body_bytes, bytes) else body_bytes
    payload = json.loads(body_str)
    assert payload["routing_reason"] == "fallback-reason"


@pytest.mark.asyncio
async def test_publish_to_queue_handles_missing_amount_and_date():
    sb = _make_sb_client()
    pub = _make_publisher(sb_client=sb)
    task = _make_task(total_amount=None)
    task.document.document_date = None

    await pub._publish_to_queue(task, "x")

    msg = sb._sender.send_messages.await_args.args[0]
    body_bytes = msg.body if isinstance(msg.body, (bytes, str)) else b"".join(msg.body)
    body_str = body_bytes.decode() if isinstance(body_bytes, bytes) else body_bytes
    payload = json.loads(body_str)
    assert payload["document_preview"]["amount"] is None
    assert payload["document_preview"]["date"] is None


@pytest.mark.asyncio
async def test_publish_to_queue_reraises_on_sender_failure():
    sb = _make_sb_client()
    sb._sender.send_messages = AsyncMock(side_effect=RuntimeError("sb down"))
    pub = _make_publisher(sb_client=sb)
    task = _make_task()

    with pytest.raises(RuntimeError, match="sb down"):
        await pub._publish_to_queue(task, "x")


# ── _send_teams_notification ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_send_teams_notification_skipped_when_webhook_unset():
    pub = _make_publisher(settings=_make_settings(teams_webhook_url=""))
    pub._http = MagicMock()
    pub._http.post = AsyncMock()
    task = _make_task()

    await pub._send_teams_notification(task, "any reason")

    pub._http.post.assert_not_called()


@pytest.mark.asyncio
async def test_send_teams_notification_posts_card():
    pub = _make_publisher(
        settings=_make_settings(teams_webhook_url="https://teams/webhook")
    )
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    pub._http = MagicMock()
    pub._http.post = AsyncMock(return_value=resp)
    task = _make_task()

    await pub._send_teams_notification(task, "review me")

    pub._http.post.assert_awaited_once()
    args, kwargs = pub._http.post.await_args
    assert args[0] == "https://teams/webhook"
    card = kwargs["json"]
    assert card["type"] == "message"
    body = card["attachments"][0]["content"]["body"]
    fact_set = body[1]["facts"]
    fact_dict = {f["title"]: f["value"] for f in fact_set}
    assert fact_dict["Type"] == "Invoice"
    assert fact_dict["Vendor/Customer"] == "ACME Corp"
    assert fact_dict["Amount"] == "$123.45"
    assert fact_dict["Confidence"] == "42%"
    assert fact_dict["Reason"] == "review me"


@pytest.mark.asyncio
async def test_send_teams_uses_customer_hint_when_no_vendor():
    pub = _make_publisher(
        settings=_make_settings(teams_webhook_url="https://teams/webhook")
    )
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    pub._http = MagicMock()
    pub._http.post = AsyncMock(return_value=resp)
    task = _make_task(vendor_hint=None, customer_hint="Big Customer")

    await pub._send_teams_notification(task, "r")

    card = pub._http.post.await_args.kwargs["json"]
    facts = {
        f["title"]: f["value"]
        for f in card["attachments"][0]["content"]["body"][1]["facts"]
    }
    assert facts["Vendor/Customer"] == "Big Customer"


@pytest.mark.asyncio
async def test_send_teams_unknown_when_no_vendor_or_customer():
    pub = _make_publisher(
        settings=_make_settings(teams_webhook_url="https://teams/webhook")
    )
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    pub._http = MagicMock()
    pub._http.post = AsyncMock(return_value=resp)
    task = _make_task(vendor_hint=None, customer_hint=None)

    await pub._send_teams_notification(task, "r")

    card = pub._http.post.await_args.kwargs["json"]
    facts = {
        f["title"]: f["value"]
        for f in card["attachments"][0]["content"]["body"][1]["facts"]
    }
    assert facts["Vendor/Customer"] == "Unknown"


@pytest.mark.asyncio
async def test_send_teams_amount_na_when_missing():
    pub = _make_publisher(
        settings=_make_settings(teams_webhook_url="https://teams/webhook")
    )
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    pub._http = MagicMock()
    pub._http.post = AsyncMock(return_value=resp)
    task = _make_task(total_amount=None)

    await pub._send_teams_notification(task, "r")

    card = pub._http.post.await_args.kwargs["json"]
    facts = {
        f["title"]: f["value"]
        for f in card["attachments"][0]["content"]["body"][1]["facts"]
    }
    assert facts["Amount"] == "N/A"


@pytest.mark.asyncio
async def test_send_teams_truncates_long_reason():
    pub = _make_publisher(
        settings=_make_settings(teams_webhook_url="https://teams/webhook")
    )
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    pub._http = MagicMock()
    pub._http.post = AsyncMock(return_value=resp)
    task = _make_task()
    long_reason = "x" * 500

    await pub._send_teams_notification(task, long_reason)

    card = pub._http.post.await_args.kwargs["json"]
    facts = {
        f["title"]: f["value"]
        for f in card["attachments"][0]["content"]["body"][1]["facts"]
    }
    assert len(facts["Reason"]) == 200


@pytest.mark.asyncio
async def test_send_teams_notification_swallows_failure():
    """Teams failures should not raise — exception is already queued elsewhere."""
    pub = _make_publisher(
        settings=_make_settings(teams_webhook_url="https://teams/webhook")
    )
    pub._http = MagicMock()
    pub._http.post = AsyncMock(side_effect=RuntimeError("teams down"))
    task = _make_task()

    # Should not raise.
    await pub._send_teams_notification(task, "r")


@pytest.mark.asyncio
async def test_send_teams_uses_zero_confidence_when_no_action_plan():
    pub = _make_publisher(
        settings=_make_settings(teams_webhook_url="https://teams/webhook")
    )
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    pub._http = MagicMock()
    pub._http.post = AsyncMock(return_value=resp)
    task = _make_task(with_action_plan=False)

    await pub._send_teams_notification(task, "r")

    card = pub._http.post.await_args.kwargs["json"]
    facts = {
        f["title"]: f["value"]
        for f in card["attachments"][0]["content"]["body"][1]["facts"]
    }
    assert facts["Confidence"] == "0%"


# ── publish (gather both) ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_publish_calls_both_branches():
    pub = _make_publisher()
    pub._publish_to_queue = AsyncMock()
    pub._send_teams_notification = AsyncMock()
    task = _make_task()

    await pub.publish(task, "reason")

    pub._publish_to_queue.assert_awaited_once_with(task, "reason")
    pub._send_teams_notification.assert_awaited_once_with(task, "reason")


@pytest.mark.asyncio
async def test_publish_isolates_teams_failure_from_queue_publish():
    """gather(return_exceptions=True) means a teams crash shouldn't bubble up."""
    pub = _make_publisher()
    pub._publish_to_queue = AsyncMock()
    pub._send_teams_notification = AsyncMock(side_effect=RuntimeError("teams"))
    task = _make_task()

    # Should NOT raise.
    await pub.publish(task, "reason")
    pub._publish_to_queue.assert_awaited_once()


@pytest.mark.asyncio
async def test_publish_isolates_queue_failure_from_teams():
    """Even queue failures are swallowed by return_exceptions=True at this layer."""
    pub = _make_publisher()
    pub._publish_to_queue = AsyncMock(side_effect=RuntimeError("sb"))
    pub._send_teams_notification = AsyncMock()
    task = _make_task()

    # Should NOT raise — exceptions are collected as results.
    await pub.publish(task, "reason")
    pub._send_teams_notification.assert_awaited_once()


# ── create() classmethod ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_builds_servicebus_client():
    settings = _make_settings()

    with patch(
        "bookbot_orchestrator.exception_publisher.DefaultAzureCredential"
    ), patch(
        "bookbot_orchestrator.exception_publisher.ServiceBusClient"
    ) as mock_sb:
        mock_sb.return_value = MagicMock()
        pub = await ExceptionPublisher.create(settings)

    assert isinstance(pub, ExceptionPublisher)
    mock_sb.assert_called_once()
    # fully_qualified_namespace passed through
    kwargs = mock_sb.call_args.kwargs
    assert kwargs["fully_qualified_namespace"] == "sb-test.servicebus.windows.net"
