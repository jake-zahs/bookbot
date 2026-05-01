"""
bookbot_orchestrator/main.py
BookBot Orchestrator — Azure Container Apps Job entry point.

Architecture (event-driven, scale-to-zero)
-------------------------------------------
This process is a run-to-completion job launched by a KEDA Service Bus
scaler: it fires ONLY when >= 1 message exists in the bookbot-tasks queue.
Zero messages = zero compute = zero cost. Each invocation:

  1. Wakes Postgres if stopped (Azure Management API) and waits up to 10 min.
  2. Drains the Service Bus tasks queue for up to BOOKBOT_BATCH_DURATION_MINUTES.
  3. Routes each task through Claude -> confidence evaluator -> QBO / exception.
  4. Emits a cycle_summary log line and exits.

Cold-start sequence
-------------------
  document arrives -> ingestion Function -> bookbot-tasks queue
  KEDA sees >= 1 message -> fires this Job
  Job calls Postgres Management API start (fire-and-forget)
  Job waits for asyncpg connection (tenacity, up to 10 min)
  Postgres ready (~2-5 min) -> Job processes queue -> exits

Environment variables
---------------------
BOOKBOT_BATCH_DURATION_MINUTES   Soft time budget per cycle (default 90).
BOOKBOT_BATCH_MAX_TASKS          Hard cap on tasks pulled per cycle (500).
BOOKBOT_BATCH_DRY_RUN            "true" -> skip Claude calls and writes.
BOOKBOT_AZURE_SUBSCRIPTION_ID    Used to build Postgres Management API URL.
BOOKBOT_AZURE_RESOURCE_GROUP     Same.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import asyncpg
import httpx
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
from azure.servicebus import ServiceBusMessage
from azure.servicebus.aio import ServiceBusClient
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception_type,
    stop_after_delay,
    wait_exponential,
)

from bookbot_core.claude_client import SIMPLE_TASK_TYPES, BookBotClaudeClient, ClaudeAPIError
from bookbot_core.config import get_settings
from bookbot_core.feature_flags import FeatureFlagClient
from bookbot_core.logging import (
    bind_task_context,
    clear_task_context,
    configure_logging,
    get_logger,
)
from bookbot_core.models import BookBotTask, DocumentType, NormalizedDocument, TaskStatus
from bookbot_core.notifier import BookBotNotifier
from bookbot_orchestrator.batch_dispatcher import BatchDispatcher, BatchRequest
from bookbot_orchestrator.confidence_evaluator import ConfidenceEvaluator
from bookbot_orchestrator.exception_publisher import ExceptionPublisher
from bookbot_orchestrator.prompt_builder import PromptBuilder
from bookbot_recon.bank_recon import run_reconciliation

logger = get_logger(__name__)

DEFAULT_BATCH_DURATION_MINUTES = 90
DEFAULT_BATCH_MAX_TASKS = 500

# Max seconds to wait for Postgres after a cold start.
# Azure Postgres Flexible Server starts in ~2-5 min; 10 min is safe headroom.
_PG_WAIT_SECONDS = 600


# ── Postgres cold-start helpers ───────────────────────────────────────────────

def _uami_credential():
    """Return a credential targeting the UAMI when AZURE_CLIENT_ID is set.

    Uses ManagedIdentityCredential directly (not DefaultAzureCredential chain)
    because DefaultAzureCredential is unreliable in Container Apps Jobs —
    the credential chain probes multiple sources before reaching IMDS, and
    any transient failure in earlier probes (EnvironmentCredential,
    WorkloadIdentityCredential) raises "Unable to load the proper Managed
    Identity" instead of falling through cleanly.

    ManagedIdentityCredential with an explicit client_id goes directly to the
    Container Apps IMDS endpoint (http://169.254.169.254/metadata/identity)
    and works reliably.

    Falls back to DefaultAzureCredential() for local development where
    AZURE_CLIENT_ID is not set (developer's own Azure CLI credential is used).
    """
    client_id = os.getenv("AZURE_CLIENT_ID")
    if client_id:
        return ManagedIdentityCredential(client_id=client_id)
    return DefaultAzureCredential()


async def _get_pg_password() -> str:
    """Obtain a short-lived AAD token for the Postgres data-plane audience.

    Azure Database for PostgreSQL Flexible Server (AAD-only mode) requires
    an OAuth2 bearer token as the connection password.  The token is scoped
    to the ossrdbms-aad audience and is valid for ~1 hour — we refresh on
    each connection attempt so cold-start retries always use a fresh token.
    """
    async with _uami_credential() as credential:
        token = await credential.get_token(
            "https://ossrdbms-aad.database.windows.net/.default"
        )
    return token.token


async def _trigger_postgres_start(settings) -> None:
    """Call Azure Management API to start Postgres. Fire-and-forget."""
    sub = settings.azure_subscription_id
    rg = settings.azure_resource_group
    host = settings.azure_postgres_host
    if not sub or not rg or not host:
        logger.debug("pg_start_skipped_no_context")
        return

    server_name = host.replace(".postgres.database.azure.com", "")
    url = (
        f"https://management.azure.com/subscriptions/{sub}"
        f"/resourceGroups/{rg}"
        f"/providers/Microsoft.DBforPostgreSQL/flexibleServers/{server_name}"
        f"/start?api-version=2022-12-01"
    )
    try:
        async with _uami_credential() as credential:
            token = await credential.get_token(
                "https://management.azure.com/.default"
            )
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {token.token}"},
            )
        if resp.status_code in (200, 202, 204):
            logger.info(
                "pg_start_triggered",
                server=server_name,
                status=resp.status_code,
            )
        elif resp.status_code == 409:
            logger.info(
                "pg_start_already_running_or_transitioning",
                server=server_name,
            )
        else:
            logger.warning(
                "pg_start_unexpected_status",
                server=server_name,
                status=resp.status_code,
                body=resp.text[:200],
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("pg_start_api_call_failed", error=str(exc))


async def _wait_for_postgres(settings) -> None:
    """Block until Postgres TCP connection succeeds or timeout expires.

    AAD-only Postgres (passwordAuth: Disabled) requires an OAuth2 bearer
    token as the connection password.  We refresh the token on every attempt
    so that long cold-start waits don't fail due to a stale token.
    """
    attempt = 0
    last_error: str = ""
    try:
        async for att in AsyncRetrying(
            retry=retry_if_exception_type(Exception),
            wait=wait_exponential(multiplier=1, min=5, max=60),
            stop=stop_after_delay(_PG_WAIT_SECONDS),
            reraise=False,
        ):
            with att:
                attempt += 1
                logger.info("pg_connection_attempt", attempt=attempt)
                try:
                    pg_password = await _get_pg_password()
                    conn = await asyncpg.connect(
                        host=settings.azure_postgres_host,
                        port=5432,
                        user=settings.azure_postgres_user,
                        password=pg_password,
                        database=settings.azure_postgres_db,
                        ssl="require",
                        timeout=10,
                    )
                    await conn.close()
                    logger.info("pg_connection_ready", attempt=attempt)
                    return  # success — exit the retry loop cleanly
                except Exception as exc:  # noqa: BLE001
                    last_error = f"{type(exc).__name__}: {exc}"
                    logger.warning(
                        "pg_connection_failed",
                        attempt=attempt,
                        error=last_error,
                    )
                    raise  # re-raise so tenacity retries
    except RetryError:
        # Non-fatal: log and continue — task routing doesn't need Postgres.
        # Reconciliation (finally block) will also fail gracefully.
        # Fix the underlying auth issue and Postgres will reconnect next cycle.
        logger.error(
            "pg_wait_timeout_continuing_without_postgres",
            host=settings.azure_postgres_host,
            attempts=attempt,
            last_error=last_error,
        )


# ── Cycle telemetry ──────────────────────────────────────────────────────────

@dataclass
class CycleStats:
    """Per-cycle counters surfaced in the cycle_summary log line."""

    cycle_id: str
    started_at: datetime
    pulled: int = 0
    written: int = 0
    exceptioned: int = 0
    claude_failures: int = 0
    dead_lettered: int = 0
    skipped_dry_run: int = 0
    estimated_cost_usd: float = 0.0
    errors: list[str] = field(default_factory=list)

    def as_log_dict(self, ended_at: datetime) -> dict:
        return {
            "cycle_id": self.cycle_id,
            "started_at": self.started_at.isoformat(),
            "ended_at": ended_at.isoformat(),
            "duration_seconds": round(
                (ended_at - self.started_at).total_seconds(), 2
            ),
            "pulled": self.pulled,
            "written": self.written,
            "exceptioned": self.exceptioned,
            "claude_failures": self.claude_failures,
            "dead_lettered": self.dead_lettered,
            "skipped_dry_run": self.skipped_dry_run,
            "estimated_cost_usd": round(self.estimated_cost_usd, 4),
            "error_sample": self.errors[:5],
        }


# ── Env helpers ──────────────────────────────────────────────────────────────

def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _cycle_id() -> str:
    name = os.getenv("CONTAINER_APP_JOB_EXECUTION_NAME")
    if name:
        return name
    return datetime.now(UTC).strftime("cycle-%Y%m%dT%H%M%SZ")


# ── Entry point ──────────────────────────────────────────────────────────────

async def run_cycle() -> int:
    """Run one orchestrator batch cycle. Returns process exit code."""
    configure_logging("bookbot-orchestrator")
    settings = get_settings()

    duration_minutes = _env_int(
        "BOOKBOT_BATCH_DURATION_MINUTES", DEFAULT_BATCH_DURATION_MINUTES
    )
    max_tasks = _env_int("BOOKBOT_BATCH_MAX_TASKS", DEFAULT_BATCH_MAX_TASKS)
    dry_run = _env_bool("BOOKBOT_BATCH_DRY_RUN", default=False)
    # BOOKBOT_BATCH_MODE=true activates Anthropic Message Batches API (50% cost
    # discount). Tasks are submitted this cycle; results are collected and routed
    # next cycle. Latency increases but cost halves. Safe to enable once the
    # direct mode is confirmed stable.
    batch_mode = _env_bool("BOOKBOT_BATCH_MODE", default=False)

    deadline = time.monotonic() + (duration_minutes * 60)
    stats = CycleStats(cycle_id=_cycle_id(), started_at=datetime.now(UTC))

    logger.info(
        "cycle_started",
        cycle_id=stats.cycle_id,
        duration_minutes=duration_minutes,
        max_tasks=max_tasks,
        dry_run=dry_run,
        batch_mode=batch_mode,
        queue=settings.tasks_queue_name,
    )

    # Cold-start: wake Postgres then wait for connectivity.
    # In the event-driven arch, Postgres may be Stopped to save cost.
    # _trigger_postgres_start fires the Management API (no-op if running).
    # _wait_for_postgres retries up to _PG_WAIT_SECONDS before giving up.
    await _trigger_postgres_start(settings)
    await _wait_for_postgres(settings)  # non-fatal — logs error and continues if PG unavailable

    flags = await FeatureFlagClient.create()
    claude = BookBotClaudeClient()
    evaluator = ConfidenceEvaluator(settings)
    exception_pub = await ExceptionPublisher.create(settings)
    notifier = BookBotNotifier(settings)
    prompt_builder = await PromptBuilder.create(settings, flags)

    credential = _uami_credential()
    sb_client = ServiceBusClient(
        fully_qualified_namespace=settings.azure_service_bus_namespace,
        credential=credential,
    )

    exit_code = 0
    try:
        if batch_mode and not dry_run:
            # ── Anthropic Batch API path (50% cost discount) ──────────────────
            # Collect completed prior-cycle batches first, then drain & submit.
            dispatcher = await BatchDispatcher.create(settings)
            try:
                exit_code = await _run_batch_mode(
                    dispatcher=dispatcher,
                    claude=claude,
                    evaluator=evaluator,
                    exception_pub=exception_pub,
                    notifier=notifier,
                    prompt_builder=prompt_builder,
                    flags=flags,
                    settings=settings,
                    stats=stats,
                    sb_client=sb_client,
                    deadline=deadline,
                    max_tasks=max_tasks,
                )
            finally:
                await dispatcher.aclose()
        else:
            # ── Direct synchronous Claude API path ────────────────────────────
            async with sb_client:
                receiver = sb_client.get_queue_receiver(
                    queue_name=settings.tasks_queue_name,
                    max_wait_time=5,
                )
                async with receiver:
                    while (
                        time.monotonic() < deadline and stats.pulled < max_tasks
                    ):
                        remaining = max(0, max_tasks - stats.pulled)
                        pull = min(10, remaining)
                        if pull == 0:
                            break
                        messages = await receiver.receive_messages(
                            max_message_count=pull,
                            max_wait_time=5,
                        )
                        if not messages:
                            logger.info(
                                "cycle_queue_drained", pulled=stats.pulled
                            )
                            break
                        for msg in messages:
                            await _process_message(
                                msg=msg,
                                receiver=receiver,
                                claude=claude,
                                evaluator=evaluator,
                                exception_pub=exception_pub,
                                notifier=notifier,
                                prompt_builder=prompt_builder,
                                flags=flags,
                                settings=settings,
                                stats=stats,
                                dry_run=dry_run,
                            )
            if time.monotonic() >= deadline:
                logger.info(
                    "cycle_time_budget_reached",
                    duration_minutes=duration_minutes,
                )
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "cycle_unrecoverable_error", error=str(exc), exc_info=True
        )
        stats.errors.append(f"unrecoverable:{exc}")
        exit_code = 1
    finally:
        # Post-drain reconciliation pass
        recon_result = {}
        try:
            _pg_recon_password = await _get_pg_password()
            _pg = await asyncpg.connect(
                host=settings.azure_postgres_host,
                port=5432,
                user=settings.azure_postgres_user,
                password=_pg_recon_password,
                database=settings.azure_postgres_db,
                ssl="require",
                timeout=10,
            )
            try:
                recon_result = await run_reconciliation(_pg, settings)
            finally:
                await _pg.close()
        except Exception as _exc:  # noqa: BLE001
            logger.warning("recon_skipped", error=str(_exc))

        ended_at = datetime.now(UTC)
        log_dict = {**stats.as_log_dict(ended_at), "reconciliation": recon_result}
        logger.info("cycle_summary", **log_dict)
        await notifier.send_cycle_summary(log_dict)
        # Close Service Bus client.  Direct mode closes it via `async with sb_client:`
        # above; batch mode does not, so we always close here.  Calling close() on an
        # already-closed client is a no-op in azure-servicebus.
        try:
            await sb_client.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            await credential.close()
        except Exception:  # noqa: BLE001
            pass
    return exit_code


async def _run_batch_mode(
    *,
    dispatcher: BatchDispatcher,
    claude: BookBotClaudeClient,
    evaluator: ConfidenceEvaluator,
    exception_pub: ExceptionPublisher,
    notifier: BookBotNotifier | None,
    prompt_builder: PromptBuilder,
    flags: FeatureFlagClient,
    settings,
    stats: CycleStats,
    sb_client: ServiceBusClient,
    deadline: float,
    max_tasks: int,
) -> int:
    """Anthropic Batch API cycle: collect prior results, drain queue, submit new batch.

    Two-cycle pipeline:
      Cycle N  : drain SB queue → build prompts → dispatcher.submit() → complete SB msgs
      Cycle N+1: dispatcher.collect_completed() → route results → repeat

    Returns 0 on success, 1 on unrecoverable error.
    """
    # ── Phase 1: collect & route completed batches from prior cycles ───────────
    auto_write_enabled = await flags.is_enabled("bookbot.enable-auto-write")
    tiering_enabled = await flags.is_enabled("bookbot.enable-model-tiering")

    try:
        completed = await dispatcher.collect_completed()
    except Exception as exc:  # noqa: BLE001
        logger.error("batch_collect_failed", error=str(exc), exc_info=True)
        completed = []
        stats.errors.append(f"collect:{exc}")

    for submission, results in completed:
        task_meta_map = {t["custom_id"]: t for t in submission.tasks}
        for result in results:
            bind_task_context(str(result.task_id), "")
            try:
                meta = task_meta_map.get(result.custom_id, {})
                doc_type_str = meta.get("doc_type", "unknown")
                vendor_hint = meta.get("vendor_hint") or None
                amount_str = meta.get("amount") or None

                if not result.succeeded:
                    logger.error(
                        "batch_result_failed",
                        batch_id=submission.batch_id,
                        custom_id=result.custom_id,
                        error=result.error_message,
                    )
                    stats.claude_failures += 1
                    stats.errors.append(f"batch_result:{result.error_message}")
                    await _route_to_exception_minimal(
                        task_id=result.task_id,
                        document_id=UUID(meta.get("document_id", str(result.task_id))),
                        doc_type_str=doc_type_str,
                        vendor_hint=vendor_hint,
                        amount_str=amount_str,
                        action_plan=None,
                        routing=None,
                        reason=f"Batch API error: {result.error_message}",
                        notifier=notifier,
                        exception_pub=exception_pub,
                        stats=stats,
                    )
                    continue

                try:
                    action_plan = claude.parse_action_plan(
                        result.raw_text or "", result.task_id
                    )
                except Exception as parse_exc:  # noqa: BLE001
                    logger.error("batch_parse_failed", error=str(parse_exc))
                    stats.claude_failures += 1
                    await _route_to_exception_minimal(
                        task_id=result.task_id,
                        document_id=UUID(meta.get("document_id", str(result.task_id))),
                        doc_type_str=doc_type_str,
                        vendor_hint=vendor_hint,
                        amount_str=amount_str,
                        action_plan=None,
                        routing=None,
                        reason=f"Batch parse error: {parse_exc}",
                        notifier=notifier,
                        exception_pub=exception_pub,
                        stats=stats,
                    )
                    continue

                stats.estimated_cost_usd += result.estimated_cost_usd
                routing = evaluator.evaluate(action_plan)

                if routing.route.value == "write" and auto_write_enabled:
                    await _publish_to_qbo_adapter_minimal(
                        task_id=result.task_id,
                        document_id=UUID(meta.get("document_id", str(result.task_id))),
                        action_plan=action_plan,
                        settings=settings,
                    )
                    stats.written += 1
                    logger.info(
                        "batch_result_routed_to_qbo",
                        task_id=str(result.task_id),
                    )
                else:
                    reason = (
                        routing.reason
                        if routing.route.value == "exception"
                        else "auto-write disabled"
                    )
                    await _route_to_exception_minimal(
                        task_id=result.task_id,
                        document_id=UUID(meta.get("document_id", str(result.task_id))),
                        doc_type_str=doc_type_str,
                        vendor_hint=vendor_hint,
                        amount_str=amount_str,
                        action_plan=action_plan,
                        routing=routing,
                        reason=reason,
                        notifier=notifier,
                        exception_pub=exception_pub,
                        stats=stats,
                    )
                    logger.info("batch_result_routed_to_exception", reason=reason)
            finally:
                clear_task_context()

    # ── Phase 2: drain queue, build prompts, enqueue ───────────────────────────
    held_messages: list = []
    try:
        async with sb_client:
            receiver = sb_client.get_queue_receiver(
                queue_name=settings.tasks_queue_name,
                max_wait_time=5,
            )
            async with receiver:
                while (
                    time.monotonic() < deadline and stats.pulled < max_tasks
                ):
                    remaining = max(0, max_tasks - stats.pulled)
                    pull = min(10, remaining)
                    if pull == 0:
                        break
                    messages = await receiver.receive_messages(
                        max_message_count=pull,
                        max_wait_time=5,
                    )
                    if not messages:
                        logger.info("cycle_queue_drained", pulled=stats.pulled)
                        break

                    for msg in messages:
                        raw = b"".join(msg.body)
                        task_data = json.loads(raw.decode("utf-8"))
                        task_id_str = task_data.get("task_id", "unknown")
                        document_id_str = task_data.get("document_id", "unknown")
                        stats.pulled += 1
                        bind_task_context(task_id_str, document_id_str)
                        try:
                            document = NormalizedDocument(**task_data["document"])
                            task = BookBotTask(
                                task_id=UUID(task_id_str),
                                document_id=UUID(document_id_str),
                                document=document,
                            )
                            system_prompt, user_message = await prompt_builder.build(
                                document
                            )
                            doc_type = document.document_type.value
                            model = (
                                settings.claude_model_simple
                                if tiering_enabled and doc_type in SIMPLE_TASK_TYPES
                                else settings.claude_model
                            )
                            dispatcher.enqueue(BatchRequest(
                                task_id=task.task_id,
                                document_id=task.document_id,
                                system_prompt=system_prompt,
                                user_message=user_message,
                                model=model,
                                max_tokens=settings.max_tokens_per_request,
                                doc_type=doc_type,
                                vendor_hint=document.vendor_hint,
                                amount_str=(
                                    str(document.total_amount)
                                    if document.total_amount is not None
                                    else None
                                ),
                            ))
                            held_messages.append(msg)
                            logger.info("task_enqueued_for_batch")
                        except Exception as exc:  # noqa: BLE001
                            logger.error(
                                "task_enqueue_error",
                                error=str(exc),
                                exc_info=True,
                            )
                            stats.errors.append(f"enqueue:{exc}")
                            await receiver.abandon_message(msg)
                        finally:
                            clear_task_context()

                # ── Phase 3: submit + complete/abandon held messages ───────────
                if held_messages:
                    try:
                        await dispatcher.submit(cycle_id=stats.cycle_id)
                        for msg in held_messages:
                            try:
                                await receiver.complete_message(msg)
                            except Exception:  # noqa: BLE001
                                pass
                        logger.info(
                            "batch_submitted_messages_completed",
                            task_count=len(held_messages),
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.error(
                            "batch_submit_failed_abandoning",
                            error=str(exc),
                            task_count=len(held_messages),
                        )
                        stats.errors.append(f"submit:{exc}")
                        for msg in held_messages:
                            try:
                                await receiver.abandon_message(msg)
                            except Exception:  # noqa: BLE001
                                pass
                else:
                    logger.info("batch_nothing_to_submit", cycle_id=stats.cycle_id)

    except Exception as exc:  # noqa: BLE001
        logger.error("batch_mode_unrecoverable", error=str(exc), exc_info=True)
        stats.errors.append(f"batch_mode:{exc}")
        return 1

    return 0


async def _route_to_exception_minimal(
    *,
    task_id: UUID,
    document_id: UUID,
    doc_type_str: str,
    vendor_hint: str | None,
    amount_str: str | None,  # noqa: ARG001 — reserved for future enrichment
    action_plan,
    routing,
    reason: str,
    notifier: BookBotNotifier | None,
    exception_pub: ExceptionPublisher,
    stats: CycleStats,
) -> None:
    """Publish a batch result to the exception queue with a minimal stub document."""
    try:
        doc_type = DocumentType(doc_type_str)
    except ValueError:
        doc_type = DocumentType.UNKNOWN
    stub_doc = NormalizedDocument(
        source="batch",
        document_type=doc_type,
        raw_blob_path="",
        vendor_hint=vendor_hint,
    )
    stub_task = BookBotTask(
        task_id=task_id,
        document_id=document_id,
        document=stub_doc,
        action_plan=action_plan,
        routing=routing,
    )
    if notifier:
        await notifier.send_exception_alert(stub_task, reason)
    await exception_pub.publish(stub_task, reason=reason)
    stats.exceptioned += 1


async def _publish_to_qbo_adapter_minimal(
    *,
    task_id: UUID,
    document_id: UUID,
    action_plan,
    settings,
) -> None:
    """Publish an approved batch action plan to the QBO adapter queue."""
    credential = _uami_credential()
    try:
        async with ServiceBusClient(
            fully_qualified_namespace=settings.azure_service_bus_namespace,
            credential=credential,
        ) as client:
            sender = client.get_queue_sender("bookbot-qbo-actions")
            async with sender:
                payload = json.dumps({
                    "task_id": str(task_id),
                    "document_id": str(document_id),
                    "action_plan": (
                        action_plan.model_dump(mode="json") if action_plan else {}
                    ),
                    "cycle_id": _cycle_id(),
                })
                await sender.send_messages(ServiceBusMessage(payload))
    finally:
        try:
            await credential.close()
        except Exception:  # noqa: BLE001
            pass


async def _process_message(
    *,
    msg,
    receiver,
    claude,
    evaluator,
    exception_pub,
    notifier: BookBotNotifier | None = None,
    prompt_builder,
    flags,
    settings,
    stats: CycleStats,
    dry_run: bool,
) -> None:
    raw = b"".join(msg.body)
    task_data = json.loads(raw.decode("utf-8"))
    task_id = task_data.get("task_id", "unknown")
    document_id = task_data.get("document_id", "unknown")

    bind_task_context(str(task_id), str(document_id))
    stats.pulled += 1
    logger.info("task_received", delivery_count=msg.delivery_count)

    try:
        document = NormalizedDocument(**task_data["document"])
        task = BookBotTask(
            task_id=UUID(task_id),
            document_id=UUID(document_id),
            document=document,
        )
        task.status = TaskStatus.PROCESSING

        if dry_run:
            stats.skipped_dry_run += 1
            logger.info("task_skipped_dry_run")
            await receiver.complete_message(msg)
            return

        auto_write_enabled = await flags.is_enabled("bookbot.enable-auto-write")
        tiering_enabled = await flags.is_enabled("bookbot.enable-model-tiering")

        system_prompt, user_message = await prompt_builder.build(document)

        try:
            action_plan = await claude.process_task(
                system_prompt=system_prompt,
                user_message=user_message,
                task_id=task.task_id,
                task_type=str(document.document_type.value),
                tiering_enabled=tiering_enabled,
            )
            task.action_plan = action_plan
        except ClaudeAPIError as exc:
            stats.claude_failures += 1
            stats.errors.append(f"claude:{exc}")
            logger.error("claude_failed_routing_to_exception", error=str(exc))
            claude_reason = f"Claude API failure: {exc}"
            if notifier:
                await notifier.send_exception_alert(task, claude_reason)
            await exception_pub.publish(task, reason=claude_reason)
            stats.exceptioned += 1
            await receiver.complete_message(msg)
            return

        est = getattr(action_plan, "estimated_cost_usd", 0.0) or 0.0
        stats.estimated_cost_usd += float(est)

        routing = evaluator.evaluate(action_plan, document)
        task.routing = routing

        logger.info(
            "confidence_evaluated",
            confidence=action_plan.confidence_score,
            route=routing.route.value,
            reason=routing.reason,
        )

        if routing.route.value == "write" and auto_write_enabled:
            await _publish_to_qbo_adapter(task, settings)
            task.status = TaskStatus.WRITTEN
            stats.written += 1
            logger.info("task_routed_to_qbo")
        else:
            reason = (
                routing.reason
                if routing.route.value == "exception"
                else "auto-write disabled"
            )
            if notifier:
                await notifier.send_exception_alert(task, reason)
            await exception_pub.publish(task, reason=reason)
            task.status = TaskStatus.EXCEPTION
            stats.exceptioned += 1
            logger.info("task_routed_to_exception", reason=reason)

        await receiver.complete_message(msg)

    except Exception as exc:  # noqa: BLE001
        stats.errors.append(f"task:{exc}")
        logger.error("task_processing_error", error=str(exc), exc_info=True)
        if msg.delivery_count >= 5:
            await receiver.dead_letter_message(
                msg, reason="max_delivery_exceeded"
            )
            stats.dead_lettered += 1
            logger.warning("message_dead_lettered", task_id=task_id)
        else:
            await receiver.abandon_message(msg)
    finally:
        clear_task_context()


async def _publish_to_qbo_adapter(task: BookBotTask, settings) -> None:
    """Publish approved action plan to the QBO adapter Service Bus queue."""
    credential = _uami_credential()
    try:
        async with ServiceBusClient(
            fully_qualified_namespace=settings.azure_service_bus_namespace,
            credential=credential,
        ) as client:
            sender = client.get_queue_sender("bookbot-qbo-actions")
            async with sender:
                payload = json.dumps({
                    "task_id": str(task.task_id),
                    "document_id": str(task.document_id),
                    "action_plan": (
                        task.action_plan.model_dump(mode="json")
                        if task.action_plan
                        else {}
                    ),
                    "cycle_id": _cycle_id(),
                })
                await sender.send_messages(ServiceBusMessage(payload))
    finally:
        try:
            await credential.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    """Synchronous entry point used by the Container Apps Job command."""
    code = asyncio.run(run_cycle())
    raise SystemExit(code)


if __name__ == "__main__":
    main()
