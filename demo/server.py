"""
BookBot Demo Server — local API server for stakeholder demos.
Serves hardcoded sample exceptions so no Azure infrastructure is needed.

Tries FastAPI/uvicorn first; falls back to stdlib http.server if not installed.

Usage:
    python server.py            # auto-selects FastAPI or stdlib
    python server.py --stdlib   # force stdlib fallback

Port: 7072  (matches Azure Function App local emulator default)
UI:   http://localhost:7072/
API:  http://localhost:7072/api/exceptions
"""
from __future__ import annotations

import json
import logging
import os
import sys
from copy import deepcopy
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Resolve path to the exception app's index.html
# ---------------------------------------------------------------------------
DEMO_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(DEMO_DIR)
INDEX_HTML = os.path.join(REPO_ROOT, "bookbot_exception_app", "index.html")

PORT = 7072
logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)s  %(message)s")
log = logging.getLogger("bookbot-demo")

# ---------------------------------------------------------------------------
# Load sample data
# ---------------------------------------------------------------------------
sys.path.insert(0, DEMO_DIR)
from sample_exceptions import SAMPLE_EXCEPTIONS  # noqa: E402

# In-memory store — keyed by id; reset each server restart
_exceptions: dict[str, dict] = {e["id"]: deepcopy(e) for e in SAMPLE_EXCEPTIONS}
_resolved_log: list[dict] = []

# ---------------------------------------------------------------------------
# Shared business logic (used by both server backends)
# ---------------------------------------------------------------------------

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, x-functions-key",
}


def _patched_index_html() -> str:
    """
    Read index.html and inject a <script> that sets window.BOOKBOT_EXCEPTION_API
    to point at this local demo server.  The original file is never modified.
    """
    with open(INDEX_HTML, encoding="utf-8") as fh:
        html = fh.read()
    inject = (
        f'<script>window.BOOKBOT_EXCEPTION_API = "http://localhost:{PORT}";</script>\n'
    )
    # Insert just before the closing </head> tag so it runs before the app script.
    html = html.replace("</head>", inject + "</head>", 1)
    return html


def get_exceptions_payload() -> list[dict]:
    """Return all pending exceptions as a list."""
    return [e for e in _exceptions.values() if e.get("resolution") == "pending"]


def resolve_exception(exc_id: str, body: dict) -> tuple[int, dict]:
    """
    Apply a resolution to an exception.
    Returns (http_status_code, response_dict).
    """
    exc = _exceptions.get(exc_id)
    if exc is None:
        return 404, {"error": f"Exception {exc_id!r} not found."}

    resolution = body.get("resolution", "").strip()
    if resolution not in ("approved", "corrected", "rejected"):
        return 400, {"error": "resolution must be one of: approved, corrected, rejected"}

    if resolution == "corrected" and not (body.get("correction_notes") or "").strip():
        return 400, {"error": "correction_notes is required when resolution is 'corrected'"}

    exc["resolution"] = resolution
    exc["resolved_by"] = body.get("resolved_by", "demo@forgepromo.com")
    exc["correction_notes"] = body.get("correction_notes")
    exc["resolved_at"] = datetime.now(timezone.utc).isoformat()

    _resolved_log.append({
        "id": exc_id,
        "resolution": resolution,
        "resolved_by": exc["resolved_by"],
        "resolved_at": exc["resolved_at"],
        "correction_notes": exc["correction_notes"],
    })

    qbo_queued = resolution in ("approved", "corrected")
    log.info(
        "RESOLVED  id=%s  resolution=%s  qbo_queued=%s  by=%s",
        exc_id, resolution, qbo_queued, exc["resolved_by"],
    )

    return 200, {
        "ok": True,
        "exception_id": exc_id,
        "resolution": resolution,
        "qbo_queued": qbo_queued,
        "message": (
            "Bill will be posted to QuickBooks Online." if qbo_queued
            else "Exception rejected and removed from queue."
        ),
    }


# ============================================================================
# ── FastAPI backend ──────────────────────────────────────────────────────────
# ============================================================================

