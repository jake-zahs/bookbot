"""
bookbot_recon
~~~~~~~~~~~~~
Reconciliation helpers for BookBot.

Public API
----------
ReconciliationSummary  — dataclass describing the result of a DB sweep.
run_reconciliation     — async function; queries bookbot_transactions and
                         returns a ReconciliationSummary-shaped dict.
BankReconciliationRunner — CSV/OFX vs QBO matcher (existing).
"""
from bookbot_recon.bank_recon import (
    BankReconciliationRunner,
    MatchResult,
    ReconciliationSummary,
    run_reconciliation,
    StatementTransaction,
)

__all__ = [
    "BankReconciliationRunner",
    "MatchResult",
    "ReconciliationSummary",
    "StatementTransaction",
    "run_reconciliation",
]
