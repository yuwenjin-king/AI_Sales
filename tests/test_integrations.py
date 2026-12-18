"""Phase-5 enterprise tests: customer handoff, CSV export, PIPL erasure, API tokens, webhooks, invite-only."""

from __future__ import annotations

import io
import json
import socket

from ai_sales.app import create_app
from ai_sales.cli import build_cli
from ai_sales.core.security import verify_webhook_signature
from ai_sales.db import set_rls_tenant
from ai_sales.services.common import FIELDS
from ai_sales.services.integrations import deliver_pending_webhooks, dispatch_event
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy import text


def post(client: TestClient, path: str, /, **fields):
    token = client.get("/api/v1/workspace").json()["csrf"]
    file_arg = fields.pop("file", None)
    fields["token"] = token
    if file_arg is not None:
        bio, filename = file_arg
        return client.post(path, data=fields, files={"file": (filename, bio)})
    return client.post(path, data=fields)


def register(client: TestClient, email: str = "admin@example.org", company: str = "集成企业"):
    assert (
        post(
            client, "/register", company=company, name="管理员", email=email, password="secure-password-1"
        ).status_code
        == 302
    )


# --- Customer Handoff (Single & Team Offboarding) ----------------------------


def test_customer_and_team_offboarding_handoff(app):
    with TestClient(app, follow_redirects=False) as admin:
        register(admin)
        post(
            admin,
            "/team",
            role="sales",
            team="一组",
            email="s1@example.org",
            name="离职销售",
            password="secure-password-1",
        )
        post(
            admin,
            "/team",
            role="sales",
            team="一组",
            email="s2@example.org",
            name="接手销售",
            password="secure-password-1",
        )
        post(
            admin,
            "/team",
            role="manager",
            team="一组",
            email="m1@example.org",
            name="主管",
            password="secure-password-1",
        )

        s1 = TestClient(app, follow_redirects=False)
        s2 = TestClient(app, follow_redirects=False)
        post(s1, "/login", email="s1@example.org", password="secure-password-1")
        post(s2, "/login", email="s2@example.org", password="secure-password-1")

        raw = (
            ",".join(FIELDS)
            + "\n客户A,王总,a@example.com,2020-01-01,演示\n客户B,李总,b@example.com,2020-01-01,报价"
        )
        post(s1, "/import", file=(io.BytesIO(raw.encode()), "c.csv"))
        post(s1, "/scan")
        assert len(s1.get("/api/v1/workspace").json()["tasks"]) == 2

        # Cannot transfer to a manager or non-admin calling transfer.
        assert post(s1, "/api/v1/customers/1/transfer", to_member_id=3).status_code == 403
        assert post(admin, "/api/v1/customers/1/transfer", to_member_id=4).status_code == 400

        # Single customer transfer moves customer 1 to s2 and cancels s1's pending task.
        assert post(admin, "/api/v1/customers/1/transfer", to_member_id=3).status_code == 200
        assert len(s1.get("/api/v1/workspace").json()["tasks"]) == 1
        assert [c["email"] for c in s2.get("/api/v1/customers").json()["customers"]] == ["a@example.com"]

        # Deactivate departing s1 and batch-transfer remaining customers to s2.
        post(admin, "/team/2/toggle")
        res = post(admin, "/api/v1/team/2/transfer", to_member_id=3)
        assert res.status_code == 200 and "1 位客户" in res.json()["message"]
        assert sorted(c["email"] for c in s2.get("/api/v1/customers").json()["customers"]) == [
            "a@example.com",
            "b@example.com",
        ]
        # Audit log records both customer_transfer and team_handoff.
        actions = {row["action"] for row in admin.get("/api/v1/audit").json()["items"]}
        assert {"customer_transfer", "team_handoff"}.issubset(actions)


# --- Formula-Safe CSV Export & PIPL Right-to-Erasure -------------------------


