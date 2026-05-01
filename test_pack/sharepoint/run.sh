#!/usr/bin/env bash
# SharePoint ingestion smoke test.
#
# We cannot invoke the change-notification endpoint directly; instead drop
# files into the watched library via the Graph upload API. The drive change
# subscription will fire the Azure Function within ~1 minute.
#
# Required env vars:
#   GRAPH_TOKEN      delegated or app-only token with Files.ReadWrite.All
#   DRIVE_ID         Drive ID for the watched library (Teams/SharePoint)
#   FOLDER_PATH      relative folder, e.g. "Shared Documents/Inbox"
set -euo pipefail
HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

upload () {
  local local_path="$1"; local remote_name="$2"
  local size; size=$(wc -c <"$local_path")
  if [ "$size" -lt 4194304 ]; then
    curl -sS -X PUT \
      "https://graph.microsoft.com/v1.0/drives/$DRIVE_ID/root:/$FOLDER_PATH/$remote_name:/content" \
      -H "Authorization: Bearer $GRAPH_TOKEN" \
      -H "Content-Type: application/pdf" \
      --data-binary "@$local_path" >/dev/null
  else
    echo "Use upload session for large files: $local_path" >&2
    return 1
  fi
  echo "uploaded $remote_name"
}

echo "[1/3] Simple invoice PDF"
upload "$HERE/01-simple.pdf"     "01-simple.pdf"

echo "[2/3] Realistic invoice PDF"
upload "$HERE/02-realistic.pdf"  "02-realistic.pdf"

echo "[3/3] Edge: 60-page PDF (expect routed to ingest-review queue with reason=pdf_too_many_pages)"
upload "$HERE/03-edge-large-image.pdf" "03-edge-large-image.pdf"

echo
echo "Wait ~60s for the drive subscription to fire the Function, then check App Insights."
