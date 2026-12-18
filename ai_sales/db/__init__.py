"""Database layer: SQLAlchemy Core metadata, connection pooling, RLS, and migrations."""

from __future__ import annotations

from ai_sales.db.engine import (
    apply_runtime_privileges,
    create_db_engine,
    create_migration_engine,
    run_migrations,
    runtime_role_from_url,
    validate_runtime_role,
)
from ai_sales.db.rls import TENANT_TABLES, bypass_rls, set_rls_tenant
from ai_sales.db.session import acquire_tenant_lock, apply_for_update, upsert
from ai_sales.db.tables import metadata

__all__ = [
    "TENANT_TABLES",
    "acquire_tenant_lock",
    "apply_for_update",
    "apply_runtime_privileges",
    "bypass_rls",
    "create_db_engine",
    "create_migration_engine",
    "metadata",
    "run_migrations",
    "runtime_role_from_url",
    "set_rls_tenant",
    "upsert",
    "validate_runtime_role",
]
