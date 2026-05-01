"""
bookbot_qbo/adapters/payment.py
QBO adapters for Payment and Deposit entities.

Payment
-------
Records a customer payment against one or more open invoices.
Key fields: CustomerRef, TotalAmt, PaymentMethodRef, DepositToAccountRef,
            Line array (each line links to an open Invoice via LinkedTxn).

Deposit
-------
Records funds deposited into a bank account, potentially combining multiple
payment sources or undeposited funds.
Key fields: DepositToAccountRef, TotalAmt, Line array.
"""
from __future__ import annotations

from typing import Any

from bookbot_core.logging import get_logger

logger = get_logger(__name__)


def _esc(s: str) -> str:
    """Escape single-quotes for QBO query strings."""
    return s.replace("'", "\\'")


class PaymentAdapter:
    def __init__(self, client) -> None:
        self._client = client

    async def create_payment(self, payload: dict[str, Any]) -> dict[str, Any]:
        existing = await self._find_existing_payment(payload)
        if existing:
            logger.warning(
                "qbo_payment_skipped_duplicate",
                txn_date=payload.get("TxnDate"),
                total_amt=payload.get("TotalAmt"),
                existing_id=existing.get("Id"),
            )
            return existing
        customer = payload.get("CustomerRef", {}).get("name")
        amount = payload.get("TotalAmt")
        method = payload.get("PaymentMethodRef", {}).get("name")
        logger.info(
            "qbo_create_payment",
            customer=customer,
            total_amt=amount,
            payment_method=method,
        )
        payload.setdefault("sparse", False)
        resp = await self._client.post("/payment", payload)
        return resp.get("Payment", resp)

    async def _find_existing_payment(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        customer_id = (payload.get("CustomerRef") or {}).get("value", "").strip()
        txn_date = (payload.get("TxnDate") or "").strip()
        total_amt = payload.get("TotalAmt")

        if not (txn_date and total_amt is not None):
            return None

        if customer_id:
            rows = await self._client.query(
                f"SELECT * FROM Payment WHERE CustomerRef = '{_esc(customer_id)}'"
                f" AND TxnDate = '{_esc(txn_date)}' MAXRESULTS 20"
            )
        else:
            rows = await self._client.query(
                f"SELECT * FROM Payment WHERE TxnDate = '{_esc(txn_date)}' MAXRESULTS 50"
            )

        matching = [
            r for r in rows
            if abs(float(r.get("TotalAmt", 0)) - float(total_amt)) < 0.01
        ]
        if matching:
            return matching[0]
        return None

    async def update_payment(self, payment_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Id"] = payment_id
        payload.setdefault("sparse", True)
        customer = payload.get("CustomerRef", {}).get("name")
        amount = payload.get("TotalAmt")
        logger.info(
            "qbo_update_payment",
            payment_id=payment_id,
            customer=customer,
            total_amt=amount,
        )
        resp = await self._client.post("/payment", payload)
        return resp.get("Payment", resp)

    async def void_payment(self, payment_id: str, sync_token: str) -> dict[str, Any]:
        logger.info("qbo_void_payment", payment_id=payment_id)
        resp = await self._client.post("/payment?operation=void", {
            "Id": payment_id, "SyncToken": sync_token, "sparse": True
        })
        return resp.get("Payment", resp)

    async def get_payment(self, payment_id: str) -> dict[str, Any]:
        resp = await self._client.get(f"/payment/{payment_id}")
        return resp.get("Payment", resp)


class DepositAdapter:
    def __init__(self, client) -> None:
        self._client = client

    async def create_deposit(self, payload: dict[str, Any]) -> dict[str, Any]:
        existing = await self._find_existing_deposit(payload)
        if existing:
            logger.warning(
                "qbo_deposit_skipped_duplicate",
                txn_date=payload.get("TxnDate"),
                total_amt=payload.get("TotalAmt"),
                existing_id=existing.get("Id"),
            )
            return existing
        account = payload.get("DepositToAccountRef", {}).get("name")
        amount = payload.get("TotalAmt")
        line_count = len(payload.get("Line", []))
        logger.info(
            "qbo_create_deposit",
            deposit_to_account=account,
            total_amt=amount,
            line_count=line_count,
        )
        payload.setdefault("sparse", False)
        resp = await self._client.post("/deposit", payload)
        return resp.get("Deposit", resp)

    async def _find_existing_deposit(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        txn_date = (payload.get("TxnDate") or "").strip()
        total_amt = payload.get("TotalAmt")

        if not (txn_date and total_amt is not None):
            return None

        rows = await self._client.query(
            f"SELECT * FROM Deposit WHERE TxnDate = '{_esc(txn_date)}' MAXRESULTS 50"
        )
        matching = [
            r for r in rows
            if abs(float(r.get("TotalAmt", 0)) - float(total_amt)) < 0.01
        ]
        if matching:
            return matching[0]
        return None

    async def update_deposit(self, deposit_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Id"] = deposit_id
        payload.setdefault("sparse", True)
        account = payload.get("DepositToAccountRef", {}).get("name")
        amount = payload.get("TotalAmt")
        logger.info(
            "qbo_update_deposit",
            deposit_id=deposit_id,
            deposit_to_account=account,
            total_amt=amount,
        )
        resp = await self._client.post("/deposit", payload)
        return resp.get("Deposit", resp)

    async def void_deposit(self, deposit_id: str, sync_token: str) -> dict[str, Any]:
        logger.info("qbo_void_deposit", deposit_id=deposit_id)
        resp = await self._client.post("/deposit?operation=void", {
            "Id": deposit_id, "SyncToken": sync_token, "sparse": True
        })
        return resp.get("Deposit", resp)

    async def get_deposit(self, deposit_id: str) -> dict[str, Any]:
        resp = await self._client.get(f"/deposit/{deposit_id}")
        return resp.get("Deposit", resp)
