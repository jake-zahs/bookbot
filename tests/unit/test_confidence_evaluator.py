"""
tests/unit/test_confidence_evaluator.py
Unit tests for ConfidenceEvaluator — covers all routing rules and edge cases.
"""
from decimal import Decimal
from uuid import uuid4

import pytest

from bookbot_core.models import (
    DocumentType,
    NormalizedDocument,
    QBOAction,
    QBOActionPlan,
    QBOEntityType,
    RoutingDecision,
)
from bookbot_orchestrator.confidence_evaluator import ConfidenceEvaluator


class FakeSettings:
    confidence_threshold = 0.85
    high_value_threshold_usd = 5000.0


@pytest.fixture
def evaluator():
    return ConfidenceEvaluator(FakeSettings())


def make_action_plan(
    entity_type=QBOEntityType.BILL,
    confidence=0.92,
    amount=Decimal("500.00"),
) -> QBOActionPlan:
    return QBOActionPlan(
        task_id=uuid4(),
        action_type=QBOAction.CREATE,
        entity_type=entity_type,
        payload={},
        confidence_score=confidence,
        reasoning="Test reasoning",
        amount=amount,
    )


def make_document() -> NormalizedDocument:
    return NormalizedDocument(
        source="test",
        document_type=DocumentType.BILL,
        raw_blob_path="raw-docs/test.pdf",
    )


# ── Rule 1: Journal entries always exception ──────────────────────────────────

def test_journal_entry_always_exception(evaluator):
    plan = make_action_plan(entity_type=QBOEntityType.JOURNAL_ENTRY, confidence=0.99)
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.EXCEPTION
    assert result.override_applied is True
    assert "journal" in result.reason.lower()


def test_journal_entry_exception_regardless_of_confidence(evaluator):
    """Even confidence=1.0 JEs must be excepted."""
    plan = make_action_plan(entity_type=QBOEntityType.JOURNAL_ENTRY, confidence=1.0)
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.EXCEPTION


# ── Rule 2: High-value threshold ──────────────────────────────────────────────

def test_high_value_routes_to_exception(evaluator):
    plan = make_action_plan(confidence=0.97, amount=Decimal("5001.00"))
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.EXCEPTION
    assert result.override_applied is True
    assert "$5,001" in result.reason


def test_exactly_at_threshold_passes(evaluator):
    """Amount exactly equal to threshold should NOT trigger high-value rule."""
    plan = make_action_plan(confidence=0.92, amount=Decimal("5000.00"))
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.WRITE


def test_null_amount_skips_high_value_rule(evaluator):
    plan = make_action_plan(confidence=0.92, amount=None)
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.WRITE


def test_high_value_overrides_high_confidence(evaluator):
    """Confidence 0.99 + amount > threshold → still exception."""
    plan = make_action_plan(confidence=0.99, amount=Decimal("10000.00"))
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.EXCEPTION


# ── Rule 3: Confidence threshold ─────────────────────────────────────────────

def test_confidence_below_threshold_routes_exception(evaluator):
    plan = make_action_plan(confidence=0.84)
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.EXCEPTION
    assert "0.84" in result.reason


def test_confidence_exactly_at_threshold_passes(evaluator):
    plan = make_action_plan(confidence=0.85)
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.WRITE


def test_confidence_above_threshold_passes(evaluator):
    plan = make_action_plan(confidence=0.95)
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.WRITE


def test_zero_confidence_routes_exception(evaluator):
    plan = make_action_plan(confidence=0.0)
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.EXCEPTION


# ── Rule priority ordering ─────────────────────────────────────────────────────

def test_journal_entry_beats_confidence_and_amount(evaluator):
    """JE rule fires first regardless of other attributes."""
    plan = make_action_plan(
        entity_type=QBOEntityType.JOURNAL_ENTRY,
        confidence=0.50,
        amount=Decimal("100.00"),
    )
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.EXCEPTION
    assert result.override_reason == "journal_entry_rule"


def test_high_value_beats_confidence_threshold(evaluator):
    """High-value rule fires before confidence check."""
    plan = make_action_plan(confidence=0.60, amount=Decimal("9999.00"))
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.EXCEPTION
    assert result.override_reason == "high_value_rule"


# ── Happy path ────────────────────────────────────────────────────────────────

def test_all_rules_pass(evaluator):
    plan = make_action_plan(
        entity_type=QBOEntityType.BILL,
        confidence=0.92,
        amount=Decimal("1500.00"),
    )
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.WRITE
    assert result.override_applied is False


@pytest.mark.parametrize("entity_type", [
    QBOEntityType.INVOICE,
    QBOEntityType.BILL,
    QBOEntityType.EXPENSE,
    QBOEntityType.PAYMENT,
    QBOEntityType.CUSTOMER,
    QBOEntityType.VENDOR,
])
def test_write_approved_for_standard_entities(evaluator, entity_type):
    plan = make_action_plan(entity_type=entity_type, confidence=0.92, amount=Decimal("500.00"))
    result = evaluator.evaluate(plan, make_document())
    assert result.route == RoutingDecision.WRITE
