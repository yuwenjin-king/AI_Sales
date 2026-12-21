"""Migration tests: in-place upgrade of pre-Alembic (v0.3-v0.8) SQLite databases."""

from __future__ import annotations

import sqlite3

from ai_sales.app import create_app
from ai_sales.config import load_settings
from ai_sales.db import create_db_engine, run_migrations
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

# Minimal v0.7-era schema: same table names as today, but workspace lacks the
# timezone / monthly_token_limit columns and there is no alembic_version.
LEGACY_SCHEMA = """
CREATE TABLE workspace (
 id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
 agent TEXT NOT NULL DEFAULT '销售跟进专员', tone TEXT NOT NULL DEFAULT '专业',
 enabled INTEGER NOT NULL DEFAULT 1, model TEXT NOT NULL DEFAULT '',
 revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE member (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES workspace(id),
 email TEXT NOT NULL UNIQUE, name TEXT NOT NULL, password_hash TEXT NOT NULL,
 role TEXT NOT NULL, team TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 epoch INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE customer (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, owner TEXT NOT NULL,
 company TEXT NOT NULL, contact TEXT NOT NULL, email TEXT NOT NULL,
 due TEXT, note TEXT NOT NULL, blocked INTEGER NOT NULL DEFAULT 0,
 UNIQUE(tenant_id,email), UNIQUE(tenant_id,id)
);
CREATE TABLE task (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, customer_id INTEGER NOT NULL,
 subject TEXT NOT NULL, body TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
 state TEXT NOT NULL, UNIQUE(tenant_id,id)
);
CREATE UNIQUE INDEX one_pending ON task(tenant_id,customer_id) WHERE state='pending';
"""

LEGACY_ROWS = """
INSERT INTO workspace(id,name) VALUES(1,'云帆科技');
INSERT INTO member(id,tenant_id,email,name,password_hash,role,team)
 VALUES(1,1,'founder@example.org','创始人','scrypt:32768:8:1$abc$def','admin','销售一组');
INSERT INTO customer(id,tenant_id,owner,company,contact,email,due,note,blocked)
 VALUES(1,1,'founder@example.org','远山科技','陈经理','a@example.com','2026-12-01','演示',0);
INSERT INTO task(id,tenant_id,customer_id,subject,body,version,state)
 VALUES(1,1,1,'主题','正文',1,'pending');
"""


def _build_legacy(path, *, with_empty_version_table=False):
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.executescript(LEGACY_ROWS)
    if with_empty_version_table:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.commit()
    conn.close()


def test_legacy_sqlite_upgrades_in_place(tmp_path):
    db = tmp_path / "legacy.db"
    _build_legacy(db)

    engine = create_db_engine(load_settings(), db)
    run_migrations(engine)
    inspector = inspect(engine)

    # Versioned at head, schema complete, rows preserved and backfilled.
    with engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        rows = conn.execute(text("SELECT company, owner FROM customer")).fetchall()
        tz = conn.execute(text("SELECT timezone, monthly_token_limit FROM workspace WHERE id=1")).first()
    assert version == "0012_pilot_auth_provenance"
    assert rows == [("远山科技", "founder@example.org")]
    assert tuple(tz) == ("Asia/Shanghai", 0)
    assert inspector.has_table("api_token")
    assert inspector.has_table("webhook_delivery")
    engine.dispose()

    # The upgraded database boots the current application.
    app = create_app(db, testing=True)
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/").status_code == 200
    assert client.get("/api/v1/workspace").status_code == 200


def test_legacy_upgrade_handles_empty_version_table(tmp_path):
    """A partially-migrated db (alembic_version table with zero rows) upgrades too."""
    db = tmp_path / "legacy_empty_version.db"
    _build_legacy(db, with_empty_version_table=True)

    engine = create_db_engine(load_settings(), db)
    run_migrations(engine)  # must not raise "table already exists"
    with engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    assert version == "0012_pilot_auth_provenance"
    engine.dispose()


def test_versioned_database_skips_legacy_path(tmp_path):
    """A database already stamped by the normal chain is left to Alembic alone."""
    db = tmp_path / "fresh.db"
    engine = create_db_engine(load_settings(), db)
    run_migrations(engine)
    with engine.connect() as conn:
        before = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert before  # stamped by the chain itself
    # Running migrations again (second boot) is a no-op that keeps data.
    run_migrations(engine)
    with engine.connect() as conn:
        after = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    assert after == before
    engine.dispose()


def test_readyz_fails_when_schema_version_is_stale(tmp_path):
    """readyz must return 503 while the db is stamped below the deployed head."""
    db = tmp_path / "readyz.db"
    app = create_app(db, testing=True)
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/api/v1/readyz").status_code == 200
        with app.state.engine.begin() as conn:
            conn.execute(
                text("UPDATE alembic_version SET version_num = '0004_enterprise_integrations'")
            )
        resp = client.get("/api/v1/readyz")
        assert resp.status_code == 503
        assert resp.json()["database"] == "stale_schema"
    app.state.engine.dispose()


