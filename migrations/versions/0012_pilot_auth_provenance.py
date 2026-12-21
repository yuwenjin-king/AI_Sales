"""Iteration 4 hotfix: model-assisted draft provenance bound to approvals (F01).

Adds ``task.model_assisted`` and ``message.model_assisted`` so that a tenant
authorized only for local-rules pilots can never send model-generated content.
Backfill is fail-closed: any task whose insight or agent run came from an
external model is marked as model-assisted.
"""

import sqlalchemy as sa
from ai_sales.db.rls import bypass_rls
from alembic import op

revision = "0012_pilot_auth_provenance"
down_revision = "0011_iteration4_scale_policy"
branch_labels = None
depends_on = None

_LOCAL_INSIGHT_SOURCES = ("本地规则",)
_LOCAL_RUN_SOURCES = ("本地规划", "模型不可用或计划无效，已回退本地", "本地批量预览")


def upgrade() -> None:
    op.add_column(
        "task",
        sa.Column("model_assisted", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "message",
        sa.Column("model_assisted", sa.Integer(), nullable=False, server_default="0"),
    )
    bind = op.get_bind()
    # FORCE RLS also applies to the migration owner. Restore its prior setting
    # before returning control to Alembic.
    with bypass_rls(bind):
        bind.execute(
            sa.text(
                "UPDATE task SET model_assisted = 1 WHERE "
                "EXISTS (SELECT 1 FROM insight i WHERE i.task_id = task.id "
                "AND i.source NOT IN :local_insight) "
                "OR EXISTS (SELECT 1 FROM agent_run r WHERE r.task_id = task.id "
                "AND r.tenant_id = task.tenant_id AND r.source NOT IN :local_run)"
            ).bindparams(
                sa.bindparam("local_insight", value=list(_LOCAL_INSIGHT_SOURCES), expanding=True),
                sa.bindparam("local_run", value=list(_LOCAL_RUN_SOURCES), expanding=True),
            )
        )
        bind.execute(
            sa.text(
                "UPDATE message SET model_assisted = 1 WHERE EXISTS ("
                "SELECT 1 FROM task t WHERE t.id = message.task_id "
                "AND t.tenant_id = message.tenant_id AND t.model_assisted = 1)"
            )
        )


def downgrade() -> None:
    op.drop_column("message", "model_assisted")
    op.drop_column("task", "model_assisted")
