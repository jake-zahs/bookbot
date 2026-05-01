"""
bookbot_qbo/adapters/expense_purchase.py
QBO adapters for Expense (Purchase) and Purchase entities.

QBO models both credit-card charges and cash purchases as the ``Purchase``
entity.  ``BillPayment`` is used for check payments against existing Bills.
``ExpenseAdapter`` targets the QBO ``Purchase`` entity (PaymentType=CreditCard
or Cash); ``PurchaseAdapter`` also targets ``Purchase`` but is used when the
caller has already shaped the payload for check/cash purchases and wants an
explicit type separation at the BookBot layer.
"""
from __future__ import annotations

from typing import Any

from bookbot_core.logging import get_logger

logger = get_logger(__name__)


def _esc(s: str) -> str:
    """Escape single-quotes for QBO query strings."""
    return s.replace("'", "\\'")


def _vendor_id(payload: dict[str, Any]) -> str:
    return (
        (payload.get("EntityRef") or {}).get("value")
        or (payload.get("VendorRef") or {}).get("value")
        or ""
    ).strip()


async def _find_existing_purchase(
    client: Any, payload: dict[str, Any], entity_label: str
) -> dict[str, Any] | None:
    """Shared dedup check for Purchase entities (Expense and Purchase share the same QBO table)."""
    txn_date = (payload.get("TxnDate") or "").strip()
    total_amt = payload.get("TotalAmt")
    vendor_id = _vendor_id(payload)

    if not (txn_date and total_amt is not None):
        return None

    if vendor_id:
        rows = await client.query(
            f"SELECT * FROM Purchase WHERE EntityRef = '{_esc(vendor_id)}'"
            f" AND TxnDate = '{_esc(txn_date)}' MAXRESULTS 20"
        )
    else:
        rows = await client.query(
            f"SELECT * FROM Purchase WHERE TxnDate = '{_esc(txn_date)}' MAXRESULTS 50"
        )

    matching = [
        r for r in rows
        if abs(float(r.get("TotalAmt", 0)) - float(total_amt)) < 0.01
    ]
    if matching:
        return matching[0]
    return None


class ExpenseAdapter:
    """Adapter for QBO Purchase (credit-card / cash expense) entities."""

    def __init__(self, client) -> None:
        self._client = client

    async def create_expense(self, payload: dict[str, Any]) -> dict[str, Any]:
        existing = await _find_existing_purchase(self._client, payload, "Expense")
        if existing:
            logger.warning(
                "qbo_expense_skipped_duplicate",
                txn_date=payload.get("TxnDate"),
                total_amt=payload.get("TotalAmt"),
                existing_id=existing.get("Id"),
            )
            return existing
        vendor = payload.get("EntityRef", {}).get("name") or payload.get("VendorRef", {}).get("name")
        amount = payload.get("TotalAmt")
        account = payload.get("AccountRef", {}).get("name")
        logger.info(
            "qbo_create_expense",
            vendor=vendor,
            total_amt=amount,
            account=account,
        )
        payload.setdefault("sparse", False)
        resp = await self._client.post("/purchase", payload)
        return resp.get("Purchase", resp)

    async def update_expense(self, expense_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Id"] = expense_id
        payload.setdefault("sparse", True)
        vendor = payload.get("EntityRef", {}).get("name") or payload.get("VendorRef", {}).get("name")
        amount = payload.get("TotalAmt")
        logger.info(
            "qbo_update_expense",
            expense_id=expense_id,
            vendor=vendor,
            total_amt=amount,
        )
        resp = await self._client.post("/purchase", payload)
        return resp.get("Purchase", resp)

    async def void_expense(self, expense_id: str, sync_token: str) -> dict[str, Any]:
        logger.info("qbo_void_expense", expense_id=expense_id)
        resp = await self._client.post("/purchase?operation=void", {
            "Id": expense_id, "SyncToken": sync_token, "sparse": True
        })
        return resp.get("Purchase", resp)

    async def get_expense(self, expense_id: str) -> dict[str, Any]:
        resp = await self._client.get(f"/purchase/{expense_id}")
        return resp.get("Purchase", resp)


class PurchaseAdapter:
    """
    Adapter for QBO Purchase entities when routed as 'Purchase' entity_type.

    Shares the same QBO endpoint as ExpenseAdapter (/purchase) but provides
    a distinct class so callers can be explicit about the BookBot entity type.
    Typically used for cash purchases or check payments that are NOT bill
    payments (those use BillPayment).
    """

    def __init__(self, client) -> None:
        self._client = client

    async def create_purchase(self, payload: dict[str, Any]) -> dict[str, Any]:
        existing = await _find_existing_purchase(self._client, payload, "Purchase")
        if existing:
            logger.warning(
                "qbo_purchase_skipped_duplicate",
                txn_date=payload.get("TxnDate"),
                total_amt=payload.get("TotalAmt"),
                existing_id=existing.get("Id"),
            )
            return existing
        vendor = payload.get("EntityRef", {}).get("name") or payload.get("VendorRef", {}).get("name")
        amount = payload.get("TotalAmt")
        account = payload.get("AccountRef", {}).get("name")
        logger.info(
            "qbo_create_purchase",
            vendor=vendor,
            total_amt=amount,
            account=account,
        )
        payload.setdefault("sparse", False)
        resp = await self._client.post("/purchase", payload)
        return resp.get("Purchase", resp)

    async def update_purchase(self, purchase_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Id"] = purchase_id
        payload.setdefault("sparse", True)
        vendor = payload.get("EntityRef", {}).get("name") or payload.get("VendorRef", {}).get("name")
        amount = payload.get("TotalAmt")
        logger.info(
            "qbo_update_purchase",
            purchase_id=purchase_id,
            vendor=vendor,
            total_amt=amount,
        )
        resp = await self._client.post("/purchase", payload)
        return resp.get("Purchase", resp)

    async def void_purchase(self, purchase_id: str, sync_token: str) -> dict[str, Any]:
        logger.info("qbo_void_purchase", purchase_id=purchase_id)
        resp = await self._client.post("/purchase?operation=void", {
            "Id": purchase_id, "SyncToken": sync_token, "sparse": True
        })
        return resp.get("Purchase", resp)

    async def get_purchase(self, purchase_id: str) -> dict[str, Any]:
        resp = await self._client.get(f"/purchase/{purchase_id}")
        return resp.get("Purchase", resp)
