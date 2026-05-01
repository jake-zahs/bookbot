"""
bookbot_orchestrator/confidence_evaluator.py
Evaluates Claude's action plan against routing rules and returns a RoutingDecision.
"""
from __future__ import annotations

from bookbot_core.logging import get_logger
from bookbot_core.models import (
    NormalizedDocument,
    QBOActionPlan,
    QBOEntityType,
    RoutingDecision,
    RoutingResult,
)

logger = get_logger(__name__)


class ConfidenceEvaluator:
    def __init__(self, settings) -> None:
        self._threshold: float = settings.confidence_threshold
        self._high_value: float = settings.high_value_threshold_usd

    def evaluate(
        self,
        action_plan: QBOActionPlan,
        document: NormalizedDocument | None = None,
    ) -> RoutingResult:
        """
        Apply all routing rules in priority order.
        Returns RoutingResult with route=WRITE or route=EXCEPTION.
        """
        score = action_plan.confidence_score
        entity = action_plan.entity_type
        amount = action_plan.amount

        # Rule 1: Journal Entries always go to human review
        if entity == QBOEntityType.JOURNAL_ENTRY:
            logger.info("routing_rule_triggered", rule="journal_entry_always_exception")
            return RoutingResult(
                route=RoutingDecision.EXCEPTION,
                reason="Journal entries always require human review — never auto-written.",
                override_applied=True,
                override_reason="journal_entry_rule",
            )

        # Rule 2: High-value transactions require human approval
        if amount is not None and float(amount) > self._high_value:
            logger.info(
                "routing_rule_triggered",
                rule="high_value",
                amount=float(amount),
                threshold=self._high_value,
            )
            return RoutingResult(
                route=RoutingDecision.EXCEPTION,
                reason=(
                    f"Transaction amount ${amount:,.2f} exceeds high-value"
                    f" threshold ${self._high_value:,.0f}. Human approval required."
                ),
                override_applied=True,
                override_reason="high_value_rule",
            )

        # Rule 3: Confidence below threshold
        if score < self._threshold:
            logger.info(
                "routing_rule_triggered",
                rule="confidence_threshold",
                score=score,
                threshold=self._threshold,
            )
            return RoutingResult(
                route=RoutingDecision.EXCEPTION,
                reason=(
                    f"Confidence score {score:.2f} is below threshold"
                    f" {self._threshold:.2f}. Reason: {action_plan.reasoning}"
                ),
            )

        # All rules passed — approve for write
        logger.info("routing_approved", score=score, entity=entity.value)
        return RoutingResult(
            route=RoutingDecision.WRITE,
            reason=f"All routing rules passed. Confidence {score:.2f} >= {self._threshold:.2f}.",
        )
