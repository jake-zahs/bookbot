"""
tests/unit/test_batch_dispatcher.py
Unit tests for bookbot_orchestrator.batch_dispatcher.

Covers:
    * BatchRequest.custom_id and to_anthropic_request shape
    * BatchSubmission round-trip via to_blob_json / from_blob_json
    * BatchResult.estimated_cost_usd
    * _estimate_cost_usd helper (correct math + 50% discount)
    * BatchDispatcher.enqueue / pending_count
    * BatchDispatcher.submit happy path + empty short-circuit
    * BatchDispatcher.collect_completed:
        - skips in-progress batches
        - swallows status lookup errors
        - swallows result-stream errors
        - parses succeeded + errored entries
        - max_batches bound
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

# Settings env: pre-seed BOOKBOT_* before any orchestrator import.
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
os.environ.setdefault("BOOKBOT_ENVIRONMENT", "test")

from bookbot_orchestrator.batch_dispatcher import (  # noqa: E402
    _BATCH_PRICE_USD_PER_1K,
    _DEFAULT_PRICE,
    DEFAULT_BATCHES_CONTAINER,
    PENDING_PREFIX,
    BatchDispatcher,
    BatchRequest,
    BatchResult,
    BatchSubmission,
    _estimate_cost_usd,
)

# ── Fakes / helpers ──────────────────────────────────────────────────────────

def _make_request(model: str = "claude-sonnet-4-6") -> BatchRequest:
    return BatchRequest(
        task_id=uuid4(),
        document_id=uuid4(),
        system_prompt="SYS",
        user_message="USER",
        model=model,
        max_tokens=2048,
    )


def _make_blob_client_mocks(*, list_blob_names: list[str] | None = None,
                            blob_data: bytes | None = None):
    """Build mocks for the layered BlobServiceClient -> Container -> Blob chain."""
    blob_client = MagicMock()
    if blob_data is not None:
        download_resp = MagicMock()
        download_resp.readall = AsyncMock(return_value=blob_data)
        blob_client.download_blob = AsyncMock(return_value=download_resp)
    else:
        blob_client.download_blob = AsyncMock()
    blob_client.upload_blob = AsyncMock(return_value=None)
    blob_client.delete_blob = AsyncMock(return_value=None)

    container_client = MagicMock()
    container_client.get_blob_client = MagicMock(return_value=blob_client)

    async def _list_blobs(name_starts_with=None):
        for name in list_blob_names or []:
            item = MagicMock()
            item.name = name
            yield item

    container_client.list_blobs = MagicMock(side_effect=_list_blobs)

    blob_service = MagicMock()
    blob_service.get_container_client = MagicMock(return_value=container_client)
    blob_service.close = AsyncMock(return_value=None)
    return blob_service, container_client, blob_client


def _make_dispatcher(blob_service, anthropic_client) -> BatchDispatcher:
    return BatchDispatcher(
        anthropic_client=anthropic_client,
        blob_service=blob_service,
        container_name=DEFAULT_BATCHES_CONTAINER,
    )


# ── BatchRequest ─────────────────────────────────────────────────────────────

def test_batch_request_custom_id_format():
    req = _make_request()
    assert req.custom_id == f"task-{req.task_id}"


def test_batch_request_to_anthropic_request_shape():
    req = _make_request()
    payload = req.to_anthropic_request()
    assert payload["custom_id"] == req.custom_id
    assert payload["params"]["model"] == "claude-sonnet-4-6"
    assert payload["params"]["max_tokens"] == 2048
    assert payload["params"]["system"] == "SYS"
    assert payload["params"]["messages"] == [
        {"role": "user", "content": "USER"}
    ]


# ── BatchSubmission round-trip ───────────────────────────────────────────────

def test_batch_submission_to_and_from_blob_json():
    sub = BatchSubmission(
        batch_id="msgbatch_abc",
        cycle_id="cycle-xyz",
        submitted_at=datetime(2026, 4, 26, 13, 0, 0, tzinfo=UTC),
        model="claude-sonnet-4-6",
        tasks=[
            {"task_id": "t1", "document_id": "d1", "custom_id": "task-t1"},
        ],
    )
    raw = sub.to_blob_json()
    parsed = json.loads(raw)
    # task_count is computed but should be present in serialized JSON
    assert parsed["task_count"] == 1
    assert parsed["batch_id"] == "msgbatch_abc"

    restored = BatchSubmission.from_blob_json(raw)
    assert restored.batch_id == sub.batch_id
    assert restored.cycle_id == sub.cycle_id
    assert restored.model == sub.model
    assert restored.task_count == 1
    assert restored.tasks[0]["custom_id"] == "task-t1"


def test_batch_submission_task_count_zero_default():
    sub = BatchSubmission(
        batch_id="b",
        cycle_id="c",
        submitted_at=datetime.now(UTC),
        model="claude-sonnet-4-6",
    )
    assert sub.task_count == 0


# ── _estimate_cost_usd ───────────────────────────────────────────────────────

def test_estimate_cost_uses_50_percent_discount():
    # 1000 input + 1000 output @ default sonnet rates → 0.003 + 0.015 = 0.018
    # × 0.5 batches discount = 0.009
    cost = _estimate_cost_usd(_DEFAULT_PRICE, 1000, 1000)
    assert abs(cost - 0.009) < 1e-9


def test_estimate_cost_zero_tokens_zero_cost():
    assert _estimate_cost_usd(_DEFAULT_PRICE, 0, 0) == 0.0


def test_estimate_cost_haiku_cheaper_than_sonnet():
    sonnet = _estimate_cost_usd(_BATCH_PRICE_USD_PER_1K["claude-sonnet-4-6"], 1000, 1000)
    haiku = _estimate_cost_usd(_BATCH_PRICE_USD_PER_1K["claude-haiku-4-5-20251001"], 1000, 1000)
    assert haiku < sonnet


# ── BatchResult ──────────────────────────────────────────────────────────────

def test_batch_result_estimated_cost_uses_default_pricing():
    res = BatchResult(
        custom_id="task-1",
        task_id=uuid4(),
        succeeded=True,
        raw_text="ok",
        input_tokens=1000,
        output_tokens=1000,
        error_message=None,
    )
    # Equivalent to the helper at default sonnet rates with batch discount.
    expected = _estimate_cost_usd(_DEFAULT_PRICE, 1000, 1000)
    assert abs(res.estimated_cost_usd - expected) < 1e-12


# ── enqueue / pending_count ──────────────────────────────────────────────────

def test_enqueue_and_pending_count():
    blob_service, _, _ = _make_blob_client_mocks()
    anthro = MagicMock()
    d = _make_dispatcher(blob_service, anthro)
    assert d.pending_count == 0
    d.enqueue(_make_request())
    d.enqueue(_make_request())
    assert d.pending_count == 2


# ── submit ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_submit_returns_none_when_pending_empty():
    blob_service, _, _ = _make_blob_client_mocks()
    anthro = MagicMock()
    d = _make_dispatcher(blob_service, anthro)
    result = await d.submit(cycle_id="cycle-1")
    assert result is None


@pytest.mark.asyncio
async def test_submit_happy_path_persists_and_clears_buffer():
    blob_service, container, blob_client = _make_blob_client_mocks()

    # Anthropic returns a fake batch object with .id
    fake_batch = MagicMock()
    fake_batch.id = "msgbatch_zzz"
    anthro = MagicMock()
    anthro.messages = MagicMock()
    anthro.messages.batches = MagicMock()
    anthro.messages.batches.create = AsyncMock(return_value=fake_batch)

    d = _make_dispatcher(blob_service, anthro)
    r1 = _make_request()
    r2 = _make_request()
    d.enqueue(r1)
    d.enqueue(r2)

    submission = await d.submit(cycle_id="cycle-1")
    assert submission is not None
    assert submission.batch_id == "msgbatch_zzz"
    assert submission.task_count == 2
    assert submission.cycle_id == "cycle-1"
    # Source-of-truth handoff: pending buffer cleared.
    assert d.pending_count == 0
    # Anthropic was called with our requests.
    create_args = anthro.messages.batches.create.await_args.kwargs
    assert "requests" in create_args
    assert len(create_args["requests"]) == 2
    # Pending blob was uploaded under pending/{cycle_id}.json
    container.get_blob_client.assert_called_with(f"{PENDING_PREFIX}cycle-1.json")
    assert blob_client.upload_blob.await_count == 1


@pytest.mark.asyncio
async def test_submit_picks_first_request_model():
    blob_service, _, _ = _make_blob_client_mocks()

    fake_batch = MagicMock()
    fake_batch.id = "msgbatch_abc"
    anthro = MagicMock()
    anthro.messages = MagicMock()
    anthro.messages.batches = MagicMock()
    anthro.messages.batches.create = AsyncMock(return_value=fake_batch)

    d = _make_dispatcher(blob_service, anthro)
    d.enqueue(_make_request(model="claude-haiku-4-5-20251001"))
    d.enqueue(_make_request(model="claude-sonnet-4-6"))
    submission = await d.submit(cycle_id="cycle-2")
    # Model is taken from the first request (NOT mixed-tier resolution)
    assert submission.model == "claude-haiku-4-5-20251001"


# ── collect_completed ────────────────────────────────────────────────────────

def _build_pending_blob_data(task_ids: list[UUID]) -> bytes:
    sub = BatchSubmission(
        batch_id="msgbatch_collect",
        cycle_id="cycle-collect",
        submitted_at=datetime.now(UTC),
        model="claude-sonnet-4-6",
        tasks=[
            {"task_id": str(tid), "document_id": str(uuid4()),
             "custom_id": f"task-{tid}"}
            for tid in task_ids
        ],
    )
    return sub.to_blob_json().encode("utf-8")


def _make_status(processing_status: str) -> MagicMock:
    s = MagicMock()
    s.processing_status = processing_status
    return s


def _make_result_entry(custom_id: str, *, succeeded: bool,
                       text: str = "ok", input_tokens: int = 100,
                       output_tokens: int = 200,
                       err_msg: str = "boom") -> MagicMock:
    entry = MagicMock()
    entry.custom_id = custom_id
    if succeeded:
        entry.result.type = "succeeded"
        msg = MagicMock()
        content_block = MagicMock()
        content_block.type = "text"
        content_block.text = text
        msg.content = [content_block]
        msg.usage.input_tokens = input_tokens
        msg.usage.output_tokens = output_tokens
        entry.result.message = msg
    else:
        entry.result.type = "errored"
        err = MagicMock()
        err.error = MagicMock()
        err.error.message = err_msg
        entry.result.error = err
    return entry


async def _async_iter(items):
    for x in items:
        yield x


@pytest.mark.asyncio
async def test_collect_completed_skips_in_progress_batches():
    task_id = uuid4()
    blob_service, container, blob_client = _make_blob_client_mocks(
        list_blob_names=[f"{PENDING_PREFIX}cycle-collect.json"],
        blob_data=_build_pending_blob_data([task_id]),
    )

    anthro = MagicMock()
    anthro.messages = MagicMock()
    anthro.messages.batches = MagicMock()
    anthro.messages.batches.retrieve = AsyncMock(
        return_value=_make_status("in_progress")
    )
    anthro.messages.batches.results = AsyncMock()  # should not be called

    d = _make_dispatcher(blob_service, anthro)
    completed = await d.collect_completed()
    assert completed == []
    anthro.messages.batches.results.assert_not_called()


@pytest.mark.asyncio
async def test_collect_completed_swallows_status_lookup_error():
    blob_service, _, _ = _make_blob_client_mocks(
        list_blob_names=[f"{PENDING_PREFIX}cycle-c.json"],
        blob_data=_build_pending_blob_data([uuid4()]),
    )
    anthro = MagicMock()
    anthro.messages = MagicMock()
    anthro.messages.batches = MagicMock()
    anthro.messages.batches.retrieve = AsyncMock(side_effect=RuntimeError("api down"))
    d = _make_dispatcher(blob_service, anthro)
    completed = await d.collect_completed()
    assert completed == []


@pytest.mark.asyncio
async def test_collect_completed_swallows_stream_error():
    task_id = uuid4()
    blob_service, _, _ = _make_blob_client_mocks(
        list_blob_names=[f"{PENDING_PREFIX}cycle-c.json"],
        blob_data=_build_pending_blob_data([task_id]),
    )
    anthro = MagicMock()
    anthro.messages = MagicMock()
    anthro.messages.batches = MagicMock()
    anthro.messages.batches.retrieve = AsyncMock(return_value=_make_status("ended"))
    anthro.messages.batches.results = AsyncMock(side_effect=RuntimeError("stream failed"))
    d = _make_dispatcher(blob_service, anthro)
    completed = await d.collect_completed()
    assert completed == []


@pytest.mark.asyncio
async def test_collect_completed_parses_succeeded_and_errored():
    t_ok = uuid4()
    t_fail = uuid4()
    blob_service, _, _ = _make_blob_client_mocks(
        list_blob_names=[f"{PENDING_PREFIX}cycle-c.json"],
        blob_data=_build_pending_blob_data([t_ok, t_fail]),
    )
    anthro = MagicMock()
    anthro.messages = MagicMock()
    anthro.messages.batches = MagicMock()
    anthro.messages.batches.retrieve = AsyncMock(return_value=_make_status("ended"))

    entries = [
        _make_result_entry(f"task-{t_ok}", succeeded=True, text="all good",
                           input_tokens=10, output_tokens=20),
        _make_result_entry(f"task-{t_fail}", succeeded=False,
                           err_msg="overloaded"),
    ]
    anthro.messages.batches.results = AsyncMock(return_value=_async_iter(entries))

    d = _make_dispatcher(blob_service, anthro)
    completed = await d.collect_completed()
    assert len(completed) == 1
    submission, results = completed[0]
    assert submission.batch_id == "msgbatch_collect"
    assert len(results) == 2
    by_id = {r.task_id: r for r in results}
    assert by_id[t_ok].succeeded is True
    assert by_id[t_ok].raw_text == "all good"
    assert by_id[t_ok].input_tokens == 10
    assert by_id[t_ok].output_tokens == 20
    assert by_id[t_fail].succeeded is False
    assert by_id[t_fail].error_message == "overloaded"
    assert by_id[t_fail].input_tokens == 0


@pytest.mark.asyncio
async def test_collect_completed_skips_unknown_custom_id():
    t = uuid4()
    blob_service, _, _ = _make_blob_client_mocks(
        list_blob_names=[f"{PENDING_PREFIX}cycle-c.json"],
        blob_data=_build_pending_blob_data([t]),
    )
    anthro = MagicMock()
    anthro.messages = MagicMock()
    anthro.messages.batches = MagicMock()
    anthro.messages.batches.retrieve = AsyncMock(return_value=_make_status("ended"))

    entries = [
        _make_result_entry("task-NOT-IN-SUBMISSION", succeeded=True),
        _make_result_entry(f"task-{t}", succeeded=True),
    ]
    anthro.messages.batches.results = AsyncMock(return_value=_async_iter(entries))

    d = _make_dispatcher(blob_service, anthro)
    completed = await d.collect_completed()
    submission, results = completed[0]
    # Unknown custom_id is logged + dropped, not raised.
    assert len(results) == 1
    assert results[0].task_id == t


@pytest.mark.asyncio
async def test_collect_completed_max_batches_bound():
    t = uuid4()
    pending_names = [f"{PENDING_PREFIX}cycle-{i}.json" for i in range(5)]
    blob_service, container, blob_client = _make_blob_client_mocks(
        list_blob_names=pending_names,
        blob_data=_build_pending_blob_data([t]),
    )
    anthro = MagicMock()
    anthro.messages = MagicMock()
    anthro.messages.batches = MagicMock()
    anthro.messages.batches.retrieve = AsyncMock(return_value=_make_status("ended"))

    def _results_factory(*a, **kw):
        return _async_iter([_make_result_entry(f"task-{t}", succeeded=True)])

    anthro.messages.batches.results = AsyncMock(side_effect=_results_factory)
    d = _make_dispatcher(blob_service, anthro)
    completed = await d.collect_completed(max_batches=2)
    assert len(completed) == 2


# ── aclose ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_aclose_closes_blob_service():
    blob_service, _, _ = _make_blob_client_mocks()
    anthro = MagicMock()
    d = _make_dispatcher(blob_service, anthro)
    await d.aclose()
    blob_service.close.assert_awaited_once()
