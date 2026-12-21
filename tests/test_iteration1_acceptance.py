"""Iteration 1 acceptance regressions: approval binding, transactional outbox, delivery safety, AI budget."""

from __future__ import annotations

import io
import json
import os
import smtplib
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
import requests
from ai_sales.core.time import utc_now
from ai_sales.db import bypass_rls, upsert
from ai_sales.db.tables import subscription, unsubscribe
from ai_sales.routers import workspace as workspace_router
from ai_sales.services import delivery as delivery_service
from ai_sales.services.ai import usage as usage_service
from ai_sales.services.ai.gateway import BudgetExceededError
from ai_sales.services.common import (
    FIELDS,
    approval_content_digest,
    digest_text,
)
from ai_sales.services.integrations import deliver_pending_webhooks, dispatch_event
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text


def post(client: TestClient, path: str, **fields):
    token = client.get("/api/v1/workspace").json()["csrf"]
    fields["token"] = token
    file_arg = fields.pop("file", None)
    if file_arg is not None:
        bio, filename = file_arg
        return client.post(path, data=fields, files={"file": (filename, bio)})
    return client.post(path, data=fields)


def register(client: TestClient, email: str = "admin@example.org", company: str = "测试企业"):
    return post(
        client,
        "/register",
        name="小云",
        company=company,
        email=email,
        password="test-only-123",
    )


def upload_one(client: TestClient):
    raw = ",".join(FIELDS) + "\n测试客户,张总,test@example.com,2020-03-01,演示"
    return post(client, "/import", file=(io.BytesIO(raw.encode()), "test.csv"))


def prepare(client: TestClient):
    upload_one(client)
    post(client, "/scan")


def db_rows(client: TestClient, sql: str, **params):
    with client.app.state.engine.connect() as conn, bypass_rls(conn):
        return conn.execute(text(sql), params).mappings().all()


def db_one(client: TestClient, sql: str, **params):
    rows = db_rows(client, sql, **params)
    assert rows, sql
    return rows[0]


def db_exec(client: TestClient, sql: str, **params):
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        return conn.execute(text(sql), params)


def enable_live(client: TestClient, monkeypatch, tenant: int = 3, gap: int = 4):
    from ai_sales.services.outbound import set_pilot_authorization

    monkeypatch.setenv("SALES_SMTP_TENANT", str(tenant))
    monkeypatch.setenv("SALES_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SALES_SMTP_FROM", "test@example.org")
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn,
            tenant_id=tenant,
            approved=True,
            mode="blind_review_approved",
            reason="集成测试试点授权",
            actor="test-operator",
        )
    pol = post(
        client,
        "/api/v1/outbound-policy",
        daily_limit="20",
        whitelist="@example.com\n@example.org",
        whitelist_enforced="on",
    )
    assert pol.status_code == 200
    res = post(client, "/workflow", gap=gap, at_time="10:00", live="on")
    assert res.status_code == 302


def approve_live(
    client: TestClient,
    *,
    version: int = 1,
    subject: str = "邮件主题",
    body: str = "邮件正文",
    sender: str = "test@example.org",
    path: str = "/api/v1/tasks/1/approve",
):
    return post(
        client,
        path,
        version=version,
        subject=subject,
        body=body,
        confirm="yes",
        sender=sender,
    )


class FakeMailbox:
    def __init__(self, calls, fail=None):
        self.calls = calls
        self.fail = fail

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def login(self, *args, **kwargs):
        return None

    def send_message(self, msg, from_addr, to_addrs):
        self.calls.append((msg, from_addr, list(to_addrs)))
        if self.fail is not None:
            raise self.fail


# --- A2: human approval binding and invalidation ----------------------------


