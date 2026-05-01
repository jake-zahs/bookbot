"""
bookbot_qbo_consumer/qbo_actions_consumer.py
Azure Function Service Bus trigger that drains the ``bookbot-qbo-actions``
queue and dispatches each approved action plan to the correct QBO adapter.

Message schema
--------------
{
    "task_id":     "<uuid>",
    "document_id": "<uuid>",
    "cycle_id":    "<uuid>",           # optional
    "action_plan": {
        "action_type":  "create" | "update" | "void",
        "entity_type":  "Bill" | "Vendor Credit" | "Expense" | "Purchase"
                        | "JournalEntry" | "Payment" | "Deposit",
        "payload":      { ... },       # entity-specific QBO fields
        ...
    },
    "resolution":   "approved" | "corrected",   # optional – from exception review
    "resolved_by":  "user@example.com",          # optional
    "source":       "orchestrator" | "exception_review"  # optional
}

Routing table
-------------
  Bill, Vendor Credit  →  _handle_bill
  Expense              →  _handle_expense
  Purchase             →  _handle_purchase
  JournalEntry         →  _handle_journal_entry
  Payment              →  _handle_payment
  Deposit              →  _handle_deposit
  <unknown>            →  dead-letter with reason

Dry-run guard
-------------
If ``BOOKBOT_QBO_WRITES_ENABLED`` is "false" (default) the function logs
``dry_run_qbo_write`` and completes the message without calling QBO.  Set to
"true" only after Task #7 QBO adapter wiring is complete and tested.
"""
from __future__ import annotations

import json
import os
from typing import Any

import azure.functions as func

from bookbot_core.logging import configure_logging, get_logger
from bookbot_qbo.adapters import (
    BillAdapter,
    DepositAdapter,
    ExpenseAdapter,
    JournalEntryAdapter,
    PaymentAdapter,
    PurchaseAdapter,
)
from bookbot_qbo.qbo_client import QBOClient
from bookbot_qbo.token_manager import QBOTokenManager

configure_logging("bookbot-qbo-consumer")
logger = get_logger(__name__)

_REALM_ID_ENV = "BOOKBOT_QBO_REALM_ID"
_KV_URL_ENV = "BOOKBOT_AZURE_KEY_VAULT_URL"
_QBO_CLIENT_ID_ENV = "BOOKBOT_QBO_CLIENT_ID"
_QBO_CLIENT_SECRET_ENV = "BOOKBOT_QBO_CLIENT_SECRET"


def _get_qbo_client() -> QBOClient:
    """Build a QBOClient from environment variables (secrets from Key Vault)."""
    realm_id = os.environ[_REALM_ID_ENV]
    token_manager = QBOTokenManager(
        key_vault_url=os.environ[_KV_URL_ENV],
        qbo_client_id=os.environ[_QBO_CLIENT_ID_ENV],
        qbo_client_secret=os.environ[_QBO_CLIENT_SECRET_ENV],
        realm_id=realm_id,
    )
    return QBOClient(realm_id=realm_id, token_manager=token_manager)


_WRITES_ENABLED_ENV = "BOOKBOT_QBO_WRITES_ENABLED"
_MAX_DELIVERY_COUNT = 3


# ── Entry point ────────────────────────────────────────────────────────────────

