"""Enterprise security, FastAPI RBAC coverage, compliance, pagination, and runtime tests."""

from __future__ import annotations

import io
import json
import pathlib
import re
import threading

import pytest
from ai_sales.app import create_app
from ai_sales.config import ROOT_DIR, ConfigError, load_settings
from ai_sales.core.context import require_csrf
from ai_sales.core.security import hash_password, make_unsubscribe_token, sign_webhook, verify_password
from ai_sales.db import set_rls_tenant, upsert
from ai_sales.db.tables import workspace
from ai_sales.services import delivery as delivery_service
from ai_sales.services.ai.model_connection import credentials, rotate_all, save_connection
from ai_sales.services.common import FIELDS
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

STRONG = "a" * 40
OTHER = "b" * 40


def post(client: TestClient, url: str, **fields):
    token = client.get("/api/v1/workspace").json()["csrf"]
    file_arg = fields.pop("file", None)
    fields["token"] = token
    if file_arg is not None:
        bio, filename = file_arg
        return client.post(url, data=fields, files={"file": (filename, bio)})
    return client.post(url, data=fields)


def register(client: TestClient, email: str = "owner@example.org", password: str = "correct-horse-1"):
    return post(client, "/register", company="加固测试", name="管理员", email=email, password=password)


# --- Configuration fail-fast -------------------------------------------------


def test_production_refuses_weak_settings(monkeypatch):
    monkeypatch.setenv("SALES_ENV", "production")
    monkeypatch.setenv("SALES_SECRET", "short")
    monkeypatch.delenv("SALES_ENC_KEY", raising=False)
    settings = load_settings()
    with pytest.raises(ConfigError) as error:
        settings.validate_runtime("/tmp/demo.sqlite3")
    message = str(error.value)
    assert "SALES_SECRET" in message and "SALES_ENC_KEY" in message and "PostgreSQL" in message


def test_production_rejects_shared_secret(monkeypatch):
    monkeypatch.setenv("SALES_ENV", "production")
    monkeypatch.setenv("SALES_SECRET", STRONG)
    monkeypatch.setenv("SALES_ENC_KEY", STRONG)
    settings = load_settings()
    with pytest.raises(ConfigError, match="不能与"):
        settings.validate_runtime("postgresql://db/sales")


def test_production_accepts_strong_settings(monkeypatch):
    monkeypatch.setenv("SALES_ENV", "production")
    monkeypatch.setenv("SALES_SECRET", STRONG)
    monkeypatch.setenv("SALES_ENC_KEY", OTHER)
    monkeypatch.delenv("SALES_DEMO", raising=False)
    monkeypatch.delenv("SALES_COOKIE_SECURE", raising=False)
    settings = load_settings()
    settings.validate_runtime("postgresql://db/sales")
    assert not settings.demo_enabled and settings.secure_cookie and not settings.docs_enabled