def test_approval_binding_snapshot_and_non_human_callers_rejected(app, monkeypatch):
    with TestClient(app, follow_redirects=False) as admin:
        register(admin)
        enable_live(admin, monkeypatch)
        prepare(admin)

        # Create a read+write API token before approval.
        rw = post(admin, "/api/v1/tokens", name="同步", scopes=["read", "write"]).json()
        assert rw["token"].startswith("ais_")

        # API token cannot approve on the seller's behalf.
        with TestClient(app, follow_redirects=False) as api:
            res = api.post(
                "/api/v1/tasks/1/approve",
                data={
                    "version": "1",
                    "subject": "令牌主题",
                    "body": "令牌正文",
                    "confirm": "yes",
                    "sender": "test@example.org",
                },
                headers={"Authorization": "Bearer " + rw["token"]},
            )
            assert res.status_code == 403

        # Manager cannot approve, even with a valid workbench session.
        post(
            admin,
            "/team",
            role="manager",
            team="销售一组",
            email="manager@example.org",
            name="主管",
            password="test-only-123",
        )
        manager = TestClient(app, follow_redirects=False)
        post(manager, "/login", email="manager@example.org", password="test-only-123")
        assert (
            post(
                manager,
                "/api/v1/tasks/1/approve",
                version=1,
                subject="主管主题",
                body="主管正文",
                confirm="yes",
                sender="test@example.org",
            ).status_code
            == 403
        )

        # Deactivated sales loses the approval right immediately.
        post(
            admin,
            "/team",
            role="sales",
            team="销售一组",
            email="leaver@example.org",
            name="离职销售",
            password="test-only-123",
        )
        leaver = TestClient(app, follow_redirects=False)
        post(leaver, "/login", email="leaver@example.org", password="test-only-123")
        leaver_token = leaver.get("/api/v1/workspace").json()["csrf"]
        leaver_id = int(db_one(admin, "SELECT id FROM member WHERE email = :e", e="leaver@example.org")["id"])
        assert post(admin, f"/team/{leaver_id}/toggle").status_code == 302
        denied = leaver.post(
            "/api/v1/tasks/1/approve",
            data={
                "token": leaver_token,
                "version": "1",
                "subject": "离职主题",
                "body": "离职正文",
                "confirm": "yes",
                "sender": "test@example.org",
            },
        )
        assert denied.status_code in (302, 401, 403)

        # No forbidden caller created an approval or delivery.
        assert int(db_one(admin, "SELECT count(*) AS n FROM message")["n"]) == 0
        assert int(db_one(admin, "SELECT count(*) AS n FROM delivery")["n"]) == 0

        # Logged-in admin/seller approves; all binding fields are snapshotted.
        res = approve_live(admin, version=1, subject="最终主题", body="最终正文")
        assert res.status_code == 200 and res.json()["location"] == "/outbox"
        member = db_one(admin, "SELECT id, epoch FROM member WHERE email = 'admin@example.org'")
        task_row = db_one(admin, "SELECT state, version FROM task WHERE id = 1")
        ws_row = db_one(admin, "SELECT revision FROM workspace WHERE id = 3")
        msg = db_one(admin, "SELECT * FROM message WHERE task_id = 1")
        deliv = db_one(admin, "SELECT * FROM delivery WHERE task_id = 1")

        digest = approval_content_digest(
            recipient="test@example.com",
            channel="email",
            subject="最终主题",
            body="最终正文",
        )
        assert task_row["state"] == "approved"
        assert msg["tenant_id"] == 3
        assert msg["customer_id"] == 1
        assert msg["approver"] == "admin@example.org"
        assert msg["approver_id"] == member["id"]
        assert msg["recipient"] == "test@example.com"
        assert msg["channel"] == "email"
        assert msg["sender"] == "test@example.org"
        assert msg["sender_config_revision"] == ws_row["revision"]
        assert msg["subject_digest"] == digest_text("最终主题")
        assert msg["body_digest"] == digest_text("最终正文")
        assert msg["content_digest"] == digest
        assert msg["version"] == task_row["version"]
        assert msg["invalidated_at"] is None
        assert deliv["status"] == "queued"
        assert deliv["approval_id"] == msg["id"]
        assert deliv["approval_version"] == msg["version"]
        assert deliv["recipient"] == "test@example.com"
        assert deliv["channel"] == "email"
        assert deliv["content_digest"] == digest
        assert deliv["sender_config_version"] == ws_row["revision"]
        assert deliv["epoch"] == member["epoch"]
        assert deliv["revision"] == ws_row["revision"]


def test_draft_edit_invalidates_approval_and_reapproval_reuses_single_send_task(app, monkeypatch):
    with TestClient(app, follow_redirects=False) as client:
        register(client)
        enable_live(client, monkeypatch)
        prepare(client)
        assert approve_live(client, version=1, subject="原主题", body="原正文").status_code == 200
        old_msg = db_one(client, "SELECT * FROM message WHERE task_id = 1")
        old_task = db_one(client, "SELECT version FROM task WHERE id = 1")
        assert db_one(client, "SELECT status FROM delivery WHERE task_id = 1")["status"] == "queued"

        edited = post(
            client,
            "/api/v1/tasks/1/draft",
            version=old_task["version"],
            subject="新主题",
            body="新正文",
        )
        assert edited.status_code == 200
        msg = db_one(client, "SELECT * FROM message WHERE task_id = 1")
        assert msg["invalidated_at"] is not None
        assert msg["invalidation_reason"] == "draft_edited"
        assert db_one(client, "SELECT status FROM delivery WHERE task_id = 1")["status"] == "cancelled"
        task = db_one(client, "SELECT state, version, subject, body FROM task WHERE id = 1")
        assert task["state"] == "pending" and task["subject"] == "新主题" and task["body"] == "新正文"

        # The old approval version can no longer be approved or dispatched.
        assert (
            approve_live(client, version=old_task["version"], subject="新主题", body="新正文").status_code
            == 409
        )

        res = approve_live(client, version=task["version"], subject="新主题", body="新正文")
        assert res.status_code == 200
        assert int(db_one(client, "SELECT count(*) AS n FROM message WHERE task_id = 1")["n"]) == 1
        assert int(db_one(client, "SELECT count(*) AS n FROM delivery WHERE task_id = 1")["n"]) == 1
        renewed = db_one(client, "SELECT * FROM message WHERE task_id = 1")
        delivery = db_one(client, "SELECT * FROM delivery WHERE task_id = 1")
        assert renewed["id"] == old_msg["id"]
        assert renewed["version"] == task["version"]
        assert renewed["subject"] == "新主题" and renewed["invalidated_at"] is None
        assert renewed["content_digest"] == approval_content_digest(
            recipient="test@example.com", channel="email", subject="新主题", body="新正文"
        )
        assert delivery["status"] == "queued" and delivery["approval_version"] == renewed["version"]


