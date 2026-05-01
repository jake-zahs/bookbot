"""
bookbot_ingestion/cost_guards.py

Cost / HITL guardrails for the ingestion layer.

Why this module exists
----------------------
Each attachment that flows through ingestion incurs real money downstream:

* Azure Document Intelligence: ~$0.01–$0.05 per page (prebuilt-invoice /
  prebuilt-receipt models).
* Service Bus messages → orchestrator Claude calls (~$0.003–$0.015 per task
  for input tokens, more if the doc is large).
* Blob storage + egress + App Insights.

A misconfigured Graph subscription, an inbox-bombing loop, or a benign
distribution list could push tens of thousands of attachments through the
pipeline in minutes.  These guards exist so the system fails *closed* (routes
to a human-review queue) instead of fanning out paid calls without bound.

All gates are configured via environment variables so they can be tuned per
environment (dev / test / prod) without code changes.  Every gate is OFF by
default unless the env var is set — except for `MAX_FILE_BYTES` and
`MAX_ATTACHMENTS_PER_MESSAGE`, which have safe defaults.

Configuration knobs
-------------------
BOOKBOT_INGEST_DRY_RUN
    "true" → store blob, skip Document Intelligence and Service Bus publish.
    Use this for the first day after going live.

BOOKBOT_INGEST_MAX_FILE_BYTES
    Reject attachments larger than this (default 25 MB).  Caps DI per-page
    cost spikes from ridiculously long PDFs.

BOOKBOT_INGEST_MAX_ATTACHMENTS_PER_MESSAGE
    Cap on attachments processed from a single email (default 10).  Anything
    beyond → routed to review queue.

BOOKBOT_INGEST_MAX_PAGES_PER_DOC
    Reject PDFs whose page count exceeds this (default 50).  We probe the
    PDF header rather than calling DI, so the check itself is free.

BOOKBOT_INGEST_DAILY_BUDGET
    Max documents per UTC day (atomic append-blob counter in storage account;
    default 0 = disabled). When exceeded, further attachments route to review
    queue. The counter implementation is bookbot_ingestion.budget_counter
    .make_blob_counter; check_daily_budget() takes the counter as a callable
    so the backend can swap without touching the gate.

BOOKBOT_INGEST_SENDER_ALLOWLIST
    Comma-separated list of emails ("a@b.com") or domains ("@vendor.com").
    If set, only matching senders are auto-processed; others go to the
    review queue.  Empty → no allowlist (every sender allowed — set this
    before going live).

BOOKBOT_INGEST_REVIEW_QUEUE
    Service Bus queue for items needing human review (default
    "bookbot-ingest-review").

Cost telemetry
--------------
Every accepted attachment emits a structured log line with an estimated
Document Intelligence cost so spend can be tracked in App Insights without
waiting for the Azure billing export.
"""
from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from bookbot_core.logging import get_logger

logger = get_logger(__name__)

# Async callable contract for the daily-document counter.
# Takes today's UTC date string ("YYYY-MM-DD"), returns the new count after
# atomically incrementing the persistent counter for that day.
# Production implementation lives in bookbot_ingestion.budget_counter
# (Azure append-blob backed). Tests pass a small async lambda.
DailyCounter = Callable[[str], Awaitable[int]]


# ── Defaults ──────────────────────────────────────────────────────────────────

DEFAULT_MAX_FILE_BYTES = 25 * 1024 * 1024          # 25 MB
DEFAULT_MAX_ATTACHMENTS_PER_MESSAGE = 10
DEFAULT_MAX_PAGES_PER_DOC = 50
DEFAULT_REVIEW_QUEUE_NAME = "bookbot-ingest-review"

# Rough Document Intelligence price per page (prebuilt models).  Used only for
# logging — actual billing comes from Azure.  Set conservatively HIGH so that
# logged dollars are an upper bound, never an under-estimate.
DI_COST_PER_PAGE_USD = 0.05


# ── Decision dataclass ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class GuardDecision:
    """Result of evaluating a guard. `allow=False` means stop processing."""
    allow: bool
    reason: str = ""
    review_payload: dict | None = None      # extra data to attach to review msg

    @classmethod
    def ok(cls) -> GuardDecision:
        return cls(allow=True)

    @classmethod
    def block(cls, reason: str, review_payload: dict | None = None) -> GuardDecision:
        return cls(allow=False, reason=reason, review_payload=review_payload)


# ── Env helpers ───────────────────────────────────────────────────────────────

def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("invalid_int_env_var", name=name, value=raw, default=default)
        return default


def _env_list(name: str) -> list[str]:
    raw = os.getenv(name, "")
    return [v.strip().lower() for v in raw.split(",") if v.strip()]


# ── Public API ────────────────────────────────────────────────────────────────

def is_dry_run() -> bool:
    return _env_bool("BOOKBOT_INGEST_DRY_RUN", default=False)


def review_queue_name() -> str:
    return os.getenv("BOOKBOT_INGEST_REVIEW_QUEUE", DEFAULT_REVIEW_QUEUE_NAME)