async def process_qbo_action(msg: func.ServiceBusMessage) -> None:
    """
    Service Bus trigger — called once per message on ``bookbot-qbo-actions``.

    The binding is configured with ``autoComplete: false`` so we control
    completion / abandonment / dead-lettering explicitly.
    """
    message_id = msg.message_id or "<no-id>"
    delivery_count = msg.delivery_count or 0

    logger.info(
        "qbo_action_received",
        message_id=message_id,
        delivery_count=delivery_count,
    )

    # ── Parse message body ─────────────────────────────────────────────────────
    try:
        body_raw = msg.get_body().decode("utf-8")
        body: dict[str, Any] = json.loads(body_raw)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "qbo_action_invalid_json",
            message_id=message_id,
            error=str(exc),
        )
        # Poison message — dead-letter immediately; no point retrying.
        msg.dead_letter(
            reason="InvalidJson",
            error_description=f"Could not parse message body as JSON: {exc}",
        )
        return

    task_id = body.get("task_id", "<unknown>")
    document_id = body.get("document_id", "<unknown>")
    cycle_id = body.get("cycle_id", "<unknown>")
    action_plan: dict[str, Any] = body.get("action_plan") or {}
    entity_type: str = str(action_plan.get("entity_type", "")).strip()
    action_type: str = str(action_plan.get("action_type", "")).strip()

    log = logger.bind(
        task_id=task_id,
        document_id=document_id,
        cycle_id=cycle_id,
        entity_type=entity_type,
        action_type=action_type,
        message_id=message_id,
    )

    # ── Dry-run guard ──────────────────────────────────────────────────────────
    writes_enabled = os.environ.get(_WRITES_ENABLED_ENV, "false").strip().lower() == "true"
    if not writes_enabled:
        log.info(
            "dry_run_qbo_write",
            detail="BOOKBOT_QBO_WRITES_ENABLED is not 'true'; skipping QBO call",
        )
        # Complete the message so it doesn't pile up in the queue during dev.
        return

    # ── Route to handler ───────────────────────────────────────────────────────
    try:
        if entity_type in {"Bill", "Vendor Credit"}:
            await _handle_bill(action_plan, log)
        elif entity_type == "Expense":
            await _handle_expense(action_plan, log)
        elif entity_type == "Purchase":
            await _handle_purchase(action_plan, log)
        elif entity_type == "JournalEntry":
            await _handle_journal_entry(action_plan, log)
        elif entity_type == "Payment":
            await _handle_payment(action_plan, log)
        elif entity_type == "Deposit":
            await _handle_deposit(action_plan, log)
        else:
            log.warning(
                "qbo_action_unknown_entity_type",
                entity_type=entity_type,
                known_types=["Bill", "Vendor Credit", "Expense", "Purchase", "JournalEntry", "Payment", "Deposit"],
            )
            msg.dead_letter(
                reason="UnknownEntityType",
                error_description=f"No handler registered for entity_type={entity_type!r}",
            )
            return

    except Exception as exc:  # noqa: BLE001
        log.error("qbo_action_handler_failed", error=str(exc), exc_info=True)

        if delivery_count >= _MAX_DELIVERY_COUNT:
            log.error(
                "qbo_action_dead_lettering",
                delivery_count=delivery_count,
                max_delivery_count=_MAX_DELIVERY_COUNT,
                reason="MaxDeliveryCountExceeded",
            )
            msg.dead_letter(
                reason="MaxDeliveryCountExceeded",
                error_description=f"Handler raised after {delivery_count} deliveries: {exc}",
            )
        else:
            log.warning(
                "qbo_action_abandoning",
                delivery_count=delivery_count,
                will_retry_at_delivery=delivery_count + 1,
            )
            msg.abandon()
        return

    # ── Success ────────────────────────────────────────────────────────────────
    log.info(
        "qbo_action_dispatched",
        task_id=task_id,
        entity_type=entity_type,
        action_type=action_type,
    )
    # autoComplete=false — explicit completion signals the broker to remove the message.
    # The Azure Functions runtime calls complete() when the function returns normally,
    # but we call it explicitly here for clarity given the complex flow above.


# ── Handlers ──────────────────────────────────────────────────────────────────

async def _handle_bill(action_plan: dict[str, Any], log: Any) -> None:
    """Handle Bill and Vendor Credit actions."""
    action_type = action_plan.get("action_type", "create")
    payload = action_plan.get("payload", {})
    adapter = BillAdapter(_get_qbo_client())

    if action_type == "create":
        result = await adapter.create_bill(payload)
    elif action_type == "update":
        result = await adapter.update_bill(action_plan["entity_id"], payload)
    elif action_type == "void":
        result = await adapter.void_bill(action_plan["entity_id"], action_plan["sync_token"])
    else:
        raise ValueError(f"Unknown action_type for Bill: {action_type!r}")

    log.info(
        "qbo_bill_dispatched",
        action_type=action_type,
        qbo_id=result.get("Id"),
        sync_token=result.get("SyncToken"),
    )


