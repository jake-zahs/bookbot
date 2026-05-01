"""
bookbot_qbo/adapters/journal_entry.py
QBO adapter for JournalEntry entities.

JournalEntry payloads carry a ``Line`` array where each element contains a
``JournalEntryLineDetail`` with:
  - ``PostingType``:  "Debit" | "Credit"
  - ``AccountRef``:  { "value": "<id>", "name": "<name>" }

and a top-level ``Amount`` field on each line.

Note: BookBot's confidence_evaluator requires human approval before any
journal entry reaches the write queue, so this adapter is only reached
after explicit human sign-off.  The stub in entities.py that raises
RuntimeError is intentionally left in place as a guard against direct
calls from non-consumer code paths.
"""
from __future__ import annotations

from typing import Any

from bookbot_core.logging import get_logger

logger = get_logger(__name__)


def _esc(s: str) -> str:
    """Escape single-quotes for QBO query strings."""
    return s.replace("'", "\\'")


class JournalEntryAdapter:
    def __init__(self, client) -> None:
        self._client = client

    async def create_journal_entry(self, payload: dict[str, Any]) -> dict[str, Any]:
        existing = await self._find_existing_journal_entry(payload)
        if existing:
            logger.warning(
                "qbo_journal_entry_skipped_duplicate",
                doc_number=payload.get("DocNumber"),
                existing_id=existing.get("Id"),
            )
            return existing
        doc_number = payload.get("DocNumber")
        lines = payload.get("Line", [])
        total_amount = sum(
            line.get("Amount", 0) for line in lines
            if line.get("JournalEntryLineDetail", {}).get("PostingType") == "Debit"
        )
        logger.info(
            "qbo_create_journal_entry",
            doc_number=doc_number,
            line_count=len(lines),
            total_debit_amt=total_amount,
        )
        payload.setdefault("sparse", False)
        resp = await self._client.post("/journalentry", payload)
        return resp.get("JournalEntry", resp)

    async def _find_existing_journal_entry(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        doc_number = (payload.get("DocNumber") or "").strip()
        # Only dedup on DocNumber — matching JEs by amount alone is too risky
        # (e.g., recurring monthly accruals legitimately have the same amount).
        if not doc_number:
            return None
        rows = await self._client.query(
            f"SELECT * FROM JournalEntry WHERE DocNumber = '{_esc(doc_number)}' MAXRESULTS 5"
        )
        if rows:
            return rows[0]
        return None

    async def update_journal_entry(self, je_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Id"] = je_id
        payload.setdefault("sparse", True)
        doc_number = payload.get("DocNumber")
        lines = payload.get("Line", [])
        logger.info(
            "qbo_update_journal_entry",
            je_id=je_id,
            doc_number=doc_number,
            line_count=len(lines),
        )
        resp = await self._client.post("/journalentry", payload)
        return resp.get("JournalEntry", resp)

    async def void_journal_entry(self, je_id: str, sync_token: str) -> dict[str, Any]:
        logger.info("qbo_void_journal_entry", je_id=je_id)
        resp = await self._client.post("/journalentry?operation=void", {
            "Id": je_id, "SyncToken": sync_token, "sparse": True
        })
        return resp.get("JournalEntry", resp)

    async def get_journal_entry(self, je_id: str) -> dict[str, Any]:
        resp = await self._client.get(f"/journalentry/{je_id}")
        return resp.get("JournalEntry", resp)
