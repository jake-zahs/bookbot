"""
tests/unit/test_claude_client.py
Unit tests for BookBotClaudeClient with mocked Anthropic responses.
"""
import json
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from bookbot_core.claude_client import (
    BookBotClaudeClient,
    StructuredOutputError,
)
from bookbot_core.models import QBOAction, QBOEntityType

VALID_ACTION_PLAN = {
    "task_id": str(uuid4()),
    "action_type": "create",
    "entity_type": "Bill",
    "payload": {
        "VendorRef": {"value": "45", "name": "Acme Corp"},
        "TxnDate": "2024-04-18",
    },
    "confidence_score": 0.92,
    "reasoning": "Vendor matched with high confidence.",
    "amount": 1250.00,
    "related_entity_id": None,
    "requires_lookup": [],
}


def make_mock_response(content: str):
    msg = MagicMock()
    msg.content = [MagicMock(text=content)]
    msg.usage.input_tokens = 1200
    msg.usage.output_tokens = 350
    return msg


@pytest.fixture
def client():
    return BookBotClaudeClient(api_key="test-key-not-real")


@pytest.mark.asyncio
async def test_process_task_returns_valid_action_plan(client):
    task_id = uuid4()
    mock_response = make_mock_response(json.dumps(VALID_ACTION_PLAN))

    with patch.object(client._client.messages, "create", new=AsyncMock(return_value=mock_response)):
        with patch.object(client._client.messages, "count_tokens", new=AsyncMock(
            return_value=MagicMock(input_tokens=1200)
        )):
            result = await client.process_task(
                system_prompt="You are BookBot.",
                user_message="Process this invoice.",
                task_id=task_id,
            )

    assert result.confidence_score == 0.92
    assert result.entity_type == QBOEntityType.BILL
    assert result.action_type == QBOAction.CREATE


@pytest.mark.asyncio
async def test_model_tiering_uses_haiku_for_simple_tasks(client):
    task_id = uuid4()
    mock_response = make_mock_response(json.dumps(VALID_ACTION_PLAN))
    calls = []

    async def mock_create(**kwargs):
        calls.append(kwargs.get("model"))
        return mock_response

    with patch.object(client._client.messages, "create", new=mock_create):
        with patch.object(client._client.messages, "count_tokens", new=AsyncMock(
            return_value=MagicMock(input_tokens=500)
        )):
            await client.process_task(
                system_prompt="You are BookBot.",
                user_message="Categorize this expense.",
                task_id=task_id,
                task_type="categorize_expense",
                tiering_enabled=True,
            )

    assert calls[0] == client._settings.claude_model_simple


@pytest.mark.asyncio
async def test_model_tiering_uses_sonnet_for_complex_tasks(client):
    task_id = uuid4()
    mock_response = make_mock_response(json.dumps(VALID_ACTION_PLAN))
    calls = []

    async def mock_create(**kwargs):
        calls.append(kwargs.get("model"))
        return mock_response

    with patch.object(client._client.messages, "create", new=mock_create):
        with patch.object(client._client.messages, "count_tokens", new=AsyncMock(
            return_value=MagicMock(input_tokens=500)
        )):
            await client.process_task(
                system_prompt="You are BookBot.",
                user_message="Process this complex invoice.",
                task_id=task_id,
                task_type="process_invoice",
                tiering_enabled=True,
            )

    assert calls[0] == client._settings.claude_model


@pytest.mark.asyncio
async def test_non_json_response_raises_structured_output_error(client):
    task_id = uuid4()
    mock_response = make_mock_response("Sorry, I cannot process this document.")

    with patch.object(client._client.messages, "create", new=AsyncMock(return_value=mock_response)):
        with patch.object(client._client.messages, "count_tokens", new=AsyncMock(
            return_value=MagicMock(input_tokens=500)
        )):
            with pytest.raises(StructuredOutputError, match="non-JSON"):
                await client.process_task(
                    system_prompt="You are BookBot.",
                    user_message="Process this.",
                    task_id=task_id,
                )


@pytest.mark.asyncio
async def test_markdown_fences_stripped_before_json_parse(client):
    task_id = uuid4()
    fenced = f"```json\n{json.dumps(VALID_ACTION_PLAN)}\n```"
    mock_response = make_mock_response(fenced)

    with patch.object(client._client.messages, "create", new=AsyncMock(return_value=mock_response)):
        with patch.object(client._client.messages, "count_tokens", new=AsyncMock(
            return_value=MagicMock(input_tokens=500)
        )):
            result = await client.process_task(
                system_prompt="You are BookBot.",
                user_message="Process this.",
                task_id=task_id,
            )

    assert result.confidence_score == 0.92


"""
tests/unit/test_entity_adapters.py
Unit tests for CustomerAdapter and VendorAdapter fuzzy deduplication.
"""
import pytest  # noqa: E402

from bookbot_qbo.adapters.entities import CustomerAdapter  # noqa: E402


def make_mock_client(query_results=None):
    client = MagicMock()
    client.query = AsyncMock(return_value=query_results if query_results is not None else [])
    client.post = AsyncMock(return_value={"Customer": {"Id": "999", "DisplayName": "New Corp"}})
    return client