def test_address_change_and_transfer_invalidate_old_approval(app, monkeypatch):
    with TestClient(app, follow_redirects=False) as admin:
        register(admin)
        enable_live(admin, monkeypatch)
        prepare(admin)
        assert approve_live(admin, version=1, subject="地址前", body="正文").status_code == 200
        assert db_one(admin, "SELECT status FROM delivery WHERE task_id = 1")["status"] == "queued"

        # Changing the customer's recipient address invalidates the approval and queued send.
        changed = post(
            admin,
            "/customers/1/update",
            due="2020-01-01",
            note="新地址",
            email="new-address@example.com",
        )
        assert changed.status_code == 302
        assert db_one(admin, "SELECT email FROM customer WHERE id = 1")["email"] == "new-address@example.com"
        msg = db_one(
            admin,
            "SELECT invalidated_at, recipient, invalidation_reason FROM message WHERE task_id = 1",
        )
        assert msg["invalidated_at"] is not None
        assert msg["recipient"] == "test@example.com"
        assert msg["invalidation_reason"] == "customer_changed"
        delivery = db_one(admin, "SELECT status, recipient FROM delivery WHERE task_id = 1")
        assert delivery["status"] == "cancelled" and delivery["recipient"] == "test@example.com"

        # Prepare a second customer, approve, then transfer ownership to another salesperson.
        post(
            admin,
            "/team",
            role="sales",
            team="销售一组",
            email="owner@example.org",
            name="接手销售",
            password="test-only-123",
        )
        target_id = int(db_one(admin, "SELECT id FROM member WHERE email = 'owner@example.org'")["id"])
        raw = ",".join(FIELDS) + "\n第二客户,李总,second@example.com,2020-03-01,演示"
        post(admin, "/import", file=(io.BytesIO(raw.encode()), "second.csv"))
        post(admin, "/scan")
        second = db_one(admin, "SELECT id, version FROM task WHERE customer_id = 2")
        assert (
            approve_live(
                admin,
                version=second["version"],
                subject="交接前",
                body="正文",
                path=f"/api/v1/tasks/{second['id']}/approve",
            ).status_code
            == 200
        )
        assert post(admin, "/api/v1/customers/2/transfer", to_member_id=target_id).status_code == 200
        msg2 = db_one(
            admin,
            "SELECT invalidated_at, invalidation_reason FROM message WHERE task_id = :t",
            t=second["id"],
        )
        assert msg2["invalidated_at"] is not None and msg2["invalidation_reason"] == "customer_changed"
        deliv2 = db_one(admin, "SELECT status FROM delivery WHERE task_id = :t", t=second["id"])
        assert deliv2["status"] == "cancelled"


def test_transaction_rollback_leaves_no_approval_delivery_audit_or_event(app, monkeypatch):
    with TestClient(app, follow_redirects=False) as admin:
        register(admin)
        enable_live(admin, monkeypatch)
        prepare(admin)
        assert (
            post(
                admin,
                "/api/v1/webhooks",
                url="https://hooks.example.invalid/sales",
                events="task.approved",
            ).status_code
            == 200
        )
        original = workspace_router.enqueue_event

        def enqueue_then_crash(conn, *args, **kwargs):
            original(conn, *args, **kwargs)
            raise RuntimeError("simulated crash after event insert")

        monkeypatch.setattr(workspace_router, "enqueue_event", enqueue_then_crash)
        with TestClient(app, follow_redirects=False, raise_server_exceptions=False) as crash_client:
            crash_client.cookies.update(admin.cookies)
            res = approve_live(crash_client, version=1, subject="回滚主题", body="回滚正文")
            assert res.status_code == 500

        task = db_one(admin, "SELECT state, version FROM task WHERE id = 1")
        assert task["state"] == "pending" and task["version"] == 1
        for table in ("message", "delivery", "webhook_delivery"):
            assert int(db_one(admin, f"SELECT count(*) AS n FROM {table}")["n"]) == 0
        audit_n = db_one(admin, "SELECT count(*) AS n FROM audit_log WHERE action = 'task_approve'")["n"]
        assert int(audit_n) == 0

        # Restoring the outbox writer lets the same approval succeed atomically.
        monkeypatch.setattr(workspace_router, "enqueue_event", original)
        ok = approve_live(admin, version=1, subject="恢复主题", body="恢复正文")
        assert ok.status_code == 200
        assert int(db_one(admin, "SELECT count(*) AS n FROM message")["n"]) == 1
        assert int(db_one(admin, "SELECT count(*) AS n FROM delivery")["n"]) == 1
        assert int(db_one(admin, "SELECT count(*) AS n FROM webhook_delivery")["n"]) == 1
        audit_n = db_one(admin, "SELECT count(*) AS n FROM audit_log WHERE action = 'task_approve'")["n"]
        assert int(audit_n) == 1


def test_committed_approval_survives_worker_restart(app, monkeypatch):
    with TestClient(app, follow_redirects=False) as client:
        register(client)
        enable_live(client, monkeypatch)
        prepare(client)
        assert approve_live(client, version=1, subject="重启主题", body="重启正文").status_code == 200
        assert db_one(client, "SELECT status FROM delivery WHERE task_id = 1")["status"] == "queued"

        calls = []
        monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: FakeMailbox(calls))
        monkeypatch.delenv("SALES_SMTP_USER", raising=False)
        # A fresh engine simulates a new worker process after the web process exited.
        fresh_engine = create_engine(client.app.state.db_url, future=True)
        try:
            assert delivery_service.dispatch(
                fresh_engine,
                settings=client.app.state.settings,
                secret=client.app.state.secret_key,
            )
            assert not delivery_service.dispatch(
                fresh_engine,
                settings=client.app.state.settings,
                secret=client.app.state.secret_key,
            )
        finally:
            fresh_engine.dispose()
        assert len(calls) == 1 and calls[0][2] == ["test@example.com"]
        assert db_one(client, "SELECT status FROM delivery WHERE task_id = 1")["status"] == "accepted"


