"""
bookbot_core/kill_switches.py

Synchronous, env-var-driven kill switches for fast cost control.

These short-circuit at the very top of each trigger so a disabled bookbot
costs nothing — no Azure SDK clients are instantiated, no Document
Intelligence calls are made, no Claude tokens consumed.

The switches are deliberately read fresh on every call (no caching) so an
operator can flip an env var on the running Function App and have it take
effect on the next invocation without redeploying.

Available switches (all default to enabled when unset):

    BOOKBOT_ENABLED                  master switch — when false, all
                                     ingestion + write paths are disabled.
    BOOKBOT_OUTLOOK_ENABLED          Outlook attachment ingestion
    BOOKBOT_SHAREPOINT_ENABLED       SharePoint document sync
    BOOKBOT_CSV_ENABLED              CSV bank statement ingestion
    BOOKBOT_HTTP_ENABLED             manual HTTP-trigger ingestion
    BOOKBOT_QBO_WRITES_ENABLED       all writes to QuickBooks Online
                                     (reads / dry-run still work)

Each per-integration switch is gated by BOOKBOT_ENABLED, so flipping the
master switch is sufficient to cut all activity. Falsy values: ``false``,
``0``, ``no``, ``off``, ``n``, ``f``. Anything else is treated as true.
"""
from __future__ import annotations

import os

_TRUTHY = {"1", "true", "yes", "on", "y", "t"}
_FALSY = {"0", "false", "no", "off", "n", "f"}


def _read_bool(env_name: str, default: bool = True) -> bool:
    raw = os.getenv(env_name, "").strip().lower()
    if not raw:
        return default
    if raw in _FALSY:
        return False
    if raw in _TRUTHY:
        return True
    return default


def is_bookbot_enabled() -> bool:
    """Master switch. When false, every other switch reports disabled too."""
    return _read_bool("BOOKBOT_ENABLED", default=True)


def is_outlook_enabled() -> bool:
    return is_bookbot_enabled() and _read_bool("BOOKBOT_OUTLOOK_ENABLED", default=True)


def is_sharepoint_enabled() -> bool:
    return is_bookbot_enabled() and _read_bool(
        "BOOKBOT_SHAREPOINT_ENABLED", default=True
    )


def is_csv_enabled() -> bool:
    return is_bookbot_enabled() and _read_bool("BOOKBOT_CSV_ENABLED", default=True)


def is_http_enabled() -> bool:
    return is_bookbot_enabled() and _read_bool("BOOKBOT_HTTP_ENABLED", default=True)


def is_qbo_writes_enabled() -> bool:
    return is_bookbot_enabled() and _read_bool(
        "BOOKBOT_QBO_WRITES_ENABLED", default=True
    )


def integration_disabled_reason(integration: str) -> str | None:
    """Return a short reason string if the named integration is disabled.

    ``integration`` is one of: ``outlook``, ``sharepoint``, ``csv``, ``http``,
    ``qbo_writes``. Returns ``None`` when the integration is enabled.
    """
    if not is_bookbot_enabled():
        return "BOOKBOT_ENABLED=false (master kill-switch active)"
    checks = {
        "outlook": ("BOOKBOT_OUTLOOK_ENABLED", is_outlook_enabled),
        "sharepoint": ("BOOKBOT_SHAREPOINT_ENABLED", is_sharepoint_enabled),
        "csv": ("BOOKBOT_CSV_ENABLED", is_csv_enabled),
        "http": ("BOOKBOT_HTTP_ENABLED", is_http_enabled),
        "qbo_writes": ("BOOKBOT_QBO_WRITES_ENABLED", is_qbo_writes_enabled),
    }
    if integration not in checks:
        return None
    env_name, fn = checks[integration]
    if not fn():
        return f"{env_name}=false"
    return None