def test_upgrade_from_0005_to_head_and_repeated_noop(tmp_path):
    """A pre-hardening 0005 database upgrades through 0006/0007 and re-runs safely."""
    from ai_sales.config import ROOT_DIR
    from alembic import command
    from alembic.config import Config as AlembicConfig

    db = tmp_path / "upgrade_0005.db"
    engine = create_db_engine(load_settings(), db)
    cfg = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "migrations"))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0005_webhook_delivery_queue")
        tenant_id = conn.execute(text("SELECT id FROM workspace ORDER BY id LIMIT 1")).scalar()
        assert tenant_id is not None
        endpoint_id = conn.execute(
            text(
                "INSERT INTO webhook_endpoint "
                "(tenant_id, url, events, secret_hash, signing_secret, created_at) "
                "VALUES (:tid, 'https://example.invalid/hook', 'task.approved', 'hash', 'secret', "
                "'2026-01-01T00:00:00+00:00') RETURNING id"
            ),
            {"tid": tenant_id},
        ).scalar()
        conn.execute(
            text(
                "INSERT INTO webhook_delivery "
                "(tenant_id, endpoint_id, event, payload, status, attempts, next_attempt_at, "
                " created_at, updated_at) "
                "VALUES (:tid, :eid, 'task.approved', '{}', 'pending', 0, "
                "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', "
                "'2026-01-01T00:00:00+00:00')"
            ),
            {"tid": tenant_id, "eid": endpoint_id},
        )

    run_migrations(engine)
    with engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        event_id = conn.execute(text("SELECT event_id FROM webhook_delivery WHERE id = 1")).scalar()
        has_attempts = bool(
            conn.execute(
                text(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'webhook_attempt'"
                )
            ).first()
        )
    assert version == "0012_pilot_auth_provenance"
    assert event_id == "legacy-1"
    assert has_attempts

    # Repeated upgrade is a no-op and preserves the data.
    run_migrations(engine)
    run_migrations(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == version
        assert conn.execute(text("SELECT count(*) FROM webhook_delivery")).scalar() == 1
    engine.dispose()


def test_pilot_provenance_upgrade_backfills_tasks_and_approvals(tmp_path):
    """Upgrade real 0011 rows as the migration owner, with no tenant selected."""
    import os
    import uuid

    from ai_sales.config import ROOT_DIR
    from ai_sales.db import bypass_rls
    from alembic import command
    from alembic.config import Config as AlembicConfig
    from sqlalchemy import create_engine

    pg = os.getenv("SALES_TEST_POSTGRES", "").strip()
    url = (os.getenv("SALES_TEST_POSTGRES_MIGRATE", "").strip() or pg) if pg else None
    engine = create_engine(url or f"sqlite:///{tmp_path / 'provenance.db'}")
    cfg = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "migrations"))
    # Roll back the entire test schema, including DDL, on connection close in PostgreSQL.
    with engine.connect() as conn:
        if pg:
            schema = "test_" + uuid.uuid4().hex
            conn.execute(text(f"CREATE SCHEMA {schema}"))
            conn.execute(text(f"SET LOCAL search_path TO {schema}"))
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0011_iteration4_scale_policy")
        with bypass_rls(conn):
            conn.execute(
                text(
                    "INSERT INTO customer(id, tenant_id, owner, company, contact, email, note) "
                    "VALUES (99, 1, 'sales', 'Company', 'Customer', 'customer@example.org', 'demo')"
                )
            )
            for tid, source in [(1, "本地规则"), (2, "mock-model"), (3, "本地规则")]:
                conn.execute(
                    text(
                        "INSERT INTO task(id, tenant_id, customer_id, subject, body, state) "
                        "VALUES (:id, 1, 99, 'subject', 'body', 'approved')"
                    ),
                    {"id": tid},
                )
                conn.execute(
                    text(
                        "INSERT INTO insight(task_id, source, summary, recommendation) "
                        "VALUES (:id, :source, '', '')"
                    ),
                    {"id": tid, "source": source},
                )
                conn.execute(
                    text(
                        "INSERT INTO message(tenant_id, task_id, approver, recipient, subject, body, "
                        "version, approved_at) VALUES (1, :id, 'sales', 'customer@example.org', "
                        "'subject', 'body', 1, CURRENT_TIMESTAMP)"
                    ),
                    {"id": tid},
                )
            conn.execute(
                text(
                    "INSERT INTO agent_run(tenant_id, task_id, version, created, source, intent, trace) "
                    "VALUES (1, 3, 1, CURRENT_TIMESTAMP, 'mock-model', 'demo', '[]')"
                )
            )
        command.upgrade(cfg, "0012_pilot_auth_provenance")
        if pg:
            assert conn.scalar(text("SELECT current_setting('app.bypass_rls', true)")) != "on"
        with bypass_rls(conn):
            rows = conn.execute(
                text(
                    "SELECT t.id, t.model_assisted, m.model_assisted FROM task t "
                    "JOIN message m ON m.task_id = t.id ORDER BY t.id"
                )
            ).all()
        assert rows == [(1, 0, 0), (2, 1, 1), (3, 1, 1)]
    engine.dispose()
