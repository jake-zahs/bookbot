"""
bookbot_qbo/adapters/invoice_bill.py
QBO adapters for Invoice and Bill entities.
"""
from __future__ import annotations

from typing import Any

from bookbot_core.logging import get_logger

logger = get_logger(__name__)


def _esc(s: str) -> str:
    """Escape single-quotes for QBO query strings."""
    return s.replace("'", "\\'")


class InvoiceAdapter:
    def __init__(self, client) -> None:
        self._client = client

    async def create_invoice(self, payload: dict[str, Any]) -> dict[str, Any]:
        existing = await self._find_existing_invoice(payload)
        if existing:
            logger.warning(
                "qbo_invoice_skipped_duplicate",
                doc_number=payload.get("DocNumber"),
                existing_id=existing.get("Id"),
                existing_doc_number=existing.get("DocNumber"),
            )
            return existing
        logger.info("qbo_create_invoice", customer=payload.get("CustomerRef", {}).get("name"))
        payload.setdefault("sparse", False)
        resp = await self._client.post("/invoice", payload)
        return resp.get("Invoice", resp)

    async def _find_existing_invoice(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        doc_number = (payload.get("DocNumber") or "").strip()
        customer_id = (payload.get("CustomerRef") or {}).get("value", "").strip()
        txn_date = (payload.get("TxnDate") or "").strip()
        total_amt = payload.get("TotalAmt")

        if doc_number and customer_id:
            rows = await self._client.query(
                f"SELECT * FROM Invoice WHERE DocNumber = '{_esc(doc_number)}' MAXRESULTS 10"
            )
            matching = [r for r in rows if (r.get("CustomerRef") or {}).get("value") == customer_id]
            if matching:
                return matching[0]

        if customer_id and txn_date and total_amt is not None:
            rows = await self._client.query(
                f"SELECT * FROM Invoice WHERE CustomerRef = '{_esc(customer_id)}'"
                f" AND TxnDate = '{_esc(txn_date)}' MAXRESULTS 20"
            )
            matching = [
                r for r in rows
                if abs(float(r.get("TotalAmt", 0)) - float(total_amt)) < 0.01
            ]
            if matching:
                return matching[0]

        return None

    async def update_invoice(self, invoice_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Id"] = invoice_id
        payload.setdefault("sparse", True)
        resp = await self._client.post("/invoice", payload)
        return resp.get("Invoice", resp)

    async def void_invoice(self, invoice_id: str, sync_token: str) -> dict[str, Any]:
        resp = await self._client.post("/invoice?operation=void", {
            "Id": invoice_id, "SyncToken": sync_token, "sparse": True
        })
        return resp.get("Invoice", resp)

    async def get_invoice(self, invoice_id: str) -> dict[str, Any]:
        resp = await self._client.get(f"/invoice/{invoice_id}")
        return resp.get("Invoice", resp)


class BillAdapter:
    def __init__(self, client) -> None:
        self._client = client

    async def create_bill(self, payload: dict[str, Any]) -> dict[str, Any]:
        existing = await self._find_existing_bill(payload)
        if existing:
            logger.warning(
                "qbo_bill_skipped_duplicate",
                doc_number=payload.get("DocNumber"),
                existing_id=existing.get("Id"),
                existing_doc_number=existing.get("DocNumber"),
            )
            return existing
        logger.info("qbo_create_bill", vendor=payload.get("VendorRef", {}).get("name"))
        resp = await self._client.post("/bill", payload)
        return resp.get("Bill", resp)

    async def _find_existing_bill(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        doc_number = (payload.get("DocNumber") or "").strip()
        vendor_id = (payload.get("VendorRef") or {}).get("value", "").strip()
        txn_date = (payload.get("TxnDate") or "").strip()
        total_amt = payload.get("TotalAmt")

        if doc_number and vendor_id:
            rows = await self._client.query(
                f"SELECT * FROM Bill WHERE DocNumber = '{_esc(doc_number)}' MAXRESULTS 10"
            )
            matching = [r for r in rows if (r.get("VendorRef") or {}).get("value") == vendor_id]
            if matching:
                return matching[0]

        if vendor_id and txn_date and total_amt is not None:
            rows = await self._client.query(
                f"SELECT * FROM Bill WHERE VendorRef = '{_esc(vendor_id)}'"
                f" AND TxnDate = '{_esc(txn_date)}' MAXRESULTS 20"
            )
            matching = [
                r for r in rows
                if abs(float(r.get("TotalAmt", 0)) - float(total_amt)) < 0.01
            ]
            if matching:
                return matching[0]

        return None

    async def update_bill(self, bill_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Id"] = bill_id
        payload.setdefault("sparse", True)
        resp = await self._client.post("/bill", payload)
        return resp.get("Bill", resp)

    async def void_bill(self, bill_id: str, sync_token: str) -> dict[str, Any]:
        resp = await self._client.post("/bill?operation=void", {
            "Id": bill_id, "SyncToken": sync_token, "sparse": True
        })
        return resp.get("Bill", resp)
