"""Phase-4 enterprise tests: Prometheus metrics, audit trail, LLM budgets, circuit breaker, cache, evals."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time

import requests
from ai_sales.app import create_app
from ai_sales.cli import build_cli
from ai_sales.db import set_rls_tenant
from ai_sales.evals.runner import run_evals
from ai_sales.services.ai.copilot import _build_tfidf_index, retrieve
from ai_sales.services.common import FIELDS
from click.testing import CliRunner
from fastapi.testclient import TestClient


def post(client: TestClient, url: str, headers: dict[str, str] | None = None, **fields):
    token = client.get("/api/v1/workspace").json()["csrf"]
    file_arg = fields.pop("file", None)
    fields["token"] = token
    if file_arg is not None:
        bio, filename = file_arg
        return client.post(url, data=fields, files={"file": (filename, bio)}, headers=headers)
    return client.post(url, data=fields, headers=headers)


def register(client: TestClient, email: str = "admin@example.org", company: str = "治理企业"):
    resp = post(
        client, "/register", company=company, name="管理员", email=email, password="secure-password-1"
    )
    assert resp.status_code == 302


def upload_one(client: TestClient):
    raw = ",".join(FIELDS) + "\n治理客户,张总,c@example.com,2020-01-01,希望预约产品演示"
    post(client, "/import", file=(io.BytesIO(raw.encode()), "c.csv"))
    post(client, "/scan")


# --- Prometheus Metrics ------------------------------------------------------


def test_prometheus_metrics_and_bearer_protection(tmp_path, monkeypatch):
    monkeypatch.setenv("SALES_METRICS_TOKEN", "scrape-secret-xyz")
    app = create_app(tmp_path / "metrics.db", testing=True)
    with TestClient(app, follow_redirects=False) as client:
        register(client)
        upload_one(client)
        client.get("/profile/1")

        # Missing or wrong Bearer token rejected.
        assert client.get("/api/v1/metrics").status_code == 403
        assert client.get("/api/v1/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 403

        # Valid Bearer token returns Prometheus exposition format with templated route labels.
        res = client.get("/api/v1/metrics", headers={"Authorization": "Bearer scrape-secret-xyz"})
        assert res.status_code == 200
        body = res.text
        assert "ai_sales_http_requests_total" in body
        assert 'route="/profile/{cid}"' in body
        assert 'route="/profile/1"' not in body
        assert "ai_sales_auth_events_total" in body

    monkeypatch.setenv("SALES_METRICS_ENABLED", "0")
    disabled_app = create_app(tmp_path / "metrics_off.db", testing=True)
    with TestClient(disabled_app) as client:
        assert client.get("/api/v1/metrics").status_code == 404


def test_metrics_multiprocess_aggregation(tmp_path):
    """With PROMETHEUS_MULTIPROC_DIR set, scrapes aggregate values from other processes."""
    script = (
        "import os\n"
        f"os.environ['PROMETHEUS_MULTIPROC_DIR'] = {str(tmp_path)!r}\n"
        "from ai_sales.core.metrics import observe_auth, render_metrics\n"
        "observe_auth('login_ok')\n"
        "observe_auth('login_throttled')\n"
        "body, _ = render_metrics()\n"
        "assert b'ai_sales_auth_events_total' in body, body\n"
        "line = [l for l in body.decode().splitlines() if l.startswith('ai_sales_auth_events_total')]\n"
        "values = {l.split('{')[1].split('}')[0]: l.rsplit(' ', 1)[1] for l in line}\n"
        "assert values.get('event=\"login_ok\"', '0') == '1.0'\n"
        "assert values.get('event=\"login_throttled\"', '0') == '1.0'\n"
    )
    completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr


# --- Enterprise Audit Trail --------------------------------------------------


def test_audit_trail_isolation_and_operator_view(app):
    with TestClient(app, follow_redirects=False) as admin:
        register(admin, "a@example.org", "企业A")
        upload_one(admin)
        post(
            admin,
            "/tasks/1/approve",
            headers={"X-Request-ID": "req-approve-99"},
            version=1,
            subject="演示确认",
            body="您好，确认演示时间。",
            confirm="yes",
        )
        post(
            admin,
            "/team",
            role="sales",
            team="一组",
            email="s@example.org",
            name="销售",
            password="secure-password-1",
        )
        post(admin, "/team/2/toggle")

        # Sales role cannot view audit logs.
        sales = TestClient(app, follow_redirects=False)
        post(admin, "/team/2/toggle")  # reactivate
        post(sales, "/login", email="s@example.org", password="secure-password-1")
        assert sales.get("/api/v1/audit").status_code == 403

        # Admin sees correlated request_id & actions for own tenant only.
        logs = admin.get("/api/v1/audit").json()
        actions = [item["action"] for item in logs["items"]]
        assert "register" in actions
        assert "task_approve" in actions
        assert "member_create" in actions
        assert "member_toggle" in actions
        approve_entry = next(item for item in logs["items"] if item["action"] == "task_approve")
        assert approve_entry["request_id"] == "req-approve-99"

        # Filtered query works.
        filtered = admin.get("/api/v1/audit?action=task_approve").json()
        assert len(filtered["items"]) == 1

        # Cross-tenant audit query forbidden for normal admin.
        other = TestClient(app, follow_redirects=False)
        register(other, "b@example.org", "企业B")
        assert admin.get("/api/v1/audit?tenant_id=4").status_code == 403

        # Operator can inspect cross-tenant audit logs.
        runner = CliRunner()
        assert runner.invoke(build_cli(app.state.db_url), ["operator", "b@example.org"]).exit_code == 0
        other.get("/")
        post(other, "/login", email="b@example.org", password="secure-password-1")
        cross = other.get("/api/v1/audit?tenant_id=3").json()
        assert any(item["action"] == "task_approve" for item in cross["items"])


# --- LLM Usage Tracking & Monthly Token Budget -------------------------------


def test_llm_usage_tracking_and_monthly_budget(client, monkeypatch):
    monkeypatch.setenv("SALES_MODEL_URL", "https://example.invalid/chat/completions")
    monkeypatch.setenv("SALES_MODELS", "budget-model")
    register(client)
    post(client, "/agent", agent="顾问", tone="专业", model="budget-model", enabled="on")
    upload_one(client)

    calls = []

    def fake_post(url, **kwargs):
        calls.append(url)
        resp = requests.Response()
        resp.status_code = 200
        draft = {
            "subject": "演示",
            "body": "请问何时方便？",
            "summary": "预约演示",
            "recommendation": "确认时间",
        }
        resp._content = json.dumps(
            {
                "choices": [{"message": {"content": json.dumps(draft)}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 80, "total_tokens": 200},
            }
        ).encode()
        return resp

    monkeypatch.setattr(requests, "post", fake_post)
    post(client, "/api/v1/tasks/1/generate", version=1)
    assert len(calls) == 1

    usage = client.get("/api/v1/usage").json()
    assert usage["calls"] == 1
    assert usage["prompt_tokens"] == 120
    assert usage["completion_tokens"] == 80
    assert usage["total_tokens"] == 200
    assert usage["by_model"][0]["model"] == "budget-model"

    # Set a monthly budget equal to already-used tokens (200) -> next call blocked locally!
    assert post(client, "/api/v1/usage/budget", monthly_token_limit=-5).status_code == 400
    assert post(client, "/api/v1/usage/budget", monthly_token_limit=200).status_code == 200

    usage_capped = client.get("/api/v1/usage").json()
    assert usage_capped["monthly_limit"] == 200 and usage_capped["remaining_tokens"] == 0

    # Calling generate again must NOT hit requests.post; it safely keeps the existing draft.
    post(client, "/tasks/1/generate", version=2)
    assert len(calls) == 1


# --- Per-Model Circuit Breaker -----------------------------------------------


def test_llm_circuit_breaker_opens_and_recovers(tmp_path, monkeypatch):
    monkeypatch.setenv("SALES_CIRCUIT_FAIL_THRESHOLD", "2")
    monkeypatch.setenv("SALES_CIRCUIT_COOLDOWN_SECONDS", "1")
    monkeypatch.setenv("SALES_MODEL_RETRIES", "0")
    app = create_app(tmp_path / "cb.db", testing=True)
    with TestClient(app, follow_redirects=False) as client:
        base = "https://api.openai.com/v1"
        attempts = []
        should_fail = True

        def fake_post(url, **kwargs):
            attempts.append(url)
            resp = requests.Response()
            if should_fail:
                resp.status_code = 503
                resp._content = b'{"error":"overloaded"}'
            else:
                resp.status_code = 200
                draft = {"subject": "演示", "body": "请问人数？", "summary": "人数", "recommendation": "确认"}
                resp._content = json.dumps(
                    {"choices": [{"message": {"content": json.dumps(draft)}}]}
                ).encode()
            return resp

        monkeypatch.setattr(requests, "post", fake_post)
        # 2 consecutive 503 failures trip the breaker.
        r1 = post(client, "/api/v1/models/test", base=base, key="sk-test", model="gpt-cb")
        r2 = post(client, "/api/v1/models/test", base=base, key="sk-test", model="gpt-cb")
        assert not r1.json()["ok"] and not r2.json()["ok"]
        assert len(attempts) == 2

        # 3rd call fast-fails via circuit breaker without touching requests.post!
        r3 = post(client, "/api/v1/models/test", base=base, key="sk-test", model="gpt-cb")
        assert not r3.json()["ok"] and "熔断" in r3.json()["detail"]
        assert len(attempts) == 2

        # After cooldown, a healthy response closes the breaker cleanly.
        time.sleep(1.1)
        should_fail = False
        r4 = post(client, "/api/v1/models/test", base=base, key="sk-test", model="gpt-cb")
        assert r4.json()["ok"] and len(attempts) == 3


# --- TF-IDF Retrieval Index Caching ------------------------------------------


def test_tfidf_retrieval_index_cache(client):
    register(client)
    post(client, "/knowledge", title="权限指南", keyword="RBAC", content="支持多角色权限管理与审批流。")
    post(client, "/knowledge", id=1)

    _build_tfidf_index.cache_clear()
    with client.app.state.engine.connect() as conn:
        set_rls_tenant(conn, 3)
        first = retrieve(conn, 3, "权限管理")
        second = retrieve(conn, 3, "审批流")
        info = _build_tfidf_index.cache_info()
    assert first and second
    assert info.misses == 1 and info.hits == 1

    # Publishing a new article immediately produces a new cache entry (no stale cache).
    post(client, "/knowledge", title="私有化部署", keyword="私有化", content="支持容器和离线部署。")
    post(client, "/knowledge", id=2)
    with client.app.state.engine.connect() as conn:
        set_rls_tenant(conn, 3)
        third = retrieve(conn, 3, "私有化")
        info_after = _build_tfidf_index.cache_info()
    assert third[0]["title"] == "私有化部署"
    assert info_after.misses == 2


# --- Offline AI Policy & Safety Evaluation Suite -----------------------------


def test_offline_ai_evals_and_cli():
    report = run_evals()
    assert report["ok"] is True
    assert report["pass_rate"] == 1.0
    assert report["total"] >= 25

    runner = CliRunner()
    res = runner.invoke(build_cli(), ["eval", "--json-output"])
    assert res.exit_code == 0
    parsed = json.loads(res.output)
    assert parsed["ok"] is True and parsed["passed"] == parsed["total"]


def test_audit_log_is_immutable_in_db(client):
    """Database triggers prevent UPDATE and DELETE on audit_log (SQLite & PostgreSQL)."""
    import pytest
    from sqlalchemy import text
    from sqlalchemy.exc import DatabaseError

    register(client)
    with client.app.state.engine.connect() as conn:
        set_rls_tenant(conn, 3)
        aid = conn.execute(text("SELECT id FROM audit_log LIMIT 1")).scalar()
    assert aid is not None

    with pytest.raises(DatabaseError), client.app.state.engine.begin() as conn:
        set_rls_tenant(conn, 3)
        conn.execute(text("UPDATE audit_log SET action = 'tampered' WHERE id = :id"), {"id": aid})

    with pytest.raises(DatabaseError), client.app.state.engine.begin() as conn:
        set_rls_tenant(conn, 3)
        conn.execute(text("DELETE FROM audit_log WHERE id = :id"), {"id": aid})


def test_llm_budget_pending_reservation_blocks_concurrent_call(client, monkeypatch):
    """An in-flight (pending) reservation must count against the monthly budget.

    This is the atomicity property the old check-then-act flow lacked: a second
    request arriving while the first LLM call is still running must be refused
    before it can send anything to the provider.
    """
    monkeypatch.setenv("SALES_MODEL_URL", "https://example.invalid/chat/completions")
    monkeypatch.setenv("SALES_MODELS", "reserve-model")
    register(client)
    post(client, "/agent", agent="顾问", tone="专业", model="reserve-model", enabled="on")
    upload_one(client)
    post(client, "/api/v1/usage/budget", monthly_token_limit=300)

    # Simulate an in-flight call: a pending reservation already holding 400 tokens.
    from ai_sales.core.time import utc_now
    from ai_sales.db import bypass_rls
    from ai_sales.db.tables import llm_usage
    from sqlalchemy import insert

    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        conn.execute(
            insert(llm_usage).values(
                tenant_id=3,
                model="reserve-model",
                purpose="chat",
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=400,
                latency_ms=0,
                status="pending",
                created_at=utc_now(),
            )
        )

    called = []

    def fake_post(url, **kwargs):
        called.append(url)
        raise AssertionError("budget-exceeded call must not reach the provider")

    monkeypatch.setattr(requests, "post", fake_post)
    resp = post(client, "/tasks/1/generate", version=1)
    assert resp.status_code == 302  # safe failure page, draft untouched
    assert not called
    assert "生成失败" in resp.headers["location"] or "task=1" in resp.headers["location"]
