"""Iteration 4: hold-override approval bindings, materialized feedback dates, and 100k-scale indexes."""

from datetime import date, timedelta

import sqlalchemy as sa
from ai_sales.core.time import format_local
from ai_sales.db.types import PK_INT
from alembic import op

revision = "0011_iteration4_scale_policy"
down_revision = "0010_outbound_monitoring"
branch_labels = None
depends_on = None

_REVIEW_DAYS = {"needs_time": 7, "not_interested": 30}


def upgrade() -> None:
    op.add_column("message", sa.Column("approved_feedback_id", PK_INT, nullable=True))
    op.add_column(
        "message",
        sa.Column("hold_override_reason", sa.String(200), nullable=False, server_default=""),
    )
    op.add_column("agent_feedback", sa.Column("recorded_on", sa.String(10), nullable=True))

    op.create_index(
        "ix_customer_tenant_owner_active_due",
        "customer",
        ["tenant_id", "owner", "blocked", "due", "id"],
    )
    op.create_index(
        "ix_task_tenant_state_cid_id",
        "task",
        ["tenant_id", "state", "customer_id", "id"],
    )
    op.create_index(
        "ix_delivery_task_status_upd",
        "delivery",
        ["task_id", "status", "updated"],
    )
    op.create_index(
        "ix_feedback_tenant_review",
        "agent_feedback",
        ["tenant_id", "review_on", "customer_id"],
    )

    # Clamp any pre-existing outbound_policy daily_limit > 20 down to 20 for pilot safety.
    bind = op.get_bind()
    bind.execute(sa.text("UPDATE outbound_policy SET daily_limit = 20 WHERE daily_limit > 20"))

    # Backfill recorded_on and missing review_on on existing feedback rows using workspace timezone.
    ws_tz = {
        int(r[0]): str(r[1] or "Asia/Shanghai")
        for r in bind.execute(sa.text("SELECT id, timezone FROM workspace")).fetchall()
    }
    fb_table = sa.table(
        "agent_feedback",
        sa.column("id", PK_INT),
        sa.column("tenant_id", PK_INT),
        sa.column("feedback_type", sa.String(32)),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("recorded_on", sa.String(10)),
        sa.column("review_on", sa.String(10)),
    )
    rows = bind.execute(
        sa.select(
            fb_table.c.id,
            fb_table.c.tenant_id,
            fb_table.c.feedback_type,
            fb_table.c.created_at,
            fb_table.c.recorded_on,
            fb_table.c.review_on,
        )
    ).fetchall()
    for row in rows:
        fid = int(row[0])
        tid = int(row[1])
        kind = str(row[2] or "")
        stamp = format_local(row[3], ws_tz.get(tid, "Asia/Shanghai"))
        if not stamp:
            continue
        rec_day = date.fromisoformat(stamp[:10])
        rec_str = row[4] or rec_day.isoformat()
        rev_str = row[5]
        if not rev_str and kind in _REVIEW_DAYS:
            rev_str = (rec_day + timedelta(days=_REVIEW_DAYS[kind])).isoformat()
        if rec_str != row[4] or rev_str != row[5]:
            bind.execute(
                sa.update(fb_table)
                .where(fb_table.c.id == fid)
                .values(recorded_on=rec_str, review_on=rev_str)
            )


def downgrade() -> None:
    op.drop_index("ix_feedback_tenant_review", table_name="agent_feedback")
    op.drop_index("ix_delivery_task_status_upd", table_name="delivery")
    op.drop_index("ix_task_tenant_state_cid_id", table_name="task")
    op.drop_index("ix_customer_tenant_owner_active_due", table_name="customer")
    op.drop_column("agent_feedback", "recorded_on")
    op.drop_column("message", "hold_override_reason")
    op.drop_column("message", "approved_feedback_id")
