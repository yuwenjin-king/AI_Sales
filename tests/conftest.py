"""Shared fixtures: per-test database isolation (SQLite or PostgreSQL) and Redis cleanup.

Set ``SALES_TEST_POSTGRES`` (runtime role, e.g. ``postgresql://sales_app:...``)
and ``SALES_TEST_POSTGRES_MIGRATE`` (separate migration/owner role, e.g.
``postgresql://sales_migrate:...``) to run the suite against PostgreSQL 16 with
per-test schemas, exercising RLS, runtime privilege checks, tenant locks and
the queue pool. Set ``SALES_REDIS_URL`` to a *dedicated* test Redis; every test
tears down the shared ``sales:*`` keys so cross-test state (throttle counters,
circuit breaker, RPM windows) cannot leak.
"""

from __future__ import annotations

import os
import uuid

import pytest
from ai_sales.app import create_app
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

PG_TARGET = os.getenv("SALES_TEST_POSTGRES", "").strip()
PG_MIGRATE_TARGET = (
    os.getenv("SALES_TEST_POSTGRES_MIGRATE", "").strip() or PG_TARGET
)


def _with_search_path(url: str, schema: str) -> str:
    parsed = make_url(url)
    return parsed.update_query_dict(
        {"options": f"-csearch_path={schema}"}
    ).render_as_string(hide_password=False)


def _flush_test_cache(app) -> None:
    cache = getattr(app.state, "redis", None)
    if cache is None:
        return
    try:
        keys: list[bytes] = []
        cursor = 0
        while True:
            cursor, batch = cache.scan(cursor=cursor, match="sales:*", count=500)
            keys.extend(batch)
            if cursor == 0:
                break
        if keys:
            cache.delete(*keys)
    except Exception:  # pragma: no cover - cache unavailable in SQLite mode
        pass


@pytest.fixture
def app(tmp_path, monkeypatch):
    if not PG_TARGET:
        application = create_app(tmp_path / "test.db", testing=True)
        try:
            yield application
        finally:
            _flush_test_cache(application)
        return

    # The migration/owner role provisions per-test schemas and runs Alembic;
    # the runtime role receives least-privilege grants and is validated by the
    # application on startup.
    monkeypatch.setenv("SALES_MIGRATE_DB_URL", PG_MIGRATE_TARGET)
    admin_engine = create_engine(PG_MIGRATE_TARGET, future=True)
    schema = "test_" + uuid.uuid4().hex
    with admin_engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    application = None
    try:
        # Per-test schema keeps RLS/pool behaviour identical to production
        # while isolating each test's tables.
        runtime_url = _with_search_path(PG_TARGET, schema)
        application = create_app(runtime_url, testing=True)
        yield application
    finally:
        if application is not None:
            _flush_test_cache(application)
            application.state.engine.dispose()
        with admin_engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        admin_engine.dispose()


@pytest.fixture
def client(app) -> TestClient:
    engine: Engine = app.state.engine
    with TestClient(app, follow_redirects=False) as c:
        yield c
    engine.dispose()