@pytest.mark.skipif(
    not os.getenv("SALES_TEST_POSTGRES", "").strip(),
    reason="PostgreSQL required for true concurrent write verification",
)
def test_concurrent_double_click_creates_one_approval_and_delivery(app, monkeypatch):
    with TestClient(app, follow_redirects=False) as admin:
        register(admin)
        enable_live(admin, monkeypatch)
        prepare(admin)

    clients = []
    for _ in range(2):
        c = TestClient(app, follow_redirects=False)
        assert post(c, "/login", email="admin@example.org", password="test-only-123").status_code == 302
        clients.append(c)
    tokens = [c.get("/api/v1/workspace").json()["csrf"] for c in clients]
    barrier = threading.Barrier(2)

    def submit(index: int) -> int:
        barrier.wait()
        res = clients[index].post(
            "/api/v1/tasks/1/approve",
            data={
                "token": tokens[index],
                "version": "1",
                "subject": "并发双击主题",
                "body": "并发双击正文",
                "confirm": "yes",
                "sender": "test@example.org",
            },
        )
        return res.status_code

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(pool.map(submit, [0, 1]))
        assert statuses == [200, 409]
        assert int(db_one(admin, "SELECT count(*) AS n FROM message WHERE task_id = 1")["n"]) == 1
        assert int(db_one(admin, "SELECT count(*) AS n FROM delivery WHERE task_id = 1")["n"]) == 1
        audit_n = db_one(admin, "SELECT count(*) AS n FROM audit_log WHERE action = 'task_approve'")["n"]
        assert int(audit_n) == 1
    finally:
        for c in clients:
            c.close()


# --- A3/A4: webhook retry ids, dispatch revalidation, manual review ---------


def test_webhook_retry_reuses_event_id_with_independent_attempt_ids(client, monkeypatch):
    register(client)
    assert (
        post(
            client,
            "/api/v1/webhooks",
            url="https://hooks.example.invalid/sales",
            events="task.approved",
        ).status_code
        == 200
    )
    keys = client.app.state.master_keys
    engine = client.app.state.engine
    captured = []

    def flaky_post(url, body, headers):
        captured.append((body, dict(headers)))
        return 500 if len(captured) == 1 else 200

    monkeypatch.setattr("ai_sales.services.integrations._post_webhook_pinned", flaky_post)
    dispatch_event(engine, keys, 3, "task.approved", {"task_id": 9})

    assert deliver_pending_webhooks(engine, keys) is True
    with engine.begin() as conn:
        db_exec_conn = conn
        with bypass_rls(db_exec_conn):
            db_exec_conn.execute(
                text("UPDATE webhook_delivery SET next_attempt_at = :past"),
                {"past": utc_now() - timedelta(seconds=1)},
            )
    assert deliver_pending_webhooks(engine, keys) is True
    assert deliver_pending_webhooks(engine, keys) is False

    first_body, first_headers = captured[0]
    second_body, second_headers = captured[1]
    event_ids = [h["X-AISales-Event-Id"] for _, h in captured]
    attempt_ids = [h["X-AISales-Attempt-Id"] for _, h in captured]
    assert len(set(event_ids)) == 1
    assert len(set(attempt_ids)) == 2
    assert event_ids[0] not in attempt_ids
    assert json.loads(first_body)["id"] == json.loads(second_body)["id"] == event_ids[0]
    assert first_headers["X-AISales-Delivery"] == attempt_ids[0]
    assert second_headers["X-AISales-Delivery"] == attempt_ids[1]

    row = db_one(client, "SELECT * FROM webhook_delivery WHERE event = 'task.approved'")
    assert row["status"] == "delivered" and row["attempts"] == 2
    assert row["event_id"] == event_ids[0]
    assert row["last_attempt_id"] == attempt_ids[1]
    attempts = db_rows(
        client,
        "SELECT attempt_id, status_code FROM webhook_attempt WHERE delivery_id = :d ORDER BY id",
        d=row["id"],
    )
    assert [a["attempt_id"] for a in attempts] == attempt_ids
    assert [a["status_code"] for a in attempts] == [500, 200]


