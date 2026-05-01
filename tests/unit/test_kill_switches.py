"""
tests/unit/test_kill_switches.py
Unit tests for env-var-driven kill switches.
"""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from bookbot_core import kill_switches as ks

# ── Defaults: every switch starts ON when no env vars are set ────────────────

ALL_SWITCH_VARS = (
    "BOOKBOT_ENABLED",
    "BOOKBOT_OUTLOOK_ENABLED",
    "BOOKBOT_SHAREPOINT_ENABLED",
    "BOOKBOT_CSV_ENABLED",
    "BOOKBOT_HTTP_ENABLED",
    "BOOKBOT_QBO_WRITES_ENABLED",
)


@pytest.fixture
def clean_env():
    """Strip every kill-switch env var so we test true defaults."""
    snapshot = {k: os.environ.get(k) for k in ALL_SWITCH_VARS}
    for k in ALL_SWITCH_VARS:
        os.environ.pop(k, None)
    try:
        yield
    finally:
        for k, v in snapshot.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_defaults_are_all_enabled(clean_env):
    assert ks.is_bookbot_enabled() is True
    assert ks.is_outlook_enabled() is True
    assert ks.is_sharepoint_enabled() is True
    assert ks.is_csv_enabled() is True
    assert ks.is_http_enabled() is True
    assert ks.is_qbo_writes_enabled() is True


# ── Master switch ────────────────────────────────────────────────────────────


def test_master_off_disables_every_integration(clean_env):
    with patch.dict(os.environ, {"BOOKBOT_ENABLED": "false"}):
        assert ks.is_bookbot_enabled() is False
        assert ks.is_outlook_enabled() is False
        assert ks.is_sharepoint_enabled() is False
        assert ks.is_csv_enabled() is False
        assert ks.is_http_enabled() is False
        assert ks.is_qbo_writes_enabled() is False


@pytest.mark.parametrize("value", ["false", "False", "FALSE", "0", "no", "off", "n", "f"])
def test_falsy_values_disable_master(clean_env, value):
    with patch.dict(os.environ, {"BOOKBOT_ENABLED": value}):
        assert ks.is_bookbot_enabled() is False


@pytest.mark.parametrize("value", ["true", "1", "yes", "on", "y", "t", ""])
def test_truthy_or_blank_keeps_master_enabled(clean_env, value):
    with patch.dict(os.environ, {"BOOKBOT_ENABLED": value}):
        assert ks.is_bookbot_enabled() is True


def test_unrecognised_value_falls_back_to_default(clean_env):
    with patch.dict(os.environ, {"BOOKBOT_ENABLED": "maybe"}):
        # Unknown -> default which is True for all switches
        assert ks.is_bookbot_enabled() is True


# ── Per-integration switches ─────────────────────────────────────────────────


def test_outlook_off_does_not_affect_others(clean_env):
    with patch.dict(os.environ, {"BOOKBOT_OUTLOOK_ENABLED": "false"}):
        assert ks.is_outlook_enabled() is False
        assert ks.is_sharepoint_enabled() is True
        assert ks.is_csv_enabled() is True
        assert ks.is_http_enabled() is True
        assert ks.is_qbo_writes_enabled() is True
        assert ks.is_bookbot_enabled() is True


def test_qbo_writes_off_does_not_affect_ingestion(clean_env):
    with patch.dict(os.environ, {"BOOKBOT_QBO_WRITES_ENABLED": "false"}):
        assert ks.is_qbo_writes_enabled() is False
        # Ingestion still flows — review queue / dry-run paths still work.
        assert ks.is_outlook_enabled() is True
        assert ks.is_csv_enabled() is True


# ── Reason strings ───────────────────────────────────────────────────────────


def test_disabled_reason_when_enabled_is_none(clean_env):
    assert ks.integration_disabled_reason("outlook") is None
    assert ks.integration_disabled_reason("qbo_writes") is None


def test_disabled_reason_master_off(clean_env):
    with patch.dict(os.environ, {"BOOKBOT_ENABLED": "false"}):
        reason = ks.integration_disabled_reason("outlook")
        assert reason is not None
        assert "BOOKBOT_ENABLED" in reason


def test_disabled_reason_specific_off(clean_env):
    with patch.dict(os.environ, {"BOOKBOT_CSV_ENABLED": "false"}):
        reason = ks.integration_disabled_reason("csv")
        assert reason == "BOOKBOT_CSV_ENABLED=false"


def test_disabled_reason_unknown_integration(clean_env):
    # Unknown name -> None (no error). Caller should treat as enabled.
    assert ks.integration_disabled_reason("nonexistent") is None
