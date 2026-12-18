"""Iteration-1 enterprise hardening: approval binding, durable outbound events,
LLM call-id idempotency, and audit TRUNCATE immutability.

Revision ID: 0007_iteration1_hardening
Revises: 0006_audit_immutability
Create Date: 2026-12-18 00:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from ai_sales.db.rls import disable_rls_for_tables, enable_rls_for_tables
from ai_sales.db.types import PK_INT, TZDateTime
from alembic import op

revision = "0007_iteration1_hardening"
down_revision = "0006_audit_immutability"
branch_labels = None
depends_on = None

_NEW_TENANT_TABLES = ("webhook_attempt",)


def upgrade() -> None:
    bind = op.get_bind()

    # --- Versioned approval / message binding (A2/A3) ---------------------
    op.add_column("message", sa.Column("customer_id", PK_INT, nullable=True))
    op.add_column("message", sa.Column("approver_id", PK_INT, nullable=True))
    op.add_column(
        "message", sa.Column("channel", sa.String(16), nullable=False, server_default="email")
    )
    op.add_column(
        "message", sa.Column("sender", sa.String(255), nullable=False, server_default="")
    )
    op.add_column(
        "message",
        sa.Column("sender_config_revision", sa.Integer, nullable=False, server_default="1"),
    )
    op.add_column(
        "message", sa.Column("subject_digest", sa.String(64), nullable=False, server_default="")
    )
    op.add_column(
        "message", sa.Column("body_digest", sa.String(64), nullable=False, server_default="")
    )
    op.add_column(
        "message", sa.Column("content_digest", sa.String(64), nullable=False, server_default="")
    )
    op.add_column("message", sa.Column("invalidated_at", TZDateTime(), nullable=True))
    op.add_column(
        "message",
        sa.Column("invalidation_reason", sa.String(120), nullable=False, server_default=""),
    )
    # SQLite cannot ALTER TABLE ADD CONSTRAINT; a unique index is equivalent
    # and also enforces the approval-version invariant on PostgreSQL.
    op.create_index(
        "uq_message_task_version",
        "message",
        ["tenant_id", "task_id", "version"],
        unique=True,
    )
    # Backfill tenant-bound customer linkage for pre-existing approvals.
    op.execute(
        "UPDATE message SET customer_id = "
        "(SELECT task.customer_id FROM task WHERE task.id = message.task_id) "
        "WHERE customer_id IS NULL"
    )

    # --- Delivery snapshot binding (A2/A4) --------------------------------
    op.add_column("delivery", sa.Column("approval_id", sa.Integer, nullable=True))
    op.add_column("delivery", sa.Column("approval_version", sa.Integer, nullable=True))
    op.add_column(
        "delivery", sa.Column("recipient", sa.String(255), nullable=False, server_default="")
    )
    op.add_column(
        "delivery", sa.Column("channel", sa.String(16), nullable=False, server_default="email")
    )
    op.add_column(
        "delivery", sa.Column("content_digest", sa.String(64), nullable=False, server_default="")
    )
    op.add_column("delivery", sa.Column("sender_config_version", sa.Integer, nullable=True))
    # Backfill recipient/content snapshot from the linked approval when present.
    op.execute(
        "UPDATE delivery SET recipient = COALESCE(("
        "SELECT message.recipient FROM message WHERE message.task_id = delivery.task_id), ''), "
        "content_digest = COALESCE(("
        "SELECT message.content_digest FROM message WHERE message.task_id = delivery.task_id), ''), "
        "approval_id = (SELECT message.id FROM message WHERE message.task_id = delivery.task_id), "
        "approval_version = (SELECT message.version FROM message WHERE message.task_id = delivery.task_id) "
        "WHERE approval_id IS NULL"
    )

    # --- LLM usage call-id idempotency (A5) -------------------------------
    op.add_column("llm_usage", sa.Column("call_id", sa.String(96), nullable=True))
    op.create_index(
        "uq_llm_usage_tenant_call_id",
        "llm_usage",
        ["tenant_id", "call_id"],
        unique=True,
        sqlite_where=sa.text("call_id IS NOT NULL"),
        postgresql_where=sa.text("call_id IS NOT NULL"),
    )

    # --- Durable outbound webhook event / attempt ids (A3) ----------------
    op.add_column(
        "webhook_delivery",
        sa.Column("event_id", sa.String(64), nullable=False, server_default=""),
    )
    op.add_column(
        "webhook_delivery",
        sa.Column("last_attempt_id", sa.String(64), nullable=False, server_default=""),
    )
    op.execute(
        "UPDATE webhook_delivery SET event_id = 'legacy-' || id WHERE event_id = ''"
    )
    op.create_index(
        "ix_webhook_delivery_event_id", "webhook_delivery", ["tenant_id", "event_id"]
    )

    op.create_table(
        "webhook_attempt",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column(
            "delivery_id",
            PK_INT,
            sa.ForeignKey("webhook_delivery.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("attempt_id", sa.String(64), nullable=False, unique=True),
        sa.Column("status_code", sa.Integer, nullable=True),
        sa.Column("error", sa.String(255), nullable=False, server_default=""),
        sa.Column("attempted_at", TZDateTime(), nullable=False),
    )
    op.create_index(
        "ix_webhook_attempt_delivery",
        "webhook_attempt",
        ["tenant_id", "delivery_id", "id"],
    )

    if bind.dialect.name == "postgresql":
        for stmt in enable_rls_for_tables(_NEW_TENANT_TABLES):
            op.execute(stmt)
        # TRUNCATE bypasses row-level UPDATE/DELETE triggers; block it explicitly.
        op.execute(
            """
            CREATE OR REPLACE FUNCTION audit_log_no_truncate() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'audit_log is append-only; TRUNCATE is prohibited';
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute("DROP TRIGGER IF EXISTS trg_audit_log_no_truncate ON audit_log")
        op.execute(
            "CREATE TRIGGER trg_audit_log_no_truncate BEFORE TRUNCATE ON audit_log "
            "FOR EACH STATEMENT EXECUTE FUNCTION audit_log_no_truncate()"
        )
    else:
        # SQLite has no TRUNCATE statement; guard against DELETE via trigger already
        # installed by 0006. Add an UPDATE/DELETE guard if an upgraded DB lacks it.
        op.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update
            BEFORE UPDATE ON audit_log
            BEGIN
                SELECT RAISE(ABORT, 'audit_log is append-only');
            END;
            """
        )
        op.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete
            BEFORE DELETE ON audit_log
            BEGIN
                SELECT RAISE(ABORT, 'audit_log is append-only');
            END;
            """
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_audit_log_no_truncate ON audit_log")
        op.execute("DROP FUNCTION IF EXISTS audit_log_no_truncate()")
        for stmt in disable_rls_for_tables(_NEW_TENANT_TABLES):
            op.execute(stmt)

    op.drop_index("ix_webhook_attempt_delivery", table_name="webhook_attempt")
    op.drop_table("webhook_attempt")
    op.drop_index("ix_webhook_delivery_event_id", table_name="webhook_delivery")
    op.drop_column("webhook_delivery", "last_attempt_id")
    op.drop_column("webhook_delivery", "event_id")

    op.drop_index("uq_llm_usage_tenant_call_id", table_name="llm_usage")
    op.drop_column("llm_usage", "call_id")

    op.drop_column("delivery", "sender_config_version")
    op.drop_column("delivery", "content_digest")
    op.drop_column("delivery", "channel")
    op.drop_column("delivery", "recipient")
    op.drop_column("delivery", "approval_version")
    op.drop_column("delivery", "approval_id")

    op.drop_index("uq_message_task_version", table_name="message")
    op.drop_column("message", "invalidation_reason")
    op.drop_column("message", "invalidated_at")
    op.drop_column("message", "content_digest")
    op.drop_column("message", "body_digest")
    op.drop_column("message", "subject_digest")
    op.drop_column("message", "sender_config_revision")
    op.drop_column("message", "sender")
    op.drop_column("message", "channel")
    op.drop_column("message", "approver_id")
    op.drop_column("message", "customer_id")
