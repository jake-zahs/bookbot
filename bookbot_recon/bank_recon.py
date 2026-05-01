"""
bookbot_recon/bank_recon.py
Bank statement reconciliation: matches QBO bank transactions to uploaded
bank statement CSV/OFX, auto-records matches, flags unmatched items.

Also exposes run_reconciliation() / ReconciliationSummary for the
orchestrator's DB-level unreconciled-transaction sweep.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from rapidfuzz import fuzz

from bookbot_core.logging import get_logger

logger = get_logger(__name__)

_DATE_TOLERANCE_DAYS = 2
_DESC_SIMILARITY_THRESHOLD = 65   # lower than entity matching — bank descriptions vary


@dataclass
class StatementTransaction:
    transaction_date: date
    description: str
    amount: Decimal
    bank_reference: str | None = None


@dataclass
class MatchResult:
    statement_tx: StatementTransaction
    qbo_tx: dict[str, Any] | None
    matched: bool
    match_score: float = 0.0
    match_reason: str = ""


class BankReconciliationRunner:
    def __init__(self, qbo_client, storage_client) -> None:
        self._qbo = qbo_client
        self._storage = storage_client

    async def run(
        self,
        account_id: str,
        period_start: date,
        period_end: date,
        statement_blob_path: str,
    ) -> dict[str, Any]:
        logger.info(
            "bank_recon_started",
            account_id=account_id,
            period=f"{period_start}:{period_end}",
        )

        # Load statement from Blob
        statement_txs = await self._load_statement(statement_blob_path)

        # Load QBO transactions for period
        qbo_txs = await self._load_qbo_transactions(account_id, period_start, period_end)

        # Match
        results = self._match_transactions(statement_txs, qbo_txs)

        matched = [r for r in results if r.matched]
        unmatched = [r for r in results if not r.matched]

        total_matched = sum(r.statement_tx.amount for r in matched)
        total_unmatched = sum(r.statement_tx.amount for r in unmatched)
        variance = total_unmatched

        logger.info(
            "bank_recon_complete",
            matched=len(matched),
            unmatched=len(unmatched),
            variance=float(variance),
        )

        return {
            "matched_count": len(matched),
            "unmatched_count": len(unmatched),
            "matched_results": matched,
            "unmatched_results": unmatched,
            "variance_amount": float(variance),
            "variance_pct": float(
                abs(variance) / max(abs(total_matched + total_unmatched), Decimal("1")) * 100
            ),
            "period_start": str(period_start),
            "period_end": str(period_end),
        }

    async def _load_statement(self, blob_path: str) -> list[StatementTransaction]:
        """Download CSV from Blob and parse into StatementTransaction list."""
        content = await self._storage.download_blob(blob_path)
        reader = csv.DictReader(io.StringIO(content.decode("utf-8")))
        txs = []
        for row in reader:
            try:
                # Handle common bank CSV column variations
                date_val = self._parse_date(
                    row.get("Date") or row.get("Transaction Date") or row.get("Posted Date", "")
                )
                amount_val = Decimal(str(
                    row.get("Amount") or row.get("Debit") or row.get("Credit", "0")
                ).replace(",", "").replace("$", ""))
                desc = row.get("Description") or row.get("Merchant") or row.get("Memo", "")
                ref = row.get("Reference") or row.get("Check Number")
                txs.append(StatementTransaction(
                    transaction_date=date_val,
                    description=desc.strip(),
                    amount=amount_val,
                    bank_reference=ref,
                ))
            except Exception as exc:
                logger.warning("statement_row_parse_error", error=str(exc), row=dict(row))
        logger.info("statement_loaded", count=len(txs))
        return txs

    async def _load_qbo_transactions(
        self, account_id: str, start: date, end: date
    ) -> list[dict[str, Any]]:
        return await self._qbo.query(
            f"SELECT * FROM Transaction WHERE AccountRef = '{account_id}' "
            f"AND TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 1000"
        )

    def _match_transactions(
        self,
        statement_txs: list[StatementTransaction],
        qbo_txs: list[dict[str, Any]],
    ) -> list[MatchResult]:
        results = []
        used_qbo_ids: set[str] = set()

        for stx in statement_txs:
            best_match = None
            best_score = 0.0

            for qtx in qbo_txs:
                qtx_id = qtx.get("Id", "")
                if qtx_id in used_qbo_ids:
                    continue

                # Amount match (exact)
                qtx_amount = Decimal(str(qtx.get("TotalAmt") or qtx.get("Amount", "0")))
                if abs(stx.amount - qtx_amount) > Decimal("0.01"):
                    continue

                # Date match (within tolerance)
                try:
                    qtx_date = date.fromisoformat(qtx.get("TxnDate", "1900-01-01"))
                except (ValueError, TypeError):
                    continue
                if abs((stx.transaction_date - qtx_date).days) > _DATE_TOLERANCE_DAYS:
                    continue

                # Description similarity
                qtx_desc = qtx.get("PrivateNote") or qtx.get("Memo") or ""
                sim = fuzz.token_sort_ratio(stx.description, qtx_desc)
                if sim > best_score:
                    best_score = float(sim)
                    best_match = qtx

            if best_match and best_score >= _DESC_SIMILARITY_THRESHOLD:
                used_qbo_ids.add(best_match["Id"])
                results.append(MatchResult(
                    statement_tx=stx,
                    qbo_tx=best_match,
                    matched=True,
                    match_score=best_score,
                    match_reason=f"Amount + date + description similarity {best_score:.0f}%",
                ))
            else:
                results.append(MatchResult(
                    statement_tx=stx,
                    qbo_tx=None,
                    matched=False,
                    match_reason="No QBO transaction matched amount + date criteria",
                ))

        return results

    def _parse_date(self, date_str: str) -> date:
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%d/%m/%Y"):
            try:
                from datetime import datetime as dt
                return dt.strptime(date_str.strip(), fmt).date()
            except ValueError:
                continue
        raise ValueError(f"Cannot parse date: {date_str}")


# ── DB-level reconciliation sweep ─────────────────────────────────────────────

@dataclass
class ReconciliationSummary:
    """
    High-level result of a DB-level reconciliation sweep.

    Attributes
    ----------
    matched_count:
        Number of bookbot_transactions rows whose amounts were accounted for
        within the configured tolerance.
    unmatched_count:
        Rows that could not be reconciled.
    total_variance_usd:
        Sum of absolute differences for unmatched rows (USD).
    status:
        "clean"  — all items reconciled within tolerance
        "needs_review" — at least one unmatched item remains
    details:
        Per-vendor/category breakdown list produced by run_reconciliation().
    """

    matched_count: int = 0
    unmatched_count: int = 0
    total_variance_usd: float = 0.0
    status: str = "clean"
    details: list[dict[str, Any]] = field(default_factory=list)


_EMPTY_SUMMARY = ReconciliationSummary()


async def run_reconciliation(pg_conn, settings) -> dict[str, Any]:
    """
    Query the bookbot_transactions table for unreconciled items, group by
    vendor/category, and return a summary dict.

    Parameters
    ----------
    pg_conn:
        An asyncpg Connection (or compatible) already connected to the
        BookBot Postgres database.
    settings:
        BookBot Settings instance.  Uses settings.reconciliation_tolerance_pct
        (default 0.1 %) to decide whether a variance is acceptable.

    Returns
    -------
    dict matching the shape of ReconciliationSummary, always safe to
    deserialise via ReconciliationSummary(**result).  Returns an empty
    summary dict on any DB error so callers never need to handle exceptions.
    """
    tolerance_pct: float = getattr(settings, "reconciliation_tolerance_pct", 0.1)

    try:
        rows = await pg_conn.fetch(
            """
            SELECT
                vendor_hint,
                category,
                COUNT(*)::int          AS tx_count,
                SUM(amount)::float     AS total_amount,
                SUM(reconciled_amount)::float AS reconciled_amount
            FROM bookbot_transactions
            WHERE reconciled = FALSE
            GROUP BY vendor_hint, category
            ORDER BY ABS(SUM(amount)) DESC
            """
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "reconciliation_query_failed",
            error=str(exc),
        )
        return _EMPTY_SUMMARY.__dict__.copy()

    details: list[dict[str, Any]] = []
    matched_count = 0
    unmatched_count = 0
    total_variance = 0.0

    for row in rows:
        tx_total: float = row["total_amount"] or 0.0
        recon_total: float = row["reconciled_amount"] or 0.0
        variance: float = abs(tx_total - recon_total)

        # Compute tolerance band — minimum $0.01 to avoid div-by-zero
        tolerance_usd = max(abs(tx_total) * (tolerance_pct / 100.0), 0.01)

        is_matched = variance <= tolerance_usd
        if is_matched:
            matched_count += int(row["tx_count"])
        else:
            unmatched_count += int(row["tx_count"])
            total_variance += variance

        details.append(
            {
                "vendor_hint": row["vendor_hint"],
                "category": row["category"],
                "tx_count": int(row["tx_count"]),
                "total_amount_usd": round(tx_total, 2),
                "reconciled_amount_usd": round(recon_total, 2),
                "variance_usd": round(variance, 2),
                "within_tolerance": is_matched,
            }
        )

    status = "clean" if unmatched_count == 0 else "needs_review"

    summary = ReconciliationSummary(
        matched_count=matched_count,
        unmatched_count=unmatched_count,
        total_variance_usd=round(total_variance, 2),
        status=status,
        details=details,
    )

    logger.info(
        "reconciliation_sweep_complete",
        matched=matched_count,
        unmatched=unmatched_count,
        variance_usd=summary.total_variance_usd,
        status=status,
        tolerance_pct=tolerance_pct,
    )

    return summary.__dict__.copy()
