"""
tests/unit/test_prompt_builder.py
Unit tests for bookbot_orchestrator.prompt_builder.

Covers:
    * EntityCache.is_empty() helper
    * _format_account_list / _format_entity_list (empty, normal, truncation)
    * _resolve_prompt_version precedence (flag override > settings > default)
    * _load_template (existing + missing falling back to default)
    * PromptBuilder.create with and without qbo_entity_loader (success + raise)
    * PromptBuilder.build returns (system, user) and caches the system prompt
    * _build_user_message memory branches: no store, no embedding, store error,
      empty results, populated results.
"""
from __future__ import annotations

import os
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

# Settings come from BOOKBOT_* env vars; provide a minimal fake set so the
# module-level get_settings() inside any transitively imported module doesn't
# fail at import time.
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

from bookbot_core.models import (  # noqa: E402
    DocumentType,
    NormalizedDocument,
    QBOEntityType,
)
from bookbot_orchestrator.prompt_builder import (  # noqa: E402
    EntityCache,
    PromptBuilder,
    _format_account_list,
    _format_entity_list,
    _load_template,
    _resolve_prompt_version,
)

# ── Helpers ──────────────────────────────────────────────────────────────────

class _FakeSettings:
    prompt_version = "v1.0"


def _make_doc(doc_type: DocumentType = DocumentType.INVOICE) -> NormalizedDocument:
    return NormalizedDocument(
        source="test",
        document_type=doc_type,
        raw_blob_path="raw-docs/test.pdf",
        vendor_hint="ACME",
        total_amount=Decimal("100.00"),
    )


def _make_template_text() -> str:
    return (
        "ROLE\n"
        "CHART={{CHART_OF_ACCOUNTS}}\n"
        "CUSTS={{CUSTOMER_LIST}}\n"
        "VENDS={{VENDOR_LIST}}\n"
        "PRODS={{PRODUCT_LIST}}\n"
        "MEMS={{MEMORY_EXAMPLES}}\n"
    )


# ── EntityCache ──────────────────────────────────────────────────────────────

def test_entity_cache_is_empty_default():
    assert EntityCache().is_empty() is True


def test_entity_cache_not_empty_when_any_list_populated():
    assert EntityCache(customers=[{"Id": "1"}]).is_empty() is False
    assert EntityCache(vendors=[{"Id": "2"}]).is_empty() is False
    assert EntityCache(products=[{"Id": "3"}]).is_empty() is False
    assert EntityCache(chart_of_accounts=[{"Id": "4"}]).is_empty() is False


# ── _format_account_list ─────────────────────────────────────────────────────

def test_format_account_list_empty_returns_placeholder():
    out = _format_account_list([])
    assert "empty" in out.lower()


def test_format_account_list_renders_known_fields():
    accounts = [
        {"Id": "1", "Name": "Cash", "AccountType": "Bank"},
        {"Id": "2", "Name": "AR",   "AccountType": "Receivable"},
    ]
    out = _format_account_list(accounts)
    assert "Bank > Cash (id=1)" in out
    assert "Receivable > AR (id=2)" in out


def test_format_account_list_truncates_long_lists():
    big = [{"Id": str(i), "Name": f"Acct{i}", "AccountType": "Other"} for i in range(250)]
    out = _format_account_list(big)
    # Original cap is 200 → only 200 items + 1 truncation footer line.
    assert "more truncated" in out
    assert out.count("Acct") >= 200


def test_format_account_list_handles_missing_fields():
    out = _format_account_list([{"Id": "1"}])
    # Missing AccountType / Name should fall back to "?".
    assert "? > ? (id=1)" in out


# ── _format_entity_list ──────────────────────────────────────────────────────

def test_format_entity_list_empty_uses_kind_label():
    assert "vendor" in _format_entity_list([], "vendor")
    assert "customer" in _format_entity_list([], "customer")


def test_format_entity_list_prefers_displayname():
    entities = [{"Id": "1", "DisplayName": "Bob's Tools"}]
    out = _format_entity_list(entities, "vendor")
    assert "Bob's Tools (id=1)" in out


def test_format_entity_list_falls_back_to_name():
    entities = [{"Id": "2", "Name": "Widget"}]
    out = _format_entity_list(entities, "product")
    assert "Widget (id=2)" in out


def test_format_entity_list_truncates():
    big = [{"Id": str(i), "DisplayName": f"E{i}"} for i in range(205)]
    out = _format_entity_list(big, "customer")
    assert "more truncated" in out


