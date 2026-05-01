# Outlook trigger test pack

Drives `bookbot_ingestion/outlook_trigger.py` (Microsoft Graph change-notification webhook -> `/api/ingest/outlook`).

## Prereqs

- Mailbox `bookbot-inbox@forgepromo.com` exists; the Function App's managed identity has `Mail.Read` (delegated via subscription) + `Mail.ReadWrite` permissions on it via Graph.
- Active Graph subscription on that mailbox pointing at `https://bookbot-fn-kyf5qr.azurewebsites.net/api/ingest/outlook`. Verify with:
  ```bash
  az rest --method GET --uri https://graph.microsoft.com/v1.0/subscriptions
  ```
  Subscription should be < 3 days from `expirationDateTime`; renew if expired.
- `BOOKBOT_GRAPH_CLIENT_STATE` env var set on the Function App and matching the subscription's `clientState`.
- Sender allowlist: `BOOKBOT_INGEST_SENDER_ALLOWLIST` must include `vendor-billing@example.com` (the from-address on the test JSONs) **and** the real-world sender you actually email from in the live test.
- The same Storage / Service Bus / DI resources as the HTTP trigger.

## Test cases

| File                            | Scenario  | What it exercises                                                                                                  |
| ------------------------------- | --------- | ------------------------------------------------------------------------------------------------------------------ |
| `01-simple-email.json`          | Simple    | Beehive Coffee invoice attachment, clean ISO date, single line item.                                                |
| `02-realistic-email.json`       | Realistic | Wasatch Janitorial, MM/DD/YY two-digit year, missing line description, $0.01 rounding mismatch.                     |
| `03-edge-attachmentless.json`   | Edge      | Notification fires for a message with `hasAttachments: false`. Expect `message_has_no_attachments` log + no SB msg. |

Each JSON contains three blocks the trigger touches:

- `notification` -- the body of the POST Graph sends to your function.
- `message` -- what `_fetch_message_envelope` returns for `?$select=from,subject,internetMessageHeaders`.
- `attachments` -- what `_list_attachments` returns; each `contentBytes` is base64 of the PDF in `attachments/`.

## Execute

You have three options, in order of fidelity:

### A. End-to-end live mailbox (recommended for a true test)

```bash
# Compose a real email FROM an allowlisted sender TO bookbot-inbox@forgepromo.com,
# attaching the source PDF.
swaks --to bookbot-inbox@forgepromo.com \
      --from ap-test@forgepromo.com \
      --server smtp.office365.com:587 --auth LOGIN \
      --auth-user "$O365_USER" --auth-password "$O365_PASS" \
      --tls \
      --header "Subject: April invoice - Beehive Coffee Roasters" \
      --attach test_pack/outlook/attachments/01-simple-vendor-invoice.pdf
# ... repeat for case 2 PDF.
# Case 3: send an email with no attachment and a non-invoice subject.
```

Within ~15s the Graph subscription fires the function.

### B. Replay through the function's webhook (no real mail flight)

The notification block is what Graph would POST. The `clientState` field has a placeholder you must replace with the real `BOOKBOT_GRAPH_CLIENT_STATE` value or the trigger will silently drop the notification.

```bash
SHARED=$(az keyvault secret show --vault-name bookbot-kv-kyf5qr \
          --name bookbot-graph-client-state --query value -o tsv)

jq --arg cs "$SHARED" '
  .notification.value[0].clientState = $cs
' test_pack/outlook/01-simple-email.json \
  | jq '.notification' \
  | curl -sS -X POST "$FUNC_HOST/api/ingest/outlook" \
      -H "Content-Type: application/json" \
      --data-binary @-
```

Note: the trigger will then make real Graph API calls to fetch the message + attachments, so this only works if the message actually exists in the mailbox. Use option A for end-to-end, option C for unit-style replay.

### C. Local replay against pytest fixtures

```bash
pytest tests/ingestion/test_outlook_trigger.py \
  -k "test_full_pipeline" --capture=no \
  -- --fixture-email test_pack/outlook/01-simple-email.json
```

(Adapt to whatever fixture-loader the test suite uses; the JSON shape is stable.)

## Success criteria

**App Insights:**

```kusto
traces
| where timestamp > ago(15m)
| where message in ("attachment_ingested", "ingest_cost_estimate", "message_has_no_attachments")
| project timestamp, message, customDimensions.filename, customDimensions.sha256
```

Expect: cases 1+2 each emit `ingest_cost_estimate` + `attachment_ingested`. Case 3 emits `message_has_no_attachments` (info-level) and nothing else.

**Postgres:**

```sql
SELECT document_id, source, vendor_name, total_amount, status
FROM ingestion_documents
WHERE source = 'outlook' AND created_at > now() - interval '15 minutes';
```

Two rows expected.

**QBO sandbox:** Two new Bills (Beehive Coffee, Wasatch Janitorial). Wasatch will likely be sent to the exception app -- the totals are off by $0.01 by design.

## Rollback

The mailbox keeps the test emails by default; move them to a `Test Replays/` folder so the Graph subscription doesn't keep re-firing them on next renewal:

```bash
# Use Graph PATCH parentFolderId to bulk-move; UI works fine for 3 messages.
```

Then run the storage + DB cleanup from the parent README.
