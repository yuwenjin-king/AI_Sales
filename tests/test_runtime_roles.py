"""PostgreSQL role-separation, audit immutability, and RLS pool tests (A1)."""

from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from ai_sales.app import create_app
from ai_sales.config import ConfigError
from ai_sales.db import set_rls_tenant
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

PG_TARGET = os.getenv("SALES_TEST_POSTGRES", "").strip()
PG_MIGRATE = os.getenv("SALES_TEST_POSTGRES_MIGRATE", "").strip() or PG_TARGET


def _require_postgres(app) -> None:
    if app.state.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL-only role/RLS verification")


def test_runtime_role_audit_append_only_and_no_ddl(app):
    """Runtime account can append audit rows but cannot mutate them or change schema."""
    _require_postgres(app)
    engine = app.state.engine

    with engine.connect() as conn:
        role_row = conn.execute(
            text(
                "SELECT current_user, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole "
                "FROM pg_roles WHERE rolname = current_user"
            )
        ).first()
    assert role_row is not None
    role, is_super, bypass_rls, createdb, createrole = role_row
    assert role and not is_super and not bypass_rls and not createdb and not createrole

    # INSERT succeeds as the runtime role under RLS tenant context.
    with engine.begin() as conn:
        set_rls_tenant(conn, 1)
        conn.execute(
            text(
                "INSERT INTO audit_log "
                "(tenant_id, actor, role, action, resource, detail, ip, request_id, created_at) "
                "VALUES (1, 'runtime@example.org', 'sales', 'role_probe', '', '', '', '', :now)"
            ),
            {"now": datetime.now(timezone.utc)},
        )
    with engine.connect() as conn:
        set_rls_tenant(conn, 1)
        assert (
            conn.execute(
                text("SELECT count(*) FROM audit_log WHERE action = 'role_probe'")
            ).scalar()
            == 1
        )

    # UPDATE / DELETE / TRUNCATE are denied (no privilege and triggers backstop).
    with pytest.raises(ProgrammingError), engine.begin() as conn:
        set_rls_tenant(conn, 1)
        conn.execute(text("UPDATE audit_log SET detail = 'tampered' WHERE action = 'role_probe'"))
    with pytest.raises(ProgrammingError), engine.begin() as conn:
        set_rls_tenant(conn, 1)
        conn.execute(text("DELETE FROM audit_log WHERE action = 'role_probe'"))
    with pytest.raises(ProgrammingError), engine.begin() as conn:
        conn.execute(text("TRUNCATE audit_log"))

    # Runtime role has no DDL/ownership/trigger rights.
    for statement in (
        "CREATE TABLE runtime_rogue (id integer)",
        "DROP TABLE customer",
        "ALTER TABLE customer ADD COLUMN rogue integer",
        "DROP TRIGGER trg_audit_log_no_truncate ON audit_log",
        "CREATE TRIGGER runtime_trigger BEFORE UPDATE ON customer "
        "FOR EACH ROW EXECUTE FUNCTION audit_log_immutable()",
    ):
        with pytest.raises(ProgrammingError), engine.begin() as conn:
            conn.execute(text(statement))

    with engine.connect() as conn:
        owned = conn.execute(
            text(
                "SELECT count(*) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() "
                "AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)"
            )
        ).scalar()
        can_create_schema = conn.execute(
            text("SELECT has_schema_privilege(current_user, current_schema(), 'CREATE')")
        ).scalar()
    assert owned == 0 and can_create_schema is False


def test_runtime_role_mismatch_fails_startup(app, monkeypatch):
    """Pointing the app at the owner/migration role must fail before serving."""
    _require_postgres(app)
    options = make_url(app.state.db_url).query.get("options")
    bad_url = make_url(PG_MIGRATE)
    if options:
        bad_url = bad_url.update_query_dict({"options": options})
    monkeypatch.setenv("SALES_AUTO_MIGRATE", "0")
    with pytest.raises(ConfigError, match="运行角色"):
        create_app(bad_url.render_as_string(hide_password=False), testing=True)


