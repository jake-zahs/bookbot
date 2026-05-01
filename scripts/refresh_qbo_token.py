#!/usr/bin/env python3
"""
scripts/refresh_qbo_token.py

Force-refresh the QBO OAuth refresh token to defeat Intuit's 100-day
"unused refresh token" expiry.

Why this exists
---------------
Intuit's refresh tokens last 100 days from last use. The orchestrator only
hits the Intuit refresh endpoint when there's actual queue work to process —
so during quiet periods the token can silently age out. This script forces a
refresh on a schedule, independent of whether the orchestrator runs.

Run from a machine that:
  * Has Azure CLI logged in to a principal with Key Vault `Get`/`Set`
    rights on `qbo-refresh-token`.
  * Has BookBot installed (`pip install -e .`) so `bookbot_qbo` imports work.
  * Has the standard BOOKBOT_AZURE_KEY_VAULT_URL + QBO_CLIENT_ID/SECRET in
    its environment (or set them on the command line — see below).

Recommended cadence: monthly via Windows Task Scheduler (see
scripts/README_kill_switches.md for the PowerShell registration snippet).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--key-vault-url",
        default=os.environ.get("BOOKBOT_AZURE_KEY_VAULT_URL", ""),
        help="https://<kv>.vault.azure.net/  (defaults to "
        "$BOOKBOT_AZURE_KEY_VAULT_URL).",
    )
    p.add_argument(
        "--client-id",
        default=os.environ.get("QBO_CLIENT_ID", ""),
        help="Intuit OAuth client_id (defaults to $QBO_CLIENT_ID).",
    )
    p.add_argument(
        "--client-secret",
        default=os.environ.get("QBO_CLIENT_SECRET", ""),
        help="Intuit OAuth client_secret (defaults to $QBO_CLIENT_SECRET).",
    )
    p.add_argument(
        "--realm-id",
        default=os.environ.get("QBO_REALM_ID", "0"),
        help="QBO realm/company ID (default 0 — only used for log lines).",
    )
    return p.parse_args()


async def _run(args: argparse.Namespace) -> int:
    if not args.key_vault_url:
        print("ERROR: --key-vault-url (or $BOOKBOT_AZURE_KEY_VAULT_URL) is required",
              file=sys.stderr)
        return 2
    if not args.client_id or not args.client_secret:
        print("ERROR: --client-id and --client-secret are required", file=sys.stderr)
        return 2

    # Imported lazily so --help works without bookbot installed.
    from bookbot_qbo.token_manager import QBOTokenManager  # noqa: WPS433

    mgr = QBOTokenManager(
        key_vault_url=args.key_vault_url,
        qbo_client_id=args.client_id,
        qbo_client_secret=args.client_secret,
        realm_id=args.realm_id,
    )
    try:
        await mgr._refresh()  # noqa: SLF001 — intentional, single-shot use
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: QBO token refresh raised {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1

    print("OK: QBO refresh token rotated and cached.")
    return 0


def main() -> int:
    return asyncio.run(_run(_parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
