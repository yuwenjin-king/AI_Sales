"""SQLAlchemy 2.0 Engine with PostgreSQL QueuePool and Alembic migration runner."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.pool import NullPool

from ai_sales.config import ROOT_DIR, Settings


def create_db_engine(settings: Settings, database_override: str | Path | None = None) -> Engine:
    """Create a pooled PostgreSQL engine or SQLite test/dev engine."""
    url = settings.resolved_db_url(database_override)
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


def run_migrations(engine_or_url: Engine | str) -> None:
    """Bring a database to ``head``: in-place legacy upgrade, then Alembic migrations."""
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
