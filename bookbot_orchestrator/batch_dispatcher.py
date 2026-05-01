"""
bookbot_orchestrator/batch_dispatcher.py

Anthropic Message Batches API dispatcher with two-cycle pipelining.

Why batches
-----------
Claude's Message Batches API gives a flat 50% discount on input + output
tokens with a 24-hour SLA. Most batches actually complete in minutes to
hours, well inside our 2-hour cycle cadence. The catch: a batch is async —
you submit, you poll, and you collect later. That maps cleanly onto the
scheduled-batch orchestrator: cycle N submits, cycle N+1 (or N+2 if the
batch is slow) collects.

Lifecycle
---------
Per cycle, the orchestrator does this in order:

  1. **Collect.** Read pending batch records from Azure Blob Storage. For
     each, poll the Anthropic Batches API. If a batch has ``ended`` status,
     stream its results, route each through the confidence evaluator and
     downstream queues, then archive the record under ``batches/completed/``.
     Batches still ``in_progress`` past the collection-deadline are left
     pending and re-tried next cycle.
  2. **Process incoming.** Receive Service Bus tasks queue messages.
     Build the (system, user) prompt pair via ``PromptBuilder`` and append
     each to an in-memory ``BatchRequest`` list. The Service Bus message is
     completed only after the batch *submission* succeeds (not after results
     come back) — this is intentional: the source-of-truth for "this task
     is in flight" becomes the persisted batch record, not the queue.
  3. **Submit.** If the in-memory list is non-empty, POST a single batch
     to Anthropic, persist the batch metadata blob, and return.

Cost & failure model
--------------------
* If a batch errors (``ended`` with errors, or fails to submit), the
  dispatcher re-routes the affected tasks to the exception queue. It
  does NOT auto-retry — most failures are deterministic (oversized
  prompts, malformed tool config) and benefit from human triage.
* Submission failure (network, 5xx) is retried up to ``max_attempts`` via
  the ``resilient`` decorator. If all attempts fail the source Service Bus
  messages are abandoned (delivery-count incremented; Service Bus retries
  next cycle).
* Cost telemetry: input + output tokens × per-model price × 0.5 (batches
  discount). Logged per batch as ``batch_cost_estimate``.

State files
-----------
Batches metadata lives in the Storage account, container ``orchestrator-batches``:

    pending/{cycle_id}.json     - submitted, not yet collected
    completed/{cycle_id}.json   - results collected, archived for audit

Each pending blob is a JSON object:

    {
      "batch_id": "msgbatch_abc123",
      "cycle_id": "cycle-...",
      "submitted_at": "2026-04-26T13:00:00Z",
      "task_count": 47,
      "model": "claude-sonnet-4-6",
      "tasks": [
        {"task_id": "...", "document_id": "...", "custom_id": "task-..."}
      ]
    }

Tests
-----
The dispatcher is constructed from injected components (anthropic client,
blob client, etc.) so tests can pass fakes without touching the network.
See tests/unit/test_batch_dispatcher.py.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import anthropic
from azure.core.exceptions import ResourceNotFoundError
from azure.identity.aio import DefaultAzureCredential
from azure.storage.blob.aio import BlobServiceClient

from bookbot_core.error_handling import resilient
from bookbot_core.logging import get_logger

logger = get_logger(__name__)

DEFAULT_BATCHES_CONTAINER = "orchestrator-batches"
PENDING_PREFIX = "pending/"
COMPLETED_PREFIX = "completed/"

# Anthropic standard (non-discounted) price table — USD per 1K tokens.
# The Batches API applies a 50% discount, which is multiplied in by
# `_estimate_cost_usd`. Refresh values from the public pricing page when
# rates change. These are conservative placeholders; track the canonical
# numbers in App Configuration so updates don't require a redeploy.
_BATCH_PRICE_USD_PER_1K = {
    "claude-sonnet-4-6": {"input": 0.003, "output": 0.015},
    "claude-sonnet-4-20250514": {"input": 0.003, "output": 0.015},
    "claude-haiku-4-5-20251001": {"input": 0.0008, "output": 0.004},
}
_DEFAULT_PRICE = {"input": 0.003, "output": 0.015}


# ── Data classes ─────────────────────────────────────────────────────────────

@dataclass
class BatchRequest:
    """A single task to include in the next outgoing batch.

    custom_id is the Anthropic-side handle that lets us correlate batch
    results back to BookBot tasks. We use ``task-{task_id}`` so it's both
    stable and human-readable when scrolling through the JSONL.

    doc_type / vendor_hint / amount_str are minimal document metadata
    persisted alongside the batch record so the collect phase can build
    exception payloads without re-fetching the original document.
    """
    task_id: UUID
    document_id: UUID
    system_prompt: str
    user_message: str
    model: str
    max_tokens: int
    # Document snapshot for exception routing during collect phase
    doc_type: str = "unknown"
    vendor_hint: str | None = None
    amount_str: str | None = None

    @property
    def custom_id(self) -> str:
        return f"task-{self.task_id}"

    def to_anthropic_request(self) -> dict[str, Any]:
        return {
            "custom_id": self.custom_id,
            "params": {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "system": self.system_prompt,
                "messages": [{"role": "user", "content": self.user_message}],
            },
        }


@dataclass
class BatchSubmission:
    """Persisted record of a submitted batch."""
    batch_id: str
    cycle_id: str
    submitted_at: datetime
    model: str
    tasks: list[dict[str, str]] = field(default_factory=list)

    @property
    def task_count(self) -> int:
        return len(self.tasks)

    def to_blob_json(self) -> str:
        return json.dumps(
            {
                "batch_id": self.batch_id,
                "cycle_id": self.cycle_id,
                "submitted_at": self.submitted_at.isoformat(),
                "model": self.model,
                "task_count": self.task_count,
                "tasks": self.tasks,
            },
            indent=2,
        )

    @classmethod
    def from_blob_json(cls, raw: str) -> BatchSubmission:
        data = json.loads(raw)
        return cls(
            batch_id=data["batch_id"],
            cycle_id=data["cycle_id"],
            submitted_at=datetime.fromisoformat(data["submitted_at"]),
            model=data["model"],
            tasks=data.get("tasks", []),
        )


@dataclass
class BatchResult:
    """A single completed result extracted from the Anthropic JSONL stream."""
    custom_id: str
    task_id: UUID
    succeeded: bool
    raw_text: str | None
    input_tokens: int
    output_tokens: int
    error_message: str | None

    @property
    def estimated_cost_usd(self) -> float:
        # Cost is computed on the parent batch using a single model rate;
        # default to Sonnet pricing here because BatchResult doesn't carry
        # model identity (the parent BatchSubmission does). The orchestrator
        # uses the parent's model for the official cost number.
        return _estimate_cost_usd(_DEFAULT_PRICE, self.input_tokens, self.output_tokens)


# ── Dispatcher ───────────────────────────────────────────────────────────────

class BatchDispatcher:
    """Submits and collects Anthropic Message Batches with state persistence.

    Construct via ``await BatchDispatcher.create(settings)``. The dispatcher
    is stateless across cycles — all in-flight state lives in blob storage.
    """

    def __init__(
        self,
        *,
        anthropic_client: anthropic.AsyncAnthropic,
        blob_service: BlobServiceClient,
        container_name: str,
    ) -> None:
        self._anthropic = anthropic_client
        self._blob = blob_service
        self._container = container_name
        self._pending: list[BatchRequest] = []

    @classmethod
    async def create(
        cls,
        settings,
        *,
        container_name: str = DEFAULT_BATCHES_CONTAINER,
    ) -> BatchDispatcher:
        anthropic_client = anthropic.AsyncAnthropic()  # reads ANTHROPIC_API_KEY
        credential = DefaultAzureCredential()
        account_url = (
            f"https://{settings.azure_storage_account_name}.blob.core.windows.net"
        )
        blob = BlobServiceClient(account_url=account_url, credential=credential)
        # Ensure container exists (idempotent).
        try:
            await blob.create_container(container_name)
        except Exception:  # noqa: BLE001
            pass
        return cls(
            anthropic_client=anthropic_client,
            blob_service=blob,
            container_name=container_name,
        )

    async def aclose(self) -> None:
        await self._blob.close()

    # ─── Stage 1: enqueue per-task prompts ────────────────────────────────────

    def enqueue(self, request: BatchRequest) -> None:
        """Add a request to the in-memory list waiting for batch submission."""
        self._pending.append(request)

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    # ─── Stage 2: submit ──────────────────────────────────────────────────────

    @resilient(operation="anthropic.batch_submit", max_attempts=3)
    async def submit(self, *, cycle_id: str) -> BatchSubmission | None:
        """Submit the in-memory list as a single batch and persist metadata.

        Returns None if there's nothing to submit (empty cycle).
        """
        if not self._pending:
            logger.info("batch_submit_skipped_empty", cycle_id=cycle_id)
            return None

        requests = [r.to_anthropic_request() for r in self._pending]
        model = self._pending[0].model

        batch = await self._anthropic.messages.batches.create(requests=requests)
        submission = BatchSubmission(
            batch_id=batch.id,
            cycle_id=cycle_id,
            submitted_at=datetime.now(UTC),
            model=model,
            tasks=[
                {
                    "task_id": str(r.task_id),
                    "document_id": str(r.document_id),
                    "custom_id": r.custom_id,
                    # Minimal document snapshot for exception routing on collect
                    "doc_type": r.doc_type,
                    "vendor_hint": r.vendor_hint,
                    "amount": r.amount_str,
                }
                for r in self._pending
            ],
        )
        await self._persist_pending(submission)

        logger.info(
            "batch_submitted",
            batch_id=submission.batch_id,
            cycle_id=cycle_id,
            task_count=submission.task_count,
            model=model,
        )
        # Clear local buffer — source of truth is now the persisted record.
        self._pending.clear()
        return submission

    # ─── Stage 3: collect ─────────────────────────────────────────────────────

    async def collect_completed(
        self,
        *,
        max_batches: int = 10,
    ) -> list[tuple[BatchSubmission, list[BatchResult]]]:
        """Poll all pending batches; return those that have ``ended`` status.

        Each returned tuple is ``(submission, results)`` where results have
        already been parsed from the JSONL stream and matched to task_ids.
        Submissions that are still in progress remain in pending storage
        and will be picked up next cycle.

        ``max_batches`` bounds how many we collect per cycle — protects
        against a runaway backlog dominating the cycle's wall-clock.
        """
        completed: list[tuple[BatchSubmission, list[BatchResult]]] = []
        async for submission in self._iter_pending():
            if len(completed) >= max_batches:
                break
            try:
                status = await self._anthropic.messages.batches.retrieve(
                    submission.batch_id
                )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "batch_status_lookup_failed",
                    batch_id=submission.batch_id,
                    error=str(exc),
                )
                continue

            if status.processing_status != "ended":
                logger.info(
                    "batch_still_in_progress",
                    batch_id=submission.batch_id,
                    status=status.processing_status,
                )
                continue

            try:
                results = await self._stream_results(submission)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "batch_result_stream_failed",
                    batch_id=submission.batch_id,
                    error=str(exc),
                )
                continue

            await self._archive_completed(submission)
            completed.append((submission, results))
            logger.info(
                "batch_collected",
                batch_id=submission.batch_id,
                cycle_id=submission.cycle_id,
                result_count=len(results),
                cost_usd=round(
                    sum(_estimate_cost_usd(
                        _BATCH_PRICE_USD_PER_1K.get(submission.model, _DEFAULT_PRICE),
                        r.input_tokens, r.output_tokens,
                    ) for r in results),
                    4,
                ),
            )

        return completed

    # ─── Internals: state persistence ─────────────────────────────────────────

    async def _persist_pending(self, submission: BatchSubmission) -> None:
        path = f"{PENDING_PREFIX}{submission.cycle_id}.json"
        container = self._blob.get_container_client(self._container)
        blob = container.get_blob_client(path)
        await blob.upload_blob(
            submission.to_blob_json().encode("utf-8"), overwrite=True
        )

    async def _archive_completed(self, submission: BatchSubmission) -> None:
        container = self._blob.get_container_client(self._container)
        src_path = f"{PENDING_PREFIX}{submission.cycle_id}.json"
        dst_path = f"{COMPLETED_PREFIX}{submission.cycle_id}.json"
        try:
            src = container.get_blob_client(src_path)
            data = await (await src.download_blob()).readall()
            dst = container.get_blob_client(dst_path)
            await dst.upload_blob(data, overwrite=True)
            await src.delete_blob()
        except ResourceNotFoundError:
            # Already archived (e.g., a duplicate collect pass).
            pass

    async def _iter_pending(self) -> Iterable[BatchSubmission]:
        container = self._blob.get_container_client(self._container)
        async for blob in container.list_blobs(name_starts_with=PENDING_PREFIX):
            try:
                blob_client = container.get_blob_client(blob.name)
                data = await (await blob_client.download_blob()).readall()
                yield BatchSubmission.from_blob_json(data.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "pending_batch_read_failed",
                    blob_name=blob.name,
                    error=str(exc),
                )
                continue

    # ─── Internals: result streaming ──────────────────────────────────────────

    async def _stream_results(
        self, submission: BatchSubmission
    ) -> list[BatchResult]:
        results: list[BatchResult] = []
        custom_id_to_task = {t["custom_id"]: t for t in submission.tasks}

        # ``results`` returns an async iterator of MessageBatchIndividualResponse.
        async for entry in await self._anthropic.messages.batches.results(
            submission.batch_id
        ):
            custom_id = entry.custom_id
            task_meta = custom_id_to_task.get(custom_id)
            if task_meta is None:
                logger.warning(
                    "batch_result_unknown_custom_id",
                    batch_id=submission.batch_id,
                    custom_id=custom_id,
                )
                continue
            task_id = UUID(task_meta["task_id"])

            if entry.result.type == "succeeded":
                msg = entry.result.message
                text = ""
                if msg.content and msg.content[0].type == "text":
                    text = msg.content[0].text
                results.append(BatchResult(
                    custom_id=custom_id,
                    task_id=task_id,
                    succeeded=True,
                    raw_text=text,
                    input_tokens=msg.usage.input_tokens,
                    output_tokens=msg.usage.output_tokens,
                    error_message=None,
                ))
            else:
                err = getattr(entry.result, "error", None)
                err_msg = (
                    err.error.message if err and getattr(err, "error", None)
                    else f"batch_result_type={entry.result.type}"
                )
                results.append(BatchResult(
                    custom_id=custom_id,
                    task_id=task_id,
                    succeeded=False,
                    raw_text=None,
                    input_tokens=0,
                    output_tokens=0,
                    error_message=err_msg,
                ))

        return results


# ── Helpers ──────────────────────────────────────────────────────────────────

def _estimate_cost_usd(
    price: dict[str, float], input_tokens: int, output_tokens: int
) -> float:
    return (
        (input_tokens / 1000.0) * price["input"]
        + (output_tokens / 1000.0) * price["output"]
    ) * 0.5  # Batches API discount


__all__ = [
    "BatchDispatcher",
    "BatchRequest",
    "BatchSubmission",
    "BatchResult",
]
