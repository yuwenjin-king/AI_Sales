"""Iteration 3: outbound email controls, atomic daily quotas, kill-switch flags, and worker heartbeats."""

import sqlalchemy as sa
from ai_sales.db.rls import disable_rls_for_tables, enable_rls_for_tables
from ai_sales.db.types import PK_INT, TZDateTime
from alembic import op

revision = "0010_outbound_monitoring"
down_revision = "0009_feedback_review"
branch_labels = None
depends_on = None

_TENANT_TABLES = ("outbound_policy", "outbound_quota")


def upgrade() -> None:
    op.create_table(
        "outbound_policy",
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), primary_key=True),
        sa.Column("daily_limit", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("whitelist", sa.Text(), nullable=False, server_default=""),
        sa.Column("whitelist_enforced", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("emergency_paused", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pause_reason", sa.String(200), nullable=False, server_default=""),
        sa.Column("updated_at", TZDateTime(), nullable=True),
        sa.Column("updated_by", sa.String(255), nullable=False, server_default=""),
        sa.CheckConstraint("daily_limit BETWEEN 0 AND 10000", name="ck_outbound_daily_limit"),
    )
    op.create_table(
        "outbound_quota",
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), primary_key=True),
        sa.Column("day", sa.String(10), primary_key=True),
        sa.Column("reserved_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", TZDateTime(), nullable=False),
        sa.CheckConstraint("reserved_count >= 0", name="ck_outbound_quota_nonneg"),
    )
    op.create_table(
        "system_flag",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False, server_default=""),
        sa.Column("reason", sa.String(200), nullable=False, server_default=""),
        sa.Column("updated_at", TZDateTime(), nullable=False),
        sa.Column("updated_by", sa.String(255), nullable=False, server_default=""),
    )
    op.create_table(
        "worker_heartbeat",
        sa.Column("worker_id", sa.String(80), primary_key=True),
        sa.Column("last_seen_at", TZDateTime(), nullable=False),
        sa.Column("last_tick_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processed_emails", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processed_webhooks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(32), nullable=False, server_default="ok"),
        sa.Column("detail", sa.String(200), nullable=False, server_default=""),
    )
    if op.get_bind().dialect.name == "postgresql":
        for stmt in enable_rls_for_tables(_TENANT_TABLES):
            op.execute(sa.text(stmt))


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for stmt in disable_rls_for_tables(_TENANT_TABLES):
            op.execute(sa.text(stmt))
    op.drop_table("worker_heartbeat")
    op.drop_table("system_flag")
    op.drop_table("outbound_quota")
    op.drop_table("outbound_policy")
