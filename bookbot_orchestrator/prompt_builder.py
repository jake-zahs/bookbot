"""
bookbot_orchestrator/prompt_builder.py

Build the (system_prompt, user_message) pair sent to Claude for each task.

Design goals
------------
1. **Static system prompt is cacheable.** The chart-of-accounts / customers /
   vendors / products sections only change when QBO entities change, which is
   on the order of hours, not seconds. We compose a single system prompt per
   *cycle* and reuse it for every task in that cycle, so the Anthropic prompt
   cache (and the Batches API discount) lands on the same ~5–10K-token prefix
   for every call. Per-task work is confined to the user message.
2. **Memory examples are per-task, not per-cycle.** Each document gets its own
   top-K similar past transactions retrieved by document type. Memory examples
   live in the user message (not the system prompt) so they don't bust the
   cached prefix.
3. **Graceful degradation.** During go-live week we run with QBO entity caches
   empty and memory_store unavailable. Both placeholders fall back to a
   sensible empty value rather than raising — the orchestrator can dry-run end
   to end before QBO OAuth and pgvector are configured.
4. **Prompt versioning is settings-driven.** We load
   ``prompts/bookbot_system_prompt_{version}.txt`` from disk so a prompt revision
   is a config change, not a code change.

Used by ``bookbot_orchestrator.main.run_cycle`` and the batch dispatcher.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bookbot_core.logging import get_logger
from bookbot_core.models import DocumentType, NormalizedDocument

if TYPE_CHECKING:
    from bookbot_core.feature_flags import FeatureFlagClient
    from bookbot_core.memory_store import MemoryStore

logger = get_logger(__name__)

_PROMPT_DIR = Path(__file__).resolve().parents[1] / "bookbot_core" / "prompts"
_DEFAULT_VERSION = "v1.0"
_MAX_ENTITIES_PER_LIST = 200  # cap per category so the cached prefix stays bounded
_MAX_MEMORY_EXAMPLES = 3


# ── Entity cache (static per cycle) ──────────────────────────────────────────

@dataclass
class EntityCache:
    """Snapshot of the QBO entities relevant to prompt construction.

    These are pulled once at the start of a cycle (or on first use) and reused
    for every task in the cycle so the cached system-prompt prefix stays
    stable. Empty lists are valid: the prompt template handles them.
    """
    chart_of_accounts: list[dict[str, Any]] = field(default_factory=list)
    customers: list[dict[str, Any]] = field(default_factory=list)
    vendors: list[dict[str, Any]] = field(default_factory=list)
    products: list[dict[str, Any]] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (
            self.chart_of_accounts or self.customers
            or self.vendors or self.products
        )


# ── Document-type → memory entity mapping ────────────────────────────────────

_DOC_TYPE_TO_QBO_ENTITY = {
    DocumentType.INVOICE: "Invoice",
    DocumentType.BILL: "Bill",
    DocumentType.RECEIPT: "Purchase",
    DocumentType.EXPENSE: "Purchase",
    DocumentType.PAYMENT: "Payment",
    DocumentType.DEPOSIT: "Deposit",
    DocumentType.BANK_TRANSACTION: "Purchase",
    DocumentType.UNKNOWN: None,
}


class PromptBuilder:
    """Compose system + user prompts for Claude per task.

    Construct via ``await PromptBuilder.create(settings, flags)``. The factory
    pulls the prompt template, primes the QBO entity cache lazily, and wires
    in an optional MemoryStore.
    """

    def __init__(
        self,
        *,
        system_template: str,
        prompt_version: str,
        entity_cache: EntityCache,
        memory_store: MemoryStore | None = None,
    ) -> None:
        self._template = system_template
        self._version = prompt_version
        self._entity_cache = entity_cache
        self._memory = memory_store
        self._cached_system_prompt: str | None = None

    # ─── Factory ──────────────────────────────────────────────────────────────

    @classmethod
    async def create(
        cls,
        settings,
        flags: FeatureFlagClient | None = None,
        *,
        memory_store: MemoryStore | None = None,
        qbo_entity_loader=None,
    ) -> PromptBuilder:
        """Build a PromptBuilder for the current cycle.

        Parameters
        ----------
        settings:
            ``bookbot_core.config.Settings`` — used for prompt_version.
        flags:
            Feature flag client. Used to override prompt_version on the fly
            via the App Configuration key ``bookbot:prompt_version_override``.
            Pass ``None`` if flags aren't initialized yet (dry-run / tests).
        memory_store:
            Optional ``MemoryStore``. If None, memory examples are omitted
            from the user message and the prompt still works.
        qbo_entity_loader:
            Optional callable ``async () -> EntityCache``. If provided we
            await it once and cache the result. If None we ship an empty
            cache — useful for dry-run where QBO OAuth isn't wired yet.
        """
        version = await _resolve_prompt_version(settings, flags)
        template = _load_template(version)

        if qbo_entity_loader is None:
            cache = EntityCache()
        else:
            try:
                cache = await qbo_entity_loader()
            except Exception as exc:  # noqa: BLE001
                # Don't block the cycle on entity load — empty cache still
                # produces a usable prompt; Claude just gets less context.
                logger.warning(
                    "qbo_entity_load_failed_using_empty_cache",
                    error=str(exc),
                )
                cache = EntityCache()

        return cls(
            system_template=template,
            prompt_version=version,
            entity_cache=cache,
            memory_store=memory_store,
        )

    # ─── Public build ─────────────────────────────────────────────────────────

    async def build(
        self, document: NormalizedDocument
    ) -> tuple[str, str]:
        """Return ``(system_prompt, user_message)`` for the given document.

        ``system_prompt`` is identical for every task in a cycle so the
        Anthropic prompt cache picks it up. ``user_message`` is per-task and
        contains the document payload + memory examples.
        """
        system_prompt = self._get_or_build_system_prompt()
        user_message = await self._build_user_message(document)
        return system_prompt, user_message

    # ─── Internals ────────────────────────────────────────────────────────────

    def _get_or_build_system_prompt(self) -> str:
        """Compose & cache the per-cycle system prompt."""
        if self._cached_system_prompt is not None:
            return self._cached_system_prompt

        rendered = (
            self._template
            .replace("{{CHART_OF_ACCOUNTS}}",
                     _format_account_list(self._entity_cache.chart_of_accounts))
            .replace("{{CUSTOMER_LIST}}", _format_entity_list(self._entity_cache.customers, "customer"))
            .replace("{{VENDOR_LIST}}", _format_entity_list(self._entity_cache.vendors, "vendor"))
            .replace("{{PRODUCT_LIST}}", _format_entity_list(self._entity_cache.products, "product"))
            # Memory examples live in the user message — strip the placeholder
            # from the system prompt so the cache prefix is fully static.
            .replace("{{MEMORY_EXAMPLES}}", "(see user message for memory examples)")
        )
        self._cached_system_prompt = rendered
        logger.debug(
            "system_prompt_built",
            version=self._version,
            cache_empty=self._entity_cache.is_empty(),
            length=len(rendered),
        )
        return rendered

    async def _build_user_message(self, document: NormalizedDocument) -> str:
        """Compose the per-task user message: doc payload + memory."""
        memory_block = await self._render_memory_block(document)
        document_block = json.dumps(
            document.model_dump(mode="json"),
            indent=2,
            default=str,
        )
        return (
            "## Memory Examples (similar past transactions)\n"
            f"{memory_block}\n\n"
            "## Document to Process\n"
            f"```json\n{document_block}\n```"
        )

    async def _render_memory_block(self, document: NormalizedDocument) -> str:
        if self._memory is None:
            return "_(none — memory store not configured for this cycle)_"

        # We don't have an embedding here; the memory store's recall API
        # expects an embedding vector. The actual embedding generation is
        # owned by the batch dispatcher (it batches embedding calls).
        # If we don't have one, return a stub so the prompt still validates.
        embedding = getattr(document, "_embedding", None)
        if embedding is None:
            return "_(none — embedding not yet computed)_"

        try:
            entity_hint = _DOC_TYPE_TO_QBO_ENTITY.get(document.document_type)
            from bookbot_core.models import QBOEntityType
            entity_filter = QBOEntityType(entity_hint) if entity_hint else None
            examples = await self._memory.retrieve_similar(
                embedding,
                top_k=_MAX_MEMORY_EXAMPLES,
                entity_type=entity_filter,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_retrieve_failed", error=str(exc))
            return "_(none — memory store error)_"

        if not examples:
            return "_(none — no similar past transactions)_"

        parts = []
        for i, ex in enumerate(examples, 1):
            parts.append(
                f"{i}. [{ex.entity_type.value}] similarity={ex.similarity:.2f} "
                f"outcome={ex.outcome_score:.2f}\n"
                f"   description: {ex.task_description}\n"
                f"   action: {ex.action_taken}"
            )
        return "\n".join(parts)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _load_template(version: str) -> str:
    path = _PROMPT_DIR / f"bookbot_system_prompt_{version}.txt"
    if not path.exists():
        # Fall back to default version. We log loudly because a missing
        # prompt is a config error worth surfacing in App Insights.
        logger.error(
            "prompt_template_not_found_using_default",
            requested=version,
            default=_DEFAULT_VERSION,
            path=str(path),
        )
        path = _PROMPT_DIR / f"bookbot_system_prompt_{_DEFAULT_VERSION}.txt"
    return path.read_text(encoding="utf-8")


async def _resolve_prompt_version(settings, flags) -> str:
    """Resolve the prompt version.

    Order of precedence:
        1. App Configuration key ``bookbot:prompt_version_override`` (if flags wired)
        2. ``settings.prompt_version`` (default ``v1.0``)
    """
    if flags is None:
        return getattr(settings, "prompt_version", _DEFAULT_VERSION)
    try:
        override = await flags.get_config("prompt_version_override", default=None)
        if override:
            return str(override)
    except Exception as exc:  # noqa: BLE001
        logger.warning("prompt_version_override_lookup_failed", error=str(exc))
    return getattr(settings, "prompt_version", _DEFAULT_VERSION)


def _format_account_list(accounts: list[dict[str, Any]]) -> str:
    if not accounts:
        return "_(empty — chart of accounts not yet loaded)_"
    bounded = accounts[:_MAX_ENTITIES_PER_LIST]
    lines = [
        f"- {a.get('AccountType', '?')} > {a.get('Name', '?')} (id={a.get('Id', '?')})"
        for a in bounded
    ]
    if len(accounts) > _MAX_ENTITIES_PER_LIST:
        lines.append(f"... ({len(accounts) - _MAX_ENTITIES_PER_LIST} more truncated)")
    return "\n".join(lines)


def _format_entity_list(entities: list[dict[str, Any]], kind: str) -> str:
    if not entities:
        return f"_(empty — no {kind} entities loaded)_"
    bounded = entities[:_MAX_ENTITIES_PER_LIST]
    lines = [
        f"- {e.get('DisplayName') or e.get('Name', '?')} (id={e.get('Id', '?')})"
        for e in bounded
    ]
    if len(entities) > _MAX_ENTITIES_PER_LIST:
        lines.append(f"... ({len(entities) - _MAX_ENTITIES_PER_LIST} more truncated)")
    return "\n".join(lines)


__all__ = ["PromptBuilder", "EntityCache"]