def test_formula_safe_csv_export_and_pipl_erasure(client):
    register(client)
    raw = ",".join(FIELDS) + "\n=CMD('calc'),@evil,victim@example.com,2020-01-01,+SUM(A1)"
    post(client, "/import", file=(io.BytesIO(raw.encode()), "c.csv"))
    post(client, "/scan")
    post(client, "/profile/1", industry="金融", scale="100人", needs="隐私合规", obstacle="预算")
    post(client, "/api/v1/memory/1", kind="客户需求", content="私人手机号 13800001111")
    post(client, "/tasks/1/approve", version=1, subject="确认", body="包含敏感信息的正文", confirm="yes")

    # CSV export neutralizes spreadsheet formula prefixes.
    csv_resp = client.get("/api/v1/customers/export?scope=tenant")
    assert csv_resp.status_code == 200
    assert "'=CMD('calc')" in csv_resp.text
    assert "'@evil" in csv_resp.text
    assert "'+SUM(A1)" in csv_resp.text

    # PIPL erasure requires confirm=yes.
    assert post(client, "/api/v1/customers/1/erase").status_code == 400
    erased = post(client, "/api/v1/customers/1/erase", confirm="yes")
    assert erased.status_code == 200

    # PII scrubbed from customer, portrait, memory, and message; original email stays suppressed.
    cust_data = client.get("/api/v1/customers").json()["customers"][0]
    assert cust_data["company"] == "[已注销]" and cust_data["blocked"] == 1
    assert "victim@example.com" not in json.dumps(cust_data)
    assert client.get("/api/v1/memory/1").json()["items"] == []
    with client.app.state.engine.connect() as conn:
        set_rls_tenant(conn, 3)
        msg_body = conn.execute(text("SELECT body FROM message WHERE id=1")).scalar()
        unsub = conn.execute(text("SELECT source FROM unsubscribe WHERE email='victim@example.com'")).scalar()
    assert msg_body == "[已按合规要求擦除]"
    assert unsub == "pipl_erasure"


# --- Open API Tokens (Bearer Auth + Scopes + Revocation) ---------------------


def test_api_tokens_bearer_auth_scopes_and_revocation(app):
    with TestClient(app, follow_redirects=False) as admin:
        register(admin)
        # Create read-only token and read+write token.
        ro = post(admin, "/api/v1/tokens", name="BI 只读看板", scopes="read").json()
        rw = post(admin, "/api/v1/tokens", name="CRM 双向同步", scopes=["read", "write"]).json()
        assert ro["token"].startswith("ais_") and rw["token"].startswith("ais_")

        # Listing tokens never exposes plaintext or hash.
        listing = admin.get("/api/v1/tokens").json()["items"]
        assert len(listing) == 2
        assert ro["token"] not in json.dumps(listing)

    # Fresh unauthenticated client using ONLY Authorization: Bearer (no cookies, no CSRF!).
    with TestClient(app, follow_redirects=False) as api_client:
        # Invalid token -> 401.
        assert (
            api_client.get(
                "/api/v1/workspace", headers={"Authorization": "Bearer ais_" + "0" * 48}
            ).status_code
            == 401
        )

        # Read-only token reads workspace cleanly, but POST fails with 403!
        ro_hdr = {"Authorization": f"Bearer {ro['token']}"}
        ws = api_client.get("/api/v1/workspace", headers=ro_hdr)
        assert ws.status_code == 200 and ws.json()["company"] == "集成企业"
        assert api_client.post("/api/v1/scan", headers=ro_hdr).status_code == 403

        # Read+write token performs POST without cookies/CSRF!
        rw_hdr = {"Authorization": f"Bearer {rw['token']}"}
        scan_res = api_client.post("/api/v1/scan", headers=rw_hdr)
        assert scan_res.status_code == 200 and "扫描完成" in scan_res.json()["message"]

    # Revoking token immediately blocks further Bearer access.
    with TestClient(app, follow_redirects=False) as admin:
        post(admin, "/login", email="admin@example.org", password="secure-password-1")
        assert post(admin, f"/api/v1/tokens/{rw['item']['id']}/revoke").status_code == 200

    with TestClient(app, follow_redirects=False) as api_client:
        assert (
            api_client.get(
                "/api/v1/workspace", headers={"Authorization": f"Bearer {rw['token']}"}
            ).status_code
            == 401
        )