def run_fastapi() -> None:
    try:
        from fastapi import FastAPI, HTTPException, Request
        from fastapi.middleware.cors import CORSMiddleware
        from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
        import uvicorn
    except ImportError as exc:
        log.warning("FastAPI/uvicorn not available (%s) — falling back to stdlib.", exc)
        run_stdlib()
        return

    app = FastAPI(title="BookBot Demo API", version="demo")

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    def health():
        return {"status": "demo_mode", "version": "demo", "port": PORT}

    @app.get("/")
    def root():
        if os.path.exists(INDEX_HTML):
            from fastapi.responses import HTMLResponse
            return HTMLResponse(_patched_index_html(), status_code=200)
        return RedirectResponse(url="/api/exceptions")

    @app.get("/api/exceptions")
    def list_exceptions():
        return get_exceptions_payload()

    @app.post("/api/exceptions/{exception_id}/resolve")
    async def resolve(exception_id: str, request: Request):
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body")
        status, resp = resolve_exception(exception_id, body)
        return JSONResponse(content=resp, status_code=status)

    log.info("BookBot Demo Server starting on http://localhost:%d  (FastAPI)", PORT)
    log.info("Open: http://localhost:%d", PORT)
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")


# ============================================================================
# ── stdlib http.server backend ───────────────────────────────────────────────
# ============================================================================

def run_stdlib() -> None:
    import http.server
    import re
    import traceback
    import urllib.parse

    class BookBotHandler(http.server.BaseHTTPRequestHandler):
        """Minimal HTTP handler — no external deps required."""

        def log_message(self, fmt, *args):  # suppress default access log noise
            log.info("HTTP  %s  %s", self.address_string(), fmt % args)

        # ── CORS pre-flight ──────────────────────────────────────────────────
        def do_OPTIONS(self):
            self._send(204, {}, "")

        # ── GET routing ─────────────────────────────────────────────────────
        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
            if path in ("", "/"):
                self._serve_index()
            elif path == "/health":
                self._json(200, {"status": "demo_mode", "version": "demo", "port": PORT})
            elif path == "/api/exceptions":
                self._json(200, get_exceptions_payload())
            else:
                self._json(404, {"error": "Not found"})

        # ── POST routing ────────────────────────────────────────────────────
        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            m = re.match(r"^/api/exceptions/([^/]+)/resolve$", path)
            if m:
                exc_id = urllib.parse.unquote(m.group(1))
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw)
                except json.JSONDecodeError:
                    self._json(400, {"error": "Invalid JSON"})
                    return
                status, resp = resolve_exception(exc_id, body)
                self._json(status, resp)
            else:
                self._json(404, {"error": "Not found"})

        # ── Helpers ──────────────────────────────────────────────────────────
        def _serve_index(self):
            if os.path.exists(INDEX_HTML):
                data = _patched_index_html().encode("utf-8")
                headers = {**CORS_HEADERS, "Content-Type": "text/html; charset=utf-8"}
                self._send(200, headers, data)
            else:
                self._json(200, {
                    "message": "BookBot Demo API is running",
                    "hint": f"index.html not found at {INDEX_HTML}",
                    "endpoints": {
                        "GET /health": "health check",
                        "GET /api/exceptions": "list pending exceptions",
                        "POST /api/exceptions/{id}/resolve": "resolve an exception",
                    },
                })

        def _json(self, status: int, data):
            body = json.dumps(data, indent=2).encode()
            headers = {**CORS_HEADERS, "Content-Type": "application/json"}
            self._send(status, headers, body)

        def _send(self, status: int, headers: dict, body):
            if isinstance(body, str):
                body = body.encode()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), BookBotHandler)
    log.info("BookBot Demo Server starting on http://localhost:%d  (stdlib)", PORT)
    log.info("Open: http://localhost:%d", PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down.")
        server.shutdown()


# ============================================================================
# ── Entry point ──────────────────────────────────────────────────────────────
# ============================================================================

if __name__ == "__main__":
    force_stdlib = "--stdlib" in sys.argv

    # index.html is served with a patched window.BOOKBOT_EXCEPTION_API so the React
    # app talks to this local demo server instead of Azure.  The original file is
    # never modified — the patch is applied in memory at serve time only.

    if force_stdlib:
        log.info("--stdlib flag detected, skipping FastAPI.")
        run_stdlib()
    else:
        run_fastapi()
