"""PostgreSQL Row-Level Security (RLS) policy helpers.

Acts as a defense-in-depth second line of isolation behind explicit repository
``tenant_id`` predicates.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import Connection

# Frozen schema for migration 0002. Later revisions enable RLS when creating their own tables.
TENANT_TABLES: tuple[str, ...] = (
    "customer",
    "task",
    "message",
    "flow",
    "run",
    "article",
    "pipeline",
    "specialist",
    "subscription",
    "portrait",
    "deal",
    "bill",
    "branch_rule",
    "execution",
    "client_memory",
    "agent_run",
    "model_connection",
    "unsubscribe",
    "bounce_event",
)

# Child tables linked through task(id) or deal(id).
TASK_CHILD_TABLES: tuple[str, ...] = ("insight", "citation", "delivery", "assignment")
DEAL_CHILD_TABLES: tuple[str, ...] = ("milestone",)


def enable_rls_for_tables(tables: tuple[str, ...]) -> list[str]:
    """Return DDL statements enabling FORCE RLS on direct tenant_id tables."""
    stmts: list[str] = []
    direct_expr = (
        "current_setting('app.bypass_rls', true) = 'on' "
        "OR tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::bigint"
    )
    for table in tables:
        stmts.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        stmts.append(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        stmts.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        stmts.append(
            f"CREATE POLICY tenant_isolation ON {table} USING ({direct_expr}) WITH CHECK ({direct_expr})"
        )
    return stmts


def disable_rls_for_tables(tables: tuple[str, ...]) -> list[str]:
    stmts: list[str] = []
    for table in tables:
        stmts.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        stmts.append(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        stmts.append(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    return stmts


def rls_upgrade_statements() -> list[str]:
    """Return DDL statements enabling FORCE RLS with tenant isolation policies on PostgreSQL."""
    stmts = enable_rls_for_tables(TENANT_TABLES)

    task_expr = (
        "current_setting('app.bypass_rls', true) = 'on' "
        "OR EXISTS (SELECT 1 FROM task t WHERE t.id = task_id "
        "AND t.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::bigint)"
    )
    for table in TASK_CHILD_TABLES:
        stmts.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        stmts.append(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        stmts.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        stmts.append(
            f"CREATE POLICY tenant_isolation ON {table} USING ({task_expr}) WITH CHECK ({task_expr})"
        )

    deal_expr = (
        "current_setting('app.bypass_rls', true) = 'on' "
        "OR EXISTS (SELECT 1 FROM deal d WHERE d.id = deal_id "
        "AND d.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::bigint)"
    )
    for table in DEAL_CHILD_TABLES:
        stmts.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        stmts.append(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        stmts.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        stmts.append(
            f"CREATE POLICY tenant_isolation ON {table} USING ({deal_expr}) WITH CHECK ({deal_expr})"
        )
    return stmts


def rls_downgrade_statements() -> list[str]:
    stmts: list[str] = []
    for table in (*TENANT_TABLES, *TASK_CHILD_TABLES, *DEAL_CHILD_TABLES):
        stmts.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        stmts.append(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        stmts.append(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    return stmts


def set_rls_tenant(conn: Connection, tenant_id: int) -> None:
    """Bind current PostgreSQL transaction to ``tenant_id`` (no-op on SQLite)."""
    if conn.dialect.name != "postgresql":
        return
    conn.execute(text("SELECT set_config('app.bypass_rls', 'off', true)"))
    conn.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(int(tenant_id))})


@contextmanager
def bypass_rls(conn: Connection) -> Iterator[None]:
    """Transaction-local RLS bypass for platform operators and background dispatchers."""
    if conn.dialect.name != "postgresql":
        yield
        return
    previous = conn.execute(text("SELECT current_setting('app.bypass_rls', true)")).scalar() or "off"
    conn.execute(text("SELECT set_config('app.bypass_rls', 'on', true)"))
    try:
        yield
    finally:
        # On PostgreSQL a failed statement aborts the whole transaction; any
        # further SQL (including this restore) raises InFailedSqlTransaction
        # and would mask the real error. The setting is transaction-local, so
        # the imminent rollback clears it anyway - only restore on clean exits.
        if sys.exc_info()[0] is None and not conn.invalidated and conn.in_transaction():
            conn.execute(text("SELECT set_config('app.bypass_rls', :prev, true)"), {"prev": previous})
