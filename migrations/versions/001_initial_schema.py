"""
Database migration 001 — initial schema + pgvector extension.
Run with: alembic upgrade head
"""
import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

# Alembic revision identifiers — required at module level for `alembic upgrade head`
# to discover this script. Originally omitted; added 2026-04-27 when first live
# migration attempt against psql-bookbot-prod failed with "Can't locate revision".
revision = "001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Enable pgvector
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # tasks — lifecycle tracking for every document processed
    op.create_table("tasks",
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("document_type", sa.String(50), nullable=False),
        sa.Column("source", sa.String(100), nullable=False),
        sa.Column("status", sa.String(50), nullable=False, server_default="pending"),
        sa.Column("input_tokens_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("confidence_score", sa.Float(), nullable=True),
        sa.Column("routing_decision", sa.String(20), nullable=True),
        sa.Column("qbo_entity_id", sa.String(100), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("task_id"),
    )
    op.create_index("ix_tasks_document_id", "tasks", ["document_id"])
    op.create_index("ix_tasks_status", "tasks", ["status"])
    op.create_index("ix_tasks_created_at", "tasks", ["created_at"])

    # qbo_writes — immutable audit log (append-only enforced via row security)
    op.create_table("qbo_writes",
        sa.Column("write_id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("entity_type", sa.String(50), nullable=False),
        sa.Column("entity_id", sa.String(100), nullable=True),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("qbo_endpoint", sa.String(200), nullable=False),
        sa.Column("http_method", sa.String(10), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("response_preview", sa.Text(), nullable=True),
        sa.Column("written_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.PrimaryKeyConstraint("write_id"),
    )
    op.execute("ALTER TABLE qbo_writes ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY qbo_writes_insert_only ON qbo_writes
        AS PERMISSIVE FOR INSERT TO bookbot_app
        WITH CHECK (true)
    """)
    op.execute("""
        CREATE POLICY qbo_writes_select ON qbo_writes
        AS PERMISSIVE FOR SELECT TO bookbot_app
        USING (true)
    """)
    op.create_index("ix_qbo_writes_task_id", "qbo_writes", ["task_id"])
    op.create_index("ix_qbo_writes_entity_id", "qbo_writes", ["entity_id"])
    op.create_index("ix_qbo_writes_written_at", "qbo_writes", ["written_at"])

    # exceptions — exception queue state
    op.create_table("exceptions",
        sa.Column("exception_id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("exception_reason", sa.Text(), nullable=False),
        sa.Column("confidence_score", sa.Float(), nullable=True),
        sa.Column("proposed_action", sa.JSON(), nullable=True),
        sa.Column("document_preview", sa.JSON(), nullable=True),
        sa.Column("resolution", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("resolved_by", sa.String(200), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("correction", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.PrimaryKeyConstraint("exception_id"),
    )
    op.create_index("ix_exceptions_task_id", "exceptions", ["task_id"])
    op.create_index("ix_exceptions_resolution", "exceptions", ["resolution"])
    op.create_index("ix_exceptions_created_at", "exceptions", ["created_at"])

    # reconciliation_runs
    op.create_table("reconciliation_runs",
        sa.Column("run_id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("recon_type", sa.String(50), nullable=False),
        sa.Column("account_id", sa.String(100), nullable=True),
        sa.Column("period_start", sa.Date(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True),
        sa.Column("matched_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unmatched_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("variance_amount", sa.Numeric(15, 2), nullable=True),
        sa.Column("variance_pct", sa.Float(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("report_blob_path", sa.String(500), nullable=True),
        sa.Column("run_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("run_id"),
    )

    # memory_embeddings — pgvector store for self-improvement
    op.create_table("memory_embeddings",
        sa.Column("embedding_id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False, unique=True),
        sa.Column("task_description", sa.Text(), nullable=False),
        sa.Column("action_taken", sa.Text(), nullable=False),
        sa.Column("entity_type", sa.String(50), nullable=False),
        sa.Column("embedding", Vector(1536), nullable=True),
        sa.Column("outcome_score", sa.Float(), nullable=False, server_default="0.5"),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("soft_deleted", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.PrimaryKeyConstraint("embedding_id"),
    )
    op.create_index("ix_memory_task_id", "memory_embeddings", ["task_id"], unique=True)
    op.create_index(
        "ix_memory_embedding_cosine",
        "memory_embeddings",
        ["embedding"],
        postgresql_using="ivfflat",
        postgresql_with={"lists": "100"},
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )


def downgrade() -> None:
    op.drop_table("memory_embeddings")
    op.drop_table("reconciliation_runs")
    op.drop_table("exceptions")
    op.drop_table("qbo_writes")
    op.drop_table("tasks")
    op.execute("DROP EXTENSION IF EXISTS vector")
