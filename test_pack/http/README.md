# HTTP trigger test pack

Drives `bookbot_ingestion/http_trigger.py` (POST `/api/ingest/http`).

## Prereqs

- Function App deployed: `bookbot-fn-kyf5qr.azurewebsites.net` (or current uniqueString suffix).
- Key Vault secrets resolved on the Function App:
  - `bookbot-http-ingest-key` -> exposed as the function key (used as `?code=` or `x-functions-key`).
  - `bookbot-http-ingest-shared-secret` -> set in env as `BOOKBOT_HTTP_INGEST_SHARED_SECRET`.
- Storage: `raw-docs` container exists on `bookbotstgkyf5qr`.
- Service Bus queues: `bookbot-tasks` and `bookbot-ingest-review` exist on `bookbot-sbns-kyf5qr`.
- Document Intelligence resource active: env var `AZURE_FORM_RECOGNIZER_ENDPOINT` set.
- Cost guards configured (suggested for the test run):
  - `BOOKBOT_INGEST_SENDER_ALLOWLIST=ap-test@forgepromo.com,@forgepromo.com`
  - `BOOKBOT_INGEST_MAX_FILE_BYTES=26214400` (25 MB)
  - `BOOKBOT_INGEST_MAX_PAGES_PER_DOC=50`
  - `BOOKBOT_INGEST_DRY_RUN=false`

## Test cases

| File                          | Scenario  | What it exercises                                                                                  |
| ----------------------------- | --------- | -------------------------------------------------------------------------------------------------- |
| `01-simple-invoice.pdf`       | Simple    | Acme Office Supplies, one line item, totals add up. Multipart form. Should write a Bill in QBO.    |
| `02-realistic-invoice.pdf`    | Realistic | Mountain West Print Co, DD/MM/YYYY date, one missing description, total off by $0.01. Raw binary.  |
| `03-edge-duplicate.pdf`       | Edge      | Byte-identical to `01-simple-invoice.pdf`. Triggers the SHA-256 dedup branch -> `outcome=duplicate`. |

Run case 1 first (so case 3 can be a duplicate of it).

## Execute

```bash
export FUNC_HOST=https://bookbot-fn-kyf5qr.azurewebsites.net
export FUNC_KEY=$(az keyvault secret show --vault-name bookbot-kv-kyf5qr \
                  --name bookbot-http-ingest-key --query value -o tsv)
export SHARED=$(az keyvault secret show --vault-name bookbot-kv-kyf5qr \
                  --name bookbot-http-ingest-shared-secret --query value -o tsv)
bash test_pack/http/run.sh
```

`run.sh` issues:

1. `multipart/form-data` POST with `file=@01-simple-invoice.pdf`, `sender=ap-test@forgepromo.com`, `subject=...`.
2. Raw `application/pdf` POST with `X-Bookbot-Filename` / `X-Bookbot-Sender` / `X-Bookbot-Subject` headers.
3. Multipart POST of the duplicate.

## Success criteria

**HTTP responses** (all 200):

- Case 1: `{"results":[{"filename":"01-simple-invoice.pdf","sha256":"<64hex>","outcome":"ingested","document_id":"<uuid>","estimated_cost_usd":...}]}`
- Case 2: `outcome:"ingested"` (DI handles the realistic mess; the rounding error gets resolved by the orchestrator's reconciler).
- Case 3: `outcome:"duplicate"` with the same `sha256` as case 1, no `document_id`.

**App Insights / CAJ logs:**

```kusto
traces
| where timestamp > ago(15m)
| where message has_any ("http_attachment_ingested", "http_ingest_duplicate_skipped", "http_ingest_cost_estimate")
| project timestamp, message, customDimensions.filename, customDimensions.sha256, customDimensions.outcome
```

Expect: 1x `http_ingest_cost_estimate` then 1x `http_attachment_ingested` for cases 1+2, and 1x `http_ingest_duplicate_skipped` for case 3.

**Postgres:**

```sql
SELECT document_id, source, vendor_name, total_amount, status, created_at
FROM ingestion_documents
WHERE source = 'http' AND created_at > now() - interval '15 minutes'
ORDER BY created_at DESC;
```

Two rows expected (Acme + Mountain West Print). The duplicate must NOT produce a third row.

**QBO sandbox:** Two new Bills under vendors "Acme Office Supplies, Inc." and "Mountain West Print Co.". The realistic one should land in the exception app review queue (`http://bookbot-app-kyf5qr.azurewebsites.net/exceptions`) because the totals don't reconcile cleanly.

## Rollback

```bash
# Delete the synthetic blobs (case 1 + case 2 only — case 3 dedups so was never written).
SHA1=$(sha256sum test_pack/http/01-simple-invoice.pdf | awk '{print $1}')
SHA2=$(sha256sum test_pack/http/02-realistic-invoice.pdf | awk '{print $1}')
for s in "$SHA1" "$SHA2"; do
  az storage blob delete-batch --account-name bookbotstgkyf5qr \
    --source raw-docs --pattern "*${s}*"
done

# Soft-delete the resulting QBO Bills via the exception app (preferred over
# the API so the audit trail captures the test purge).
```
