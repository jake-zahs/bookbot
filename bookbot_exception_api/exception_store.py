"""
bookbot_exception_api/exception_store.py
Postgres helpers for reading and writing the ``exceptions`` table.

Connection pattern
------------------
Uses per-request ``asyncpg.connect()`` (not a pool) so that each connection
acquires a fresh AAD token.  Pools cache passwords at connection-create time,
so a long-lived pool would fail after the token's ~1-hour TTL expires.

Auth
----
Production: Azure AD token via ManagedIdentityCredential.  The Function App
must have AZURE_CLIENT_ID set to the UAMI client ID (the orchestrator UAMI
is attached to the Function App by deploy_function_apps.sh so it can reuse the
same Postgres role ``caj-bookbot-prod-orchestrator`` that already has grants).

Local dev fallback: set ``BOOKBOT_POSTGRES_PASSWORD`` and the code will use
password-based auth (no token fetch).
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import asyncpg
from azure.identity.aio import ManagedIdentityCredential

from bookbot_core.logging import get_logger

logger = get_logger(__name__)

# ── Auth / connection ─────────────────────────────────────────────────────────

async def _get_pg_password() -> str:
    """Return an AAD access token for Postgres, or the static password for local dev."""
    static = os.environ.get("BOOKBOT_POSTGRES_PASSWORD", "").strip()
    if static:
        return static
    client_id = os.environ.get("AZURE_CLIENT_ID")
    async with ManagedIdentityCredential(client_id=client_id) as cred:
        token = await cred.get_token("https://ossrdbms-aad.database.windows.net/.default")
    return token.token


async def _connect() -> asyncpg.Connection:
    """Open a fresh Postgres connection with AAD token auth."""
    host = os.environ["BOOKBOT_AZURE_POSTGRES_HOST"]
    db = os.environ.get("BOOKBOT_AZURE_POSTGRES_DB", "bookbot")
    user = os.environ["BOOKBOT_AZURE_POSTGRES_USER"]
    password = await _get_pg_password()
    conn = await asyncpg.connect(
        host=host,
        database=db,
        user=user,
        password=password,
        ssl="require",
        command_timeout=10,
    )
    logger.debug("exception_store_connected")
    return conn


# ── Public interface (kept pool-compatible so callers don't change) ───────────
# "pool" here is a thin shim: callers use ``pool.acquire()`` as a context
# manager — we satisfy that by returning a connection wrapped in an object
# that supports the same protocol via a simple adapter.

class _ConnAdapter:
    """Wraps a single asyncpg connection to look like a pool acquire() result."""
    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def __aenter__(self) -> asyncpg.Connection:
        return self._conn

    async def __aexit__(self, *args: object) -> None:
        await self._conn.close()


class _ConnPool:
    """Minimal asyncpg-pool shim: each acquire() opens a new connection."""
    def acquire(self) -> _ConnAdapter:
        # acquire() is called as `async with pool.acquire() as conn:` — but
        # we need to defer the actual connect() coroutine to __aenter__.
        return _LazyConnAdapter()


class _LazyConnAdapter:
    """Opens the connection on __aenter__ so the coroutine runs inside async with."""
    def __init__(self) -> None:
        self._conn: asyncpg.Connection | None = None

    async def __aenter__(self) -> asyncpg.Connection:
        self._conn = await _connect()
        return self._conn

    async def __aexit__(self, *args: object) -> None:
        if self._conn is not None:
            await self._conn.close()


_POOL = _ConnPool()


async def get_pool() -> _ConnPool:
    """Return the connection shim (API-compatible with asyncpg pool callers)."""
    return _POOL


# ── Writes ────────────────────────────────────────────────────────────────────

async def upsert_exception(pool: asyncpg.Pool, payload: dict[str, Any]) -> str | None:
    """
    Persist a Service Bus exception payload to the ``exceptions`` table.

    Returns the ``exception_id`` (UUID string) on first insert, ``None`` if
    this ``task_id`` was already present (idempotent re-delivery).
    """
    task_id = payload.get("task_id", "")
    document_id = payload.get("document_id", "")
    reason = payload.get("exception_reason") or payload.get("routing_reason") or ""
    confidence = float(payload.get("confidence_score") or 0.0)
    proposed_action = payload.get("proposed_action") or {}
    doc_preview = payload.get("document_preview") or {}

    async with pool.acquire() as conn:
        # Guard against duplicate Service Bus deliveries using task_id.
        existing = await conn.fetchval(
            "SELECT exception_id::text FROM exceptions WHERE task_id = $1::uuid LIMIT 1",
            task_id,
        )
        if existing:
            logger.info("exception_already_persisted", task_id=task_id, exception_id=existing)
            return None

        row = await conn.fetchrow(
            """
            INSERT INTO exceptions
                (task_id, document_id, exception_reason, confidence_score,
                 proposed_action, document_preview, resolution, created_at)
            VALUES ($1::uuid, $2::uuid, $3, $4, $5::json, $6::json, 'pending', NOW())
            RETURNING exception_id::text
            """,
            task_id,
            document_id,
            reason,
            confidence,
            json.dumps(proposed_action),
            json.dumps(doc_preview),
        )

    exception_id = row["exception_id"] if row else None
    logger.info("exception_persisted", exception_id=exception_id, task_id=task_id)
    return exception_id


async def resolve_exception(
    pool: asyncpg.Pool,
    exception_id: str,
    resolution: str,
    resolved_by: str,
    correction_notes: str | None = None,
    corrected_payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Mark an exception as resolved.

    Returns the updated row dict (for downstream publishing) or ``None`` if
    the exception does not exist or was already resolved.

    ``resolution`` must be one of: ``approved``, ``corrected``, ``rejected``.
    """
    if resolution not in {"approved", "corrected", "rejected"}:
        raise ValueError(f"Invalid resolution '{resolution}'")

    correction: dict[str, Any] = {}
    if correction_notes:
        correction["notes"] = correction_notes
    if corrected_payload:
        correction["corrected_payload"] = corrected_payload

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE exceptions
            SET resolution  = $2,
                resolved_by = $3,
                resolved_at = NOW(),
                correction  = CASE WHEN $4::text IS NULL THEN NULL
                                   ELSE $4::json END
            WHERE exception_id = $1::uuid
              AND resolution = 'pending'
            RETURNING
                exception_id::text,
                task_id::text,
                document_id::text,
                exception_reason,
                proposed_action,
                document_preview,
                resolution
            """,
            exception_id,
            resolution,
            resolved_by,
            json.dumps(correction) if correction else None,
        )

    if not row:
        return None

    logger.info(
        "exception_resolved",
        exception_id=row["exception_id"],
        resolution=resolution,
        resolved_by=resolved_by,
    )
    return dict(row)


# ── Reads ─────────────────────────────────────────────────────────────────────

async def list_pending_exceptions(pool: asyncpg.Pool) -> list[dict[str, Any]]:
    """
    Return all pending exceptions, newest first, formatted for the React UI.

    The shape matches ``MOCK_EXCEPTIONS`` in ``bookbot_exception_app/index.html``
    so the front end can switch from mock data to this endpoint without any
    UI changes.
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT exception_id, task_id, document_id, exception_reason,
                   confidence_score, proposed_action, document_preview,
                   resolution, created_at
            FROM   exceptions
            WHERE  resolution = 'pending'
            ORDER  BY created_at DESC
            LIMIT  200
            """
        )

    now = datetime.now(UTC)
    result: list[dict[str, Any]] = []
    for row in rows:
        doc: dict[str, Any] = row["document_preview"] or {}
        action: dict[str, Any] = row["proposed_action"] or {}

        # created_at is timezone-aware (column has timezone=True in migration)
        created_at = row["created_at"]
        if created_at.tzinfo is None:
            # Defensive: treat naive timestamps as UTC
            created_at = created_at.replace(tzinfo=UTC)
        age_minutes = max(0, int((now - created_at).total_seconds() / 60))

        amount_raw = doc.get("amount")
        try:
            amount = float(amount_raw) if amount_raw is not None else 0.0
        except (TypeError, ValueError):
            amount = 0.0

        result.append({
            "id": str(row["exception_id"]),
            "task_id": str(row["task_id"]),
            "document_type": (doc.get("type") or "unknown").title(),
            "vendor": doc.get("vendor"),
            "customer": doc.get("customer"),
            "amount": amount,
            "confidence": float(row["confidence_score"] or 0.0),
            "reason": row["exception_reason"],
            "invoice_number": doc.get("invoice_number"),
            "document_date": doc.get("date"),
            "age_minutes": age_minutes,
            "proposed_action": action,
            # reasoning lives inside the action plan JSON
            "reasoning": action.get("reasoning", ""),
        })

    return result
