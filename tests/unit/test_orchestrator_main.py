"""
tests/unit/test_orchestrator_main.py
Unit tests for bookbot_orchestrator.main — the cycle entry point and
Service Bus message-loop processor.

Covers:
    * _env_int / _env_bool helpers (default, valid, invalid)
    * _cycle_id (Container Apps env var + UTC fallback)
    * CycleStats.as_log_dict serialization
    * _process_message:
        - dry-run branch completes message and increments skipped counter
        - happy path: write route -> QBO publish + complete
        - happy path: exception route -> exception_pub.publish + complete
        - auto-write disabled flag falls through to exception
        - ClaudeAPIError -> exception_pub + claude_failures stat + complete
        - generic exception with delivery_count < 5 -> abandon
        - generic exception with delivery_count >= 5 -> dead-letter
    * run_cycle:
        - kill switch via empty queue exits cleanly
        - max_tasks budget halts pulling
        - unrecoverable error sets exit_code=1 and logs
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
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
os.environ.setdefault("BOOKBOT_ENVIRONMENT", "test")

from bookbot_core.claude_client import ClaudeAPIError  # noqa: E402
from bookbot_core.models import (  # noqa: E402
    DocumentType,
    QBOAction,
    QBOActionPlan,
    QBOEntityType,
    RoutingDecision,
    RoutingResult,
)
from bookbot_orchestrator import main as main_mod  # noqa: E402
from bookbot_orchestrator.main import (  # noqa: E402
    CycleStats,
    _cycle_id,
    _env_bool,
    _env_int,
    _process_message,
    _publish_to_qbo_adapter,
    run_cycle,
)

# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_settings():
    s = MagicMock()
    s.tasks_queue_name = "bookbot-tasks"
    s.exceptions_queue_name = "bookbot-exceptions"
    s.azure_service_bus_namespace = "sb-test.servicebus.windows.net"
    return s


def _make_action_plan(confidence: float = 0.95) -> QBOActionPlan:
    return QBOActionPlan(
        task_id=uuid4(),
        action_type=QBOAction.CREATE,
        entity_type=QBOEntityType.INVOICE,
        payload={"foo": "bar"},
        confidence_score=confidence,
        reasoning="r",
        amount=Decimal("100.00"),
    )


def _make_task_payload(*, task_id=None, document_id=None) -> dict:
    task_id = task_id or uuid4()
    document_id = document_id or uuid4()
    return {
        "task_id": str(task_id),
        "document_id": str(document_id),
        "document": {
            "document_id": str(document_id),
            "source": "outlook",
            "document_type": "invoice",
            "raw_blob_path": "raw-docs/test.pdf",
            "vendor_hint": "ACME",
            "total_amount": "100.00",
        },
    }


def _make_sb_message(payload: dict, *, delivery_count: int = 1) -> MagicMock:
    """Build a fake ServiceBusReceivedMessage whose body is a generator of bytes."""
    raw = json.dumps(payload).encode("utf-8")
    msg = MagicMock()
    msg.delivery_count = delivery_count

    def _body_gen():
        # Mimic azure-servicebus 7.x — body is a generator of bytes chunks.
        yield raw

    msg.body = _body_gen()
    return msg


def _make_receiver():
    receiver = MagicMock()
    receiver.complete_message = AsyncMock()
    receiver.abandon_message = AsyncMock()
    receiver.dead_letter_message = AsyncMock()
    return receiver


# ── _env_int / _env_bool ─────────────────────────────────────────────────────


def test_env_int_returns_default_when_unset():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("BOOKBOT_TEST_NOPE", None)
        assert _env_int("BOOKBOT_TEST_NOPE", 42) == 42


def test_env_int_parses_valid_value():
    with patch.dict(os.environ, {"BOOKBOT_TEST_INT": "17"}):
        assert _env_int("BOOKBOT_TEST_INT", 1) == 17


def test_env_int_falls_back_on_invalid_value():
    with patch.dict(os.environ, {"BOOKBOT_TEST_INT": "not-a-number"}):
        assert _env_int("BOOKBOT_TEST_INT", 5) == 5


def test_env_int_treats_blank_as_unset():
    with patch.dict(os.environ, {"BOOKBOT_TEST_INT": "   "}):
        assert _env_int("BOOKBOT_TEST_INT", 99) == 99


def test_env_bool_default_when_unset():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("BOOKBOT_TEST_BOOL", None)
        assert _env_bool("BOOKBOT_TEST_BOOL", default=True) is True
        assert _env_bool("BOOKBOT_TEST_BOOL", default=False) is False


def test_env_bool_truthy_values():
    for val in ("1", "true", "yes", "on", "TRUE", "Yes"):
        with patch.dict(os.environ, {"BOOKBOT_TEST_BOOL": val}):
            assert _env_bool("BOOKBOT_TEST_BOOL") is True


def test_env_bool_falsy_values():
    for val in ("0", "false", "no", "off"):
        with patch.dict(os.environ, {"BOOKBOT_TEST_BOOL": val}):
            assert _env_bool("BOOKBOT_TEST_BOOL", default=True) is False


# ── _cycle_id ────────────────────────────────────────────────────────────────


def test_cycle_id_uses_container_app_execution_name():
    with patch.dict(
        os.environ, {"CONTAINER_APP_JOB_EXECUTION_NAME": "bookbot-cycle-abc123"}
    ):
        assert _cycle_id() == "bookbot-cycle-abc123"


def test_cycle_id_falls_back_to_utc_timestamp():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("CONTAINER_APP_JOB_EXECUTION_NAME", None)
        cid = _cycle_id()
    # cycle-YYYYMMDDTHHMMSSZ
    assert cid.startswith("cycle-")
    assert cid.endswith("Z")


# ── CycleStats ───────────────────────────────────────────────────────────────


def test_cycle_stats_as_log_dict_shape_and_truncation():
    started = datetime(2026, 4, 27, 12, 0, 0, tzinfo=UTC)
    ended = datetime(2026, 4, 27, 12, 1, 30, tzinfo=UTC)
    stats = CycleStats(cycle_id="cycle-x", started_at=started)
    stats.pulled = 10
    stats.written = 6
    stats.exceptioned = 3
    stats.claude_failures = 1
    stats.dead_lettered = 0
    stats.skipped_dry_run = 0
    stats.estimated_cost_usd = 1.234567
    # 7 errors → only first 5 should appear in error_sample
    stats.errors = [f"e{i}" for i in range(7)]

    log = stats.as_log_dict(ended)
    assert log["cycle_id"] == "cycle-x"
    assert log["pulled"] == 10
    assert log["written"] == 6
    assert log["exceptioned"] == 3
    assert log["claude_failures"] == 1
    assert log["duration_seconds"] == 90.0
    assert log["estimated_cost_usd"] == 1.2346  # rounded to 4 dp
    assert log["error_sample"] == ["e0", "e1", "e2", "e3", "e4"]


# ── _process_message: dry run ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_process_message_dry_run_completes_and_increments_skipped():
    receiver = _make_receiver()
    payload = _make_task_payload()
    msg = _make_sb_message(payload)

    stats = CycleStats(cycle_id="c", started_at=datetime.now(UTC))

    claude = MagicMock()
    claude.process_task = AsyncMock()
    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)
    prompt_builder = MagicMock()
    prompt_builder.build = AsyncMock(return_value=("SYS", "USER"))
    evaluator = MagicMock()
    exception_pub = MagicMock()
    exception_pub.publish = AsyncMock()

    await _process_message(
        msg=msg,
        receiver=receiver,
        claude=claude,
        evaluator=evaluator,
        exception_pub=exception_pub,
        prompt_builder=prompt_builder,
        flags=flags,
        settings=_make_settings(),
        stats=stats,
        dry_run=True,
    )

    receiver.complete_message.assert_awaited_once_with(msg)
    assert stats.skipped_dry_run == 1
    assert stats.pulled == 1
    claude.process_task.assert_not_called()
    prompt_builder.build.assert_not_called()


# ── _process_message: happy path WRITE ───────────────────────────────────────


@pytest.mark.asyncio
async def test_process_message_write_route_publishes_to_qbo():
    receiver = _make_receiver()
    payload = _make_task_payload()
    msg = _make_sb_message(payload)

    stats = CycleStats(cycle_id="c", started_at=datetime.now(UTC))

    plan = _make_action_plan(confidence=0.99)
    claude = MagicMock()
    claude.process_task = AsyncMock(return_value=plan)

    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)  # auto-write + tiering on

    prompt_builder = MagicMock()
    prompt_builder.build = AsyncMock(return_value=("SYS", "USER"))

    evaluator = MagicMock()
    evaluator.evaluate = MagicMock(
        return_value=RoutingResult(route=RoutingDecision.WRITE, reason="hi conf")
    )

    exception_pub = MagicMock()
    exception_pub.publish = AsyncMock()

    with patch.object(
        main_mod, "_publish_to_qbo_adapter", new=AsyncMock()
    ) as pub_mock:
        await _process_message(
            msg=msg,
            receiver=receiver,
            claude=claude,
            evaluator=evaluator,
            exception_pub=exception_pub,
            prompt_builder=prompt_builder,
            flags=flags,
            settings=_make_settings(),
            stats=stats,
            dry_run=False,
        )

    assert stats.written == 1
    assert stats.exceptioned == 0
    pub_mock.assert_awaited_once()
    receiver.complete_message.assert_awaited_once_with(msg)
    exception_pub.publish.assert_not_called()


# ── _process_message: write but auto-write disabled ──────────────────────────


@pytest.mark.asyncio
async def test_process_message_write_route_blocked_by_auto_write_flag():
    receiver = _make_receiver()
    payload = _make_task_payload()
    msg = _make_sb_message(payload)

    stats = CycleStats(cycle_id="c", started_at=datetime.now(UTC))

    plan = _make_action_plan(confidence=0.99)
    claude = MagicMock()
    claude.process_task = AsyncMock(return_value=plan)

    # auto-write disabled, tiering doesn't matter
    async def _flag(name):
        return name == "bookbot.enable-model-tiering"

    flags = MagicMock()
    flags.is_enabled = AsyncMock(side_effect=_flag)

    prompt_builder = MagicMock()
    prompt_builder.build = AsyncMock(return_value=("SYS", "USER"))

    evaluator = MagicMock()
    evaluator.evaluate = MagicMock(
        return_value=RoutingResult(route=RoutingDecision.WRITE, reason="hi conf")
    )

    exception_pub = MagicMock()
    exception_pub.publish = AsyncMock()

    with patch.object(main_mod, "_publish_to_qbo_adapter", new=AsyncMock()) as pub_mock:
        await _process_message(
            msg=msg,
            receiver=receiver,
            claude=claude,
            evaluator=evaluator,
            exception_pub=exception_pub,
            prompt_builder=prompt_builder,
            flags=flags,
            settings=_make_settings(),
            stats=stats,
            dry_run=False,
        )

    pub_mock.assert_not_called()
    exception_pub.publish.assert_awaited_once()
    # Reason should be the "auto-write disabled" fallback.
    _, kwargs = exception_pub.publish.await_args
    assert kwargs["reason"] == "auto-write disabled"
    assert stats.exceptioned == 1
    assert stats.written == 0
    receiver.complete_message.assert_awaited_once()


# ── _process_message: exception route ────────────────────────────────────────


@pytest.mark.asyncio
async def test_process_message_exception_route_publishes_exception():
    receiver = _make_receiver()
    payload = _make_task_payload()
    msg = _make_sb_message(payload)

    stats = CycleStats(cycle_id="c", started_at=datetime.now(UTC))

    plan = _make_action_plan(confidence=0.30)
    claude = MagicMock()
    claude.process_task = AsyncMock(return_value=plan)

    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)

    prompt_builder = MagicMock()
    prompt_builder.build = AsyncMock(return_value=("SYS", "USER"))

    evaluator = MagicMock()
    evaluator.evaluate = MagicMock(
        return_value=RoutingResult(
            route=RoutingDecision.EXCEPTION, reason="too low"
        )
    )

    exception_pub = MagicMock()
    exception_pub.publish = AsyncMock()

    await _process_message(
        msg=msg,
        receiver=receiver,
        claude=claude,
        evaluator=evaluator,
        exception_pub=exception_pub,
        prompt_builder=prompt_builder,
        flags=flags,
        settings=_make_settings(),
        stats=stats,
        dry_run=False,
    )

    exception_pub.publish.assert_awaited_once()
    _, kwargs = exception_pub.publish.await_args
    assert kwargs["reason"] == "too low"
    assert stats.exceptioned == 1
    assert stats.written == 0
    receiver.complete_message.assert_awaited_once()


# ── _process_message: claude error ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_process_message_claude_error_routes_to_exception():
    receiver = _make_receiver()
    payload = _make_task_payload()
    msg = _make_sb_message(payload)

    stats = CycleStats(cycle_id="c", started_at=datetime.now(UTC))

    claude = MagicMock()
    claude.process_task = AsyncMock(side_effect=ClaudeAPIError("overloaded"))

    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)

    prompt_builder = MagicMock()
    prompt_builder.build = AsyncMock(return_value=("SYS", "USER"))

    evaluator = MagicMock()  # should not be called

    exception_pub = MagicMock()
    exception_pub.publish = AsyncMock()

    await _process_message(
        msg=msg,
        receiver=receiver,
        claude=claude,
        evaluator=evaluator,
        exception_pub=exception_pub,
        prompt_builder=prompt_builder,
        flags=flags,
        settings=_make_settings(),
        stats=stats,
        dry_run=False,
    )

    assert stats.claude_failures == 1
    assert stats.exceptioned == 1
    exception_pub.publish.assert_awaited_once()
    _, kwargs = exception_pub.publish.await_args
    assert "Claude API failure" in kwargs["reason"]
    receiver.complete_message.assert_awaited_once()
    evaluator.evaluate.assert_not_called()
    # Claude failure recorded in error sample.
    assert any(e.startswith("claude:") for e in stats.errors)


# ── _process_message: generic crash → abandon vs dead-letter ─────────────────


@pytest.mark.asyncio
async def test_process_message_unexpected_error_abandons_when_low_delivery_count():
    receiver = _make_receiver()
    payload = _make_task_payload()
    msg = _make_sb_message(payload, delivery_count=2)

    stats = CycleStats(cycle_id="c", started_at=datetime.now(UTC))

    claude = MagicMock()
    claude.process_task = AsyncMock()
    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)

    # Force prompt_builder.build to raise so we hit the broad-except branch.
    prompt_builder = MagicMock()
    prompt_builder.build = AsyncMock(side_effect=RuntimeError("template missing"))

    evaluator = MagicMock()
    exception_pub = MagicMock()
    exception_pub.publish = AsyncMock()

    await _process_message(
        msg=msg,
        receiver=receiver,
        claude=claude,
        evaluator=evaluator,
        exception_pub=exception_pub,
        prompt_builder=prompt_builder,
        flags=flags,
        settings=_make_settings(),
        stats=stats,
        dry_run=False,
    )

    receiver.abandon_message.assert_awaited_once_with(msg)
    receiver.dead_letter_message.assert_not_called()
    assert stats.dead_lettered == 0
    assert any(e.startswith("task:") for e in stats.errors)


@pytest.mark.asyncio
async def test_process_message_unexpected_error_dead_letters_at_threshold():
    receiver = _make_receiver()
    payload = _make_task_payload()
    msg = _make_sb_message(payload, delivery_count=5)

    stats = CycleStats(cycle_id="c", started_at=datetime.now(UTC))

    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)

    prompt_builder = MagicMock()
    prompt_builder.build = AsyncMock(side_effect=RuntimeError("template missing"))

    await _process_message(
        msg=msg,
        receiver=receiver,
        claude=MagicMock(process_task=AsyncMock()),
        evaluator=MagicMock(),
        exception_pub=MagicMock(publish=AsyncMock()),
        prompt_builder=prompt_builder,
        flags=flags,
        settings=_make_settings(),
        stats=stats,
        dry_run=False,
    )

    receiver.dead_letter_message.assert_awaited_once()
    receiver.abandon_message.assert_not_called()
    assert stats.dead_lettered == 1


# ── _publish_to_qbo_adapter ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_publish_to_qbo_adapter_sends_message_and_closes_credential():
    """The adapter publishes a JSON-serialized envelope to bookbot-qbo-actions."""
    sender = MagicMock()
    sender.send_messages = AsyncMock()
    sender.__aenter__ = AsyncMock(return_value=sender)
    sender.__aexit__ = AsyncMock(return_value=None)

    sb = MagicMock()
    sb.__aenter__ = AsyncMock(return_value=sb)
    sb.__aexit__ = AsyncMock(return_value=None)
    sb.get_queue_sender = MagicMock(return_value=sender)

    cred = MagicMock()
    cred.close = AsyncMock()

    from bookbot_core.models import BookBotTask, NormalizedDocument

    document_id = uuid4()
    doc = NormalizedDocument(
        document_id=document_id,
        source="outlook",
        document_type=DocumentType.INVOICE,
        raw_blob_path="raw/x.pdf",
    )
    task = BookBotTask(
        document_id=document_id,
        document=doc,
        action_plan=_make_action_plan(),
    )

    with patch.object(main_mod, "DefaultAzureCredential", return_value=cred), patch.object(
        main_mod, "ServiceBusClient", return_value=sb
    ):
        await _publish_to_qbo_adapter(task, _make_settings())

    sb.get_queue_sender.assert_called_once_with("bookbot-qbo-actions")
    sender.send_messages.assert_awaited_once()
    sent_msg = sender.send_messages.await_args.args[0]
    # Inspect serialized payload
    body = sent_msg.body if isinstance(sent_msg.body, (bytes, str)) else b"".join(
        sent_msg.body
    )
    body_str = body.decode() if isinstance(body, bytes) else body
    payload = json.loads(body_str)
    assert payload["task_id"] == str(task.task_id)
    assert payload["document_id"] == str(document_id)
    assert "cycle_id" in payload
    assert payload["action_plan"] != {}
    cred.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_publish_to_qbo_adapter_handles_credential_close_failure():
    """Credential .close() raising should not bubble up."""
    sender = MagicMock()
    sender.send_messages = AsyncMock()
    sender.__aenter__ = AsyncMock(return_value=sender)
    sender.__aexit__ = AsyncMock(return_value=None)
    sb = MagicMock()
    sb.__aenter__ = AsyncMock(return_value=sb)
    sb.__aexit__ = AsyncMock(return_value=None)
    sb.get_queue_sender = MagicMock(return_value=sender)

    cred = MagicMock()
    cred.close = AsyncMock(side_effect=RuntimeError("creds gone"))

    from bookbot_core.models import BookBotTask, NormalizedDocument

    doc = NormalizedDocument(
        source="outlook",
        document_type=DocumentType.INVOICE,
        raw_blob_path="raw/x.pdf",
    )
    task = BookBotTask(document_id=doc.document_id, document=doc)

    with patch.object(main_mod, "DefaultAzureCredential", return_value=cred), patch.object(
        main_mod, "ServiceBusClient", return_value=sb
    ):
        # Should not raise.
        await _publish_to_qbo_adapter(task, _make_settings())


# ── run_cycle ────────────────────────────────────────────────────────────────


def _build_run_cycle_dependencies(messages_per_pull):
    """Build the long stack of mocks `run_cycle` resolves at startup.

    `messages_per_pull` is a list of message-batches the receiver returns
    on successive `receive_messages` calls. After the list is exhausted we
    keep returning [] (queue drained).
    """
    pulls = list(messages_per_pull)

    receiver = MagicMock()
    receiver.complete_message = AsyncMock()
    receiver.abandon_message = AsyncMock()
    receiver.dead_letter_message = AsyncMock()
    receiver.__aenter__ = AsyncMock(return_value=receiver)
    receiver.__aexit__ = AsyncMock(return_value=None)

    async def _receive(max_message_count, max_wait_time):
        return pulls.pop(0) if pulls else []

    receiver.receive_messages = AsyncMock(side_effect=_receive)

    sb_client = MagicMock()
    sb_client.get_queue_receiver = MagicMock(return_value=receiver)
    sb_client.__aenter__ = AsyncMock(return_value=sb_client)
    sb_client.__aexit__ = AsyncMock(return_value=None)

    cred = MagicMock()
    cred.close = AsyncMock()
    return sb_client, receiver, cred


@pytest.mark.asyncio
async def test_run_cycle_drains_empty_queue_returns_zero(monkeypatch):
    """Empty queue → log 'queue_drained' and exit 0."""
    monkeypatch.delenv("BOOKBOT_BATCH_DURATION_MINUTES", raising=False)
    monkeypatch.delenv("BOOKBOT_BATCH_MAX_TASKS", raising=False)
    monkeypatch.delenv("BOOKBOT_BATCH_DRY_RUN", raising=False)

    sb_client, receiver, cred = _build_run_cycle_dependencies([[]])

    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)

    with patch.object(main_mod, "configure_logging"), patch.object(
        main_mod, "get_settings", return_value=_make_settings()
    ), patch.object(
        main_mod.FeatureFlagClient, "create", new=AsyncMock(return_value=flags)
    ), patch.object(
        main_mod, "BookBotClaudeClient", return_value=MagicMock()
    ), patch.object(
        main_mod, "ConfidenceEvaluator", return_value=MagicMock()
    ), patch.object(
        main_mod.ExceptionPublisher,
        "create",
        new=AsyncMock(return_value=MagicMock()),
    ), patch.object(
        main_mod.PromptBuilder,
        "create",
        new=AsyncMock(return_value=MagicMock()),
    ), patch.object(
        main_mod, "DefaultAzureCredential", return_value=cred
    ), patch.object(
        main_mod, "ServiceBusClient", return_value=sb_client
    ):
        code = await run_cycle()

    assert code == 0
    receiver.receive_messages.assert_awaited()
    cred.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_cycle_processes_messages_and_exits_clean(monkeypatch):
    monkeypatch.delenv("BOOKBOT_BATCH_DURATION_MINUTES", raising=False)
    monkeypatch.setenv("BOOKBOT_BATCH_MAX_TASKS", "3")
    monkeypatch.delenv("BOOKBOT_BATCH_DRY_RUN", raising=False)

    payload = _make_task_payload()
    msg1 = _make_sb_message(payload)
    sb_client, receiver, cred = _build_run_cycle_dependencies([[msg1], []])

    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)

    process_mock = AsyncMock()
    with patch.object(main_mod, "configure_logging"), patch.object(
        main_mod, "get_settings", return_value=_make_settings()
    ), patch.object(
        main_mod.FeatureFlagClient, "create", new=AsyncMock(return_value=flags)
    ), patch.object(
        main_mod, "BookBotClaudeClient", return_value=MagicMock()
    ), patch.object(
        main_mod, "ConfidenceEvaluator", return_value=MagicMock()
    ), patch.object(
        main_mod.ExceptionPublisher,
        "create",
        new=AsyncMock(return_value=MagicMock()),
    ), patch.object(
        main_mod.PromptBuilder,
        "create",
        new=AsyncMock(return_value=MagicMock()),
    ), patch.object(
        main_mod, "DefaultAzureCredential", return_value=cred
    ), patch.object(
        main_mod, "ServiceBusClient", return_value=sb_client
    ), patch.object(
        main_mod, "_process_message", new=process_mock
    ):
        code = await run_cycle()

    assert code == 0
    process_mock.assert_awaited()  # message routed to processor


@pytest.mark.asyncio
async def test_run_cycle_dry_run_flag_propagates(monkeypatch):
    monkeypatch.setenv("BOOKBOT_BATCH_DRY_RUN", "true")
    monkeypatch.delenv("BOOKBOT_BATCH_DURATION_MINUTES", raising=False)

    payload = _make_task_payload()
    msg = _make_sb_message(payload)
    sb_client, receiver, cred = _build_run_cycle_dependencies([[msg], []])

    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)

    captured = {}

    async def _spy_process(*, dry_run, **kw):
        captured["dry_run"] = dry_run
        # Mark message complete so receiver bookkeeping behaves.
        await kw["receiver"].complete_message(kw["msg"])

    with patch.object(main_mod, "configure_logging"), patch.object(
        main_mod, "get_settings", return_value=_make_settings()
    ), patch.object(
        main_mod.FeatureFlagClient, "create", new=AsyncMock(return_value=flags)
    ), patch.object(
        main_mod, "BookBotClaudeClient", return_value=MagicMock()
    ), patch.object(
        main_mod, "ConfidenceEvaluator", return_value=MagicMock()
    ), patch.object(
        main_mod.ExceptionPublisher,
        "create",
        new=AsyncMock(return_value=MagicMock()),
    ), patch.object(
        main_mod.PromptBuilder,
        "create",
        new=AsyncMock(return_value=MagicMock()),
    ), patch.object(
        main_mod, "DefaultAzureCredential", return_value=cred
    ), patch.object(
        main_mod, "ServiceBusClient", return_value=sb_client
    ), patch.object(
        main_mod, "_process_message", new=AsyncMock(side_effect=_spy_process)
    ):
        await run_cycle()

    assert captured["dry_run"] is True


@pytest.mark.asyncio
async def test_run_cycle_unrecoverable_error_returns_one(monkeypatch):
    """A crash inside the receiver context manager → exit_code 1."""
    monkeypatch.delenv("BOOKBOT_BATCH_DURATION_MINUTES", raising=False)

    sb_client = MagicMock()

    # Make the SB client async-context entry blow up so we exercise the
    # outer try/except → exit_code = 1 path.
    sb_client.__aenter__ = AsyncMock(side_effect=RuntimeError("sb auth failed"))
    sb_client.__aexit__ = AsyncMock(return_value=None)

    cred = MagicMock()
    cred.close = AsyncMock()

    flags = MagicMock()
    flags.is_enabled = AsyncMock(return_value=True)

    with patch.object(main_mod, "configure_logging"), patch.object(
        main_mod, "get_settings", return_value=_make_settings()
    ), patch.object(
        main_mod.FeatureFlagClient, "create", new=AsyncMock(return_value=flags)
    ), patch.object(
        main_mod, "BookBotClaudeClient", return_value=MagicMock()
    ), patch.object(
        main_mod, "ConfidenceEvaluator", return_value=MagicMock()
    ), patch.object(
        main_mod.ExceptionPublisher,
        "create",
        new=AsyncMock(return_value=MagicMock()),
    ), patch.object(
        main_mod.PromptBuilder,
        "create",
        new=AsyncMock(return_value=MagicMock()),
    ), patch.object(
        main_mod, "DefaultAzureCredential", return_value=cred
    ), patch.object(
        main_mod, "ServiceBusClient", return_value=sb_client
    ):
        code = await run_cycle()

    assert code == 1
    cred.close.assert_awaited_once()


# ── main() entry point ───────────────────────────────────────────────────────


def test_main_raises_systemexit_with_run_cycle_code():
    with patch.object(
        main_mod, "run_cycle", new=AsyncMock(return_value=7)
    ), patch.object(main_mod.asyncio, "run", side_effect=lambda coro: 7):
        with pytest.raises(SystemExit) as exc:
            main_mod.main()
    assert exc.value.code == 7
