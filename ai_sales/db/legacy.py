"""In-place upgrade for pre-Alembic (v0.3 - v0.8) SQLite databases.

Before v0.9 the schema was created by a hand-written ``schema.sql`` with no
``alembic_version`` table, so running the Alembic chain crashed with
"table already exists". This module brings such databases up to the current
schema in place, preserving all rows:

1. create any table that is missing (``Table.create(checkfirst=True)``);
2. ``ALTER TABLE ... ADD COLUMN [NOT NULL] DEFAULT ...`` for columns added
   after the legacy release (both ``workspace`` additions carry server
   defaults, so SQLite backfills existing rows immediately);
3. create any missing index by name;
4. stamp Alembic at head - the versioned chain then guards future upgrades.

The legacy v0.3-v0.8 and current schemas share identical column definitions
for all pre-existing tables (verified column-by-column), so no row rewrite or
TEXT-to-timestamp conversion is required on SQLite.
"""

from __future__ import annotations

import logging

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from ai_sales.config import ROOT_DIR
from ai_sales.db.tables import metadata

log = logging.getLogger("sales.legacy")


def _stamp_head(engine: Engine) -> None:
    alembic_cfg = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT_DIR / "migrations"))
    with engine.begin() as conn:
        alembic_cfg.attributes["connection"] = conn
        command.stamp(alembic_cfg, "head")


def _default_clause(column) -> str:
    default = column.server_default
    if default is None:
        return ""
    arg = getattr(default, "arg", default)
    raw = getattr(arg, "text", arg)
    if isinstance(raw, str) and raw.isdigit():
        return f"DEFAULT {raw}"
    if isinstance(raw, (int, float)):
        return f"DEFAULT {raw}"
    return f"DEFAULT '{raw}'"


def _known_revisions() -> set[str]:
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(ROOT_DIR / "migrations"))
    return {rev.revision for rev in script.walk_revisions()}


def _existing_index_names(conn, table_name: str) -> set[str]:
    """Index names on ``table``; PRAGMA on SQLite (its inspector skips expression indexes)."""
    if conn.dialect.name == "sqlite":
        # PRAGMA index_list rows: (seq, name, unique, origin, partial).
        return {row[1] for row in conn.execute(text(f"PRAGMA index_list({table_name})"))}
    inspector = inspect(conn)
    if not inspector.has_table(table_name):
        return set()
    return {idx["name"] for idx in inspector.get_indexes(table_name)}


def upgrade_legacy_database(engine: Engine) -> dict[str, int] | None:
    """Upgrade a detected legacy database in place; return a change summary.

    Legacy states handled (all observed in the wild):
    - no ``alembic_version`` table (v0.7 / v0.8 ``schema.sql`` databases);
    - an ``alembic_version`` table with zero rows (partially migrated dev db);
    - a recorded revision unknown to this codebase (a pre-release chain).

    Returns ``None`` when the database is empty (fresh) or already stamped with
    a known revision - the normal Alembic chain handles both.
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "member" not in tables:
        # Empty or unknown database: let the Alembic chain build it from scratch.
        return None
    known = _known_revisions()
    if "alembic_version" in tables:
        with engine.connect() as conn:
            current = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        if current and current in known:
            return None  # properly versioned: the normal upgrade path applies
        # Drop the stale/empty version table so stamping starts from a clean state.
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS alembic_version"))

    created_tables = added_columns = created_indexes = 0
    with engine.begin() as conn:
        existing = {t for t in inspector.get_table_names()}
        for table in metadata.sorted_tables:
            if table.name not in existing:
                table.create(conn, checkfirst=True)
                created_tables += 1

        current = inspect(conn)
        for table in metadata.sorted_tables:
            if not current.has_table(table.name):
                continue
            existing_cols = {c["name"] for c in current.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing_cols:
                    continue
                if not column.nullable and not column.server_default:
                    raise RuntimeError(
                        f"旧库缺少列 {table.name}.{column.name} 且无默认值，请先备份后联系管理员手工迁移。"
                    )
                alter = (
                    f"ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile(engine.dialect)}"
                )
                default_clause = _default_clause(column)
                if not column.nullable:
                    alter += " NOT NULL"
                if default_clause:
                    alter += f" {default_clause}"
                conn.execute(text(alter))
                added_columns += 1

        for table in metadata.sorted_tables:
            if not current.has_table(table.name):
                continue
            existing_idx = _existing_index_names(conn, table.name)
            for index in table.indexes:
                if index.name in existing_idx:
                    continue
                index.create(conn)
                created_indexes += 1

    _stamp_head(engine)
    log.info(
        "旧版数据库已原位升级：新建 %s 张表、补充 %s 列、新建 %s 个索引",
        created_tables,
        added_columns,
        created_indexes,
    )
    return {"tables": created_tables, "columns": added_columns, "indexes": created_indexes}