# --- SSRF-Safe Outbound Webhooks ---------------------------------------------


def test_webhooks_ssrf_guard_and_signed_delivery(client, monkeypatch):
    register(client)

    # SSRF attempts (HTTP, localhost, loopback, private IP, cloud metadata, userinfo) rejected.
    for bad_url in (
        "http://hooks.example.com/ev",
        "https://localhost/hook",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/internal",
        "https://192.168.1.10/internal",
        "https://user:pass@hooks.example.com/ev",
    ):
        assert post(client, "/api/v1/webhooks", url=bad_url, events="task.approved").status_code == 400

    created = post(
        client,
        "/api/v1/webhooks",
        url="https://hooks.example.invalid/sales",
        events=["task.approved", "deal.updated"],
    ).json()
    wid = created["item"]["id"]
    secret = created["signing_secret"]
    assert secret.startswith("whsec_")
    assert secret not in json.dumps(client.get("/api/v1/webhooks").json())

    delivered = []

    def fake_pinned_post(url, body, headers):
        assert url == "https://hooks.example.invalid/sales"
        assert verify_webhook_signature(secret, body, headers["X-AISales-Signature"])
        delivered.append((headers["X-AISales-Event"], json.loads(body.decode("utf-8"))))
        return 200

    monkeypatch.setattr("ai_sales.services.integrations._post_webhook_pinned", fake_pinned_post)
    ping = post(client, f"/api/v1/webhooks/{wid}/test").json()
    assert ping["ok"] is True and ping["status"] == 200
    assert delivered[-1][0] == "webhook.ping"

    keys = client.app.state.master_keys

    # Synchronous event dispatch verifies payload signing & event filtering.
    results = dispatch_event(
        client.app.state.engine,
        keys,
        3,
        "task.approved",
        {"task_id": 42},
        sync=True,
    )
    assert len(results) == 1 and results[0]["ok"]
    assert delivered[-1][0] == "task.approved" and delivered[-1][1]["data"]["task_id"] == 42

    # Async dispatch enqueues durable queue rows drained by the background worker.
    assert (
        dispatch_event(
            client.app.state.engine,
            keys,
            3,
            "task.approved",
            {"task_id": 44},
        )
        == []
    )
    with client.app.state.engine.connect() as conn:
        set_rls_tenant(conn, 3)
        delivered_count = conn.execute(
            text("SELECT COUNT(*) FROM webhook_delivery WHERE status = 'delivered'")
        ).scalar()
    assert delivered_count == 1  # the sync delivery above
    assert deliver_pending_webhooks(client.app.state.engine, keys) is True
    assert delivered[-1][1]["data"]["task_id"] == 44
    assert deliver_pending_webhooks(client.app.state.engine, keys) is False
    with client.app.state.engine.connect() as conn:
        set_rls_tenant(conn, 3)
        statuses = [
            tuple(r) for r in conn.execute(text("SELECT status, attempts FROM webhook_delivery")).fetchall()
        ]
    assert statuses == [("delivered", 1), ("delivered", 1)]

    # Unsubscribed event is not delivered; toggle disables delivery; delete removes endpoint.
    assert (
        dispatch_event(
            client.app.state.engine,
            keys,
            3,
            "customer.unsubscribed",
            {"email": "x@example.com"},
            sync=True,
        )
        == []
    )
    assert post(client, f"/api/v1/webhooks/{wid}/toggle").status_code == 200
    assert (
        dispatch_event(
            client.app.state.engine,
            keys,
            3,
            "task.approved",
            {"task_id": 43},
            sync=True,
        )
        == []
    )
    assert post(client, f"/api/v1/webhooks/{wid}/delete").status_code == 200
    assert client.get("/api/v1/webhooks").json()["items"] == []


