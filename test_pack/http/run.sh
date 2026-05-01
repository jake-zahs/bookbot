#!/usr/bin/env bash
# HTTP ingestion smoke test - run after `az login` and exporting:
#   FUNC_HOST=https://bookbot-fn-<suffix>.azurewebsites.net
#   FUNC_KEY=$(az keyvault secret show --vault-name bookbot-kv-<suffix> \
#               --name bookbot-http-ingest-key --query value -o tsv)
#   SHARED=$(az keyvault secret show --vault-name bookbot-kv-<suffix> \
#               --name bookbot-http-ingest-shared-secret --query value -o tsv)
set -euo pipefail
HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

echo "[1/3] Simple invoice (multipart/form-data)"
curl -sS -X POST "$FUNC_HOST/api/ingest/http?code=$FUNC_KEY" \
  -H "X-Bookbot-Ingest-Token: $SHARED" \
  -F "file=@$HERE/01-simple-invoice.pdf;type=application/pdf" \
  -F "sender=ap-test@forgepromo.com" \
  -F "subject=Acme April invoice" \
  | tee /tmp/bookbot-http-simple.json
echo

echo "[2/3] Realistic invoice (raw binary body)"
curl -sS -X POST "$FUNC_HOST/api/ingest/http?code=$FUNC_KEY" \
  -H "X-Bookbot-Ingest-Token: $SHARED" \
  -H "Content-Type: application/pdf" \
  -H "X-Bookbot-Filename: 02-realistic-invoice.pdf" \
  -H "X-Bookbot-Sender: ap-test@forgepromo.com" \
  -H "X-Bookbot-Subject: MW Print April invoice" \
  --data-binary "@$HERE/02-realistic-invoice.pdf" \
  | tee /tmp/bookbot-http-realistic.json
echo

echo "[3/3] Edge: duplicate of #1 - should return outcome=duplicate"
curl -sS -X POST "$FUNC_HOST/api/ingest/http?code=$FUNC_KEY" \
  -H "X-Bookbot-Ingest-Token: $SHARED" \
  -F "file=@$HERE/03-edge-duplicate.pdf;type=application/pdf" \
  -F "sender=ap-test@forgepromo.com" \
  | tee /tmp/bookbot-http-duplicate.json
echo
