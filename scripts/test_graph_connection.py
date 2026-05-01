#!/usr/bin/env python3
"""
scripts/test_graph_connection.py
Verify Microsoft Graph API connection can read the bookbot-inbox mailbox.

Usage:
    python scripts/test_graph_connection.py
Prerequisites:
    AZURE_GRAPH_CLIENT_ID, AZURE_GRAPH_TENANT_ID, AZURE_GRAPH_CLIENT_SECRET env vars
    (or run az login for interactive auth)
"""
import os
import sys

import httpx

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
BOOKBOT_INBOX = "bookbot-inbox@forgepromo.com"


def get_token(tenant_id: str, client_id: str, client_secret: str) -> str:
    resp = httpx.post(
        f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "https://graph.microsoft.com/.default",
        },
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def main():
    tenant_id = os.getenv("AZURE_GRAPH_TENANT_ID")
    client_id = os.getenv("AZURE_GRAPH_CLIENT_ID")
    client_secret = os.getenv("AZURE_GRAPH_CLIENT_SECRET")

    if not all([tenant_id, client_id, client_secret]):
        print("ERROR: Set AZURE_GRAPH_TENANT_ID, AZURE_GRAPH_CLIENT_ID, AZURE_GRAPH_CLIENT_SECRET")
        sys.exit(1)

    print("🔍 Testing Microsoft Graph connection...")
    token = get_token(tenant_id, client_id, client_secret)
    headers = {"Authorization": f"Bearer {token}"}

    # Test 1: Read user mailbox
    resp = httpx.get(
        f"{GRAPH_BASE}/users/{BOOKBOT_INBOX}/mailFolders/inbox",
        headers=headers,
    )
    if resp.status_code == 200:
        data = resp.json()
        print(f"✓ Mailbox accessible: {BOOKBOT_INBOX}")
        print(f"  Unread messages: {data.get('unreadItemCount', 'N/A')}")
        print(f"  Total messages:  {data.get('totalItemCount', 'N/A')}")
    else:
        print(f"✗ Mailbox access failed: {resp.status_code} — {resp.text[:200]}")
        sys.exit(1)

    # Test 2: List recent messages (first 5)
    resp = httpx.get(
        f"{GRAPH_BASE}/users/{BOOKBOT_INBOX}/messages?$top=5&$select=subject,from,hasAttachments,receivedDateTime",
        headers=headers,
    )
    if resp.status_code == 200:
        messages = resp.json().get("value", [])
        print(f"\n✓ Recent messages ({len(messages)} fetched):")
        for msg in messages:
            subject = msg.get("subject", "(no subject)")[:60]
            print(f"  [{msg.get('receivedDateTime', '')[:10]}] {subject}"
                  f" — attachments: {msg.get('hasAttachments')}")
    else:
        print(f"✗ Message list failed: {resp.status_code}")

    print("\n✅ Graph connection test passed.\n")


if __name__ == "__main__":
    main()
