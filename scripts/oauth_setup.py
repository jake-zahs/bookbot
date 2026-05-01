#!/usr/bin/env python3
"""
scripts/oauth_setup.py
QBO OAuth 2.0 Authorization Code flow.
Captures the refresh token and stores it in Azure Key Vault.

Usage:
    python scripts/oauth_setup.py --env dev
    python scripts/oauth_setup.py --env prod

Prerequisites:
    - AZURE_KEY_VAULT_URL env var set (or pass --key-vault-url)
    - QBO_CLIENT_ID and QBO_CLIENT_SECRET env vars set
    - Azure CLI logged in (az login) for Managed Identity fallback
"""
import argparse
import http.server
import os
import secrets
import threading
import urllib.parse
import webbrowser
from urllib.parse import urlencode

import httpx
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

INTUIT_AUTH_URL = "https://appcenter.intuit.com/connect/oauth2"
INTUIT_TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
REDIRECT_URI = "http://localhost:8765/callback"
SCOPES = "com.intuit.quickbooks.accounting"

_auth_code: str | None = None
_realm_id: str | None = None
_server_done = threading.Event()


class CallbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        global _auth_code, _realm_id
        parsed = urllib.parse.urlparse(self.path)
        params = dict(urllib.parse.parse_qsl(parsed.query))
        _auth_code = params.get("code")
        _realm_id = params.get("realmId")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"""
        <html><body style="font-family:sans-serif;padding:40px;text-align:center">
        <h2 style="color:#1F4E79">&#10003; Authorization Successful</h2>
        <p>BookBot has been authorized. You can close this window.</p>
        </body></html>""")
        _server_done.set()

    def log_message(self, *args):
        pass   # suppress server logs


def main():
    parser = argparse.ArgumentParser(description="QBO OAuth 2.0 setup")
    parser.add_argument("--env", choices=["dev", "staging", "prod"], default="dev")
    parser.add_argument("--key-vault-url", default=os.getenv("AZURE_KEY_VAULT_URL"))
    parser.add_argument("--client-id", default=os.getenv("QBO_CLIENT_ID"))
    parser.add_argument("--client-secret", default=os.getenv("QBO_CLIENT_SECRET"))
    args = parser.parse_args()

    if not args.key_vault_url:
        raise SystemExit("ERROR: --key-vault-url or AZURE_KEY_VAULT_URL required")
    if not args.client_id or not args.client_secret:
        raise SystemExit("ERROR: QBO_CLIENT_ID and QBO_CLIENT_SECRET required")

    state = secrets.token_urlsafe(16)

    # Build authorization URL
    auth_params = {
        "client_id": args.client_id,
        "response_type": "code",
        "scope": SCOPES,
        "redirect_uri": REDIRECT_URI,
        "state": state,
    }
    auth_url = f"{INTUIT_AUTH_URL}?{urlencode(auth_params)}"

    # Start local callback server
    server = http.server.HTTPServer(("localhost", 8765), CallbackHandler)
    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()

    print(f"\n🔐 BookBot QBO OAuth Setup ({args.env})")
    print("=" * 50)
    print("Opening browser for Intuit authorization...")
    print(f"\nIf the browser doesn't open, visit:\n{auth_url}\n")
    webbrowser.open(auth_url)

    _server_done.wait(timeout=120)
    server.shutdown()

    if not _auth_code:
        raise SystemExit("ERROR: No authorization code received. Timed out after 120s.")

    print(f"✓ Authorization code received. Realm ID: {_realm_id}")
    print("Exchanging for tokens...")

    # Exchange code for tokens
    resp = httpx.post(
        INTUIT_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": _auth_code,
            "redirect_uri": REDIRECT_URI,
        },
        auth=(args.client_id, args.client_secret),
        headers={"Accept": "application/json"},
    )
    resp.raise_for_status()
    tokens = resp.json()

    refresh_token = tokens["refresh_token"]
    print(f"✓ Tokens received. Access token expires in {tokens.get('expires_in', 3600)}s")

    # Store in Azure Key Vault
    credential = DefaultAzureCredential()
    kv_client = SecretClient(vault_url=args.key_vault_url, credential=credential)

    kv_client.set_secret("qbo-refresh-token", refresh_token)
    print(f"✓ Refresh token stored in Key Vault: {args.key_vault_url}")

    if args.client_id:
        kv_client.set_secret("qbo-client-id", args.client_id)
    if args.client_secret:
        kv_client.set_secret("qbo-client-secret", args.client_secret)
    if _realm_id:
        kv_client.set_secret("qbo-realm-id", _realm_id)

    print(f"""
✅ QBO OAuth Setup Complete ({args.env})
Secrets stored in Key Vault:
  - qbo-refresh-token  ✓
  - qbo-client-id      ✓
  - qbo-client-secret  ✓
  - qbo-realm-id       {_realm_id}

Next step: Run the connection test:
  python scripts/test_qbo_connection.py --env {args.env}
""")


if __name__ == "__main__":
    main()
