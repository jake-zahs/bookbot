# SharePoint trigger test pack

Drives `bookbot_ingestion/sharepoint_trigger.py` (Graph drive change subscription -> `/api/ingest/sharepoint`).

## Prereqs

- A SharePoint document library or Teams Files tab is the watched folder. Find its `driveId`:
  ```bash
  az rest --method GET --uri \
    "https://graph.microsoft.com/v1.0/sites/forgepromo.sharepoint.com:/sites/Finance:/drives" \
    --query "value[?name=='Documents'].id" -o tsv
  ```
- Active Graph subscription on that drive pointing at `https://bookbot-fn-kyf5qr.azurewebsites.net/api/ingest/sharepoint`, with `clientState == BOOKBOT_GRAPH_CLIENT_STATE`.
- The Function App's managed identity has `Files.Read.All` (or `Sites.Read.All`) on the target site.
- Storage container `ingest-state` exists on `bookbotstgkyf5qr` (delta tokens are persisted there).
- Uploader allowlist: the user / app identity that performs the upload must satisfy `BOOKBOT_INGEST_SENDER_ALLOWLIST` (matched against `createdBy.user.email`).
- `BOOKBOT_INGEST_MAX_PAGES_PER_DOC=50` (default). The edge case is a 60-page PDF specifically to trip this guard.

## Test cases

| File                            | Scenario  | What it exercises                                                                                                                                 |
| ------------------------------- | --------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `01-simple.pdf`                 | Simple    | Canyon Tech monthly retainer, single line, no tax. Should resolve to a Bill in QBO.                                                                |
| `02-realistic.pdf`              | Realistic | Park City Catering, MM-DD-YYYY date, missing line description, totals slightly off. Tests the messy-PDF path through DI.                            |
| `03-edge-large-image.pdf`       | Edge      | 60-page PDF -- exceeds `BOOKBOT_INGEST_MAX_PAGES_PER_DOC`. Expect routing to `bookbot-ingest-review` with `reason=pdf_too_many_pages`. No DI cost. |
| `FOLDER-README.txt`             | n/a       | Drop alongside the PDFs as a sanity check that non-PDF/image content types are skipped (`sharepoint_skipping_unsupported`).                        |

## Execute

```bash
export GRAPH_TOKEN=$(az account get-access-token --resource https://graph.microsoft.com \
                     --query accessToken -o tsv)
export DRIVE_ID=b!XXXX...
export FOLDER_PATH="Shared Documents/Bookbot-Inbox"
bash test_pack/sharepoint/run.sh
```

`run.sh` PUTs each PDF to `/drives/{DRIVE_ID}/root:/{FOLDER_PATH}/{filename}:/content`. The drive subscription fires within ~60s and the Function pulls the items via the delta endpoint.

If you want to **avoid** the actual subscription latency for case 3, you can also POST a synthetic notification body to the function endpoint:

```bash
curl -sS -X POST "$FUNC_HOST/api/ingest/sharepoint" \
  -H "Content-Type: application/json" \
  -d "{\"value\":[{\"subscriptionId\":\"...\",\"changeType\":\"updated\",\"resource\":\"drives/$DRIVE_ID/root\",\"clientState\":\"$BOOKBOT_GRAPH_CLIENT_STATE\"}]}"
```

The trigger will then delta-query the drive itself.

## Success criteria

**App Insights:**

```kusto
traces
| where timestamp > ago(15m)
| where message in ("sharepoint_attachment_ingested",
                    "sharepoint_attachment_blocked",
                    "sharepoint_skipping_unsupported")
| project timestamp, message, customDimensions.filename,
          customDimensions.sha256, customDimensions.reason
```

Expect:

- `sharepoint_attachment_ingested` x2 (cases 1 + 2).
- `sharepoint_attachment_blocked` with `reason=pdf_too_many_pages` for case 3.
- `sharepoint_skipping_unsupported` for `FOLDER-README.txt`.

**Postgres:**

```sql
SELECT document_id, vendor_name, total_amount, status, metadata->>'sharepoint_filename' AS sp_file
FROM ingestion_documents
WHERE source = 'sharepoint' AND created_at > now() - interval '15 minutes';
```

Two rows expected (Canyon Tech, Park City Catering). Case 3 must not appear here -- it stays in the review queue.

**Service Bus review queue:**

```bash
az servicebus queue show -g bookbot-prod \
  --namespace-name bookbot-sbns-kyf5qr --name bookbot-ingest-review \
  --query countDetails
```

`activeMessageCount` should increase by 1 (the page-count rejection).

**QBO sandbox:** Two new Bills.

## Rollback

```bash
# Remove uploaded items from the SharePoint library.
for f in 01-simple.pdf 02-realistic.pdf 03-edge-large-image.pdf FOLDER-README.txt; do
  curl -sS -X DELETE \
    "https://graph.microsoft.com/v1.0/drives/$DRIVE_ID/root:/$FOLDER_PATH/$f" \
    -H "Authorization: Bearer $GRAPH_TOKEN"
done

# Drain the review queue (recreate to wipe).
az servicebus queue delete -g bookbot-prod \
  --namespace-name bookbot-sbns-kyf5qr --name bookbot-ingest-review
az servicebus queue create -g bookbot-prod \
  --namespace-name bookbot-sbns-kyf5qr --name bookbot-ingest-review

# Reset the delta token so the next live test gets a clean walk.
az storage blob delete --account-name bookbotstgkyf5qr \
  --container-name ingest-state \
  --name "sharepoint/$DRIVE_ID.delta-token"
```
