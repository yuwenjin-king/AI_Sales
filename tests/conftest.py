"""Shared fixtures: per-test database isolation (SQLite or PostgreSQL) and Redis cleanup.

Set ``SALES_TEST_POSTGRES`` (e.g. ``postgresql://sales:pass@127.0.0.1:5432/sales``)
to run the suite against PostgreSQL 16 with per-test schemas, exercising RLS,
tenant locks and the queue pool. Set ``SALES_REDIS_URL`` to a *dedicated* test
Redis; every test tears down the shared ``sales:*`` keys so cross-test state
(throttle counters, circuit breaker, RPM windows) cannot leak.
"""

from __future__ import annotations

import os
import uuid

import pytest
from ai_sales.app import create_app
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

PG_TARGET = os.getenv("SALES_TEST_POSTGRES", "").strip()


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
def app(tmp_path):
    if not PG_TARGET:
        application = create_app(tmp_path / "test.db", testing=True)
        try:
            yield application
        finally:
            _flush_test_cache(application)
        return

    admin_engine = create_engine(PG_TARGET, future=True)
    schema = "test_" + uuid.uuid4().hex
    with admin_engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        # Per-test schema keeps RLS/pool behaviour identical to production
        # while isolating each test's tables.
        application = create_app(PG_TARGET + "?options=-csearch_path%3D" + schema, testing=True)
        yield application
    finally:
        _flush_test_cache(application)
        with admin_engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin_engine.dispose()


@pytest.fixture
def client(app) -> TestClient:
    engine: Engine = app.state.engine
    with TestClient(app, follow_redirects=False) as c:
        yield c
    engine.dispose()
