"""Add enterprise audit_log, llm_usage tracking, and per-tenant monthly token budgets.

Revision ID: 0003_audit_and_usage
Revises: 0002_postgres_rls
Create Date: 2026-12-15 00:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from ai_sales.db.rls import disable_rls_for_tables, enable_rls_for_tables
from ai_sales.db.types import PK_INT, TZDateTime
from alembic import op

revision = "0003_audit_and_usage"
down_revision = "0002_postgres_rls"
branch_labels = None
depends_on = None

_NEW_TENANT_TABLES = ("audit_log", "llm_usage")


def upgrade() -> None:
    op.add_column(
        "workspace",
        sa.Column("monthly_token_limit", PK_INT, nullable=False, server_default="0"),
    )

    op.create_table(
        "audit_log",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, nullable=False),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("resource", sa.String(120), nullable=False, server_default=""),
        sa.Column("detail", sa.Text, nullable=False, server_default=""),
        sa.Column("ip", sa.String(64), nullable=False, server_default=""),
        sa.Column("request_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("created_at", TZDateTime(), nullable=False),
    )
    op.create_index("ix_audit_log_tenant_id", "audit_log", ["tenant_id", "id"])
    op.create_index("ix_audit_log_action", "audit_log", ["tenant_id", "action"])

    op.create_table(
        "llm_usage",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, nullable=False),
        sa.Column("model", sa.String(160), nullable=False),
        sa.Column("purpose", sa.String(40), nullable=False, server_default="chat"),
        sa.Column("prompt_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Integer, nullable=False, server_default="0"),
        sa.Column("status", sa.String(24), nullable=False, server_default="ok"),
        sa.Column("created_at", TZDateTime(), nullable=False),
    )
    op.create_index("ix_llm_usage_tenant_created", "llm_usage", ["tenant_id", "created_at"])

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in enable_rls_for_tables(_NEW_TENANT_TABLES):
            op.execute(stmt)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in disable_rls_for_tables(_NEW_TENANT_TABLES):
            op.execute(stmt)
    op.drop_table("llm_usage")
    op.drop_table("audit_log")
    op.drop_column("workspace", "monthly_token_limit")
