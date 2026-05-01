"""
Database migration 002 — add UNIQUE constraint on exceptions.task_id
and a correction_notes text column for the exception API.

The exception_store.py upsert relies on uniqueness by task_id to guarantee
idempotency across Service Bus re-deliveries.  Without the constraint, a SB
retry after a transient DB error would insert a duplicate row.

Run with: alembic upgrade head
"""
import sqlalchemy as sa
from alembic import op

revision = "002_exceptions_task_unique"
down_revision = "001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Make task_id unique so the exception store can rely on it for idempotency.
    op.create_unique_constraint(
        "uq_exceptions_task_id",
        "exceptions",
        ["task_id"],
    )

    # Add a customer field to document_preview is stored in JSON, but add a
    # dedicated correction_notes text column for human-readable notes that
    # are easy to query without JSON operators.
    op.add_column(
        "exceptions",
        sa.Column("correction_notes", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("exceptions", "correction_notes")
    op.drop_constraint("uq_exceptions_task_id", "exceptions", type_="unique")
