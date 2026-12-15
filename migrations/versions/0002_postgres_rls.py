"""Enable PostgreSQL Row-Level Security (RLS) on all tenant-owned tables.

Revision ID: 0002_postgres_rls
Revises: 0001_initial_schema
Create Date: 2026-12-14 00:01:00
"""

from __future__ import annotations

from ai_sales.db.rls import rls_downgrade_statements, rls_upgrade_statements
from alembic import op

revision = "0002_postgres_rls"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for stmt in rls_upgrade_statements():
        op.execute(stmt)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for stmt in rls_downgrade_statements():
        op.execute(stmt)
