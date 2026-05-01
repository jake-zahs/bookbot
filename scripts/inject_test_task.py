"""
scripts/inject_test_task.py
Manually publish a synthetic task message to the bookbot-tasks Service Bus
queue, bypassing the (currently un-deployed) ingestion trigger layer.

Why this exists
---------------
Per docs/v1_gap_analysis.md, the 4 ingestion trigger files exist as code but
no Function Apps are provisioned. The orchestrator therefore drains an
always-empty queue. To exercise the orchestrator's brain (Claude, confidence
evaluation, memory retrieval, exception publishing) against real test data
before the trigger layer is built, we publish hand-curated NormalizedDocument
payloads directly to the queue.

Usage
-----
With the project venv active and Azure CLI logged in:

    python scripts/inject_test_task.py \\
        --doc-type invoice \\
        --vendor "Acme Promotional Products" \\
        --customer "Forge Promo Internal" \\
        --total 245.00 \\
        --tax 18.50 \\
        --date 2026-04-15 \\
        --description "Branded mugs - 50 units" \\
        --blob-path "test-injection/manual-001.pdf"

The script prints the task_id; use it to filter App Insights logs:

    ContainerAppConsoleLogs_CL
    | where Log_s contains '<task_id>'
    | project TimeGenerated, Log_s
    | order by TimeGenerated asc

Notes
-----
* The blob does NOT need to actually exist for Phase 1 — the orchestrator's
  current path uses the NormalizedDocument we provide directly and never
  re-fetches the blob unless something later in the pipeline tries to.
  When Phase 1.5 lands (Form Recognizer wired in), the blob will need to
  exist in the raw-docs container.
* By default the orchestrator's `bookbot.enable-auto-write` feature flag
  should be FALSE for these tests so the bot routes to the exception queue
  instead of attempting the (currently broken) QBO write path.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os as _os

# Allow running as a script from the repo root without installing the package.
import pathlib
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

from azure.identity.aio import DefaultAzureCredential
from azure.servicebus import ServiceBusMessage, TransportType
from azure.servicebus.aio import ServiceBusClient

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bookbot_core.config import get_settings  # noqa: E402
from bookbot_core.models import (  # noqa: E402
    DocumentType,
    LineItem,
    NormalizedDocument,
)


def _build_normalized_document(args: argparse.Namespace) -> NormalizedDocument:
    """Translate CLI args into a NormalizedDocument the orchestrator will consume."""
    line_items: list[LineItem] = []
    if args.description:
        line_items.append(
            LineItem(
                description=args.description,
                quantity=Decimal(str(args.quantity)),
                unit_price=Decimal(str(args.unit_price)) if args.unit_price else Decimal(str(args.total)),
                total=Decimal(str(args.total)),
            )
        )

    parsed_date: date | None = None
    if args.date:
        try:
            parsed_date = datetime.strptime(args.date, "%Y-%m-%d").date()
        except ValueError:
            print(f"ERROR: --date must be YYYY-MM-DD, got {args.date!r}", file=sys.stderr)
            sys.exit(2)

    return NormalizedDocument(
        source="manual_test_injection",
        document_type=DocumentType(args.doc_type),
        raw_blob_path=args.blob_path,
        vendor_hint=args.vendor,
        customer_hint=args.customer,
        document_date=parsed_date,
        total_amount=Decimal(str(args.total)) if args.total is not None else None,
        tax_amount=Decimal(str(args.tax)) if args.tax is not None else None,
        line_items=line_items,
        raw_text=args.raw_text,
        parse_confidence=args.parse_confidence,
        ingested_at=datetime.now(UTC),
        metadata={"injection_tool": "inject_test_task.py", "injected_by": _os.getenv("USER", "unknown")},
    )


async def _publish(document: NormalizedDocument) -> str:
    """Publish the task message to bookbot-tasks. Returns task_id."""
    settings = get_settings()
    task_id = str(uuid4())
    document_id = str(uuid4())
    payload = {
        "task_id": task_id,
        "document_id": document_id,
        "document": document.model_dump(mode="json"),
    }
    credential = DefaultAzureCredential()
    try:
        async with ServiceBusClient(
            fully_qualified_namespace=settings.azure_service_bus_namespace,
            credential=credential,
            transport_type=TransportType.AmqpOverWebsocket,
        ) as client:
            sender = client.get_queue_sender(settings.tasks_queue_name)
            async with sender:
                await sender.send_messages(ServiceBusMessage(json.dumps(payload)))
    finally:
        await credential.close()
    return task_id


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--doc-type", required=True, choices=["invoice", "bill", "receipt", "statement"],
                   help="What kind of document this is")
    p.add_argument("--vendor", default=None, help="Vendor name (for bills/receipts)")
    p.add_argument("--customer", default=None, help="Customer name (for invoices)")
    p.add_argument("--total", type=float, default=None, help="Document total amount, e.g. 245.00")
    p.add_argument("--tax", type=float, default=None, help="Tax amount, e.g. 18.50")
    p.add_argument("--date", default=None, help="Document date in YYYY-MM-DD")
    p.add_argument("--description", default=None,
                   help="Short description of the line item (creates a single-line LineItem)")
    p.add_argument("--quantity", type=float, default=1.0, help="Line item quantity (default 1)")
    p.add_argument("--unit-price", type=float, default=None,
                   help="Line item unit price (default: same as --total)")
    p.add_argument("--raw-text", default=None, help="Optional raw OCR text to attach")
    p.add_argument("--parse-confidence", type=float, default=0.95,
                   help="Synthetic parse confidence value (default 0.95)")
    p.add_argument("--blob-path", default=None,
                   help="Blob path under raw-docs/. Default: test-injection/manual-<uuid>.pdf")
    return p.parse_args()


async def _main() -> None:
    args = _parse_args()
    if args.blob_path is None:
        args.blob_path = f"test-injection/manual-{uuid4()}.pdf"

    print("→ Building NormalizedDocument:")
    print(f"  document_type:    {args.doc_type}")
    print(f"  vendor / customer: {args.vendor or '(none)'} / {args.customer or '(none)'}")
    print(f"  total / tax:       {args.total} / {args.tax}")
    print(f"  date:              {args.date or '(none)'}")
    print(f"  blob_path:         {args.blob_path}")

    document = _build_normalized_document(args)
    settings = get_settings()
    print(f"\n→ Publishing to Service Bus queue '{settings.tasks_queue_name}'...")
    task_id = await _publish(document)
    print(f"  ✓ Published. task_id = {task_id}\n")

    print("Next steps:")
    print("  1. Trigger the orchestrator:")
    print("     az containerapp job start -g rg-bookbot-prod -n caj-bookbot-prod-orchestrator")
    print("  2. Wait ~30s, then watch logs in App Insights (Log Analytics workspace):")
    print("")
    print("     ContainerAppConsoleLogs_CL")
    print(f"     | where Log_s contains '{task_id}'")
    print("     | project TimeGenerated, Log_s")
    print("     | order by TimeGenerated asc")
    print("")
    print("  3. Expected log lifecycle:")
    print("     task_received → confidence_evaluated → task_routed_to_exception")


if __name__ == "__main__":
    asyncio.run(_main())
