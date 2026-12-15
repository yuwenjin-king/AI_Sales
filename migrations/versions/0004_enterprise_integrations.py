"""Add tenant API tokens (Bearer auth) and outbound event webhooks.

Revision ID: 0004_enterprise_integrations
Revises: 0003_audit_and_usage
Create Date: 2026-12-15 01:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from ai_sales.db.rls import disable_rls_for_tables, enable_rls_for_tables
from ai_sales.db.types import PK_INT, TZDateTime
from alembic import op

revision = "0004_enterprise_integrations"
down_revision = "0003_audit_and_usage"
branch_labels = None
depends_on = None

_NEW_TENANT_TABLES = ("api_token", "webhook_endpoint")


def upgrade() -> None:
    op.create_table(
        "api_token",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("member_id", PK_INT, sa.ForeignKey("member.id"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("prefix", sa.String(16), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("scopes", sa.String(200), nullable=False, server_default="read,write"),
        sa.Column("last_used_at", TZDateTime(), nullable=True),
        sa.Column("revoked_at", TZDateTime(), nullable=True),
        sa.Column("created_at", TZDateTime(), nullable=False),
    )
    op.create_index("ix_api_token_tenant", "api_token", ["tenant_id", "id"])

    op.create_table(
        "webhook_endpoint",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("url", sa.String(512), nullable=False),
        sa.Column("events", sa.String(255), nullable=False),
        sa.Column("secret_hash", sa.String(64), nullable=False),
        sa.Column("signing_secret", sa.Text, nullable=False),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="1"),
        sa.Column("last_status", sa.Integer, nullable=True),
        sa.Column("last_error", sa.String(255), nullable=False, server_default=""),
        sa.Column("created_at", TZDateTime(), nullable=False),
    )
    op.create_index("ix_webhook_tenant", "webhook_endpoint", ["tenant_id", "id"])

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in enable_rls_for_tables(_NEW_TENANT_TABLES):
            op.execute(stmt)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in disable_rls_for_tables(_NEW_TENANT_TABLES):
            op.execute(stmt)
    op.drop_table("webhook_endpoint")
    op.drop_table("api_token")
