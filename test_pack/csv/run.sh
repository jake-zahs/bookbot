#!/usr/bin/env bash
# CSV ingestion smoke test. Same env vars as test_pack/http/run.sh.
set -euo pipefail
HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

echo "[1/3] Simple CSV (multipart, with account_hint form field)"
curl -sS -X POST "$FUNC_HOST/api/ingest/csv?code=$FUNC_KEY" \
  -H "X-Bookbot-Ingest-Token: $SHARED" \
  -F "file=@$HERE/01-simple.csv;type=text/csv" \
  -F "account_hint=Operating Checking - Chase 1234" \
  -F "sender=ap-test@forgepromo.com" \
  | tee /tmp/bookbot-csv-simple.json
echo

echo "[2/3] Realistic CSV (raw text/csv body, BOM + semicolon delimiter + split debit/credit)"
curl -sS -X POST "$FUNC_HOST/api/ingest/csv?code=$FUNC_KEY" \
  -H "X-Bookbot-Ingest-Token: $SHARED" \
  -H "Content-Type: text/csv" \
  -H "X-Bookbot-Filename: 02-realistic.csv" \
  -H "X-Bookbot-Account-Hint: Operating Checking - Chase 1234" \
  -H "X-Bookbot-Sender: ap-test@forgepromo.com" \
  --data-binary "@$HERE/02-realistic.csv" \
  | tee /tmp/bookbot-csv-realistic.json
echo

echo "[3/3] Edge: malformed CSV - expect HTTP 400 with error=csv_missing_date_column"
curl -sS -X POST "$FUNC_HOST/api/ingest/csv?code=$FUNC_KEY" \
  -H "X-Bookbot-Ingest-Token: $SHARED" \
  -H "Content-Type: text/csv" \
  -H "X-Bookbot-Filename: 03-edge-malformed.csv" \
  -H "X-Bookbot-Sender: ap-test@forgepromo.com" \
  --data-binary "@$HERE/03-edge-malformed.csv" \
  -w "\nHTTP %{http_code}\n" \
  | tee /tmp/bookbot-csv-malformed.json
echo
