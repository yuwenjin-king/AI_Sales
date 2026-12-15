"""Transaction helpers: tenant-scoped advisory lock, FOR UPDATE, and portable upserts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import Select, Table, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from ai_sales.db.rls import set_rls_tenant


def acquire_tenant_lock(conn: Connection, tenant_id: int) -> None:
    """Serialize conflicting writes WITHIN a single tenant without blocking other tenants.

    Replaces the legacy global advisory lock (507300) that serialized the entire database.
    Also configures PostgreSQL transaction-local RLS context for ``tenant_id``.
    """
    set_rls_tenant(conn, tenant_id)
    if conn.dialect.name == "postgresql":
        conn.execute(text("SELECT pg_advisory_xact_lock(:tid)"), {"tid": int(tenant_id)})


def apply_for_update(stmt: Select[Any], conn: Connection, *, skip_locked: bool = False) -> Select[Any]:
    """Apply ``SELECT ... FOR UPDATE [SKIP LOCKED]`` on PostgreSQL (no-op on SQLite)."""
    if conn.dialect.name == "postgresql":
        return stmt.with_for_update(skip_locked=skip_locked)
    return stmt


def upsert(
    conn: Connection,
    table: Table,
    values: dict[str, Any] | list[dict[str, Any]],
    *,
    index_elements: Sequence[str] | None = None,
    update_cols: Sequence[str] | None = None,
    do_nothing: bool = False,
) -> Any:
    """Build a dialect-native INSERT ... ON CONFLICT statement for PostgreSQL or SQLite."""
    ins = pg_insert(table) if conn.dialect.name == "postgresql" else sqlite_insert(table)
    stmt = ins.values(values)
    if do_nothing:
        if index_elements:
            return stmt.on_conflict_do_nothing(index_elements=list(index_elements))
        return stmt.on_conflict_do_nothing()
    if not index_elements or not update_cols:
        raise ValueError("upsert requires index_elements and update_cols unless do_nothing=True")
    set_map = {col: getattr(stmt.excluded, col) for col in update_cols}
    return stmt.on_conflict_do_update(index_elements=list(index_elements), set_=set_map)
