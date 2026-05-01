"""
bookbot_ingestion/budget_counter.py

Atomic per-day document counter backed by an Azure append blob.

Why append blob (vs Redis / Table Storage / Postgres)
------------------------------------------------------
* **Atomic.** Each `append_block` call is server-side atomic — the new bytes
  are committed at exactly one offset, no read–modify–write race window. The
  blob's `size` after the append IS the count of appends, no separate
  counter read needed.
* **No new infra.** Uses the storage account already provisioned in
  ``infra/main.bicep``. We can decommission Azure Cache for Redis (Session D)
  without leaving an orphaned dependency.
* **Cheap.** ~$0.045/GB/month + $0.00036 per 10K transactions. At our
  worst-case volume (200 docs × 365 days = 73K transactions/year and
  73 KB of blob data), the entire counter system costs well under $0.10/year.
* **Auditable.** Each day's blob is a pure ledger — its size is the count,
  and an Azure Storage lifecycle rule can age them out after 30 days.

How `check_daily_budget()` consumes this
----------------------------------------
``check_daily_budget(counter, sha256)`` accepts a ``DailyCounter`` callable.
``make_blob_counter(account_name)`` here returns one. The gate calls it
with today's UTC date string; we append a single byte to
``ingest-budget/{date}.log`` and return the blob's size as the count.

Container ``ingest-budget`` is created on demand on first use.

Tests do not need this module — they pass a fake async callable.
"""
from __future__ import annotations

import os
from collections.abc import Awaitable, Callable

from azure.core.exceptions import ResourceExistsError
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
from azure.storage.blob.aio import BlobServiceClient

from bookbot_core.logging import get_logger

logger = get_logger(__name__)

DEFAULT_BUDGET_CONTAINER = "ingest-budget"

DailyCounter = Callable[[str], Awaitable[int]]


def _budget_container_name() -> str:
    return os.getenv("BOOKBOT_INGEST_BUDGET_CONTAINER", DEFAULT_BUDGET_CONTAINER)


def _blob_account_url(account_name: str) -> str:
    return f"https://{account_name}.blob.core.windows.net"


def _get_credential():
    """Get credential targeting UAMI when AZURE_CLIENT_ID is set.
    Uses ManagedIdentityCredential directly (not DefaultAzureCredential chain)
    because DefaultAzureCredential is unreliable in Container Apps."""
    client_id = os.getenv("AZURE_CLIENT_ID")
    if client_id:
        return ManagedIdentityCredential(client_id=client_id)
    return DefaultAzureCredential()


def make_blob_counter(account_name: str) -> DailyCounter:
    """
    Build a ``DailyCounter`` that atomically increments today's counter via
    an Azure append blob and returns the new count.

    The returned callable opens & closes its own credential + client per
    invocation. That's the right trade-off for an Azure Function: each
    invocation is short-lived, the per-call overhead is small (~50 ms once
    DNS + AAD token are warm), and we avoid leaking handles across requests
    in a stateless host.

    Parameters
    ----------
    account_name:
        Azure Storage account name (e.g. ``settings.azure_storage_account_name``).
    """
    container_name = _budget_container_name()
    account_url = _blob_account_url(account_name)

    async def increment(date_str: str) -> int:
        blob_path = f"{date_str}.log"
        async with _get_credential() as credential:
            async with BlobServiceClient(
                account_url=account_url, credential=credential
            ) as svc:
                container = svc.get_container_client(container_name)

                # Idempotent container creation.
                try:
                    await container.create_container()
                except ResourceExistsError:
                    pass
                except Exception as exc:  # noqa: BLE001
                    # If creation failed for any other reason, surface to the
                    # caller (cost_guards' check_daily_budget will fail-open).
                    raise RuntimeError(
                        f"budget_container_create_failed: {exc}"
                    ) from exc

                blob = container.get_blob_client(blob_path)

                # Idempotent append-blob creation.
                try:
                    await blob.create_append_blob()
                except ResourceExistsError:
                    pass

                # Atomic single-byte append. The "." byte is arbitrary; only
                # the blob length matters.
                await blob.append_block(b".")

                props = await blob.get_blob_properties()
                # `size` reflects the post-append byte count, which equals
                # the number of successful appends today.
                return int(props.size)

    return increment


__all__ = ["DailyCounter", "make_blob_counter"]