@pytest.mark.parametrize("scenario", ["owner", "version", "unsubscribe", "pause"])
def test_pre_send_recheck_cancels_stale_delivery(app, monkeypatch, scenario):
    with TestClient(app, follow_redirects=False) as client:
        register(client)
        enable_live(client, monkeypatch)
        prepare(client)
        assert approve_live(client, version=1, subject="复核主题", body="复核正文").status_code == 200
        assert db_one(client, "SELECT status FROM delivery WHERE task_id = 1")["status"] == "queued"

        if scenario == "owner":
            db_exec(client, "UPDATE customer SET owner = 'intruder@example.org' WHERE id = 1")
        elif scenario == "version":
            db_exec(client, "UPDATE task SET version = version + 1 WHERE id = 1")
        elif scenario == "unsubscribe":
            # Simulate suppression arriving between approval and send without the
            # route's eager cancellation, so dispatch itself must recheck it.
            with client.app.state.engine.begin() as conn, bypass_rls(conn):
                conn.execute(
                    upsert(
                        conn,
                        unsubscribe,
                        {
                            "tenant_id": 3,
                            "email": "test@example.com",
                            "reason": "测试退订",
                            "source": "recipient",
                            "created_at": utc_now(),
                        },
                        index_elements=["tenant_id", "email"],
                        do_nothing=True,
                    )
                )
        else:
            with client.app.state.engine.begin() as conn, bypass_rls(conn):
                conn.execute(
                    upsert(
                        conn,
                        subscription,
                        {"tenant_id": 3, "plan": "试用版", "seats": 10, "paused": 1},
                        index_elements=["tenant_id"],
                        update_cols=["paused"],
                    )
                )

        calls = []
        monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: FakeMailbox(calls))
        monkeypatch.delenv("SALES_SMTP_USER", raising=False)
        assert delivery_service.dispatch(
            client.app.state.engine,
            settings=client.app.state.settings,
            secret=client.app.state.secret_key,
        )
        assert not delivery_service.dispatch(
            client.app.state.engine,
            settings=client.app.state.settings,
            secret=client.app.state.secret_key,
        )
        assert calls == []
        row = db_one(client, "SELECT status, resolution FROM delivery WHERE task_id = 1")
        assert row["status"] == "cancelled"
        assert row["resolution"] == "发送前复核未通过"


def test_ambiguous_smtp_response_needs_manual_review_and_never_auto_resends(app, monkeypatch):
    with TestClient(app, follow_redirects=False) as client:
        register(client)
        enable_live(client, monkeypatch)
        prepare(client)
        assert approve_live(client, version=1, subject="超时主题", body="超时正文").status_code == 200

        calls = []
        monkeypatch.setattr(
            smtplib, "SMTP_SSL", lambda *a, **k: FakeMailbox(calls, fail=TimeoutError("smtp timeout"))
        )
        monkeypatch.delenv("SALES_SMTP_USER", raising=False)
        assert delivery_service.dispatch(
            client.app.state.engine,
            settings=client.app.state.settings,
            secret=client.app.state.secret_key,
        )
        assert len(calls) == 1
        assert db_one(client, "SELECT status FROM delivery WHERE task_id = 1")["status"] == "unknown"
        assert "待核对" in client.get("/outbox").text

        # A second worker pass must not re-claim or resend an unknown delivery.
        assert not delivery_service.dispatch(
            client.app.state.engine,
            settings=client.app.state.settings,
            secret=client.app.state.secret_key,
        )
        assert len(calls) == 1

        # A human resolves it explicitly from the outbox.
        assert post(client, "/outbox", id=1, status="accepted").status_code == 302
        row = db_one(client, "SELECT status, resolution FROM delivery WHERE task_id = 1")
        assert row["status"] == "accepted" and row["resolution"]


# --- A4: polling worker and Celery queue coverage ---------------------------


def _queue_email_and_webhook(client: TestClient, monkeypatch):
    register(client)
    enable_live(client, monkeypatch)
    prepare(client)
    assert (
        post(
            client,
            "/api/v1/webhooks",
            url="https://hooks.example.invalid/sales",
            events="task.approved",
        ).status_code
        == 200
    )
    assert approve_live(client, version=1, subject="队列主题", body="队列正文").status_code == 200
    calls = []
    webhooks = []
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: FakeMailbox(calls))
    monkeypatch.delenv("SALES_SMTP_USER", raising=False)
    monkeypatch.setattr(
        "ai_sales.services.integrations._post_webhook_pinned",
        lambda url, body, headers: (webhooks.append((body, headers)), 200)[1],
    )
    return calls, webhooks


def test_polling_worker_drains_email_and_webhook_queues(app, monkeypatch):
    with TestClient(app, follow_redirects=False) as client:
        calls, webhooks = _queue_email_and_webhook(client, monkeypatch)
        delivery_service.tick(
            client.app.state.engine,
            client.app.state.settings,
            client.app.state.secret_key,
        )
        assert len(calls) == 1
        assert len(webhooks) == 1 and webhooks[0][1]["X-AISales-Event"] == "task.approved"
        assert db_one(client, "SELECT status FROM delivery WHERE task_id = 1")["status"] == "accepted"
        assert db_one(client, "SELECT status FROM webhook_delivery")["status"] == "delivered"


