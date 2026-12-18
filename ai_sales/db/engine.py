"""SQLAlchemy 2.0 Engine with PostgreSQL QueuePool, role validation, and Alembic migration runner."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.pool import NullPool

from ai_sales.config import ROOT_DIR, ConfigError, Settings


def _build_engine(url: str, settings: Settings) -> Engine:
    """Create a pooled PostgreSQL engine or SQLite test/dev engine for ``url``."""
    if url.startswith(("postgresql://", "postgres://")):
        # SQLAlchemy expects postgresql:// rather than legacy postgres://
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://") :]
        return create_engine(
            url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
            pool_recycle=settings.db_pool_recycle,
            connect_args={"connect_timeout": 4},
            future=True,
        )

    engine = create_engine(
        url,
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    return engine


def create_db_engine(settings: Settings, database_override: str | Path | None = None) -> Engine:
    """Create the least-privilege runtime engine (no DDL privileges in production)."""
    return _build_engine(settings.resolved_db_url(database_override), settings)


def create_migration_engine(settings: Settings, database_override: str | Path | None = None) -> Engine:
    """Create an engine using the separate migration/DDL account."""
    return _build_engine(settings.resolved_migrate_db_url(database_override), settings)


def runtime_role_from_url(url: str) -> str | None:
    """Return the PostgreSQL login role from ``url`` (``None`` for SQLite)."""
    if not url.startswith(("postgresql://", "postgres://")):
        return None
    return Settings.db_role(url) or None


def apply_runtime_privileges(conn: Any, runtime_role: str) -> None:
    """Grant the runtime role least-privilege DML after migrations (PostgreSQL only).

    * Business tables: SELECT/INSERT/UPDATE/DELETE on current schema.
    * ``audit_log``: SELECT/INSERT only (append-only; UPDATE/DELETE/TRUNCATE revoked).
    * Sequences: USAGE/SELECT.
    * No table ownership, no CREATE on schema/database, no TRIGGER privilege.
    Must be called with a role that owns the migrated tables (the migration role).
    """
    if conn.dialect.name != "postgresql":
        return
    role = runtime_role.strip()
    if not role:
        return
    quoted = '"' + role.replace('"', '""') + '"'
    schema = conn.execute(text("SELECT current_schema()")).scalar_one()
    schema_ident = '"' + str(schema).replace('"', '""') + '"'
    owner = conn.execute(
        text(
            "SELECT n.nspowner = (SELECT oid FROM pg_roles WHERE rolname = current_user) "
            "FROM pg_namespace n WHERE n.nspname = current_schema()"
        )
    ).scalar()
    if owner:
        conn.execute(text(f"GRANT USAGE ON SCHEMA {schema_ident} TO {quoted}"))
    conn.execute(text(f"REVOKE ALL ON ALL TABLES IN SCHEMA {schema_ident} FROM {quoted}"))
    conn.execute(
        text(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema_ident} TO {quoted}"
        )
    )
    conn.execute(
        text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {schema_ident} TO {quoted}")
    )
    audit_exists = conn.execute(
        text(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = 'audit_log'"
        )
    ).first()
    if audit_exists:
        conn.execute(text(f"REVOKE ALL ON TABLE {schema_ident}.audit_log FROM {quoted}"))
        conn.execute(
            text(f"GRANT SELECT, INSERT ON TABLE {schema_ident}.audit_log TO {quoted}")
        )
    conn.execute(
        text(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema_ident} "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {quoted}"
        )
    )
    conn.execute(
        text(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema_ident} "
            f"GRANT USAGE, SELECT ON SEQUENCES TO {quoted}"
        )
    )


def validate_runtime_role(engine: Engine) -> None:
    """Fail fast if the runtime PostgreSQL role has DDL/ownership/RLS-bypass privileges.

    This is the runtime guard behind "CI 角色不符直接失败": connecting the app
    with a superuser, table owner, CREATEDB role, or a role that can modify
    ``audit_log`` raises :class:`ConfigError` before serving traffic.
    """
    if engine.dialect.name != "postgresql":
        return
    with engine.connect() as conn:
        role = str(conn.execute(text("SELECT current_user")).scalar_one())
        attrs = conn.execute(
            text(
                "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole "
                "FROM pg_roles WHERE rolname = current_user"
            )
        ).first()
        if attrs is None:
            raise ConfigError("无法读取运行数据库角色属性")
        rolsuper, bypassrls, createdb, createrole = [bool(v) for v in attrs]
        create_db = bool(
            conn.execute(
                text("SELECT has_database_privilege(current_user, current_database(), 'CREATE')")
            ).scalar()
        )
        create_schema = bool(
            conn.execute(
                text("SELECT has_schema_privilege(current_user, current_schema(), 'CREATE')")
            ).scalar()
        )
        owned = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema() "
                    "AND c.relkind IN ('r','p','v','m','S','f') "
                    "AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)"
                )
            ).scalar()
            or 0
        )
        owned_funcs = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_proc p "
                    "JOIN pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = current_schema() "
                    "AND p.proowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)"
                )
            ).scalar()
            or 0
        )
        schema = str(conn.execute(text("SELECT current_schema()")).scalar_one())
        schema_ident = '"' + schema.replace('"', '""') + '"'
        audit_exists = bool(
            conn.execute(
                text(
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_schema = current_schema() AND table_name = 'audit_log'"
                )
            ).first()
        )
        audit_rights: dict[str, bool] = {}
        if audit_exists:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "TRIGGER"):
                audit_rights[priv] = bool(
                    conn.execute(
                        text("SELECT has_table_privilege(current_user, :rel, :priv)"),
                        {"rel": f"{schema_ident}.audit_log", "priv": priv},
                    ).scalar()
                )
    problems: list[str] = []
    if rolsuper:
        problems.append("运行角色不能是 SUPERUSER")
    if bypassrls:
        problems.append("运行角色不能有 BYPASSRLS")
    if createdb:
        problems.append("运行角色不能有 CREATEDB")
    if createrole:
        problems.append("运行角色不能有 CREATEROLE")
    if create_db:
        problems.append("运行角色不能拥有数据库 CREATE 权限")
    if create_schema:
        problems.append("运行角色不能拥有模式 CREATE 权限")
    if owned or owned_funcs:
        problems.append("运行角色不能拥有业务表、序列或函数（须使用独立迁移账号）")
    if audit_exists:
        if not audit_rights.get("SELECT") or not audit_rights.get("INSERT"):
            problems.append("运行角色必须可查询并写入审计日志")
        if (
            audit_rights.get("UPDATE")
            or audit_rights.get("DELETE")
            or audit_rights.get("TRUNCATE")
            or audit_rights.get("TRIGGER")
        ):
            problems.append("运行角色对 audit_log 仅可 SELECT/INSERT，禁止更新、删除、清表或修改触发器")
    if problems:
        raise ConfigError(f"数据库运行角色 {role} 权限不符合最小权限要求：" + "；".join(problems))


def run_migrations(
    engine_or_url: Engine | str,
    *,
    runtime_role: str | None = None,
) -> None:
    """Bring a database to ``head``: in-place legacy upgrade, then Alembic migrations.

    ``runtime_role`` (PostgreSQL) receives least-privilege table grants after the
    schema update; the caller must pass a migration/DDL engine.
    """
    alembic_cfg = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT_DIR / "migrations"))
    if isinstance(engine_or_url, str):
        alembic_cfg.set_main_option("sqlalchemy.url", engine_or_url)
        command.upgrade(alembic_cfg, "head")
        return

    engine = engine_or_url
    if engine.dialect.name == "sqlite":
        from ai_sales.db.legacy import upgrade_legacy_database

        upgrade_legacy_database(engine)

    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(507300)"))
        alembic_cfg.attributes["connection"] = conn
        command.upgrade(alembic_cfg, "head")
        if runtime_role:
            apply_runtime_privileges(conn, runtime_role)
