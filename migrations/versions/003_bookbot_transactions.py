"""
Database migration 003 — add bookbot_transactions table

This table backs the DB-level reconciliation sweep in
bookbot_recon/bank_recon.py::run_reconciliation().

It stores the result of every financial transaction that BookBot has
classified and (optionally) written to QBO, so the reconciliation loop
can compare booked amounts against bank statement totals and surface
any variance.

Columns
-------
tx_id            UUID primary key (auto-generated)
task_id          UUID FK-ish reference to the originating tasks row
                 (nullable — pre-existing transactions may not have one)
vendor_hint      Free-text vendor name extracted during classification
category         Expense/income category string (matches QBO account name)
amount           Gross transaction amount (USD, 2 dp)
reconciled_amount Amount already matched to a bank statement line (USD, 2 dp)
                 Starts at 0; updated by the reconciliation sweep.
reconciled       False until the reconciliation sweep marks it clean
source           Originating document type: "invoice", "receipt", "statement"
transaction_date Calendar date of the transaction (from the source document)
created_at       Row insertion timestamp (UTC)

Run with: alembic upgrade head
"""
import sqlalchemy as sa
import sqlalchemy.dialects.postgresql as pg
from alembic import op

revision = "003_bookbot_transactions"
down_revision = "002_exceptions_task_unique"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bookbot_transactions",
        sa.Column(
            "tx_id",
            pg.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("task_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("vendor_hint", sa.String(200), nullable=True),
        sa.Column("category", sa.String(100), nullable=True),
        sa.Column(
            "amount",
            sa.Numeric(15, 2),
            nullable=False,
            server_default=sa.text("0.00"),
        ),
        sa.Column(
            "reconciled_amount",
            sa.Numeric(15, 2),
            nullable=False,
            server_default=sa.text("0.00"),
        ),
        sa.Column(
            "reconciled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("source", sa.String(100), nullable=True),
        sa.Column("transaction_date", sa.Date(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    # Index on task_id for join lookups from the tasks table
    op.create_index(
        "ix_bookbot_transactions_task_id",
        "bookbot_transactions",
        ["task_id"],
    )

    # Index supporting the reconciliation sweep: WHERE reconciled = FALSE
    op.create_index(
        "ix_bookbot_transactions_reconciled",
        "bookbot_transactions",
        ["reconciled"],
        postgresql_where=sa.text("reconciled = FALSE"),
    )

    # Index on transaction_date for period-bounded queries
    op.create_index(
        "ix_bookbot_transactions_transaction_date",
        "bookbot_transactions",
        ["transaction_date"],
    )


def downgrade() -> None:
    op.drop_index("ix_bookbot_transactions_transaction_date", "bookbot_transactions")
    op.drop_index("ix_bookbot_transactions_reconciled", "bookbot_transactions")
    op.drop_index("ix_bookbot_transactions_task_id", "bookbot_transactions")
    op.drop_table("bookbot_transactions")