def test_webhook_queue_retries_then_deadlines(client, monkeypatch):
    register(client)
    post(
        client,
        "/api/v1/webhooks",
        url="https://hooks.example.invalid/sales",
        events=["task.approved"],
    ).json()
    keys = client.app.state.master_keys
    engine = client.app.state.engine

    calls = []

    def flaky_post(url, body, headers):
        calls.append(1)
        if len(calls) == 1:
            return 500
        return 200

    monkeypatch.setattr("ai_sales.services.integrations._post_webhook_pinned", flaky_post)
    dispatch_event(engine, keys, 3, "task.approved", {"task_id": 7})

    # First pass records a failure and schedules a retry - no immediate re-send.
    assert deliver_pending_webhooks(engine, keys) is True
    with engine.connect() as conn:
        set_rls_tenant(conn, 3)
        status, attempts, due = conn.execute(
            text("SELECT status, attempts, next_attempt_at FROM webhook_delivery WHERE id = 1")
        ).first()
    assert status == "pending" and attempts == 1
    assert due is not None  # retry scheduled in the future

    # Not due yet: no work is claimed.
    assert deliver_pending_webhooks(engine, keys) is False

    # Once due, the retry succeeds and the row becomes delivered.
    with engine.begin() as conn:
        set_rls_tenant(conn, 3)
        conn.execute(text("UPDATE webhook_delivery SET next_attempt_at = '2000-01-01T00:00:00+00:00'"))
    assert deliver_pending_webhooks(engine, keys) is True
    with engine.connect() as conn:
        set_rls_tenant(conn, 3)
        status, attempts = conn.execute(
            text("SELECT status, attempts FROM webhook_delivery WHERE id = 1")
        ).first()
    assert status == "delivered" and attempts == 2


def test_webhook_pinned_post_rejects_internal_resolution(client, monkeypatch):
    """A domain resolving to an internal IP is refused at delivery time (anti DNS-rebinding)."""
    register(client)
    post(client, "/api/v1/webhooks", url="https://public.example.invalid/hook", events="task.approved")
    keys = client.app.state.master_keys
    engine = client.app.state.engine

    def fake_getaddrinfo(host, port, proto=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, proto, "", ("10.1.2.3", port))]

    monkeypatch.setattr("ai_sales.services.integrations.socket.getaddrinfo", fake_getaddrinfo)
    dispatch_event(engine, keys, 3, "task.approved", {"task_id": 1})
    with engine.begin() as conn:
        set_rls_tenant(conn, 3)
        conn.execute(text("UPDATE webhook_delivery SET max_attempts = 1"))
    assert deliver_pending_webhooks(engine, keys) is True
    with engine.connect() as conn:
        set_rls_tenant(conn, 3)
        status, error = conn.execute(
            text("SELECT status, last_error FROM webhook_delivery WHERE id = 1")
        ).first()
    assert status == "dead"
    assert "受限" in error
    with engine.connect() as conn:
        set_rls_tenant(conn, 3)
        last_error = conn.execute(text("SELECT last_error FROM webhook_endpoint WHERE id = 1")).scalar()
    assert "受限" in last_error


# --- Invite-Only Mode & CLI Tenant Provisioning ------------------------------


def test_closed_self_registration_and_cli_create_tenant(tmp_path, monkeypatch):
    monkeypatch.setenv("SALES_ALLOW_SELF_REGISTER", "0")
    monkeypatch.setenv("SALES_DEMO", "0")
    app = create_app(tmp_path / "closed.db", testing=True)
    with TestClient(app, follow_redirects=False) as client:
        ws = client.get("/api/v1/workspace").json()
        assert ws["role"] == "guest" and ws["allow_self_register"] is False
        assert (
            post(
                client,
                "/api/v1/register",
                company="外部",
                name="访客",
                email="x@example.org",
                password="password-123",
            ).status_code
            == 403
        )

        # Provision tenant via CLI instead.
        runner = CliRunner()
        cli_res = runner.invoke(
            build_cli(app.state.db_url),
            ["create-tenant", "内邀企业", "invite@example.org", "张总", "--password", "invited-pass-9"],
        )
        assert cli_res.exit_code == 0 and "内邀企业" in cli_res.output

        # Provisioned admin logs in cleanly.
        login = post(client, "/api/v1/login", email="invite@example.org", password="invited-pass-9")
        assert login.status_code == 200 and login.json()["authenticated"] is True
        assert client.get("/api/v1/workspace").json()["company"] == "内邀企业"
