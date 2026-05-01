"""
bookbot_qbo/adapters/entities.py
Customer, Vendor, and Product adapters with fuzzy deduplication.
"""
from __future__ import annotations

from typing import Any

from rapidfuzz import fuzz, process
from rapidfuzz import utils as fuzz_utils

from bookbot_core.logging import get_logger

logger = get_logger(__name__)

_FUZZY_THRESHOLD = 80   # minimum score to consider a match


class CustomerAdapter:
    def __init__(self, client) -> None:
        self._client = client

    async def create_customer(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Check for near-duplicate before creating
        existing = await self.get_by_name_fuzzy(payload.get("DisplayName", ""))
        if existing:
            logger.warning(
                "customer_dedup_skipped_create",
                name=payload.get("DisplayName"),
                matched_id=existing["Id"],
            )
            return existing
        resp = await self._client.post("/customer", payload)
        return resp.get("Customer", resp)

    async def update_customer(self, customer_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Id"] = customer_id
        payload.setdefault("sparse", True)
        resp = await self._client.post("/customer", payload)
        return resp.get("Customer", resp)

    async def get_by_name_fuzzy(self, name: str) -> dict[str, Any] | None:
        if not name:
            return None
        rows = await self._client.query(
            "SELECT * FROM Customer WHERE Active = true MAXRESULTS 1000"
        )
        if not rows:
            return None
        names = [r.get("DisplayName", "") for r in rows]
        # rapidfuzz 3.x no longer applies the default processor automatically
        # when a scorer is passed — without it, "ACME CORP" vs "Acme Corp"
        # is case-sensitive and falls below threshold. utils.default_process
        # lowercases and strips punctuation, restoring case-insensitive match.
        match = process.extractOne(
            name,
            names,
            scorer=fuzz.token_sort_ratio,
            processor=fuzz_utils.default_process,
        )
        if match and match[1] >= _FUZZY_THRESHOLD:
            idx = names.index(match[0])
            logger.info("customer_fuzzy_match", query=name, matched=match[0], score=match[1])
            return rows[idx]
        return None


class VendorAdapter:
    def __init__(self, client) -> None:
        self._client = client

    async def create_vendor(self, payload: dict[str, Any]) -> dict[str, Any]:
        existing = await self.get_by_name_fuzzy(payload.get("DisplayName", ""))
        if existing:
            logger.warning("vendor_dedup_skipped_create", name=payload.get("DisplayName"))
            return existing
        resp = await self._client.post("/vendor", payload)
        return resp.get("Vendor", resp)

    async def update_vendor(self, vendor_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Id"] = vendor_id
        payload.setdefault("sparse", True)
        resp = await self._client.post("/vendor", payload)
        return resp.get("Vendor", resp)

    async def get_by_name_fuzzy(self, name: str) -> dict[str, Any] | None:
        if not name:
            return None
        rows = await self._client.query(
            "SELECT * FROM Vendor WHERE Active = true MAXRESULTS 1000"
        )
        if not rows:
            return None
        names = [r.get("DisplayName", "") for r in rows]
        match = process.extractOne(
            name,
            names,
            scorer=fuzz.token_sort_ratio,
            processor=fuzz_utils.default_process,
        )
        if match and match[1] >= _FUZZY_THRESHOLD:
            idx = names.index(match[0])
            return rows[idx]
        return None


class ProductAdapter:
    def __init__(self, client) -> None:
        self._client = client

    async def create_service_item(self, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Type"] = "Service"
        resp = await self._client.post("/item", payload)
        return resp.get("Item", resp)

    async def create_inventory_item(self, payload: dict[str, Any]) -> dict[str, Any]:
        payload["Type"] = "Inventory"
        payload.setdefault("TrackQtyOnHand", True)
        resp = await self._client.post("/item", payload)
        return resp.get("Item", resp)

    async def update_price(self, item_id: str, new_price: float) -> dict[str, Any]:
        resp = await self._client.post("/item", {
            "Id": item_id,
            "sparse": True,
            "UnitPrice": new_price,
        })
        return resp.get("Item", resp)


class ProjectAdapter:
    """QBO Projects are implemented as sub-customers."""
    def __init__(self, client) -> None:
        self._client = client

    async def create_project(self, name: str, parent_customer_id: str) -> dict[str, Any]:
        logger.info("qbo_create_project", name=name, parent_id=parent_customer_id)
        resp = await self._client.post("/customer", {
            "DisplayName": name,
            "ParentRef": {"value": parent_customer_id},
            "Job": True,
        })
        return resp.get("Customer", resp)

    async def close_project(self, project_id: str) -> dict[str, Any]:
        return await self._client.post("/customer", {
            "Id": project_id, "sparse": True, "Active": False
        })

    async def get_open_projects(self) -> list[dict[str, Any]]:
        return await self._client.query(
            "SELECT * FROM Customer WHERE Job = true AND Active = true MAXRESULTS 1000"
        )


class JournalEntryAdapter:
    """Journal entries ALWAYS route to exception queue — never auto-written."""
    def __init__(self, client) -> None:
        self._client = client

    async def create_journal_entry(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError(
            "JournalEntryAdapter.create_journal_entry() must never be called autonomously. "
            "Journal entries always require human review. Check confidence_evaluator.py."
        )
