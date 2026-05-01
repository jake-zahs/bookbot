"""
tests/unit/test_memory_store.py
Unit tests for MemoryStore: store/retrieve/update/soft-delete with a mocked
asyncpg pool.
"""
from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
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

from bookbot_core.memory_store import MemoryStore  # noqa: E402
from bookbot_core.models import QBOEntityType  # noqa: E402


def _make_pool(conn):
    """Build a mock asyncpg pool whose acquire() context manager yields conn."""
    pool = MagicMock()
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool.acquire = MagicMock(return_value=acquire_cm)
    return pool


def _make_conn(fetch_result=None, execute_result="UPDATE 0"):
    conn = MagicMock()
    conn.execute = AsyncMock(return_value=execute_result)
    conn.fetch = AsyncMock(return_value=fetch_result or [])
    return conn


# ── store_embedding ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_store_embedding_executes_insert():
    conn = _make_conn()
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    task_id = uuid4()
    embedding = [0.1] * 1536

    await store.store_embedding(
        task_id=task_id,
        task_description="Pay vendor invoice",
        action_taken="created Bill",
        entity_type=QBOEntityType.BILL,
        embedding=embedding,
        outcome_score=0.95,
    )

    assert conn.execute.await_count == 1
    args = conn.execute.await_args.args
    # First arg is the SQL string; remaining args are bind params.
    assert "INSERT INTO memory_embeddings" in args[0]
    assert args[1] == str(task_id)
    assert args[2] == "Pay vendor invoice"
    assert args[3] == "created Bill"
    assert args[4] == QBOEntityType.BILL.value
    assert args[5] == embedding
    assert args[6] == 0.95


@pytest.mark.asyncio
async def test_store_embedding_default_outcome_score():
    conn = _make_conn()
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    await store.store_embedding(
        task_id=uuid4(),
        task_description="x",
        action_taken="y",
        entity_type=QBOEntityType.INVOICE,
        embedding=[0.0] * 1536,
    )

    assert conn.execute.await_args.args[6] == 0.5


# ── retrieve_similar ─────────────────────────────────────────────────────────


def _row(task_id, sim, score=0.9, entity=QBOEntityType.BILL.value):
    return {
        "task_id": str(task_id),
        "task_description": "desc",
        "action_taken": "act",
        "entity_type": entity,
        "outcome_score": score,
        "confirmed_at": datetime.now(UTC),
        "similarity": sim,
    }


@pytest.mark.asyncio
async def test_retrieve_similar_filters_by_threshold():
    """Rows below _MIN_SIMILARITY (0.75) must be excluded."""
    rows = [
        _row(uuid4(), 0.95),
        _row(uuid4(), 0.80),
        _row(uuid4(), 0.50),  # below threshold
        _row(uuid4(), 0.40),  # below threshold
    ]
    conn = _make_conn(fetch_result=rows)
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    results = await store.retrieve_similar(query_embedding=[0.1] * 1536, top_k=5)

    assert len(results) == 2
    assert all(r.similarity >= 0.75 for r in results)


@pytest.mark.asyncio
async def test_retrieve_similar_respects_top_k():
    """Should stop after top_k examples even if more are above threshold."""
    rows = [_row(uuid4(), 0.99) for _ in range(10)]
    conn = _make_conn(fetch_result=rows)
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    results = await store.retrieve_similar(query_embedding=[0.1] * 1536, top_k=3)

    assert len(results) == 3


@pytest.mark.asyncio
async def test_retrieve_similar_with_entity_filter():
    """When entity_type is supplied, the SQL gains an `AND entity_type = '...'`."""
    conn = _make_conn(fetch_result=[])
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    await store.retrieve_similar(
        query_embedding=[0.1] * 1536,
        top_k=3,
        entity_type=QBOEntityType.INVOICE,
    )

    sql = conn.fetch.await_args.args[0]
    assert "entity_type = 'Invoice'" in sql


@pytest.mark.asyncio
async def test_retrieve_similar_without_entity_filter_omits_clause():
    conn = _make_conn(fetch_result=[])
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    await store.retrieve_similar(query_embedding=[0.1] * 1536, top_k=3)

    sql = conn.fetch.await_args.args[0]
    assert "entity_type =" not in sql


@pytest.mark.asyncio
async def test_retrieve_similar_empty_result():
    conn = _make_conn(fetch_result=[])
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    results = await store.retrieve_similar(query_embedding=[0.1] * 1536)

    assert results == []


@pytest.mark.asyncio
async def test_retrieve_similar_overfetches():
    """Should pass top_k * 2 as the LIMIT parameter."""
    conn = _make_conn(fetch_result=[])
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    await store.retrieve_similar(query_embedding=[0.1] * 1536, top_k=4)

    # The 3rd positional arg to fetch is the LIMIT bind param.
    assert conn.fetch.await_args.args[2] == 8


@pytest.mark.asyncio
async def test_retrieve_similar_populates_memory_example_fields():
    task_id = uuid4()
    rows = [_row(task_id, 0.88, score=0.77, entity=QBOEntityType.BILL.value)]
    conn = _make_conn(fetch_result=rows)
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    results = await store.retrieve_similar(query_embedding=[0.1] * 1536)

    assert len(results) == 1
    ex = results[0]
    assert ex.task_id == task_id
    assert ex.task_description == "desc"
    assert ex.action_taken == "act"
    assert ex.entity_type == QBOEntityType.BILL
    assert ex.outcome_score == 0.77
    assert ex.similarity == 0.88


# ── update_outcome ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_outcome_executes_update():
    conn = _make_conn()
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    task_id = uuid4()
    await store.update_outcome(task_id=task_id, outcome_score=0.85)

    assert conn.execute.await_count == 1
    args = conn.execute.await_args.args
    assert "UPDATE memory_embeddings" in args[0]
    assert args[1] == str(task_id)
    assert args[2] == 0.85


@pytest.mark.asyncio
async def test_update_outcome_with_correction_logs_but_still_updates():
    conn = _make_conn()
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    await store.update_outcome(
        task_id=uuid4(),
        outcome_score=1.0,
        correction={"new": "payload"},
    )

    # Update still runs even when correction is supplied.
    assert conn.execute.await_count == 1


# ── soft_delete_stale ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_soft_delete_stale_returns_count():
    conn = _make_conn(execute_result="UPDATE 7")
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    count = await store.soft_delete_stale(min_outcome=0.3, age_days=90)

    assert count == 7
    args = conn.execute.await_args.args
    assert "soft_deleted = TRUE" in args[0]
    assert args[1] == 0.3
    assert args[2] == 90


@pytest.mark.asyncio
async def test_soft_delete_stale_zero_when_nothing_deleted():
    conn = _make_conn(execute_result="UPDATE 0")
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    count = await store.soft_delete_stale()

    assert count == 0


@pytest.mark.asyncio
async def test_soft_delete_stale_uses_default_args():
    conn = _make_conn(execute_result="UPDATE 1")
    pool = _make_pool(conn)
    store = MemoryStore(pool)

    await store.soft_delete_stale()

    args = conn.execute.await_args.args
    assert args[1] == 0.3
    assert args[2] == 90
