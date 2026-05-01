"""
bookbot_core/claude_client.py
Async Claude API client with retry logic, token budgeting, structured output
parsing, model tiering, and Application Insights telemetry.
"""
from __future__ import annotations

import json
import time
from typing import Any
from uuid import UUID

import anthropic
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from bookbot_core.config import get_settings
from bookbot_core.logging import get_logger
from bookbot_core.models import QBOActionPlan

logger = get_logger(__name__)

# Task complexity hint injected by orchestrator
SIMPLE_TASK_TYPES = {"categorize_expense", "match_bank_transaction", "update_product_price"}


class ClaudeAPIError(Exception):
    pass


class TokenBudgetExceededError(ClaudeAPIError):
    pass


class StructuredOutputError(ClaudeAPIError):
    pass


class BookBotClaudeClient:
    """
    Async wrapper around anthropic.AsyncAnthropic.

    Features:
    - Automatic model tiering (Haiku for simple tasks, Sonnet for complex)
    - Token counting before dispatch (aborts if over budget)
    - Retry on 529 / overload with exponential backoff
    - Pydantic validation of structured JSON output
    - Application Insights telemetry per call
    """

    def __init__(self, api_key: str | None = None) -> None:
        self._settings = get_settings()
        self._client = anthropic.AsyncAnthropic(api_key=api_key)  # None → reads ANTHROPIC_API_KEY env
        self._tiering_enabled: bool = True  # overridden by feature flag at call time

    async def process_task(
        self,
        *,
        system_prompt: str,
        user_message: str,
        task_id: UUID,
        task_type: str = "generic",
        tiering_enabled: bool = True,
    ) -> QBOActionPlan:
        """
        Send a document to Claude and return a validated QBOActionPlan.
        Raises ClaudeAPIError on unrecoverable failure.
        """
        model = self._select_model(task_type, tiering_enabled)

        # Pre-flight token count
        await self._check_token_budget(system_prompt, user_message, model)

        start = time.perf_counter()
        try:
            response = await self._call_with_retry(
                model=model,
                system=system_prompt,
                user=user_message,
            )
        except Exception as exc:
            logger.error(
                "claude_api_failure",
                task_id=str(task_id),
                error=str(exc),
                model=model,
            )
            raise ClaudeAPIError(f"Claude API failed: {exc}") from exc

        latency_ms = int((time.perf_counter() - start) * 1000)
        input_tokens = response.usage.input_tokens
        output_tokens = response.usage.output_tokens

        logger.info(
            "claude_api_success",
            task_id=str(task_id),
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
        )

        # Parse and validate structured output
        raw_text = response.content[0].text
        action_plan = self._parse_action_plan(raw_text, task_id)
        action_plan_dict = action_plan.model_dump()
        action_plan_dict["input_tokens"] = input_tokens
        action_plan_dict["output_tokens"] = output_tokens

        return action_plan

    def _select_model(self, task_type: str, tiering_enabled: bool) -> str:
        if tiering_enabled and task_type in SIMPLE_TASK_TYPES:
            return self._settings.claude_model_simple
        return self._settings.claude_model

    async def _check_token_budget(
        self, system: str, user: str, model: str
    ) -> None:
        """Count tokens before sending. Abort if over MAX_TOKENS_PER_REQUEST."""
        try:
            count_response = await self._client.messages.count_tokens(
                model=model,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
            total = count_response.input_tokens
            max_tokens = self._settings.max_tokens_per_request
            if total > max_tokens:
                raise TokenBudgetExceededError(
                    f"Input token count {total} exceeds budget {max_tokens}. "
                    "Reduce context or increase MAX_TOKENS_PER_REQUEST."
                )
            logger.debug("token_budget_check", input_tokens=total, budget=max_tokens)
        except TokenBudgetExceededError:
            raise
        except Exception as exc:
            # Non-fatal: log warning but proceed
            logger.warning("token_count_failed", error=str(exc))

    @retry(
        retry=retry_if_exception_type(anthropic.InternalServerError),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _call_with_retry(
        self, *, model: str, system: str, user: str
    ) -> anthropic.types.Message:
        return await self._client.messages.create(
            model=model,
            max_tokens=self._settings.max_tokens_per_request,
            system=system,
            messages=[{"role": "user", "content": user}],
        )

    def parse_action_plan(self, raw_text: str, task_id: UUID) -> QBOActionPlan:
        """
        Public entry point for structured output parsing.
        Used by the batch dispatcher collect phase to parse Batch API results.
        Delegates to _parse_action_plan.
        """
        return self._parse_action_plan(raw_text, task_id)

    def _parse_action_plan(self, raw_text: str, task_id: UUID) -> QBOActionPlan:
        """
        Extract JSON from Claude's response and validate against QBOActionPlan schema.
        Claude is instructed to return pure JSON, but we handle markdown code fences too.
        """
        # Strip markdown code fences if present
        text = raw_text.strip()
        if text.startswith("```"):
            lines = text.split("\n")
            text = "\n".join(lines[1:-1]) if len(lines) > 2 else text

        try:
            data: dict[str, Any] = json.loads(text)
        except json.JSONDecodeError as exc:
            raise StructuredOutputError(
                f"Claude returned non-JSON output: {raw_text[:200]}"
            ) from exc

        # Inject task_id if not present
        data.setdefault("task_id", str(task_id))

        try:
            return QBOActionPlan(**data)
        except Exception as exc:
            raise StructuredOutputError(
                f"Claude output failed Pydantic validation: {exc}\nRaw: {raw_text[:500]}"
            ) from exc
