"""Initial versioned schema with TIMESTAMPTZ, tenant timezone, compliance tables, and indexes.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-14 00:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from ai_sales.db.tables import workspace
from ai_sales.db.types import PK_INT, TZDateTime
from alembic import op
from sqlalchemy import text

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workspace",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("agent", sa.String(60), nullable=False, server_default="销售跟进专员"),
        sa.Column("tone", sa.String(20), nullable=False, server_default="专业"),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="1"),
        sa.Column("model", sa.String(160), nullable=False, server_default=""),
        sa.Column("revision", sa.Integer, nullable=False, server_default="1"),
        sa.Column("timezone", sa.String(64), nullable=False, server_default="Asia/Shanghai"),
    )

    op.create_table(
        "member",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("email", sa.String(255), nullable=False, unique=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("password_hash", sa.Text, nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("team", sa.String(80), nullable=False),
        sa.Column("active", sa.Integer, nullable=False, server_default="1"),
        sa.Column("epoch", sa.Integer, nullable=False, server_default="1"),
        sa.CheckConstraint("role IN ('admin','sales','manager')", name="ck_member_role"),
    )
    op.create_index("ix_member_tenant_active", "member", ["tenant_id", "active"])

    op.create_table(
        "operator",
        sa.Column("member_id", PK_INT, sa.ForeignKey("member.id"), primary_key=True),
    )

    op.create_table(
        "customer",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("owner", sa.String(255), nullable=False),
        sa.Column("company", sa.String(200), nullable=False),
        sa.Column("contact", sa.String(120), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("due", sa.String(10), nullable=True),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("blocked", sa.Integer, nullable=False, server_default="0"),
        sa.UniqueConstraint("tenant_id", "email", name="uq_customer_tenant_email"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_customer_tenant_id"),
    )
    op.create_index("ix_customer_tenant_owner_due", "customer", ["tenant_id", "owner", "due"])

    op.create_table(
        "task",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, nullable=False),
        sa.Column("customer_id", PK_INT, nullable=False),
        sa.Column("subject", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("state", sa.String(20), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "customer_id"],
            ["customer.tenant_id", "customer.id"],
            name="fk_task_customer",
        ),
        sa.UniqueConstraint("tenant_id", "id", name="uq_task_tenant_id"),
        sa.CheckConstraint("state IN ('pending','cancelled','simulated','approved')", name="ck_task_state"),
    )
    op.create_index(
        "one_pending",
        "task",
        ["tenant_id", "customer_id"],
        unique=True,
        sqlite_where=text("state = 'pending'"),
        postgresql_where=text("state = 'pending'"),
    )
    op.create_index("ix_task_tenant_state", "task", ["tenant_id", "state"])

    op.create_table(
        "message",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, nullable=False),
        sa.Column("task_id", PK_INT, nullable=False, unique=True),
        sa.Column("approver", sa.String(255), nullable=False),
        sa.Column("recipient", sa.String(255), nullable=False),
        sa.Column("subject", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("approved_at", TZDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            ["task.tenant_id", "task.id"],
            name="fk_message_task",
        ),
    )
    op.create_index("ix_message_tenant_approver_id", "message", ["tenant_id", "approver", "id"])
    op.create_index("ix_message_tenant_approved_at", "message", ["tenant_id", "approved_at"])

    op.create_table(
        "insight",
        sa.Column("task_id", PK_INT, sa.ForeignKey("task.id"), primary_key=True),
        sa.Column("source", sa.String(160), nullable=False),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("recommendation", sa.Text, nullable=False),
    )

    op.create_table(
        "flow",
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), primary_key=True),
        sa.Column("scheduled", sa.Integer, nullable=False, server_default="0"),
        sa.Column("at_time", sa.String(5), nullable=False, server_default="09:00"),
        sa.Column("gap", sa.Integer, nullable=False, server_default="7"),
        sa.Column("live", sa.Integer, nullable=False, server_default="0"),
        sa.CheckConstraint("gap BETWEEN 1 AND 90", name="ck_flow_gap"),
    )

    op.create_table(
        "run",
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), primary_key=True),
        sa.Column("day", sa.String(10), primary_key=True),
        sa.Column("started", sa.String(16), nullable=True),
        sa.Column("created", sa.Integer, nullable=True),
    )

    op.create_table(
        "article",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("keyword", sa.String(60), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("published", sa.Integer, nullable=False, server_default="0"),
    )
    op.create_index("ix_article_tenant_published", "article", ["tenant_id", "published"])

    op.create_table(
        "citation",
        sa.Column("task_id", PK_INT, sa.ForeignKey("task.id"), primary_key=True),
        sa.Column("article_id", PK_INT, sa.ForeignKey("article.id"), nullable=True),
    )

    op.create_table(
        "delivery",
        sa.Column("task_id", PK_INT, sa.ForeignKey("task.id"), primary_key=True),
        sa.Column("sender", sa.String(255), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("revision", sa.Integer, nullable=True),
        sa.Column("epoch", sa.Integer, nullable=True),
        sa.Column("gap", sa.Integer, nullable=True),
        sa.Column("updated", TZDateTime(), nullable=False),
        sa.Column("reference", sa.String(255), nullable=False, unique=True),
        sa.Column("resolution", sa.Text, nullable=True),
    )
    op.create_index("delivery_status", "delivery", ["status"])
    op.create_index("ix_delivery_status_updated", "delivery", ["status", "updated"])

    op.create_table(
        "pipeline",
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), primary_key=True),
        sa.Column("nodes", sa.String(120), nullable=False),
        sa.Column("extra", sa.Text, nullable=False),
    )

    op.create_table(
        "specialist",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("keyword", sa.String(60), nullable=False),
        sa.Column("tone", sa.String(20), nullable=False),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="1"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_specialist_tenant_name"),
    )
    op.execute("CREATE UNIQUE INDEX specialist_keyword ON specialist (tenant_id, lower(keyword))")

    op.create_table(
        "assignment",
        sa.Column("task_id", PK_INT, sa.ForeignKey("task.id"), primary_key=True),
        sa.Column("agent_name", sa.String(80), nullable=False),
        sa.Column("specialist_id", PK_INT, sa.ForeignKey("specialist.id"), nullable=True),
    )

    op.create_table(
        "subscription",
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), primary_key=True),
        sa.Column("plan", sa.String(40), nullable=False),
        sa.Column("seats", sa.Integer, nullable=False),
        sa.Column("paused", sa.Integer, nullable=False, server_default="0"),
        sa.CheckConstraint("seats > 0", name="ck_subscription_seats"),
    )

    op.create_table(
        "operation",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=True),
        sa.Column("operator_id", PK_INT, sa.ForeignKey("member.id"), nullable=True),
        sa.Column("changed_at", TZDateTime(), nullable=False),
        sa.Column("previous", sa.Text, nullable=False),
        sa.Column("current", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
    )

    op.create_table(
        "portrait",
        sa.Column("tenant_id", PK_INT, nullable=False),
        sa.Column("customer_id", PK_INT, primary_key=True),
        sa.Column("industry", sa.String(80), nullable=False),
        sa.Column("scale", sa.String(80), nullable=False),
        sa.Column("needs", sa.Text, nullable=False),
        sa.Column("obstacle", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "customer_id"],
            ["customer.tenant_id", "customer.id"],
            name="fk_portrait_customer",
        ),
    )

    op.create_table(
        "deal",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, nullable=False),
        sa.Column("customer_id", PK_INT, nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("cents", PK_INT, nullable=False),
        sa.Column("expected", sa.String(10), nullable=False),
        sa.Column("stage", sa.Integer, nullable=False, server_default="0"),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created", TZDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "customer_id"],
            ["customer.tenant_id", "customer.id"],
            name="fk_deal_customer",
        ),
        sa.CheckConstraint("cents >= 0", name="ck_deal_cents"),
        sa.CheckConstraint("stage BETWEEN 0 AND 5", name="ck_deal_stage"),
    )
    op.create_index(
        "one_open_deal",
        "deal",
        ["customer_id"],
        unique=True,
        sqlite_where=text("stage < 4"),
        postgresql_where=text("stage < 4"),
    )
    op.create_index("deal_scope", "deal", ["tenant_id", "customer_id", "id"])

    op.create_table(
        "milestone",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("deal_id", PK_INT, sa.ForeignKey("deal.id"), nullable=False),
        sa.Column("stage", sa.Integer, nullable=False),
        sa.Column("cents", PK_INT, nullable=False),
        sa.Column("expected", sa.String(10), nullable=False),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("stamp", TZDateTime(), nullable=False),
        sa.Column("note", sa.Text, nullable=False),
    )
    op.create_index("deal_history", "milestone", ["deal_id", "id"])

    op.create_table(
        "bill",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("period", sa.String(7), nullable=False),
        sa.Column("plan", sa.String(40), nullable=False),
        sa.Column("seats", sa.Integer, nullable=False),
        sa.Column("price", PK_INT, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("issued", TZDateTime(), nullable=False),
        sa.Column("issuer", PK_INT, sa.ForeignKey("member.id"), nullable=False),
        sa.Column("updated", TZDateTime(), nullable=True),
        sa.Column("operator_id", PK_INT, sa.ForeignKey("member.id"), nullable=True),
        sa.Column("memo", sa.Text, nullable=True),
        sa.CheckConstraint("price >= 0", name="ck_bill_price"),
        sa.CheckConstraint("state IN ('open','paid','void')", name="ck_bill_state"),
    )
    op.create_index(
        "one_bill",
        "bill",
        ["tenant_id", "period"],
        unique=True,
        sqlite_where=text("state != 'void'"),
        postgresql_where=text("state != 'void'"),
    )

    op.create_table(
        "branch_rule",
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), primary_key=True),
        sa.Column("definition", sa.Text, nullable=False),
    )

    op.create_table(
        "execution",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, nullable=False),
        sa.Column("task_id", PK_INT, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("created", TZDateTime(), nullable=False),
        sa.Column("steps", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            ["task.tenant_id", "task.id"],
            name="fk_execution_task",
        ),
        sa.UniqueConstraint("task_id", "version", name="uq_execution_task_version"),
    )
    op.create_index("ix_execution_tenant_task_id", "execution", ["tenant_id", "task_id", "id"])

    op.create_table(
        "client_memory",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, nullable=False),
        sa.Column("customer_id", PK_INT, nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("created", TZDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "customer_id"],
            ["customer.tenant_id", "customer.id"],
            name="fk_client_memory_customer",
        ),
    )
    op.create_index("recall_client", "client_memory", ["tenant_id", "customer_id", "id"])

    op.create_table(
        "agent_run",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, nullable=False),
        sa.Column("task_id", PK_INT, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("created", TZDateTime(), nullable=False),
        sa.Column("source", sa.String(200), nullable=False),
        sa.Column("intent", sa.String(80), nullable=False),
        sa.Column("trace", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            ["task.tenant_id", "task.id"],
            name="fk_agent_run_task",
        ),
    )
    op.create_index("agent_history", "agent_run", ["tenant_id", "task_id", "id"])

    op.create_table(
        "model_connection",
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), primary_key=True),
        sa.Column("base_url", sa.String(512), nullable=False),
        sa.Column("model_ids", sa.Text, nullable=False),
        sa.Column("encrypted_key", sa.Text, nullable=False),
    )

    op.create_table(
        "unsubscribe",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("reason", sa.String(200), nullable=False, server_default=""),
        sa.Column("source", sa.String(40), nullable=False, server_default="recipient"),
        sa.Column("created_at", TZDateTime(), nullable=False),
        sa.UniqueConstraint("tenant_id", "email", name="uq_unsubscribe_tenant_email"),
    )
    op.create_index("ix_unsubscribe_tenant_email", "unsubscribe", ["tenant_id", "email"])

    op.create_table(
        "bounce_event",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("task_id", PK_INT, sa.ForeignKey("task.id"), nullable=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("detail", sa.Text, nullable=False, server_default=""),
        sa.Column("created_at", TZDateTime(), nullable=False),
        sa.CheckConstraint(
            "event_type IN ('hard_bounce','soft_bounce','complaint')",
            name="ck_bounce_type",
        ),
    )
    op.create_index("ix_bounce_tenant_email", "bounce_event", ["tenant_id", "email"])

    # Seed reserved demo workspace IDs 1 and 2 so registered tenants start at ID 3.
    bind = op.get_bind()
    op.bulk_insert(workspace, [{"id": 1, "name": "云帆科技"}, {"id": 2, "name": "星河软件"}])
    if bind.dialect.name == "postgresql":
        op.execute(
            "SELECT setval(pg_get_serial_sequence('workspace', 'id'), "
            "GREATEST(2, COALESCE((SELECT MAX(id) FROM workspace), 2)), true)"
        )


def downgrade() -> None:
    for name in (
        "bounce_event",
        "unsubscribe",
        "model_connection",
        "agent_run",
        "client_memory",
        "execution",
        "branch_rule",
        "bill",
        "milestone",
        "deal",
        "portrait",
        "operation",
        "subscription",
        "assignment",
        "specialist",
        "pipeline",
        "delivery",
        "citation",
        "article",
        "run",
        "flow",
        "insight",
        "message",
        "task",
        "customer",
        "operator",
        "member",
        "workspace",
    ):
        op.drop_table(name)
