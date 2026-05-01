#!/usr/bin/env bash
# Start the BookBot demo server locally.
# No Azure infrastructure required — all data is hardcoded.
#
# Usage:
#   cd demo && ./run_demo.sh
#   Then open: http://localhost:7072

set -euo pipefail
cd "$(dirname "$0")"

echo ""
echo "=========================================="
echo "  BookBot Demo Server"
echo "  http://localhost:7072"
echo "=========================================="
echo ""

# Try to install FastAPI/uvicorn for a nicer server experience.
# Falls back to Python stdlib if pip fails (e.g., no internet, corp proxy).
pip install fastapi uvicorn httpx --quiet --break-system-packages 2>/dev/null || true

python3 server.py