def test_sender_config_never_falls_back_to_another_tenant(app, monkeypatch):
    from ai_sales.core.context import smtp_sender

    with TestClient(app, follow_redirects=False) as first, TestClient(app, follow_redirects=False) as second:
        register(first, email="admin@example.org", company="第一企业")
        register(second, email="other@example.org", company="第二企业")
        enable_live(first, monkeypatch, tenant=3, gap=4)
        assert smtp_sender(3) == "test@example.org"
        # The same deployment SMTP environment must never authorize tenant 4.
        assert smtp_sender(4) == ""
        refused = post(second, "/workflow", gap=4, at_time="10:00", live="on")
        assert refused.status_code == 400
        assert second.get("/api/v1/workspace").json()["sender"] == ""

        prepare(second)
        assert post(second, "/workflow", gap=4, at_time="10:00").status_code == 302
        # Even a forced live flag in the second tenant cannot borrow tenant 3's sender.
        db_exec(second, "UPDATE flow SET live = 1 WHERE tenant_id = 4")
        assert int(db_one(second, "SELECT live FROM flow WHERE tenant_id = 4")["live"]) == 1
        task_row = db_one(second, "SELECT id, version FROM task WHERE tenant_id = 4 ORDER BY id LIMIT 1")
        task_id = int(task_row["id"])
        res = post(
            second,
            f"/api/v1/tasks/{task_id}/approve",
            version=int(task_row["version"]),
            subject="越权发件",
            body="越权正文",
            confirm="yes",
            sender="test@example.org",
        )
        assert res.status_code == 400
        assert int(db_one(second, "SELECT count(*) AS n FROM message WHERE tenant_id = 4")["n"]) == 0
        deliveries = db_one(second, "SELECT count(*) AS n FROM delivery WHERE task_id = :tid", tid=task_id)[
            "n"
        ]
        assert int(deliveries) == 0


def test_celery_tasks_drain_email_and_webhook_queues(app, monkeypatch):
    from ai_sales.workers import celery_app as celery_module

    with TestClient(app, follow_redirects=False) as client:
        # Development tests run without SALES_SECRET; align the worker fallback
        # with the app's in-process generated signing key.
        monkeypatch.setattr(
            client.app.state.settings,
            "secret",
            client.app.state.secret_key.decode("utf-8"),
        )
        calls, webhooks = _queue_email_and_webhook(client, monkeypatch)
        monkeypatch.setattr(
            celery_module,
            "_get_runtime",
            lambda: (client.app.state.engine, client.app.state.settings),
        )
        assert celery_module.dispatch_queued_deliveries.run() == 1
        assert celery_module.deliver_queued_webhooks.run() >= 1
        assert len(calls) == 1 and len(webhooks) == 1
        assert db_one(client, "SELECT status FROM delivery WHERE task_id = 1")["status"] == "accepted"
        assert db_one(client, "SELECT status FROM webhook_delivery")["status"] == "delivered"
        schedule = celery_module.celery_app.conf.beat_schedule
        assert "dispatch-emails" in schedule and "dispatch-webhooks" in schedule


# --- A5: atomic AI budget, idempotent settlement, unknown model guard -------


def test_monthly_budget_remaining_admits_at_most_one_of_two_80_token_requests(app):
    with TestClient(app, follow_redirects=False) as client:
        register(client)
        engine = client.app.state.engine
    model = "qwen3.8-omni-flash"
    call_ids = ["call-a", "call-b"]
    if engine.dialect.name == "postgresql":
        barrier = threading.Barrier(2)

        def reserve(idx: int):
            call_id = call_ids[idx]
            try:
                with engine.begin() as conn, bypass_rls(conn):
                    bar = barrier
                    bar.wait()
                    usage_service.reserve_monthly_budget(
                        conn,
                        3,
                        100,
                        "Asia/Shanghai",
                        80,
                        model=model,
                        purpose="chat",
                        call_id=call_id,
                    )
                return "ok"
            except BudgetExceededError:
                return "blocked"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = sorted(pool.map(reserve, [0, 1]))
        assert results == ["blocked", "ok"]
    else:
        # SQLite serializes writers; verify the same admission rule deterministically.
        with engine.begin() as conn:
            usage_service.reserve_monthly_budget(
                conn, 3, 100, "Asia/Shanghai", 80, model=model, purpose="chat", call_id="call-a"
            )
        with pytest.raises(BudgetExceededError), engine.begin() as conn:
            usage_service.reserve_monthly_budget(
                conn, 3, 100, "Asia/Shanghai", 80, model=model, purpose="chat", call_id="call-b"
            )
    with engine.connect() as conn, bypass_rls(conn):
        rows = conn.execute(
            text("SELECT call_id, total_tokens, status FROM llm_usage WHERE tenant_id = 3 ORDER BY id")
        ).fetchall()
    assert len(rows) == 1 and rows[0][0] in ("call-a", "call-b")
    assert tuple(rows[0][1:]) == (80, "pending")


