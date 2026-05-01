# CSV trigger test pack

Drives `bookbot_ingestion/csv_trigger.py` (POST `/api/ingest/csv`). One Service Bus message per row of the CSV.

## Prereqs

Same Function App / Key Vault / storage / Service Bus prereqs as the HTTP trigger. Specific to CSV:

- `BOOKBOT_INGEST_MAX_CSV_ROWS=1000` (default; the test files are well under).
- An "Operating Checking - Chase 1234" account exists in the QBO sandbox **chart of accounts** so the orchestrator's account-hint resolver can resolve `csv_account_hint`.
- The orchestrator's bank-row dedup field `bank_row_key` is configured on the QBO bank account (custom field), otherwise re-runs will write duplicates.

## Test cases

| File                    | Scenario  | What it exercises                                                                                                                              |
| ----------------------- | --------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `01-simple.csv`         | Simple    | UTF-8, comma delimited, signed `Amount` column, 7 rows including 0.00 carryforward and bank fee.                                                |
| `02-realistic.csv`      | Realistic | UTF-8 BOM, `;` delimiter, DD/MM/YYYY date, split `Money Out` / `Money In` columns, parenthesised negatives, `$` and `,` inside amounts.        |
| `03-edge-malformed.csv` | Edge      | Header columns are `alpha,beta,gamma` -- no recognisable date column. Trigger raises `_BadRequest("csv_missing_date_column")` -> HTTP 400.     |

## Execute

```bash
export FUNC_HOST=https://bookbot-fn-kyf5qr.azurewebsites.net
export FUNC_KEY=$(az keyvault secret show --vault-name bookbot-kv-kyf5qr \
                  --name bookbot-http-ingest-key --query value -o tsv)
export SHARED=$(az keyvault secret show --vault-name bookbot-kv-kyf5qr \
                  --name bookbot-http-ingest-shared-secret --query value -o tsv)
bash test_pack/csv/run.sh
```

`run.sh` issues:

1. multipart/form-data with `file=@01-simple.csv` + `account_hint` form field.
2. Raw `text/csv` with `X-Bookbot-Account-Hint` / `X-Bookbot-Filename` headers.
3. Raw `text/csv` of the malformed file -- expect HTTP 400.

## Success criteria

**HTTP responses:**

- Case 1: `{"outcome":"ingested","filename":"01-simple.csv","sha256":"...","rows_summary":{"total":7,"published":7,"failed":0}}`
- Case 2: `outcome:"ingested"`, `total:10`, `published:10` (or `9` if the OPENING BALANCE row with empty amounts is treated as a `zero_amount_row` skip -- both are acceptable).
- Case 3: HTTP 400 with body `{"error":"csv_missing_date_column"}`.

**App Insights:**

```kusto
traces
| where timestamp > ago(15m)
| where message in ("csv_ingest_complete", "csv_ingest_parse_failed", "csv_row_skipped")
| project timestamp, message, customDimensions.filename, customDimensions.row_count, customDimensions.published
```

Case 1 -> `published=7`. Case 2 -> `published>=9`. Case 3 -> `csv_ingest_parse_failed` with `reason=csv_missing_date_column`.

**Postgres:**

```sql
SELECT csv_filename, count(*) AS rows_published
FROM bank_transactions
WHERE created_at > now() - interval '15 minutes'
GROUP BY 1;
```

Expect ~17 rows total split across the two filenames.

**QBO sandbox:** Bank Transactions tab on the "Operating Checking - Chase 1234" account shows the new lines. Categorisation lands them per the orchestrator's classifier; review queue catches anything below confidence threshold.

## Rollback

```bash
# CSV-source bank transactions only.
psql "$BOOKBOT_DB_URL" -c "
  DELETE FROM bank_transactions
  WHERE bank_row_key LIKE '%:0' ESCAPE '!'  -- demo-friendly; tighten for prod
    AND created_at > now() - interval '2 hours'
    AND csv_filename IN ('01-simple.csv','02-realistic.csv');
"
# Also remove the QBO bank-transaction rows in the sandbox via the writer's
# undo endpoint (or just reset the sandbox).
```