def check_sender_allowlist(sender_email: str | None) -> GuardDecision:
    """Block the message unless the sender matches the allowlist."""
    allowlist = _env_list("BOOKBOT_INGEST_SENDER_ALLOWLIST")
    if not allowlist:
        return GuardDecision.ok()  # empty allowlist = open

    sender = (sender_email or "").lower()
    if not sender:
        return GuardDecision.block(
            "no_sender_address",
            review_payload={"allowlist_size": len(allowlist)},
        )

    for entry in allowlist:
        if entry.startswith("@"):
            # Domain match
            if sender.endswith(entry):
                return GuardDecision.ok()
        elif sender == entry:
            return GuardDecision.ok()

    return GuardDecision.block(
        "sender_not_allowlisted",
        review_payload={"sender": sender_email},
    )


def check_attachment_count(attachment_count: int) -> GuardDecision:
    cap = _env_int(
        "BOOKBOT_INGEST_MAX_ATTACHMENTS_PER_MESSAGE",
        DEFAULT_MAX_ATTACHMENTS_PER_MESSAGE,
    )
    if attachment_count > cap:
        return GuardDecision.block(
            "too_many_attachments",
            review_payload={"attachment_count": attachment_count, "cap": cap},
        )
    return GuardDecision.ok()


def check_file_size(content: bytes, filename: str) -> GuardDecision:
    cap = _env_int("BOOKBOT_INGEST_MAX_FILE_BYTES", DEFAULT_MAX_FILE_BYTES)
    size = len(content)
    if size > cap:
        return GuardDecision.block(
            "file_too_large",
            review_payload={
                "filename": filename,
                "size_bytes": size,
                "cap_bytes": cap,
            },
        )
    return GuardDecision.ok()


def check_pdf_page_count(content: bytes, filename: str) -> GuardDecision:
    """
    Cheap PDF page-count probe: counts '/Type /Page' object headers.
    Approximate but free, and protects against pathological 500-page PDFs
    that would each cost ~$2.50 to OCR.

    Non-PDF files always pass.
    """
    if not content[:5].startswith(b"%PDF-"):
        return GuardDecision.ok()

    cap = _env_int("BOOKBOT_INGEST_MAX_PAGES_PER_DOC", DEFAULT_MAX_PAGES_PER_DOC)
    # Robust to whitespace variants between '/Type' and '/Page'.
    page_markers = content.count(b"/Type /Page") + content.count(b"/Type/Page")
    if page_markers > cap:
        return GuardDecision.block(
            "pdf_too_many_pages",
            review_payload={
                "filename": filename,
                "estimated_pages": page_markers,
                "cap": cap,
                "estimated_cost_usd": round(page_markers * DI_COST_PER_PAGE_USD, 2),
            },
        )
    return GuardDecision.ok()


async def check_daily_budget(
    counter: DailyCounter | None,
    sha256: str,
) -> GuardDecision:
    """
    Block when today's document count exceeds BOOKBOT_INGEST_DAILY_BUDGET.

    Implementation is decoupled from any specific backend via the
    DailyCounter callable: pass an async function that, given today's date,
    atomically increments the persistent counter and returns the new count.
    bookbot_ingestion.budget_counter.make_blob_counter() returns the
    production implementation (Azure append blob, atomic, no Redis).

    Fail-open: if the counter raises, log a warning and allow the document
    through. We'd rather process a doc than drop it because storage is
    flaky — App Insights will surface the warning so the issue gets fixed.

    Pass counter=None to disable this gate (used in tests, and during the
    transitional period before the counter backend is provisioned).
    """
    budget = _env_int("BOOKBOT_INGEST_DAILY_BUDGET", 0)
    if budget <= 0 or counter is None:
        return GuardDecision.ok()

    today = datetime.now(UTC).strftime("%Y-%m-%d")

    try:
        current = await counter(today)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "daily_budget_counter_unavailable",
            error=str(exc),
            date=today,
        )
        return GuardDecision.ok()

    if current > budget:
        return GuardDecision.block(
            "daily_budget_exceeded",
            review_payload={
                "budget": budget,
                "consumed": current,
                "sha256": sha256,
                "date": today,
            },
        )
    return GuardDecision.ok()


# ── Cost estimation ───────────────────────────────────────────────────────────

def estimate_di_cost(content: bytes, content_type: str) -> dict:
    """
    Return a structured estimate of Document Intelligence cost for this file.
    Logged only — never used for billing.
    """
    if content[:5].startswith(b"%PDF-"):
        pages = max(1, content.count(b"/Type /Page") + content.count(b"/Type/Page"))
    else:
        # Single-image attachments are 1 page.
        pages = 1
    cost = pages * DI_COST_PER_PAGE_USD
    return {
        "estimated_pages": pages,
        "estimated_cost_usd": round(cost, 4),
        "content_type": content_type,
        "size_bytes": len(content),
    }


__all__ = [
    "GuardDecision",
    "DailyCounter",
    "is_dry_run",
    "review_queue_name",
    "check_sender_allowlist",
    "check_attachment_count",
    "check_file_size",
    "check_pdf_page_count",
    "check_daily_budget",
    "estimate_di_cost",
    "DI_COST_PER_PAGE_USD",
]