def test_postgres_rls_alternating_pooled_connections(app):
    """Alternating pooled connections across tenants cannot cross-read/write data."""
    _require_postgres(app)
    engine = app.state.engine

    # Seed two tenants' customers, knowledge (articles), usage, and audit rows.
    with engine.begin() as conn:
        tenant_a = int(
            conn.execute(text("INSERT INTO workspace (name) VALUES ('RLS-A') RETURNING id")).scalar()
        )
        tenant_b = int(
            conn.execute(text("INSERT INTO workspace (name) VALUES ('RLS-B') RETURNING id")).scalar()
        )
    for tenant_id, label in ((tenant_a, "A"), (tenant_b, "B")):
        with engine.begin() as conn:
            set_rls_tenant(conn, tenant_id)
            conn.execute(
                text(
                    "INSERT INTO customer (tenant_id, owner, company, contact, email, due, note) "
                    "VALUES (:tid, 'owner@example.org', :company, '联系人', :email, '2030-01-01', 'note')"
                ),
                {
                    "tid": tenant_id,
                    "company": f"客户-{label}",
                    "email": f"tenant-{label.lower()}@example.com",
                },
            )
            conn.execute(
                text(
                    "INSERT INTO article (tenant_id, title, keyword, content, published) "
                    "VALUES (:tid, :title, '产品', :content, 1)"
                ),
                {
                    "tid": tenant_id,
                    "title": f"知识-{label}",
                    "content": f"仅{label}可见",
                },
            )
            conn.execute(
                text(
                    "INSERT INTO llm_usage "
                    "(tenant_id, call_id, model, purpose, prompt_tokens, completion_tokens, "
                    " total_tokens, latency_ms, status, created_at) "
                    "VALUES (:tid, :cid, 'rls-model', 'chat', 1, 1, 2, 1, 'ok', :now)"
                ),
                {
                    "tid": tenant_id,
                    "cid": f"call-{label}",
                    "now": datetime.now(timezone.utc),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO audit_log "
                    "(tenant_id, actor, role, action, resource, detail, ip, request_id, created_at) "
                    "VALUES (:tid, 'owner@example.org', 'admin', :action, '', '', '', '', :now)"
                ),
                {
                    "tid": tenant_id,
                    "action": f"rls-{label}",
                    "now": datetime.now(timezone.utc),
                },
            )

    checks = (
        "SELECT count(*) FROM customer",
        "SELECT count(*) FROM article",
        "SELECT count(*) FROM llm_usage",
        "SELECT count(*) FROM audit_log",
    )

    # Hold multiple pooled connections and alternate tenant context on each.
    with engine.connect() as conn_a, engine.connect() as conn_b, engine.connect() as conn_c:
        for conn in (conn_a, conn_b, conn_c):
            for tid, other in ((tenant_a, tenant_b), (tenant_b, tenant_a)):
                set_rls_tenant(conn, tid)
                assert [int(conn.execute(text(q)).scalar()) for q in checks] == [1, 1, 1, 1]
                company = conn.execute(text("SELECT company FROM customer")).scalar_one()
                assert company.endswith("A" if tid == tenant_a else "B")
                # Cross-tenant UPDATE/DELETE affects zero rows, not the other tenant.
                result = conn.execute(
                    text("UPDATE customer SET company = 'hacked' WHERE tenant_id = :other"),
                    {"other": other},
                )
                assert result.rowcount == 0
                result = conn.execute(
                    text("DELETE FROM article WHERE tenant_id = :other"), {"other": other}
                )
                assert result.rowcount == 0
                # Cross-tenant INSERT is rejected by the RLS WITH CHECK policy.
                with pytest.raises(ProgrammingError):
                    conn.execute(
                        text(
                            "INSERT INTO customer "
                            "(tenant_id, owner, company, contact, email, due, note) "
                            "VALUES (:other, 'owner@example.org', '越权', '联系人', "
                            "        'cross@example.com', '2030-01-01', 'note')"
                        ),
                        {"other": other},
                    )
                conn.rollback()
            # Context is transaction-local: a fresh transaction sees no tenant rows.
            conn.rollback()
            assert int(conn.execute(text("SELECT count(*) FROM customer")).scalar()) == 0

    # Data for both tenants remains intact and export source queries stay isolated.
    for tenant_id, label in ((tenant_a, "A"), (tenant_b, "B")):
        with engine.begin() as conn:
            set_rls_tenant(conn, tenant_id)
            rows = conn.execute(
                text("SELECT company FROM customer ORDER BY id")
            ).scalars().all()
            assert rows == [f"客户-{label}"]
            assert conn.execute(
                text("SELECT count(*) FROM audit_log WHERE action = :action"),
                {"action": f"rls-{label}"},
            ).scalar() == 1