# ── _load_template ───────────────────────────────────────────────────────────

def test_load_template_returns_existing_version():
    # v1.0 ships in the repo.
    text = _load_template("v1.0")
    assert "{{CHART_OF_ACCOUNTS}}" in text


def test_load_template_falls_back_to_default(tmp_path, caplog):
    # Asking for a version that doesn't exist must silently fall back to v1.0.
    text = _load_template("vDOES_NOT_EXIST")
    assert "{{CHART_OF_ACCOUNTS}}" in text


# ── _resolve_prompt_version ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_resolve_prompt_version_returns_settings_when_flags_none():
    settings = _FakeSettings()
    settings.prompt_version = "v9.9"
    version = await _resolve_prompt_version(settings, None)
    assert version == "v9.9"


@pytest.mark.asyncio
async def test_resolve_prompt_version_uses_flag_override():
    settings = _FakeSettings()
    settings.prompt_version = "v1.0"
    flags = MagicMock()
    flags.get_config = AsyncMock(return_value="v2.5")
    version = await _resolve_prompt_version(settings, flags)
    assert version == "v2.5"


@pytest.mark.asyncio
async def test_resolve_prompt_version_falls_back_when_flag_returns_none():
    settings = _FakeSettings()
    settings.prompt_version = "v1.2"
    flags = MagicMock()
    flags.get_config = AsyncMock(return_value=None)
    version = await _resolve_prompt_version(settings, flags)
    assert version == "v1.2"


@pytest.mark.asyncio
async def test_resolve_prompt_version_swallows_flag_errors():
    settings = _FakeSettings()
    settings.prompt_version = "v3.3"
    flags = MagicMock()
    flags.get_config = AsyncMock(side_effect=RuntimeError("network down"))
    version = await _resolve_prompt_version(settings, flags)
    assert version == "v3.3"


# ── PromptBuilder.create ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_without_loader_uses_empty_cache():
    settings = _FakeSettings()
    builder = await PromptBuilder.create(settings, flags=None)
    assert builder._entity_cache.is_empty() is True
    assert builder._version == "v1.0"


@pytest.mark.asyncio
async def test_create_invokes_qbo_entity_loader():
    settings = _FakeSettings()
    cache_in = EntityCache(
        chart_of_accounts=[{"Id": "1", "Name": "Cash", "AccountType": "Bank"}],
        customers=[{"Id": "2", "DisplayName": "Acme"}],
    )
    loader = AsyncMock(return_value=cache_in)
    builder = await PromptBuilder.create(
        settings, flags=None, qbo_entity_loader=loader
    )
    loader.assert_awaited_once()
    assert builder._entity_cache.is_empty() is False


@pytest.mark.asyncio
async def test_create_falls_back_to_empty_cache_on_loader_error():
    settings = _FakeSettings()
    loader = AsyncMock(side_effect=RuntimeError("qbo down"))
    builder = await PromptBuilder.create(
        settings, flags=None, qbo_entity_loader=loader
    )
    assert builder._entity_cache.is_empty() is True


# ── PromptBuilder.build ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_build_returns_system_and_user_pair():
    settings = _FakeSettings()
    builder = await PromptBuilder.create(settings, flags=None)
    system, user = await builder.build(_make_doc())
    assert isinstance(system, str)
    assert isinstance(user, str)
    # Memory placeholder gets replaced with a "see user message" stub.
    assert "see user message" in system
    # User message includes the document JSON block.
    assert "Document to Process" in user
    assert "raw_blob_path" in user


@pytest.mark.asyncio
async def test_build_caches_system_prompt():
    settings = _FakeSettings()
    builder = await PromptBuilder.create(settings, flags=None)
    s1, _ = await builder.build(_make_doc(DocumentType.INVOICE))
    s2, _ = await builder.build(_make_doc(DocumentType.BILL))
    # Same identity object (cached).
    assert s1 is s2


@pytest.mark.asyncio
async def test_build_renders_entities_into_system_prompt():
    """Use a tiny in-memory template so we can assert exact substitution."""
    template = _make_template_text()
    cache = EntityCache(
        chart_of_accounts=[{"Id": "10", "Name": "Cash", "AccountType": "Bank"}],
        customers=[{"Id": "100", "DisplayName": "Acme"}],
        vendors=[{"Id": "200", "Name": "Office Depot"}],
        products=[{"Id": "300", "DisplayName": "T-Shirt"}],
    )
    builder = PromptBuilder(
        system_template=template,
        prompt_version="v1.0",
        entity_cache=cache,
    )
    system, _ = await builder.build(_make_doc())
    assert "Bank > Cash (id=10)" in system
    assert "Acme (id=100)" in system
    assert "Office Depot (id=200)" in system
    assert "T-Shirt (id=300)" in system
    assert "see user message for memory examples" in system


