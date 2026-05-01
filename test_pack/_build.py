"""
Generates the synthetic test artefacts for test_pack/.

Run from the bookbot repo root:
    python3 test_pack/_build.py

It is idempotent — re-running overwrites the output PDFs/CSVs/JSON.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import textwrap
from datetime import datetime, timezone
from pathlib import Path

from reportlab.lib.pagesizes import LETTER
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas

ROOT = Path(__file__).parent
HTTP_DIR = ROOT / "http"
OUTLOOK_DIR = ROOT / "outlook"
OUTLOOK_ATTACH = OUTLOOK_DIR / "attachments"
CSV_DIR = ROOT / "csv"
SP_DIR = ROOT / "sharepoint"

for d in (HTTP_DIR, OUTLOOK_DIR, OUTLOOK_ATTACH, CSV_DIR, SP_DIR):
    d.mkdir(parents=True, exist_ok=True)


# -- PDF helpers --------------------------------------------------------------
def render_invoice_pdf(
    path: Path,
    *,
    vendor_name: str,
    vendor_address: list[str],
    bill_to: list[str],
    invoice_number: str,
    invoice_date: str,
    due_date: str,
    line_items: list[dict],
    tax_rate: float = 0.0,
    notes: str = "",
    extra_pages: int = 0,
) -> None:
    c = canvas.Canvas(str(path), pagesize=LETTER)
    width, height = LETTER

    c.setFillColorRGB(0.12, 0.20, 0.36)
    c.rect(0, height - 1.0 * inch, width, 1.0 * inch, fill=1, stroke=0)
    c.setFillColorRGB(1, 1, 1)
    c.setFont("Helvetica-Bold", 22)
    c.drawString(0.5 * inch, height - 0.65 * inch, vendor_name)
    c.setFont("Helvetica", 10)
    c.drawRightString(width - 0.5 * inch, height - 0.55 * inch, "INVOICE")
    c.drawRightString(width - 0.5 * inch, height - 0.75 * inch, "# " + invoice_number)

    c.setFillColorRGB(0, 0, 0)
    c.setFont("Helvetica", 10)
    y = height - 1.4 * inch
    for line in vendor_address:
        c.drawString(0.5 * inch, y, line)
        y -= 0.18 * inch

    y2 = height - 1.4 * inch
    c.setFont("Helvetica-Bold", 10)
    c.drawString(4.0 * inch, y2, "Bill To:")
    c.setFont("Helvetica", 10)
    y2 -= 0.18 * inch
    for line in bill_to:
        c.drawString(4.0 * inch, y2, line)
        y2 -= 0.18 * inch

    c.setFont("Helvetica-Bold", 10)
    c.drawString(6.0 * inch, height - 1.4 * inch, "Invoice Date:")
    c.drawString(6.0 * inch, height - 1.6 * inch, "Due Date:")
    c.setFont("Helvetica", 10)
    c.drawString(7.0 * inch, height - 1.4 * inch, invoice_date)
    c.drawString(7.0 * inch, height - 1.6 * inch, due_date)

    table_top = height - 3.2 * inch
    c.setFillColorRGB(0.93, 0.94, 0.98)
    c.rect(0.5 * inch, table_top - 0.05 * inch, width - 1.0 * inch, 0.30 * inch, fill=1, stroke=0)
    c.setFillColorRGB(0, 0, 0)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(0.6 * inch, table_top + 0.06 * inch, "Description")
    c.drawRightString(5.6 * inch, table_top + 0.06 * inch, "Qty")
    c.drawRightString(6.6 * inch, table_top + 0.06 * inch, "Unit Price")
    c.drawRightString(7.9 * inch, table_top + 0.06 * inch, "Amount")

    c.setFont("Helvetica", 10)
    y = table_top - 0.30 * inch
    subtotal = 0.0
    for item in line_items:
        desc = item.get("description") or ""
        qty = float(item.get("qty") or 0)
        unit = float(item.get("unit_price") or 0)
        amount = round(qty * unit, 2)
        subtotal += amount
        wrapped = textwrap.wrap(desc, width=55) or [""]
        for i, line in enumerate(wrapped):
            c.drawString(0.6 * inch, y, line)
            if i == 0:
                c.drawRightString(5.6 * inch, y, ("%g" % qty))
                c.drawRightString(6.6 * inch, y, "$%s" % format(unit, ",.2f"))
                c.drawRightString(7.9 * inch, y, "$%s" % format(amount, ",.2f"))
            y -= 0.20 * inch
        y -= 0.05 * inch

    tax = round(subtotal * tax_rate, 2)
    total = round(subtotal + tax, 2)
    y -= 0.10 * inch
    c.setFont("Helvetica", 10)
    c.drawRightString(6.6 * inch, y, "Subtotal:")
    c.drawRightString(7.9 * inch, y, "$%s" % format(subtotal, ",.2f"))
    y -= 0.20 * inch
    c.drawRightString(6.6 * inch, y, "Tax (%.2f%%):" % (tax_rate * 100))
    c.drawRightString(7.9 * inch, y, "$%s" % format(tax, ",.2f"))
    y -= 0.05 * inch
    c.line(5.5 * inch, y, 7.9 * inch, y)
    y -= 0.20 * inch
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(6.6 * inch, y, "Total Due:")
    c.drawRightString(7.9 * inch, y, "$%s" % format(total, ",.2f"))

    if notes:
        c.setFont("Helvetica-Oblique", 9)
        c.setFillColorRGB(0.30, 0.30, 0.30)
        nx = 0.5 * inch
        ny = 1.2 * inch
        for line in textwrap.wrap(notes, width=95):
            c.drawString(nx, ny, line)
            ny -= 0.14 * inch

    c.setFillColorRGB(0.45, 0.45, 0.45)
    c.setFont("Helvetica", 8)
    c.drawCentredString(width / 2, 0.5 * inch, "Thank you for your business.")
    c.showPage()

    for i in range(extra_pages):
        c.setFont("Helvetica", 9)
        c.setFillColorRGB(0, 0, 0)
        c.drawString(0.5 * inch, height - 0.5 * inch,
                     vendor_name + " - Invoice " + invoice_number + " - appendix p." + str(i + 2))
        c.setFont("Helvetica-Oblique", 9)
        c.setFillColorRGB(0.4, 0.4, 0.4)
        c.drawString(0.5 * inch, height - 0.8 * inch,
                     "Detailed transaction backup attached for reference.")
        c.showPage()

    c.save()


# -- HTTP test pack -----------------------------------------------------------
def build_http() -> dict:
    simple = HTTP_DIR / "01-simple-invoice.pdf"
    realistic = HTTP_DIR / "02-realistic-invoice.pdf"
    edge = HTTP_DIR / "03-edge-duplicate.pdf"

    render_invoice_pdf(
        simple,
        vendor_name="Acme Office Supplies, Inc.",
        vendor_address=[
            "1200 Industrial Pkwy",
            "Salt Lake City, UT 84104",
            "billing@acme-office.example",
            "Tax ID: 87-1234567",
        ],
        bill_to=[
            "ForgePromo, LLC",
            "Attn: Accounts Payable",
            "200 W South Temple, Salt Lake City, UT 84101",
        ],
        invoice_number="ACM-2026-04-0042",
        invoice_date="2026-04-21",
        due_date="2026-05-21",
        line_items=[
            {"description": "Premium copy paper, 10-ream case", "qty": 1, "unit_price": 89.50},
        ],
        tax_rate=0.0725,
        notes="Net 30. Remit to ACH routing 124000054, account ****7891.",
    )

    render_invoice_pdf(
        realistic,
        vendor_name="Mountain West Print Co.",
        vendor_address=[
            "488 S 700 W, Suite C",
            "Salt Lake City, UT 84104",
            "ar@mwprint.example",
        ],
        bill_to=[
            "ForgePromo",
            "200 W South Temple",
            "SLC UT 84101",
        ],
        invoice_number="MWP/04-26/0917",
        invoice_date="21/04/2026",
        due_date="Upon receipt",
        line_items=[
            {"description": "4-color process printing, 24# stock - booklets", "qty": 500, "unit_price": 1.74},
            {"description": "", "qty": 1, "unit_price": 45.00},
            {"description": "Bindery / saddle-stitch", "qty": 1, "unit_price": 120.33},
            {"description": "Delivery", "qty": 1, "unit_price": 25.00},
        ],
        tax_rate=0.0725,
        notes="TOTAL DUE: $1,137.21 (rounded). Card payments add 3.0% surcharge.",
    )

    edge.write_bytes(simple.read_bytes())

    sha_simple = hashlib.sha256(simple.read_bytes()).hexdigest()
    sha_real = hashlib.sha256(realistic.read_bytes()).hexdigest()
    sha_edge = hashlib.sha256(edge.read_bytes()).hexdigest()

    run_sh = HTTP_DIR / "run.sh"
    run_sh.write_text(
        '#!/usr/bin/env bash\n'
        '# HTTP ingestion smoke test - run after `az login` and exporting:\n'
        '#   FUNC_HOST=https://bookbot-fn-<suffix>.azurewebsites.net\n'
        '#   FUNC_KEY=$(az keyvault secret show --vault-name bookbot-kv-<suffix> \\\n'
        '#               --name bookbot-http-ingest-key --query value -o tsv)\n'
        '#   SHARED=$(az keyvault secret show --vault-name bookbot-kv-<suffix> \\\n'
        '#               --name bookbot-http-ingest-shared-secret --query value -o tsv)\n'
        'set -euo pipefail\n'
        'HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)\n'
        '\n'
        'echo "[1/3] Simple invoice (multipart/form-data)"\n'
        'curl -sS -X POST "$FUNC_HOST/api/ingest/http?code=$FUNC_KEY" \\\n'
        '  -H "X-Bookbot-Ingest-Token: $SHARED" \\\n'
        '  -F "file=@$HERE/01-simple-invoice.pdf;type=application/pdf" \\\n'
        '  -F "sender=ap-test@forgepromo.com" \\\n'
        '  -F "subject=Acme April invoice" \\\n'
        '  | tee /tmp/bookbot-http-simple.json\n'
        'echo\n'
        '\n'
        'echo "[2/3] Realistic invoice (raw binary body)"\n'
        'curl -sS -X POST "$FUNC_HOST/api/ingest/http?code=$FUNC_KEY" \\\n'
        '  -H "X-Bookbot-Ingest-Token: $SHARED" \\\n'
        '  -H "Content-Type: application/pdf" \\\n'
        '  -H "X-Bookbot-Filename: 02-realistic-invoice.pdf" \\\n'
        '  -H "X-Bookbot-Sender: ap-test@forgepromo.com" \\\n'
        '  -H "X-Bookbot-Subject: MW Print April invoice" \\\n'
        '  --data-binary "@$HERE/02-realistic-invoice.pdf" \\\n'
        '  | tee /tmp/bookbot-http-realistic.json\n'
        'echo\n'
        '\n'
        'echo "[3/3] Edge: duplicate of #1 - should return outcome=duplicate"\n'
        'curl -sS -X POST "$FUNC_HOST/api/ingest/http?code=$FUNC_KEY" \\\n'
        '  -H "X-Bookbot-Ingest-Token: $SHARED" \\\n'
        '  -F "file=@$HERE/03-edge-duplicate.pdf;type=application/pdf" \\\n'
        '  -F "sender=ap-test@forgepromo.com" \\\n'
        '  | tee /tmp/bookbot-http-duplicate.json\n'
        'echo\n'
    )
    try:
        os.chmod(run_sh, 0o755)
    except Exception:
        pass
    return {"simple": sha_simple, "realistic": sha_real, "edge": sha_edge}


# -- Outlook test pack --------------------------------------------------------
def build_outlook(http_hashes: dict) -> dict:
    simple_pdf = OUTLOOK_ATTACH / "01-simple-vendor-invoice.pdf"
    realistic_pdf = OUTLOOK_ATTACH / "02-realistic-vendor-invoice.pdf"

    render_invoice_pdf(
        simple_pdf,
        vendor_name="Beehive Coffee Roasters",
        vendor_address=[
            "612 E 400 S",
            "Salt Lake City, UT 84102",
            "billing@beehive-coffee.example",
        ],
        bill_to=[
            "ForgePromo - Office Pantry",
            "200 W South Temple",
            "Salt Lake City, UT 84101",
        ],
        invoice_number="BCR-04826",
        invoice_date="2026-04-22",
        due_date="2026-05-22",
        line_items=[
            {"description": "Whole bean coffee, 5lb bag (House Blend)", "qty": 4, "unit_price": 62.00},
        ],
        tax_rate=0.0725,
        notes="Net 30. Auto-pay enrolled - card on file will be charged on due date.",
    )

    render_invoice_pdf(
        realistic_pdf,
        vendor_name="Wasatch Janitorial Services",
        vendor_address=[
            "PO Box 27734, Salt Lake City UT 84127",
            "(801) 555-0119  ar@wasatchjanitorial.example",
        ],
        bill_to=[
            "FORGEPROMO LLC",
            "200 W S TEMPLE",
            "SLC, UT",
        ],
        invoice_number="WJS#2026.04-1188",
        invoice_date="04/22/26",
        due_date="Net 15",
        line_items=[
            {"description": "Nightly janitorial - April 1-15", "qty": 15, "unit_price": 145.00},
            {"description": "Carpet shampoo (conf room A)", "qty": 1, "unit_price": 220.00},
            {"description": "", "qty": 1, "unit_price": 35.00},
        ],
        tax_rate=0.0725,
        notes="Total $2,627.41 - 1 cent rounding. Late fee 1.5%/mo on past-due balances.",
    )

    sender = "vendor-billing@example.com"
    mailbox = "bookbot-inbox@forgepromo.com"
    user_id = "AAMkAGE1MWNkM2VkLTk5N2YtNDlj"

    def make_email_payload(*, message_id: str, subject: str, attachments: list) -> dict:
        atts = []
        for p in attachments:
            content_b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            atts.append(
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "id": "AAMkAGI2" + p.stem + "_att",
                    "name": p.name,
                    "contentType": "application/pdf",
                    "size": p.stat().st_size,
                    "isInline": False,
                    "contentBytes": content_b64,
                }
            )
        return {
            "_comment": (
                "Mocks the two Graph payloads bookbot_ingestion/outlook_trigger.py touches: "
                "`notification` is the body of the POST to /api/ingest/outlook (Graph "
                "change-notification webhook). `message` and `attachments` are the GET "
                "responses the trigger then fetches from "
                "https://graph.microsoft.com/v1.0/{resource}. Use `message.from.emailAddress.address` "
                "to verify allowlist behaviour."
            ),
            "notification": {
                "value": [
                    {
                        "subscriptionId": "11111111-2222-3333-4444-555555555555",
                        "subscriptionExpirationDateTime": "2026-05-05T00:00:00Z",
                        "changeType": "created",
                        "resource": "Users/" + user_id + "/Messages/" + message_id,
                        "resourceData": {
                            "@odata.type": "#Microsoft.Graph.Message",
                            "@odata.id": "Users/" + user_id + "/Messages/" + message_id,
                            "id": message_id,
                        },
                        "clientState": "REPLACE_WITH_BOOKBOT_GRAPH_CLIENT_STATE",
                        "tenantId": "00000000-0000-0000-0000-000000000000",
                    }
                ]
            },
            "message": {
                "id": message_id,
                "subject": subject,
                "from": {"emailAddress": {"name": "Vendor Billing", "address": sender}},
                "toRecipients": [{"emailAddress": {"name": "BookBot Inbox", "address": mailbox}}],
                "hasAttachments": bool(attachments),
                "receivedDateTime": "2026-04-28T14:02:11Z",
                "internetMessageHeaders": [
                    {"name": "Authentication-Results", "value": "spf=pass; dkim=pass"},
                ],
            },
            "attachments": {"value": atts},
        }

    simple = OUTLOOK_DIR / "01-simple-email.json"
    realistic = OUTLOOK_DIR / "02-realistic-email.json"
    edge = OUTLOOK_DIR / "03-edge-attachmentless.json"

    simple.write_text(
        json.dumps(
            make_email_payload(
                message_id="AAMkAGI2OWY2MDk1LWMyZGQtNDk1NS04ZmZj_simple",
                subject="April invoice - Beehive Coffee Roasters",
                attachments=[simple_pdf],
            ),
            indent=2,
        )
    )
    realistic.write_text(
        json.dumps(
            make_email_payload(
                message_id="AAMkAGI2OWY2MDk1LWMyZGQtNDk1NS04ZmZj_realistic",
                subject="Invoice WJS#2026.04-1188",
                attachments=[realistic_pdf],
            ),
            indent=2,
        )
    )
    edge.write_text(
        json.dumps(
            make_email_payload(
                message_id="AAMkAGI2OWY2MDk1LWMyZGQtNDk1NS04ZmZj_edge",
                subject="Following up on last week's quote - call me",
                attachments=[],
            ),
            indent=2,
        )
    )
    return {"simple": simple.name, "realistic": realistic.name, "edge": edge.name}


# -- CSV test pack ------------------------------------------------------------
def build_csv() -> None:
    simple = CSV_DIR / "01-simple.csv"
    realistic = CSV_DIR / "02-realistic.csv"
    edge = CSV_DIR / "03-edge-malformed.csv"

    simple.write_text(
        "Date,Description,Amount,Reference\n"
        "2026-04-01,Opening balance carryforward,0.00,\n"
        "2026-04-03,ACH DEPOSIT - CUSTOMER PAYMENT INV-1042,4250.00,DEP-44021\n"
        "2026-04-05,COMCAST BUSINESS BILL PMT,-189.99,CHK-1108\n"
        "2026-04-09,STAPLES STORE #2233 SLC UT,-127.43,POS-99812\n"
        "2026-04-15,PAYROLL TRANSFER,-12450.00,WIRE-77\n"
        "2026-04-22,ACH DEPOSIT - CUSTOMER PAYMENT INV-1051,8800.00,DEP-44099\n"
        "2026-04-28,MONTHLY BANK SERVICE FEE,-22.00,FEE-04\n"
    )

    realistic_body = (
        "Posted Date;Narrative;Money Out;Money In;Reference\n"
        "01/04/2026;OPENING BALANCE;;;\n"
        "03/04/2026;Square Inc. settlement batch 88421;;\"$3,742.18\";SQR-88421\n"
        "04/04/2026;ROCKY MTN POWER  AUTO-PAY;\"$612.40\";;UTL-04\n"
        "07/04/2026;UBER FOR BUSINESS;$48.22;;UBR-7711\n"
        "12/04/2026;ZOOM.US 888-799-9666;$199.90;;SaaS-04\n"
        "15/04/2026;Refund - Office Depot return;;\"$84.99\";RET-OD\n"
        "18/04/2026;Cash deposit - branch 0042;;\"$1,200.00\";DEP-04-18\n"
        "22/04/2026;FEDEX 4-PKG SHIPMENT;(75.61);;SHIP-22\n"
        "27/04/2026;CHASE QUICKPAY ZELLE TO J SMITH;\"$1,500.00\";;ZLL-04-27\n"
        "30/04/2026;MONTHLY ANALYSIS FEE;$22.00;;FEE-04\n"
    )
    realistic.write_bytes(b"\xef\xbb\xbf" + realistic_body.encode("utf-8"))

    edge.write_text(
        "alpha,beta,gamma\n"
        "x,y,z\n"
        "this row is just to make the parser try harder,nope,still nope\n"
    )

    run_sh = CSV_DIR / "run.sh"
    run_sh.write_text(
        '#!/usr/bin/env bash\n'
        '# CSV ingestion smoke test. Same env vars as test_pack/http/run.sh.\n'
        'set -euo pipefail\n'
        'HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)\n'
        '\n'
        'echo "[1/3] Simple CSV (multipart, with account_hint form field)"\n'
        'curl -sS -X POST "$FUNC_HOST/api/ingest/csv?code=$FUNC_KEY" \\\n'
        '  -H "X-Bookbot-Ingest-Token: $SHARED" \\\n'
        '  -F "file=@$HERE/01-simple.csv;type=text/csv" \\\n'
        '  -F "account_hint=Operating Checking - Chase 1234" \\\n'
        '  -F "sender=ap-test@forgepromo.com" \\\n'
        '  | tee /tmp/bookbot-csv-simple.json\n'
        'echo\n'
        '\n'
        'echo "[2/3] Realistic CSV (raw text/csv body, BOM + semicolon delimiter + split debit/credit)"\n'
        'curl -sS -X POST "$FUNC_HOST/api/ingest/csv?code=$FUNC_KEY" \\\n'
        '  -H "X-Bookbot-Ingest-Token: $SHARED" \\\n'
        '  -H "Content-Type: text/csv" \\\n'
        '  -H "X-Bookbot-Filename: 02-realistic.csv" \\\n'
        '  -H "X-Bookbot-Account-Hint: Operating Checking - Chase 1234" \\\n'
        '  -H "X-Bookbot-Sender: ap-test@forgepromo.com" \\\n'
        '  --data-binary "@$HERE/02-realistic.csv" \\\n'
        '  | tee /tmp/bookbot-csv-realistic.json\n'
        'echo\n'
        '\n'
        'echo "[3/3] Edge: malformed CSV - expect HTTP 400 with error=csv_missing_date_column"\n'
        'curl -sS -X POST "$FUNC_HOST/api/ingest/csv?code=$FUNC_KEY" \\\n'
        '  -H "X-Bookbot-Ingest-Token: $SHARED" \\\n'
        '  -H "Content-Type: text/csv" \\\n'
        '  -H "X-Bookbot-Filename: 03-edge-malformed.csv" \\\n'
        '  -H "X-Bookbot-Sender: ap-test@forgepromo.com" \\\n'
        '  --data-binary "@$HERE/03-edge-malformed.csv" \\\n'
        '  -w "\\nHTTP %{http_code}\\n" \\\n'
        '  | tee /tmp/bookbot-csv-malformed.json\n'
        'echo\n'
    )
    try:
        os.chmod(run_sh, 0o755)
    except Exception:
        pass


# -- SharePoint test pack -----------------------------------------------------
def build_sharepoint() -> None:
    simple = SP_DIR / "01-simple.pdf"
    realistic = SP_DIR / "02-realistic.pdf"
    edge = SP_DIR / "03-edge-large-image.pdf"

    render_invoice_pdf(
        simple,
        vendor_name="Canyon Tech Solutions",
        vendor_address=[
            "1450 Foothill Dr, Suite 220",
            "Salt Lake City, UT 84108",
            "billing@canyontech.example",
        ],
        bill_to=[
            "ForgePromo, LLC",
            "Attn: AP",
            "200 W South Temple, SLC UT 84101",
        ],
        invoice_number="CTS-2026-0418",
        invoice_date="2026-04-18",
        due_date="2026-05-18",
        line_items=[
            {"description": "Managed IT support - April retainer", "qty": 1, "unit_price": 1850.00},
        ],
        tax_rate=0.0,
        notes="Retainer covers up to 20 hours; overage billed at $145/hr separately.",
    )

    render_invoice_pdf(
        realistic,
        vendor_name="Park City Catering Co.",
        vendor_address=[
            "2100 Park Ave",
            "Park City, UT 84060",
            "events@pccatering.example",
        ],
        bill_to=[
            "ForgePromo - Marketing",
            "200 W S Temple, SLC UT",
        ],
        invoice_number="PCC.2026/04.B-0339",
        invoice_date="04-22-2026",
        due_date="On receipt",
        line_items=[
            {"description": "Boxed-lunch service for 45 attendees, Apr 18", "qty": 45, "unit_price": 18.50},
            {"description": "Beverage station + barista (3 hr)", "qty": 3, "unit_price": 95.00},
            {"description": "", "qty": 1, "unit_price": 60.00},
            {"description": "Gratuity (suggested 18%)", "qty": 1, "unit_price": 207.36},
        ],
        tax_rate=0.0825,
        notes="Total $1,471.45 (rounded $0.01). Delivery included in line items.",
    )

    render_invoice_pdf(
        edge,
        vendor_name="Big Dump Vendor Co.",
        vendor_address=["12 Stack Trace Ln, Bug Town"],
        bill_to=["ForgePromo"],
        invoice_number="BIG-9999",
        invoice_date="2026-04-28",
        due_date="2026-05-28",
        line_items=[{"description": "Bulk-export PDF (over page-count cap)", "qty": 1, "unit_price": 0.01}],
        notes="Intentionally exceeds BOOKBOT_INGEST_MAX_PAGES_PER_DOC (default 50).",
        extra_pages=60,
    )

    run_sh = SP_DIR / "run.sh"
    run_sh.write_text(
        '#!/usr/bin/env bash\n'
        '# SharePoint ingestion smoke test.\n'
        '#\n'
        '# We cannot invoke the change-notification endpoint directly; instead drop\n'
        '# files into the watched library via the Graph upload API. The drive change\n'
        '# subscription will fire the Azure Function within ~1 minute.\n'
        '#\n'
        '# Required env vars:\n'
        '#   GRAPH_TOKEN      delegated or app-only token with Files.ReadWrite.All\n'
        '#   DRIVE_ID         Drive ID for the watched library (Teams/SharePoint)\n'
        '#   FOLDER_PATH      relative folder, e.g. "Shared Documents/Inbox"\n'
        'set -euo pipefail\n'
        'HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)\n'
        '\n'
        'upload () {\n'
        '  local local_path="$1"; local remote_name="$2"\n'
        '  local size; size=$(wc -c <"$local_path")\n'
        '  if [ "$size" -lt 4194304 ]; then\n'
        '    curl -sS -X PUT \\\n'
        '      "https://graph.microsoft.com/v1.0/drives/$DRIVE_ID/root:/$FOLDER_PATH/$remote_name:/content" \\\n'
        '      -H "Authorization: Bearer $GRAPH_TOKEN" \\\n'
        '      -H "Content-Type: application/pdf" \\\n'
        '      --data-binary "@$local_path" >/dev/null\n'
        '  else\n'
        '    echo "Use upload session for large files: $local_path" >&2\n'
        '    return 1\n'
        '  fi\n'
        '  echo "uploaded $remote_name"\n'
        '}\n'
        '\n'
        'echo "[1/3] Simple invoice PDF"\n'
        'upload "$HERE/01-simple.pdf"     "01-simple.pdf"\n'
        '\n'
        'echo "[2/3] Realistic invoice PDF"\n'
        'upload "$HERE/02-realistic.pdf"  "02-realistic.pdf"\n'
        '\n'
        'echo "[3/3] Edge: 60-page PDF (expect routed to ingest-review queue with reason=pdf_too_many_pages)"\n'
        'upload "$HERE/03-edge-large-image.pdf" "03-edge-large-image.pdf"\n'
        '\n'
        'echo\n'
        'echo "Wait ~60s for the drive subscription to fire the Function, then check App Insights."\n'
    )
    try:
        os.chmod(run_sh, 0o755)
    except Exception:
        pass

    folder_readme = SP_DIR / "FOLDER-README.txt"
    folder_readme.write_text(
        "Drop these PDFs into the SharePoint library that has a Graph drive\n"
        "subscription registered against the BookBot SharePoint trigger.\n"
        "Typical location: Teams > Finance > Files > Inbox.\n"
        "Filename is preserved into normalized.metadata.sharepoint_filename.\n"
    )


def main():
    h = build_http()
    build_outlook(h)
    build_csv()
    build_sharepoint()
    print("Generated test_pack assets in", ROOT)


if __name__ == "__main__":
    main()
