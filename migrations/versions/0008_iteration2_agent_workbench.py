"""Iteration-2 agent workbench: knowledge provenance, feedback, draft diffs, rollback config.

Revision ID: 0008_iteration2_agent_workbench
Revises: 0007_iteration1_hardening
Create Date: 2026-12-18 00:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from ai_sales.db.rls import disable_rls_for_tables, enable_rls_for_tables
from ai_sales.db.types import PK_INT, TZDateTime
from alembic import op

revision = "0008_iteration2_agent_workbench"
down_revision = "0007_iteration1_hardening"
branch_labels = None
depends_on = None

_NEW_TENANT_TABLES = ("agent_feedback", "draft_snapshot")


def upgrade() -> None:
    bind = op.get_bind()

    # --- Knowledge provenance & update time --------------------------------
    op.add_column(
        "article",
        sa.Column("source", sa.String(120), nullable=False, server_default="人工录入"),
    )
    op.add_column("article", sa.Column("updated_at", TZDateTime(), nullable=True))
    op.execute("UPDATE article SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL")

    # --- Prompt/model rollback retention on workspace ----------------------
    op.add_column(
        "workspace",
        sa.Column("prompt_version", sa.String(32), nullable=False, server_default="v1"),
    )
    op.add_column(
        "workspace",
        sa.Column("previous_model", sa.String(160), nullable=False, server_default=""),
    )
    op.add_column(
        "workspace",
        sa.Column("previous_prompt_version", sa.String(32), nullable=False, server_default=""),
    )

    # --- Feedback capture ---------------------------------------------------
    op.create_table(
        "agent_feedback",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("task_id", PK_INT, nullable=False),
        sa.Column("customer_id", PK_INT, nullable=True),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("actor_id", PK_INT, nullable=True),
        sa.Column("verdict", sa.String(20), nullable=False),
        sa.Column("feedback_type", sa.String(32), nullable=False, server_default=""),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", TZDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            ["task.tenant_id", "task.id"],
            name="fk_agent_feedback_task",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "customer_id"],
            ["customer.tenant_id", "customer.id"],
            name="fk_agent_feedback_customer",
        ),
        sa.CheckConstraint(
            "verdict IN ('accepted','edited','rejected','manual')",
            name="ck_agent_feedback_verdict",
        ),
        sa.CheckConstraint(
            "feedback_type IN ('','interested','needs_time','not_interested','unsubscribed','other')",
            name="ck_agent_feedback_type",
        ),
    )
    op.create_index(
        "ix_agent_feedback_task",
        "agent_feedback",
        ["tenant_id", "task_id", "id"],
    )

    # --- Draft snapshots for diff/rewrite/adoption measurement -------------
    op.create_table(
        "draft_snapshot",
        sa.Column("id", PK_INT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", PK_INT, sa.ForeignKey("workspace.id"), nullable=False),
        sa.Column("task_id", PK_INT, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(20), nullable=False, server_default="generated"),
        sa.Column("subject", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("source", sa.String(200), nullable=False, server_default=""),
        sa.Column("author", sa.String(255), nullable=False, server_default=""),
        sa.Column("created_at", TZDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            ["task.tenant_id", "task.id"],
            name="fk_draft_snapshot_task",
        ),
        sa.CheckConstraint(
            "kind IN ('generated','saved','approved')",
            name="ck_draft_snapshot_kind",
        ),
    )
    op.create_index(
        "ix_draft_snapshot_task",
        "draft_snapshot",
        ["tenant_id", "task_id", "id"],
    )

    if bind.dialect.name == "postgresql":
        for stmt in enable_rls_for_tables(_NEW_TENANT_TABLES):
            op.execute(stmt)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in disable_rls_for_tables(_NEW_TENANT_TABLES):
            op.execute(stmt)
    op.drop_index("ix_draft_snapshot_task", table_name="draft_snapshot")
    op.drop_table("draft_snapshot")
    op.drop_index("ix_agent_feedback_task", table_name="agent_feedback")
    op.drop_table("agent_feedback")
    op.drop_column("workspace", "previous_prompt_version")
    op.drop_column("workspace", "previous_model")
    op.drop_column("workspace", "prompt_version")
    op.drop_column("article", "updated_at")
    op.drop_column("article", "source")