def test_development_defaults(monkeypatch):
    for name in ("SALES_ENV", "SALES_DEMO", "SALES_COOKIE_SECURE", "SALES_OPENAPI_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    settings = load_settings()
    assert settings.demo_enabled and not settings.secure_cookie and settings.docs_enabled


# --- HTTP Security Baseline & Observability ----------------------------------


def test_security_headers_and_request_id(app):
    with TestClient(app, follow_redirects=False) as client:
        for url in ("/", "/api/v1/workspace", "/static/style.css"):
            resp = client.get(url, headers={"X-Request-ID": "trace-abc-123"})
            headers = resp.headers
            assert "script-src 'self'" in headers["content-security-policy"]
            assert headers["x-frame-options"] == "DENY"
            assert headers["x-content-type-options"] == "nosniff"
            assert headers["x-request-id"] == "trace-abc-123"
        assert "strict-transport-security" not in resp.headers

    with TestClient(app, base_url="https://localhost", follow_redirects=False) as secure_client:
        secure = secure_client.get("/api/v1/health").headers
        assert "max-age" in secure["strict-transport-security"]
        assert secure["x-request-id"]


def test_kubernetes_probes_and_openapi(tmp_path, monkeypatch):
    app = create_app(tmp_path / "probes.db", testing=True)
    with TestClient(app) as client:
        assert client.get("/api/v1/livez").json() == {"ok": True}
        assert client.get("/api/v1/readyz").json()["ok"] is True
        openapi = client.get("/openapi.json")
        assert openapi.status_code == 200 and "/api/v1/workspace" in openapi.json()["paths"]

    monkeypatch.setenv("SALES_OPENAPI_ENABLED", "0")
    no_docs = create_app(tmp_path / "nodocs.db", testing=True)
    with TestClient(no_docs) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404


def test_templates_have_no_inline_handlers():
    for path in pathlib.Path(ROOT_DIR, "templates").glob("*.html"):
        assert not re.search(r'\son[a-z]+="', path.read_text(encoding="utf-8")), path.name


def test_session_cookie_flags(client):
    resp = client.get("/")
    set_cookie = resp.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie and "samesite=strict" in set_cookie


def test_body_size_limit_returns_413(tmp_path, monkeypatch):
    monkeypatch.setenv("SALES_MAX_CONTENT_LENGTH", "2048")
    small_app = create_app(tmp_path / "small.db", testing=True)
    with TestClient(small_app, follow_redirects=False) as client:
        resp = client.post("/api/v1/scan", content=b"x" * 4096)
        assert resp.status_code == 413
        assert "过长" in resp.json()["message"]


# --- Declarative RBAC & CSRF Route Coverage Guard ----------------------------


def _collect_dependencies(dependant):
    found = []
    for sub in dependant.dependencies:
        if sub.call is not None:
            found.append(sub.call)
        found.extend(_collect_dependencies(sub))
    return found


def test_every_route_declares_access_policy_and_csrf(app):
    """Fail immediately if a new route is added without an explicit access policy or CSRF guard."""
    csrf_exempt_posts = {"/unsubscribe/{token}", "/api/v1/webhooks/bounce"}
    docs_paths = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
    checked = 0
    for route in app.routes:
        if not isinstance(route, APIRoute) or route.path in docs_paths:
            continue
        checked += 1
        deps = _collect_dependencies(route.dependant)
        policies = [getattr(fn, "_access_policy", None) for fn in deps if getattr(fn, "_access_policy", None)]
        assert policies, f"Route {route.methods} {route.path} missing declarative _access_policy dependency"
        if "POST" in route.methods and route.path not in csrf_exempt_posts:
            assert require_csrf in deps, f"POST route {route.path} missing require_csrf dependency"
    assert checked >= 50


# --- Demo Mode Gating --------------------------------------------------------


def test_demo_disabled_requires_login(app):
    app.state.demo = False
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/").headers["location"] == "/login"
        assert client.get("/customers").headers["location"] == "/login"
        assert client.get("/login").status_code == 200
        assert client.get("/api/v1/customers").status_code == 401
        guest = client.get("/api/v1/workspace").json()
        assert guest["role"] == "guest" and guest["csrf"] and "tasks" in guest
        assert post(client, "/switch").headers["location"] == "/login"
        assert (
            post(
                client, "/api/v1/models/test", model="x", base="https://api.openai.com/v1", key="k"
            ).status_code
            == 401
        )
        assert register(client).status_code == 302
        assert client.get("/").status_code == 200


# --- Brute-Force Throttling & Password Hashing -------------------------------


def test_login_lockout(app):
    with TestClient(app, follow_redirects=False) as client:
        register(client)
        post(client, "/logout")
        for _ in range(5):
            assert (
                post(client, "/login", email="owner@example.org", password="wrong-password").status_code
                == 302
            )
        locked = post(client, "/login", email="owner@example.org", password="correct-horse-1")
        assert locked.status_code == 429
        api_locked = post(client, "/api/v1/login", email="owner@example.org", password="correct-horse-1")
        assert api_locked.status_code == 429 and "频繁" in api_locked.json()["message"]
        # Other accounts are not locked by one account's failures.
        other = TestClient(app, follow_redirects=False)
        assert post(other, "/login", email="nobody@example.org", password="whatever-1").status_code == 302


def test_successful_login_resets_counter(client):
    register(client)
    post(client, "/logout")
    for _ in range(4):
        post(client, "/login", email="owner@example.org", password="wrong-password")
    assert (
        post(client, "/login", email="owner@example.org", password="correct-horse-1").headers["location"]
        == "/"
    )
    post(client, "/logout")
    for _ in range(4):
        post(client, "/login", email="owner@example.org", password="wrong-password")
    assert (
        post(client, "/login", email="owner@example.org", password="correct-horse-1").headers["location"]
        == "/"
    )


def test_register_rate_limit(client):
    for i in range(10):
        register(client, email=f"r{i}@example.org")
        post(client, "/logout")
    assert register(client, email="r99@example.org").status_code == 429


def test_password_hash_supports_scrypt_and_pbkdf2():
    scrypt_hash = hash_password("enterprise-pass-9")
    assert scrypt_hash.startswith("scrypt:")
    assert verify_password(scrypt_hash, "enterprise-pass-9")
    assert not verify_password(scrypt_hash, "wrong-pass")
    # Legacy Werkzeug pbkdf2:sha256 format compatibility
    import hashlib

    salt = "legacySalt123456"
    digest = hashlib.pbkdf2_hmac("sha256", b"legacy-pass-1", salt.encode(), 1000).hex()
    pbkdf2_hash = f"pbkdf2:sha256:1000${salt}${digest}"
    assert verify_password(pbkdf2_hash, "legacy-pass-1")
    assert not verify_password(pbkdf2_hash, "other")


# --- Encryption Key Split & Rotation -----------------------------------------


def test_legacy_secret_still_decrypts_and_rotates(app, monkeypatch):
    app.state.testing = False
    base = "https://api.openai.com/v1"
    db_url = app.state.db_url
    with app.state.engine.begin() as conn:
        conn.execute(
            upsert(conn, workspace, {"id": 3, "name": "密钥测试"}, index_elements=["id"], do_nothing=True)
        )

    monkeypatch.delenv("SALES_ENC_KEY", raising=False)
    monkeypatch.delenv("SALES_ENC_KEYS_PREVIOUS", raising=False)
    monkeypatch.setenv("SALES_SECRET", STRONG)
    with app.state.engine.begin() as conn:
        set_rls_tenant(conn, 3)
        save_connection(conn, 3, base, ["gpt-x"], "sk-legacy", db_url=db_url)

    # Split keys: old session secret still decrypts prior to rotation.
    monkeypatch.setenv("SALES_ENC_KEY", OTHER)
    with app.state.engine.begin() as conn:
        set_rls_tenant(conn, 3)
        assert credentials(conn, 3, "gpt-x", db_url=db_url)[2] == "sk-legacy"
        rotated, failed = rotate_all(conn, db_url=db_url)
        assert rotated == [3] and not failed

    # After rotation, changing session secret does not affect decryption.
    monkeypatch.setenv("SALES_SECRET", "c" * 40)
    with app.state.engine.connect() as conn:
        set_rls_tenant(conn, 3)
        assert credentials(conn, 3, "gpt-x", db_url=db_url)[2] == "sk-legacy"

    # Retiring SALES_ENC_KEY works via SALES_ENC_KEYS_PREVIOUS.
    monkeypatch.setenv("SALES_ENC_KEY", "d" * 40)
    with app.state.engine.connect() as conn:
        set_rls_tenant(conn, 3)
        with pytest.raises(ValueError):
            credentials(conn, 3, "gpt-x", db_url=db_url)
    monkeypatch.setenv("SALES_ENC_KEYS_PREVIOUS", OTHER)
    with app.state.engine.connect() as conn:
        set_rls_tenant(conn, 3)
        assert credentials(conn, 3, "gpt-x", db_url=db_url)[2] == "sk-legacy"


# --- Marketing Email Compliance: One-Click Unsubscribe & Bounce Webhook ------


def test_one_click_unsubscribe_and_bounce_webhook(tmp_path, monkeypatch):
    monkeypatch.setenv("SALES_BOUNCE_WEBHOOK_SECRET", "webhook-test-secret")
    app = create_app(tmp_path / "compliance.db", testing=True)
    with TestClient(app, follow_redirects=False) as client:
        register(client)
        raw = ",".join(FIELDS) + "\n".join(
            [
                "\n合规客户,李总,optout@example.com,2020-01-01,演示",
                "退信客户,赵总,bounce@example.com,2020-01-01,演示",
            ]
        )
        post(client, "/import", file=(io.BytesIO(raw.encode()), "c.csv"))
        post(client, "/scan")
        assert len(client.get("/api/v1/workspace").json()["tasks"]) == 2

        # Invalid token rejected.
        assert client.get("/unsubscribe/invalid.token").status_code == 400

        # Valid RFC 8058 POST one-click unsubscribe blocks customer & cancels pending task.
        token = make_unsubscribe_token(app.state.secret_key, 3, "optout@example.com")
        res = client.post(f"/unsubscribe/{token}")
        assert res.status_code == 200 and res.json()["ok"] is True
        post(client, "/scan")
        tasks = client.get("/api/v1/workspace").json()["tasks"]
        assert [t["email"] for t in tasks] == ["bounce@example.com"]

        # Unsigned bounce webhook rejected.
        body = json.dumps(
            {"tenant_id": 3, "email": "bounce@example.com", "event_type": "hard_bounce", "detail": "550"}
        ).encode()
        assert client.post("/api/v1/webhooks/bounce", content=body).status_code == 403

        # Properly HMAC-signed hard bounce suppresses customer & cancels pending task.
        sig = sign_webhook("webhook-test-secret", body)
        ok = client.post(
            "/api/v1/webhooks/bounce",
            content=body,
            headers={"X-Webhook-Signature": f"sha256={sig}", "Content-Type": "application/json"},
        )
        assert ok.status_code == 200 and ok.json()["suppressed_customers"] == 1
        assert client.get("/api/v1/workspace").json()["tasks"] == []


# --- Pagination & Per-Tenant Timezone ----------------------------------------


def test_pagination_and_tenant_timezone(client):
    register(client)
    lines = [",".join(FIELDS)] + [
        f"公司{i},联系人{i},u{i}@example.com,2020-01-0{i},演示" for i in range(1, 6)
    ]
    post(client, "/import", file=(io.BytesIO("\n".join(lines).encode()), "p.csv"))

    p1 = client.get("/api/v1/customers?page=1&page_size=2").json()
    p2 = client.get("/api/v1/customers?page=2&page_size=2").json()
    assert len(p1["customers"]) == 2 and len(p2["customers"]) == 2
    assert p1["pagination"] == {"page": 1, "page_size": 2, "total": 5, "pages": 3}
    assert {c["email"] for c in p1["customers"]}.isdisjoint({c["email"] for c in p2["customers"]})

    # Per-tenant timezone update & validation
    assert (
        post(
            client, "/agent", agent="顾问", tone="专业", model="", enabled="on", timezone="Bad/Zone"
        ).status_code
        == 400
    )
    assert (
        post(client, "/agent", agent="顾问", tone="专业", model="", enabled="on", timezone="UTC").status_code
        == 302
    )
    assert client.get("/api/v1/workspace").json()["timezone"] == "UTC"


# --- Worker Graceful Shutdown ------------------------------------------------


def test_worker_loop_stops_on_signal(app):
    stop = threading.Event()
    stop.set()
    delivery_service.run_worker(app.state.engine, app.state.settings, app.state.secret_key, stop, interval=0)

    calls = []
    original = delivery_service.tick
    try:
        delivery_service.tick = lambda *a, **kw: (calls.append(1), stop.set())
        stop.clear()
        thread = threading.Thread(
            target=delivery_service.run_worker,
            args=(app.state.engine, app.state.settings, app.state.secret_key, stop, 0),
        )
        thread.start()
        thread.join(5)
        assert not thread.is_alive() and calls == [1]
    finally:
        delivery_service.tick = original


def test_postgres_rls_enforces_tenant_isolation(app):
    """Under a non-superuser PostgreSQL role, FORCE RLS blocks cross-tenant raw SQL."""
    from sqlalchemy import text
    from sqlalchemy.exc import ProgrammingError

    if app.state.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL-only RLS verification")
    with app.state.engine.connect() as conn:
        is_super = conn.execute(text("SELECT current_setting('is_superuser')")).scalar()
    if is_super == "on":
        pytest.skip("Superusers bypass RLS; run as NOSUPERUSER NOBYPASSRLS role")

    with TestClient(app, follow_redirects=False) as client:
        register(client, email="t3@example.org")
        raw = ",".join(FIELDS) + "\n隔离客户,李总,iso@example.com,2020-01-01,演示"
        post(client, "/import", file=(io.BytesIO(raw.encode()), "c.csv"))

    # Tenant 4 sees 0 rows from tenant 3 even without a WHERE clause.
    with app.state.engine.connect() as conn:
        set_rls_tenant(conn, 4)
        visible = conn.execute(text("SELECT count(*) FROM customer")).scalar()
    assert visible == 0

    # Tenant 4 cannot INSERT a row claiming tenant_id = 3.
    with pytest.raises(ProgrammingError), app.state.engine.begin() as conn:
        set_rls_tenant(conn, 4)
        conn.execute(
            text(
                "INSERT INTO customer(tenant_id,owner,company,contact,email,due,note) "
                "VALUES(3,'x@e.com','Co','C','x@e.com','2020-01-01','n')"
            )
        )
