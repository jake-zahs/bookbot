"""
tests/unit/test_exception_api.py
Unit tests for bookbot_exception_api — store helpers + HTTP handlers.
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ── Pool mock helper ──────────────────────────────────────────────────────────

def _mock_pool(conn):
    """Build a minimal asyncpg pool mock wired to *conn*."""
    ctx = AsyncMock(__aenter__=AsyncMock(return_value=conn), __aexit__=AsyncMock())
    pool = AsyncMock()
    pool.acquire = MagicMock(return_value=ctx)
    return pool


# ── exception_store tests ─────────────────────────────────────────────────────

class TestUpsertException:
    @pytest.fixture
    def payload(self):
        return {
            "task_id": "11111111-0000-0000-0000-000000000001",
            "document_id": "22222222-0000-0000-0000-000000000002",
            "exception_reason": "Confidence 0.42 below threshold 0.85",
            "confidence_score": 0.42,
            "proposed_action": {"action_type": "create", "entity_type": "Bill", "reasoning": "low conf"},
            "document_preview": {
                "type": "bill",
                "vendor": "Acme Corp",
                "amount": "1234.56",
                "date": "2024-01-15",
                "invoice_number": "INV-001",
            },
        }

    @pytest.mark.asyncio
    async def test_first_insert_returns_id(self, payload):
        from bookbot_exception_api.exception_store import upsert_exception

        mock_conn = AsyncMock()
        mock_conn.fetchval = AsyncMock(return_value=None)  # not already present
        mock_conn.fetchrow = AsyncMock(
            return_value={"exception_id": "eeeeeeee-0000-0000-0000-000000000001"}
        )
        mock_pool = _mock_pool(mock_conn)

        result = await upsert_exception(mock_pool, payload)
        assert result == "eeeeeeee-0000-0000-0000-000000000001"
        mock_conn.fetchrow.assert_called_once()

    @pytest.mark.asyncio
    async def test_duplicate_returns_none(self, payload):
        from bookbot_exception_api.exception_store import upsert_exception

        mock_conn = AsyncMock()
        mock_conn.fetchval = AsyncMock(return_value="eeeeeeee-0000-0000-0000-000000000001")
        mock_pool = _mock_pool(mock_conn)

        result = await upsert_exception(mock_pool, payload)
        assert result is None
        mock_conn.fetchrow.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_fields_use_defaults(self):
        from bookbot_exception_api.exception_store import upsert_exception

        minimal_payload = {
            "task_id": "11111111-0000-0000-0000-000000000001",
            "document_id": "22222222-0000-0000-0000-000000000002",
        }
        mock_conn = AsyncMock()
        mock_conn.fetchval = AsyncMock(return_value=None)
        mock_conn.fetchrow = AsyncMock(
            return_value={"exception_id": "eeeeeeee-0000-0000-0000-000000000001"}
        )
        mock_pool = _mock_pool(mock_conn)

        # Should not raise even with a minimal payload
        result = await upsert_exception(mock_pool, minimal_payload)
        assert result == "eeeeeeee-0000-0000-0000-000000000001"


class TestResolveException:
    @pytest.mark.asyncio
    async def test_approve_returns_row(self):
        from bookbot_exception_api.exception_store import resolve_exception

        mock_row = {
            "exception_id": "eeeeeeee-0000-0000-0000-000000000001",
            "task_id": "11111111-0000-0000-0000-000000000001",
            "document_id": "22222222-0000-0000-0000-000000000002",
            "exception_reason": "test",
            "proposed_action": {"action_type": "create"},
            "document_preview": {},
            "resolution": "approved",
        }
        mock_conn = AsyncMock()
        mock_conn.fetchrow = AsyncMock(return_value=mock_row)
        mock_pool = _mock_pool(mock_conn)

        result = await resolve_exception(
            mock_pool,
            "eeeeeeee-0000-0000-0000-000000000001",
            "approved",
            "jake@forgepromo.com",
        )
        assert result is not None
        assert result["resolution"] == "approved"

    @pytest.mark.asyncio
    async def test_not_found_returns_none(self):
        from bookbot_exception_api.exception_store import resolve_exception

        mock_conn = AsyncMock()
        mock_conn.fetchrow = AsyncMock(return_value=None)
        mock_pool = _mock_pool(mock_conn)

        result = await resolve_exception(
            mock_pool,
            "eeeeeeee-0000-0000-0000-000000000001",
            "approved",
            "user@example.com",
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_invalid_resolution_raises(self):
        from bookbot_exception_api.exception_store import resolve_exception

        mock_pool = AsyncMock()
        with pytest.raises(ValueError, match="Invalid resolution"):
            await resolve_exception(mock_pool, "some-id", "maybe", "user@example.com")


class TestListPendingExceptions:
    @pytest.mark.asyncio
    async def test_formats_rows_correctly(self):
        from bookbot_exception_api.exception_store import list_pending_exceptions

        created_at = datetime(2024, 4, 18, 10, 0, 0, tzinfo=UTC)
        mock_rows = [
            {
                "exception_id": "eeeeeeee-0000-0000-0000-000000000001",
                "task_id": "11111111-0000-0000-0000-000000000001",
                "document_id": "22222222-0000-0000-0000-000000000002",
                "exception_reason": "High value",
                "confidence_score": 0.91,
                "proposed_action": {"action_type": "create", "reasoning": "high val"},
                "document_preview": {
                    "type": "bill",
                    "vendor": "Acme",
                    "amount": "5500.00",
                    "date": "2024-04-18",
                    "invoice_number": "INV-001",
                },
                "resolution": "pending",
                "created_at": created_at,
            }
        ]
        mock_conn = AsyncMock()
        mock_conn.fetch = AsyncMock(return_value=mock_rows)
        mock_pool = _mock_pool(mock_conn)

        result = await list_pending_exceptions(mock_pool)
        assert len(result) == 1
        exc = result[0]
        assert exc["id"] == "eeeeeeee-0000-0000-0000-000000000001"
        assert exc["document_type"] == "Bill"
        assert exc["vendor"] == "Acme"
        assert exc["amount"] == 5500.0
        assert exc["confidence"] == 0.91
        assert exc["reasoning"] == "high val"
        assert exc["age_minutes"] >= 0  # computed from now

    @pytest.mark.asyncio
    async def test_empty_result(self):
        from bookbot_exception_api.exception_store import list_pending_exceptions

        mock_conn = AsyncMock()
        mock_conn.fetch = AsyncMock(return_value=[])
        mock_pool = _mock_pool(mock_conn)

        result = await list_pending_exceptions(mock_pool)
        assert result == []


# ── HTTP handler tests ─────────────────────────────────────────────────────────

def _make_http_req(method="GET", route_params=None, body=None, params=None):
    """Build a minimal azure.functions.HttpRequest mock."""
    req = MagicMock()
    req.method = method
    req.route_params = route_params or {}
    req.params = params or {}
    if body is not None:
        req.get_json = MagicMock(return_value=body)
    else:
        req.get_json = MagicMock(side_effect=ValueError("no body"))
    return req


class TestListExceptionsHttp:
    @pytest.mark.asyncio
    async def test_returns_exceptions_json(self):
        from bookbot_exception_api.exceptions_api import list_exceptions_http

        fake_exceptions = [
            {"id": "eeee-0001", "document_type": "Bill", "amount": 100.0, "confidence": 0.9, "age_minutes": 5}
        ]
        with (
            patch("bookbot_exception_api.exceptions_api.get_pool", new_callable=AsyncMock) as mock_pool_fn,
            patch(
                "bookbot_exception_api.exceptions_api.list_pending_exceptions",
                new_callable=AsyncMock,
            ) as mock_list,
        ):
            mock_pool_fn.return_value = AsyncMock()
            mock_list.return_value = fake_exceptions

            req = _make_http_req("GET")
            resp = await list_exceptions_http(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["count"] == 1
        assert data["exceptions"][0]["id"] == "eeee-0001"

    @pytest.mark.asyncio
    async def test_rejects_post(self):
        from bookbot_exception_api.exceptions_api import list_exceptions_http

        req = _make_http_req("POST")
        resp = await list_exceptions_http(req)
        assert resp.status_code == 405

    @pytest.mark.asyncio
    async def test_db_error_returns_500(self):
        from bookbot_exception_api.exceptions_api import list_exceptions_http

        with (
            patch("bookbot_exception_api.exceptions_api.get_pool", new_callable=AsyncMock),
            patch(
                "bookbot_exception_api.exceptions_api.list_pending_exceptions",
                new_callable=AsyncMock,
            ) as mock_list,
        ):
            mock_list.side_effect = RuntimeError("connection refused")
            req = _make_http_req("GET")
            resp = await list_exceptions_http(req)

        assert resp.status_code == 500
        data = json.loads(resp.get_body())
        assert "database_error" in data["error"]


class TestResolveExceptionHttp:
    @pytest.mark.asyncio
    async def test_approve_queues_action(self):
        from bookbot_exception_api.exceptions_api import resolve_exception_http

        resolved_row = {
            "exception_id": "eeee-0001",
            "task_id": "tttt-0001",
            "document_id": "dddd-0001",
            "exception_reason": "high value",
            "proposed_action": {"action_type": "create", "entity_type": "Bill"},
            "document_preview": {},
            "resolution": "approved",
        }
        with (
            patch("bookbot_exception_api.exceptions_api.get_pool", new_callable=AsyncMock),
            patch(
                "bookbot_exception_api.exceptions_api.resolve_exception",
                new_callable=AsyncMock,
            ) as mock_resolve,
            patch(
                "bookbot_exception_api.exceptions_api._publish_to_qbo_actions",
                new_callable=AsyncMock,
            ) as mock_pub,
        ):
            mock_resolve.return_value = resolved_row
            req = _make_http_req(
                "POST",
                route_params={"exception_id": "eeee-0001"},
                body={"resolution": "approved", "resolved_by": "jake@forgepromo.com"},
            )
            resp = await resolve_exception_http(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["ok"] is True
        assert data["qbo_queued"] is True
        mock_pub.assert_called_once()

    @pytest.mark.asyncio
    async def test_reject_does_not_queue(self):
        from bookbot_exception_api.exceptions_api import resolve_exception_http

        resolved_row = {
            "exception_id": "eeee-0001",
            "task_id": "tttt-0001",
            "document_id": "dddd-0001",
            "exception_reason": "test",
            "proposed_action": {},
            "document_preview": {},
            "resolution": "rejected",
        }
        with (
            patch("bookbot_exception_api.exceptions_api.get_pool", new_callable=AsyncMock),
            patch(
                "bookbot_exception_api.exceptions_api.resolve_exception",
                new_callable=AsyncMock,
            ) as mock_resolve,
            patch(
                "bookbot_exception_api.exceptions_api._publish_to_qbo_actions",
                new_callable=AsyncMock,
            ) as mock_pub,
        ):
            mock_resolve.return_value = resolved_row
            req = _make_http_req(
                "POST",
                route_params={"exception_id": "eeee-0001"},
                body={"resolution": "rejected", "resolved_by": "jake@forgepromo.com"},
            )
            resp = await resolve_exception_http(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["qbo_queued"] is False
        mock_pub.assert_not_called()

    @pytest.mark.asyncio
    async def test_corrected_requires_notes(self):
        from bookbot_exception_api.exceptions_api import resolve_exception_http

        with (
            patch("bookbot_exception_api.exceptions_api.get_pool", new_callable=AsyncMock),
            patch("bookbot_exception_api.exceptions_api.resolve_exception", new_callable=AsyncMock),
        ):
            req = _make_http_req(
                "POST",
                route_params={"exception_id": "eeee-0001"},
                body={"resolution": "corrected"},
            )
            resp = await resolve_exception_http(req)

        assert resp.status_code == 400
        data = json.loads(resp.get_body())
        assert data["error"] == "correction_required"

    @pytest.mark.asyncio
    async def test_not_found_returns_404(self):
        from bookbot_exception_api.exceptions_api import resolve_exception_http

        with (
            patch("bookbot_exception_api.exceptions_api.get_pool", new_callable=AsyncMock),
            patch(
                "bookbot_exception_api.exceptions_api.resolve_exception",
                new_callable=AsyncMock,
            ) as mock_resolve,
        ):
            mock_resolve.return_value = None
            req = _make_http_req(
                "POST",
                route_params={"exception_id": "no-such-id"},
                body={"resolution": "approved", "resolved_by": "user@example.com"},
            )
            resp = await resolve_exception_http(req)

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_invalid_resolution_returns_400(self):
        from bookbot_exception_api.exceptions_api import resolve_exception_http

        with patch("bookbot_exception_api.exceptions_api.get_pool", new_callable=AsyncMock):
            req = _make_http_req(
                "POST",
                route_params={"exception_id": "eeee-0001"},
                body={"resolution": "maybe"},
            )
            resp = await resolve_exception_http(req)

        assert resp.status_code == 400
        data = json.loads(resp.get_body())
        assert data["error"] == "invalid_resolution"

    @pytest.mark.asyncio
    async def test_missing_exception_id_returns_400(self):
        from bookbot_exception_api.exceptions_api import resolve_exception_http

        req = _make_http_req("POST", body={"resolution": "approved"})
        resp = await resolve_exception_http(req)
        assert resp.status_code == 400
        data = json.loads(resp.get_body())
        assert "exception_id" in data["error"]