# ── _render_memory_block branches ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_user_message_no_memory_store_uses_stub():
    settings = _FakeSettings()
    builder = await PromptBuilder.create(settings, flags=None)
    _, user = await builder.build(_make_doc())
    assert "memory store not configured" in user


@pytest.mark.asyncio
async def test_user_message_no_embedding_uses_stub():
    memory = MagicMock()
    memory.retrieve_similar = AsyncMock(return_value=[])
    builder = PromptBuilder(
        system_template=_make_template_text(),
        prompt_version="v1.0",
        entity_cache=EntityCache(),
        memory_store=memory,
    )
    _, user = await builder.build(_make_doc())
    # Document has no _embedding attr → memory store is NOT consulted.
    assert "embedding not yet computed" in user
    memory.retrieve_similar.assert_not_called()


@pytest.mark.asyncio
async def test_user_message_memory_returns_empty():
    """Document with embedding but memory returns no examples → 'no similar'."""
    memory = MagicMock()
    memory.retrieve_similar = AsyncMock(return_value=[])
    builder = PromptBuilder(
        system_template=_make_template_text(),
        prompt_version="v1.0",
        entity_cache=EntityCache(),
        memory_store=memory,
    )
    doc = _make_doc(DocumentType.INVOICE)
    object.__setattr__(doc, "_embedding", [0.1, 0.2, 0.3])
    _, user = await builder.build(doc)
    memory.retrieve_similar.assert_awaited_once()
    # The entity_filter kw must map invoice → QBOEntityType.INVOICE
    call_kwargs = memory.retrieve_similar.await_args.kwargs
    assert call_kwargs["entity_type"] == QBOEntityType.INVOICE
    assert call_kwargs["top_k"] == 3
    assert "no similar past transactions" in user


@pytest.mark.asyncio
async def test_user_message_memory_with_examples():
    """Populated memory examples render with similarity + outcome formatting."""
    fake_example = MagicMock()
    fake_example.entity_type = QBOEntityType.INVOICE
    fake_example.similarity = 0.91
    fake_example.outcome_score = 0.88
    fake_example.task_description = "ACME invoice for booth setup"
    fake_example.action_taken = "Created invoice 4001"

    memory = MagicMock()
    memory.retrieve_similar = AsyncMock(return_value=[fake_example])
    builder = PromptBuilder(
        system_template=_make_template_text(),
        prompt_version="v1.0",
        entity_cache=EntityCache(),
        memory_store=memory,
    )
    doc = _make_doc(DocumentType.INVOICE)
    object.__setattr__(doc, "_embedding", [0.1, 0.2, 0.3])
    _, user = await builder.build(doc)
    assert "similarity=0.91" in user
    assert "outcome=0.88" in user
    assert "ACME invoice for booth setup" in user
    assert "Created invoice 4001" in user


@pytest.mark.asyncio
async def test_user_message_memory_swallows_errors():
    memory = MagicMock()
    memory.retrieve_similar = AsyncMock(side_effect=RuntimeError("pgvector down"))
    builder = PromptBuilder(
        system_template=_make_template_text(),
        prompt_version="v1.0",
        entity_cache=EntityCache(),
        memory_store=memory,
    )
    doc = _make_doc(DocumentType.INVOICE)
    object.__setattr__(doc, "_embedding", [0.1])
    _, user = await builder.build(doc)
    assert "memory store error" in user


@pytest.mark.asyncio
async def test_user_message_unknown_document_type_no_entity_filter():
    """DocumentType.UNKNOWN maps to None → no entity filter applied."""
    memory = MagicMock()
    memory.retrieve_similar = AsyncMock(return_value=[])
    builder = PromptBuilder(
        system_template=_make_template_text(),
        prompt_version="v1.0",
        entity_cache=EntityCache(),
        memory_store=memory,
    )
    doc = _make_doc(DocumentType.UNKNOWN)
    object.__setattr__(doc, "_embedding", [0.1])
    await builder.build(doc)
    call_kwargs = memory.retrieve_similar.await_args.kwargs
    assert call_kwargs["entity_type"] is None