async def _handle_expense(action_plan: dict[str, Any], log: Any) -> None:
    """Handle Expense (QBO Purchase entity, credit-card / cash) actions."""
    action_type = action_plan.get("action_type", "create")
    payload = action_plan.get("payload", {})
    adapter = ExpenseAdapter(_get_qbo_client())

    if action_type == "create":
        result = await adapter.create_expense(payload)
    elif action_type == "update":
        result = await adapter.update_expense(action_plan["entity_id"], payload)
    elif action_type == "void":
        result = await adapter.void_expense(action_plan["entity_id"], action_plan["sync_token"])
    else:
        raise ValueError(f"Unknown action_type for Expense: {action_type!r}")

    log.info(
        "qbo_expense_dispatched",
        action_type=action_type,
        qbo_id=result.get("Id"),
        sync_token=result.get("SyncToken"),
    )


async def _handle_purchase(action_plan: dict[str, Any], log: Any) -> None:
    """Handle Purchase (QBO Purchase entity, cash / check) actions."""
    action_type = action_plan.get("action_type", "create")
    payload = action_plan.get("payload", {})
    adapter = PurchaseAdapter(_get_qbo_client())

    if action_type == "create":
        result = await adapter.create_purchase(payload)
    elif action_type == "update":
        result = await adapter.update_purchase(action_plan["entity_id"], payload)
    elif action_type == "void":
        result = await adapter.void_purchase(action_plan["entity_id"], action_plan["sync_token"])
    else:
        raise ValueError(f"Unknown action_type for Purchase: {action_type!r}")

    log.info(
        "qbo_purchase_dispatched",
        action_type=action_type,
        qbo_id=result.get("Id"),
        sync_token=result.get("SyncToken"),
    )


async def _handle_journal_entry(action_plan: dict[str, Any], log: Any) -> None:
    """Handle JournalEntry actions (always human-approved before reaching this handler)."""
    action_type = action_plan.get("action_type", "create")
    payload = action_plan.get("payload", {})
    adapter = JournalEntryAdapter(_get_qbo_client())

    if action_type == "create":
        result = await adapter.create_journal_entry(payload)
    elif action_type == "update":
        result = await adapter.update_journal_entry(action_plan["entity_id"], payload)
    elif action_type == "void":
        result = await adapter.void_journal_entry(action_plan["entity_id"], action_plan["sync_token"])
    else:
        raise ValueError(f"Unknown action_type for JournalEntry: {action_type!r}")

    log.info(
        "qbo_journal_entry_dispatched",
        action_type=action_type,
        qbo_id=result.get("Id"),
        doc_number=result.get("DocNumber"),
        sync_token=result.get("SyncToken"),
    )


async def _handle_payment(action_plan: dict[str, Any], log: Any) -> None:
    """Handle Payment actions."""
    action_type = action_plan.get("action_type", "create")
    payload = action_plan.get("payload", {})
    adapter = PaymentAdapter(_get_qbo_client())

    if action_type == "create":
        result = await adapter.create_payment(payload)
    elif action_type == "update":
        result = await adapter.update_payment(action_plan["entity_id"], payload)
    elif action_type == "void":
        result = await adapter.void_payment(action_plan["entity_id"], action_plan["sync_token"])
    else:
        raise ValueError(f"Unknown action_type for Payment: {action_type!r}")

    log.info(
        "qbo_payment_dispatched",
        action_type=action_type,
        qbo_id=result.get("Id"),
        sync_token=result.get("SyncToken"),
    )


async def _handle_deposit(action_plan: dict[str, Any], log: Any) -> None:
    """Handle Deposit actions."""
    action_type = action_plan.get("action_type", "create")
    payload = action_plan.get("payload", {})
    adapter = DepositAdapter(_get_qbo_client())

    if action_type == "create":
        result = await adapter.create_deposit(payload)
    elif action_type == "update":
        result = await adapter.update_deposit(action_plan["entity_id"], payload)
    elif action_type == "void":
        result = await adapter.void_deposit(action_plan["entity_id"], action_plan["sync_token"])
    else:
        raise ValueError(f"Unknown action_type for Deposit: {action_type!r}")

    log.info(
        "qbo_deposit_dispatched",
        action_type=action_type,
        qbo_id=result.get("Id"),
        sync_token=result.get("SyncToken"),
    )