def test_budget_settlement_is_idempotent_and_keeps_original_month(client):
    register(client)
    engine = client.app.state.engine
    old_month = utc_now().replace(day=1, hour=0, minute=0, second=0, microsecond=0) - timedelta(days=35)

    with engine.begin() as conn, bypass_rls(conn):
        conn.execute(
            text(
                "INSERT INTO llm_usage "
                "(tenant_id, call_id, model, purpose, prompt_tokens, completion_tokens, "
                " total_tokens, latency_ms, status, created_at) "
                "VALUES (3, 'reservation-1', 'qwen3.8-omni-flash', 'chat', 0, 0, 80, 0, "
                " 'pending', :created)"
            ),
            {"created": old_month},
        )
        reservation = conn.execute(
            text("SELECT id FROM llm_usage WHERE tenant_id = 3 AND call_id = 'reservation-1'")
        ).scalar_one()

    usage_service.settle_reservation(
        engine,
        reservation,
        tenant_id=3,
        model="qwen3.8-omni-flash",
        purpose="chat",
        prompt_tokens=30,
        completion_tokens=20,
        total_tokens=50,
        latency_ms=123,
        status="ok",
        call_id="reservation-1",
    )
    # Duplicate receipt with the same call id must not overwrite or double-charge.
    usage_service.settle_reservation(
        engine,
        reservation,
        tenant_id=3,
        model="qwen3.8-omni-flash",
        purpose="chat",
        prompt_tokens=30,
        completion_tokens=20,
        total_tokens=900,
        latency_ms=999,
        status="error",
        call_id="reservation-1",
    )
    usage_service.record_usage(
        engine,
        tenant_id=3,
        model="qwen3.8-omni-flash",
        purpose="chat",
        prompt_tokens=30,
        completion_tokens=20,
        total_tokens=50,
        latency_ms=123,
        status="ok",
        call_id="reservation-1",
    )
    row = db_one(
        client,
        "SELECT total_tokens, status, prompt_tokens, completion_tokens, created_at "
        "FROM llm_usage WHERE id = :id",
        id=reservation,
    )
    assert row["total_tokens"] == 50 and row["status"] == "ok"
    assert row["prompt_tokens"] == 30 and row["completion_tokens"] == 20
    usage_n = db_one(client, "SELECT count(*) AS n FROM llm_usage WHERE call_id = 'reservation-1'")["n"]
    assert int(usage_n) == 1
    assert row["created_at"] == old_month or str(row["created_at"]).startswith(str(old_month)[:10])
    with engine.connect() as conn, bypass_rls(conn):
        current_total = conn.execute(
            text(
                "SELECT coalesce(sum(total_tokens), 0) FROM llm_usage "
                "WHERE tenant_id = 3 AND created_at >= :start"
            ),
            {"start": utc_now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)},
        ).scalar()
    assert int(current_total) == 0


def test_unknown_max_output_model_blocked_under_hard_limit(client, monkeypatch):
    monkeypatch.setenv("SALES_MODEL_URL", "https://example.invalid/chat/completions")
    monkeypatch.setenv("SALES_MODELS", "unknown-model")
    monkeypatch.delenv("SALES_MODEL_MAX_OUTPUT", raising=False)
    monkeypatch.delenv("SALES_MODEL_DEFAULT_MAX_OUTPUT", raising=False)
    register(client)
    post(client, "/agent", agent="小帆", tone="专业", model="unknown-model", enabled="on")
    prepare(client)
    assert post(client, "/api/v1/usage/budget", monthly_token_limit=1000).status_code == 200
    called = []

    def fail(*args, **kwargs):
        called.append(1)
        raise AssertionError("unknown max output model must be blocked before HTTP")

    monkeypatch.setattr(requests, "post", fail)
    res = post(client, "/api/v1/tasks/1/generate", version=1)
    assert res.status_code == 200 and "生成失败" in res.json()["message"]
    assert called == []
    usage = client.get("/api/v1/usage").json()
    assert usage["calls"] == 0 and usage["pending_reservations"] == 0
    assert usage_service.model_max_output_tokens("unknown-model") is None
    monkeypatch.setenv("SALES_MODEL_MAX_OUTPUT", '{"unknown-model": 64}')
    assert usage_service.model_max_output_tokens("unknown-model") == 64


def test_probe_respects_budget_and_metrics_expose_pending_and_unknown(client, monkeypatch):
    register(client)
    assert post(client, "/api/v1/usage/budget", monthly_token_limit=100).status_code == 200
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        conn.execute(
            text(
                "INSERT INTO llm_usage "
                "(tenant_id, model, purpose, prompt_tokens, completion_tokens, total_tokens, "
                " latency_ms, status, created_at) "
                "VALUES (3, 'qwen3.8-omni-flash', 'chat', 60, 30, 90, 1, 'pending', :now)"
            ),
            {"now": utc_now()},
        )
        usage_service.refresh_reservation_metrics(conn, 3)
    called = []

    def fail(*args, **kwargs):
        called.append(1)
        raise AssertionError("budget-exceeded probe must not call the provider")

    monkeypatch.setattr(requests, "post", fail)
    probe = post(
        client,
        "/api/v1/models/test",
        base="https://llm-example.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        key="test-key",
        model="qwen3.8-omni-flash",
    )
    assert probe.status_code == 200 and not probe.json()["ok"]
    assert "额度" in probe.json()["detail"]
    assert called == []

    usage = client.get("/api/v1/usage").json()
    assert usage["pending_reservations"] == 1 and usage["unknown_reservations"] == 0
    from ai_sales.core.metrics import render_metrics

    body, _ = render_metrics()
    text_body = body.decode()
    assert "ai_sales_llm_pending_reservations 1.0" in text_body
    assert "ai_sales_llm_unknown_reservations 0.0" in text_body


