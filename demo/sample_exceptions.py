"""
BookBot Demo — Realistic sample exceptions for Forge Promo demo.
Imported by server.py; can also be run standalone to print JSON.
"""
import json

SAMPLE_EXCEPTIONS = [
    # 1. High-value bill from Stouse LLC (promotional materials)
    {
        "id": "a1b2c3d4-0001",
        "task_id": "t1b2c3d4-0001",
        "document_type": "Bill",
        "vendor": "Stouse LLC",
        "customer": None,
        "amount": 4800.00,
        "confidence": 0.71,
        "reason": (
            "Transaction amount $4,800.00 exceeds high-value threshold of $2,500. "
            "Human approval required before posting to QuickBooks."
        ),
        "invoice_number": "STU-2026-04217",
        "document_date": "2026-04-25",
        "age_minutes": 47,
        "proposed_action": {
            "action_type": "create",
            "entity_type": "Bill",
            "account_suggestion": "COGS - Promotional Materials",
            "reasoning": (
                "Vendor 'Stouse LLC' matched to QBO vendor ID 78 with 94% confidence. "
                "Invoice STU-2026-04217 not found in recent history — no duplicate risk. "
                "Amount $4,800.00 maps to COGS - Promotional Materials (account 5010). "
                "Routed for approval because amount exceeds the $2,500 high-value threshold."
            ),
            "payload": {
                "VendorRef": {"value": "78", "name": "Stouse LLC"},
                "TxnDate": "2026-04-25",
                "DueDate": "2026-05-25",
                "Line": [
                    {
                        "Amount": 4800.00,
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "AccountBasedExpenseLineDetail": {
                            "AccountRef": {"value": "5010", "name": "COGS - Promotional Materials"}
                        },
                    }
                ],
            },
        },
        "reasoning": (
            "Vendor 'Stouse LLC' matched to QBO vendor ID 78 with 94% confidence. "
            "Invoice STU-2026-04217 not found in recent history — no duplicate risk. "
            "Amount $4,800.00 maps to COGS - Promotional Materials (account 5010). "
            "Routed for approval because amount exceeds the $2,500 high-value threshold."
        ),
        "resolution": "pending",
    },
    # 2. Unknown vendor — Delta Air Lines receipt
    {
        "id": "a1b2c3d4-0002",
        "task_id": "t1b2c3d4-0002",
        "document_type": "Receipt",
        "vendor": "Delta Air Lines",
        "customer": None,
        "amount": 342.00,
        "confidence": 0.63,
        "reason": (
            "Vendor 'Delta Air Lines' is not in the QuickBooks vendor list. "
            "Travel receipts require expense account confirmation before posting."
        ),
        "invoice_number": None,
        "document_date": "2026-04-24",
        "age_minutes": 130,
        "proposed_action": {
            "action_type": "create",
            "entity_type": "Purchase",
            "account_suggestion": "Travel & Entertainment",
            "reasoning": (
                "No QBO vendor record found for 'Delta Air Lines'. "
                "Receipt appears to be airfare; best-match account is 'Travel & Entertainment' (6200). "
                "Cannot confirm business purpose from receipt image alone. "
                "A new vendor record will be created upon approval."
            ),
            "payload": {
                "PaymentType": "CreditCard",
                "TxnDate": "2026-04-24",
                "Line": [
                    {
                        "Amount": 342.00,
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "AccountBasedExpenseLineDetail": {
                            "AccountRef": {"value": "6200", "name": "Travel & Entertainment"}
                        },
                    }
                ],
            },
        },
        "reasoning": (
            "No QBO vendor record found for 'Delta Air Lines'. "
            "Receipt appears to be airfare; best-match account is 'Travel & Entertainment' (6200). "
            "Cannot confirm business purpose from receipt image alone. "
            "A new vendor record will be created upon approval."
        ),
        "resolution": "pending",
    },
    # 3. Ambiguous Amazon Business charge
    {
        "id": "a1b2c3d4-0003",
        "task_id": "t1b2c3d4-0003",
        "document_type": "Bill",
        "vendor": "Amazon Business",
        "customer": None,
        "amount": 1247.38,
        "confidence": 0.68,
        "reason": (
            "Expense category ambiguous: line items span both Office Supplies ($312) "
            "and potential equipment ($935). Split coding required."
        ),
        "invoice_number": "AMZ-B2B-7741992",
        "document_date": "2026-04-23",
        "age_minutes": 95,
        "proposed_action": {
            "action_type": "create",
            "entity_type": "Bill",
            "account_suggestion": "Office Supplies OR Equipment < $2,500",
            "reasoning": (
                "Amazon Business vendor matched (ID 102, 99% confidence). "
                "Order contains 14 line items. Detected: printer cartridges ($312) → Office Supplies; "
                "standing desk converter ($935) → may qualify as equipment under capitalization policy. "
                "Flagged for human review to confirm account split before posting."
            ),
            "payload": {
                "VendorRef": {"value": "102", "name": "Amazon Business"},
                "TxnDate": "2026-04-23",
                "DueDate": "2026-05-23",
                "Line": [
                    {
                        "Amount": 312.00,
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "AccountBasedExpenseLineDetail": {
                            "AccountRef": {"value": "6100", "name": "Office Supplies"}
                        },
                    },
                    {
                        "Amount": 935.38,
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "AccountBasedExpenseLineDetail": {
                            "AccountRef": {"value": "6150", "name": "Equipment < $2,500"}
                        },
                    },
                ],
            },
        },
        "reasoning": (
            "Amazon Business vendor matched (ID 102, 99% confidence). "
            "Order contains 14 line items. Detected: printer cartridges ($312) → Office Supplies; "
            "standing desk converter ($935) → may qualify as equipment under capitalization policy. "
            "Flagged for human review to confirm account split before posting."
        ),
        "resolution": "pending",
    },
    # 4. UPS Store — amount anomaly (usual ~$45, this invoice $89)
    {
        "id": "a1b2c3d4-0004",
        "task_id": "t1b2c3d4-0004",
        "document_type": "Receipt",
        "vendor": "UPS Store #4872",
        "customer": None,
        "amount": 89.00,
        "confidence": 0.72,
        "reason": (
            "Amount $89.00 is 2.0x the 6-month average for this vendor ($44.50). "
            "Amount anomaly rule triggered — please confirm before posting."
        ),
        "invoice_number": None,
        "document_date": "2026-04-26",
        "age_minutes": 22,
        "proposed_action": {
            "action_type": "create",
            "entity_type": "Purchase",
            "account_suggestion": "Postage & Shipping",
            "reasoning": (
                "UPS Store #4872 matched to vendor ID 55 (98% confidence). "
                "Last 6 invoices averaged $44.50 (range $38–$52). "
                "Current receipt is $89.00 — 2.0x average, exceeding the 1.75x anomaly threshold. "
                "Possible causes: large sample shipment, overnight freight, or duplicate scan. "
                "Routed for confirmation before posting to Postage & Shipping (6300)."
            ),
            "payload": {
                "PaymentType": "CreditCard",
                "TxnDate": "2026-04-26",
                "Line": [
                    {
                        "Amount": 89.00,
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "AccountBasedExpenseLineDetail": {
                            "AccountRef": {"value": "6300", "name": "Postage & Shipping"}
                        },
                    }
                ],
            },
        },
        "reasoning": (
            "UPS Store #4872 matched to vendor ID 55 (98% confidence). "
            "Last 6 invoices averaged $44.50 (range $38–$52). "
            "Current receipt is $89.00 — 2.0x average, exceeding the 1.75x anomaly threshold. "
            "Possible causes: large sample shipment, overnight freight, or duplicate scan. "
            "Routed for confirmation before posting to Postage & Shipping (6300)."
        ),
        "resolution": "pending",
    },
    # 5. 4imprint invoice with mismatched PO
    {
        "id": "a1b2c3d4-0005",
        "task_id": "t1b2c3d4-0005",
        "document_type": "Bill",
        "vendor": "4imprint Inc.",
        "customer": None,
        "amount": 2180.00,
        "confidence": 0.58,
        "reason": (
            "Invoice references PO# FP-PO-2026-0391, but that PO is recorded for $1,950.00. "
            "Amount discrepancy of $230.00 — PO mismatch rule triggered."
        ),
        "invoice_number": "4IMP-2026-18843",
        "document_date": "2026-04-22",
        "age_minutes": 210,
        "proposed_action": {
            "action_type": "create",
            "entity_type": "Bill",
            "account_suggestion": "COGS - Promotional Materials",
            "reasoning": (
                "4imprint Inc. matched to vendor ID 34 (99% confidence). "
                "Invoice 4IMP-2026-18843 references PO FP-PO-2026-0391 ($1,950.00 approved). "
                "Invoice total is $2,180.00 — $230 over PO. "
                "Possible causes: rush charge, additional branded item added post-PO, or billing error. "
                "Cannot auto-approve when invoice exceeds PO by more than 5%."
            ),
            "payload": {
                "VendorRef": {"value": "34", "name": "4imprint Inc."},
                "TxnDate": "2026-04-22",
                "DueDate": "2026-05-22",
                "PONumber": "FP-PO-2026-0391",
                "Line": [
                    {
                        "Amount": 2180.00,
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "AccountBasedExpenseLineDetail": {
                            "AccountRef": {"value": "5010", "name": "COGS - Promotional Materials"}
                        },
                    }
                ],
            },
        },
        "reasoning": (
            "4imprint Inc. matched to vendor ID 34 (99% confidence). "
            "Invoice 4IMP-2026-18843 references PO FP-PO-2026-0391 ($1,950.00 approved). "
            "Invoice total is $2,180.00 — $230 over PO. "
            "Possible causes: rush charge, additional branded item added post-PO, or billing error. "
            "Cannot auto-approve when invoice exceeds PO by more than 5%."
        ),
        "resolution": "pending",
    },
    # 6. SanMar credit memo — above threshold but flagged for review
    {
        "id": "a1b2c3d4-0006",
        "task_id": "t1b2c3d4-0006",
        "document_type": "Credit Memo",
        "vendor": "SanMar Corporation",
        "customer": None,
        "amount": -618.50,
        "confidence": 0.81,
        "reason": (
            "Credit memo received from SanMar. Confidence 81% — above posting threshold, "
            "but credit memos always require human confirmation to prevent erroneous revenue entries."
        ),
        "invoice_number": "SMAR-CM-2026-00512",
        "document_date": "2026-04-21",
        "age_minutes": 175,
        "proposed_action": {
            "action_type": "create",
            "entity_type": "VendorCredit",
            "account_suggestion": "COGS - Apparel & Wearables",
            "reasoning": (
                "SanMar Corporation matched to vendor ID 19 (99% confidence). "
                "Credit memo SMAR-CM-2026-00512 likely related to returned defective blanks "
                "from order SM-2026-03901 (shirt misprints). Credit of $618.50 maps to "
                "COGS - Apparel & Wearables (5020). Policy requires human sign-off on all vendor credits."
            ),
            "payload": {
                "VendorRef": {"value": "19", "name": "SanMar Corporation"},
                "TxnDate": "2026-04-21",
                "Line": [
                    {
                        "Amount": 618.50,
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "AccountBasedExpenseLineDetail": {
                            "AccountRef": {"value": "5020", "name": "COGS - Apparel & Wearables"}
                        },
                    }
                ],
            },
        },
        "reasoning": (
            "SanMar Corporation matched to vendor ID 19 (99% confidence). "
            "Credit memo SMAR-CM-2026-00512 likely related to returned defective blanks "
            "from order SM-2026-03901 (shirt misprints). Credit of $618.50 maps to "
            "COGS - Apparel & Wearables (5020). Policy requires human sign-off on all vendor credits."
        ),
        "resolution": "pending",
    },
]


if __name__ == "__main__":
    print(json.dumps(SAMPLE_EXCEPTIONS, indent=2))
