"""Durable webhook delivery queue with bounded retries.

Revision ID: 0005_webhook_delivery_queue
Revises: 0004_enterprise_integrations
Create Date: 2026-12-15 00:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from ai_sales.db.rls import disable_rls_for_tables, enable_rls_for_tables
from ai_sales.db.types import PK_INT, TZDateTime
from alembic import op

revision = "0005_webhook_delivery_queue"
down_revision = "0004_enterprise_integrations"
branch_labels = None
depends_on = None

_QUEUE_TABLES = ("webhook_delivery",)


def upgrade() -> None:
    op.create_table(
        "webhook_delivery",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column(
            "endpoint_id", PK_INT, sa.ForeignKey("webhook_endpoint.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default="5"),
        sa.Column("next_attempt_at", TZDateTime(), nullable=False),
        sa.Column("last_status", sa.Integer, nullable=True),
        sa.Column("last_error", sa.String(255), nullable=False, server_default=""),
        sa.Column("created_at", TZDateTime(), nullable=False),
        sa.Column("updated_at", TZDateTime(), nullable=False),
    )
    op.create_index("ix_webhook_delivery_due", "webhook_delivery", ["status", "next_attempt_at"])
    op.create_index("ix_webhook_delivery_tenant", "webhook_delivery", ["tenant_id", "id"])

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in enable_rls_for_tables(_QUEUE_TABLES):
            op.execute(stmt)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in disable_rls_for_tables(_QUEUE_TABLES):
            op.execute(stmt)
    op.drop_index("ix_webhook_delivery_tenant", table_name="webhook_delivery")
    op.drop_index("ix_webhook_delivery_due", table_name="webhook_delivery")
    op.drop_table("webhook_delivery")