def test_ai_budget_retry_reserves_each_attempt_once(client, monkeypatch):
    monkeypatch.setenv("SALES_MODEL_URL", "https://example.invalid/chat/completions")
    monkeypatch.setenv("SALES_MODELS", "qwen3.8-omni-flash")
    monkeypatch.setenv("SALES_MODEL_RETRIES", "1")
    monkeypatch.setenv("SALES_PYTEST_UNUSED", "1")
    register(client)
    post(client, "/agent", agent="小帆", tone="专业", model="qwen3.8-omni-flash", enabled="on")
    prepare(client)
    assert post(client, "/api/v1/usage/budget", monthly_token_limit=100000).status_code == 200
    attempts = []

    def flaky(url, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            resp = requests.Response()
            resp.status_code = 503
            resp._content = b'{"error":"transient"}'
            return resp
        draft = {"subject": "演示", "body": "正文", "summary": "摘要", "recommendation": "跟进"}
        resp = requests.Response()
        resp.status_code = 200
        resp._content = json.dumps({"choices": [{"message": {"content": json.dumps(draft)}}]}).encode()
        return resp

    monkeypatch.setattr(requests, "post", flaky)
    res = post(client, "/api/v1/tasks/1/generate", version=1)
    assert res.status_code == 200 and res.json()["location"] == "/?task=1"
    assert len(attempts) == 2
    rows = db_rows(
        client, "SELECT status, call_id, total_tokens FROM llm_usage WHERE tenant_id = 3 ORDER BY id"
    )
    assert [r["status"] for r in rows] == ["unknown", "ok"]
    assert rows[0]["call_id"] != rows[1]["call_id"]
    assert rows[0]["total_tokens"] >= 8192


def test_worker_claim_during_edit_preserves_accepted_delivery(client, monkeypatch):
    register(client)
    enable_live(client, monkeypatch)
    prepare(client)
    assert approve_live(client).status_code == 200
    version = db_one(client, "SELECT version FROM task WHERE id=1")["version"]
    state = client.app.state
    sent = []
    original = workspace_router.invalidate_task_approvals

    def claim_before_invalidation(*args, **kwargs):
        assert delivery_service.dispatch(state.engine, settings=state.settings, secret=state.secret_key)
        original(*args, **kwargs)

    monkeypatch.setattr(delivery_service, "smtp", lambda *args, **kwargs: sent.append(1))
    monkeypatch.setattr(workspace_router, "invalidate_task_approvals", claim_before_invalidation)
    result = post(client, "/api/v1/tasks/1/draft", version=version, subject="改稿", body="待确认")
    assert result.status_code == 409
    assert db_one(client, "SELECT state FROM task WHERE id=1")["state"] == "approved"
    assert db_one(client, "SELECT status FROM delivery WHERE task_id=1")["status"] == "accepted"
    assert db_one(client, "SELECT invalidated_at FROM message WHERE task_id=1")["invalidated_at"] is None
    assert approve_live(client, version=version).status_code == 409
    assert sent == [1]


def test_old_draft_conflicts_with_replacement_pending_task(client, monkeypatch):
    register(client)
    enable_live(client, monkeypatch)
    prepare(client)
    assert approve_live(client).status_code == 200
    version = db_one(client, "SELECT version FROM task WHERE id=1")["version"]
    assert post(client, "/outbox", id=1, status="cancelled").status_code == 302
    post(client, "/scan")
    result = post(client, "/api/v1/tasks/1/draft", version=version, subject="旧任务", body="改稿")
    assert result.status_code == 409
    assert db_one(client, "SELECT id FROM task WHERE state='pending'")["id"] == 2


@pytest.mark.parametrize("scenario", ["timeout", "bad_response", "retry_over_budget"])
def test_uncertain_usage_retained_and_reconciled_once(client, monkeypatch, scenario):
    from ai_sales.services.ai.gateway import chat

    register(client)
    calls = []

    def mock_provider(url, **kwargs):
        calls.append(kwargs["json"]["max_tokens"])
        if scenario == "timeout":
            raise requests.Timeout()
        response = requests.Response()
        response.status_code = 503 if scenario == "retry_over_budget" else 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(requests, "post", mock_provider)
    engine = client.app.state.engine
    call_id = usage_service.new_call_id()
    with engine.begin() as conn:
        reservation = usage_service.reserve_monthly_budget(
            conn,
            3,
            160,
            None,
            150,
            model="test",
            purpose="draft",
            call_id=call_id,
        )
    error = {"timeout": requests.Timeout, "bad_response": KeyError, "retry_over_budget": BudgetExceededError}[
        scenario
    ]
    with pytest.raises(error):
        chat(
            "https://example.invalid",
            "test",
            None,
            "sys",
            "user",
            tenant_id=3,
            engine=engine,
            reservation=reservation,
            call_id=call_id,
            monthly_limit=160,
            max_output_tokens=79,
            retries=1,
        )
    assert calls == [79]
    row = client.get("/api/v1/usage/unresolved").json()["items"][0]
    assert row["total_tokens"] == 150 and row["call_id"] == call_id
    path = f"/api/v1/usage/{reservation}/reconcile"
    with TestClient(client.app, follow_redirects=False) as other:
        register(other, "other@example.org", "另一企业")
        assert other.get("/api/v1/usage/unresolved").json()["items"] == []
        assert post(other, path, prompt_tokens=0, completion_tokens=0).status_code == 409
    assert post(client, path, prompt_tokens=-1, completion_tokens=2).status_code == 400
    assert post(client, path, prompt_tokens=10, completion_tokens=2).status_code == 200
    assert post(client, path, prompt_tokens=0, completion_tokens=0).status_code == 409
    usage = client.get("/api/v1/usage").json()
    assert usage["unknown_reservations"] == 0 and usage["total_tokens"] == 12
    assert db_one(client, "SELECT count(*) AS n FROM audit_log WHERE action='usage_reconcile'")["n"] == 1