@pytest.mark.asyncio
async def test_customer_fuzzy_match_prevents_duplicate():
    existing = [{"Id": "45", "DisplayName": "Acme Corp"}]
    client = MagicMock()
    client.query = AsyncMock(return_value=existing)
    client.post = AsyncMock(return_value={"Customer": {"Id": "999", "DisplayName": "New"}})
    adapter = CustomerAdapter(client)
    result = await adapter.get_by_name_fuzzy("ACME CORP")
    assert result is not None
    assert result["Id"] == "45"


@pytest.mark.asyncio
async def test_customer_no_match_returns_none():
    existing = [{"Id": "45", "DisplayName": "Acme Corp"}]
    adapter = CustomerAdapter(make_mock_client(existing))

    result = await adapter.get_by_name_fuzzy("Completely Different Company XYZ")
    assert result is None


@pytest.mark.asyncio
async def test_create_customer_skips_if_fuzzy_match_found():
    existing = [{"Id": "45", "DisplayName": "Acme Corp"}]
    client = MagicMock()
    client.query = AsyncMock(return_value=existing)
    client.post = AsyncMock(return_value={"Customer": {"Id": "999", "DisplayName": "New"}})
    adapter = CustomerAdapter(client)
    result = await adapter.create_customer({"DisplayName": "ACME CORP"})
    assert result["Id"] == "45"
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_create_customer_posts_if_no_match():
    """No fuzzy match → POST to QBO to create."""
    client = make_mock_client([])
    adapter = CustomerAdapter(client)

    await adapter.create_customer({"DisplayName": "Brand New Customer Inc"})
    client.post.assert_called_once()


@pytest.mark.asyncio
async def test_journal_entry_adapter_raises_on_create():
    from bookbot_qbo.adapters.entities import JournalEntryAdapter
    adapter = JournalEntryAdapter(make_mock_client())
    with pytest.raises(RuntimeError, match="never be called autonomously"):
        await adapter.create_journal_entry({})


"""
tests/unit/test_bank_recon.py
Unit tests for BankReconciliationRunner matching logic.
"""
from datetime import date  # noqa: E402

import pytest  # noqa: E402

from bookbot_recon.bank_recon import BankReconciliationRunner, StatementTransaction  # noqa: E402


def make_qbo_tx(amount, txn_date, memo=""):
    return {"Id": "qbo1", "TotalAmt": str(amount), "TxnDate": str(txn_date), "PrivateNote": memo}


def make_stmt_tx(amount, txn_date, description=""):
    return StatementTransaction(
        transaction_date=txn_date, description=description, amount=Decimal(str(amount))
    )


def make_runner():
    return BankReconciliationRunner(qbo_client=None, storage_client=None)


def test_exact_match_by_amount_date_description():
    runner = make_runner()
    stmt = [make_stmt_tx(1250.00, date(2024, 4, 18), "Office Depot purchase")]
    qbo = [make_qbo_tx(1250.00, date(2024, 4, 18), "Office Depot purchase")]

    results = runner._match_transactions(stmt, qbo)
    assert results[0].matched is True
    assert results[0].match_score >= 65


def test_date_tolerance_matches_within_2_days():
    runner = make_runner()
    stmt = [make_stmt_tx(500.00, date(2024, 4, 20), "Vendor payment")]
    qbo = [make_qbo_tx(500.00, date(2024, 4, 18), "Vendor payment")]  # 2 days difference

    results = runner._match_transactions(stmt, qbo)
    assert results[0].matched is True


def test_no_match_when_amount_differs():
    runner = make_runner()
    stmt = [make_stmt_tx(1250.00, date(2024, 4, 18), "Office Depot")]
    qbo = [make_qbo_tx(1251.00, date(2024, 4, 18), "Office Depot")]  # 1 cent difference

    results = runner._match_transactions(stmt, qbo)
    assert results[0].matched is False


def test_no_match_when_date_outside_tolerance():
    runner = make_runner()
    stmt = [make_stmt_tx(500.00, date(2024, 4, 20), "Payment")]
    qbo = [make_qbo_tx(500.00, date(2024, 4, 17), "Payment")]  # 3 days → outside tolerance

    results = runner._match_transactions(stmt, qbo)
    assert results[0].matched is False


def test_each_qbo_tx_used_only_once():
    """Two statement transactions with same amount should not both match same QBO tx."""
    runner = make_runner()
    stmt = [
        make_stmt_tx(500.00, date(2024, 4, 18), "Payment A"),
        make_stmt_tx(500.00, date(2024, 4, 18), "Payment B"),
    ]
    qbo = [make_qbo_tx(500.00, date(2024, 4, 18), "Payment A")]  # only one QBO tx

    results = runner._match_transactions(stmt, qbo)
    matched = [r for r in results if r.matched]
    assert len(matched) == 1  # only one can match


def test_date_parsing_us_format():
    runner = make_runner()
    result = runner._parse_date("04/18/2024")
    assert result == date(2024, 4, 18)


def test_date_parsing_iso_format():
    runner = make_runner()
    result = runner._parse_date("2024-04-18")
    assert result == date(2024, 4, 18)
