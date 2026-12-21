"""Iteration 4 acceptance & defect regression suite (R02–R06, fixing F1–F7).

Covers:
- R02 (F1 & F5): unified live outbound policy (empty whitelist rejected, daily_limit > 20 rejected,
  tenant mismatch/paused rejected identically across approve/dispatch/pilot-check), 21 concurrent
  tasks contending for 20 daily slots (<=20 sent), hold default-blocking with explicit audited
  override, and post-queue feedback hold cancellation excluding self.
- R04 (F3 & F4): strict multi-tenant monitoring isolation (Tenant B traffic has 0 effect on
  Tenant A; non-operator denied platform scope), recovery target identity & empty-target guard
  (SQLite & PostgreSQL), 17-table verification including system_flag, post-restore outbound freeze.
- R05 (F6): live_eval separated statuses (simulated vs live HTTP vs quality vs signoff), all-timeout
  and missing-usage rejected, 1-token budget executes 0 calls, explicit max_tokens cap, full-draft
  blind review sheet strictly isolated from blinding key.
- R06 (F7): DB-first SQL pagination over 125 tasks (pages 1..3 reach #101..#125 with zero duplicates
  or omissions), on-demand task detail endpoint, exact Manager Cockpit reconciliation with per-rep
  priority queues, and 0010 -> 0011 migration upgrade & backfill.
"""

from __future__ import annotations

import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
import requests
from ai_sales.cli import build_cli
from ai_sales.config import ROOT_DIR, load_settings
from ai_sales.db import bypass_rls, create_db_engine, run_migrations
from ai_sales.evals.live_eval import (
    ANONYMIZED_SAMPLES,
    ModelEndpointConfig,
    export_blind_review_artifacts,
    openai_compatible_caller,
    run_live_model_comparison,
)
from ai_sales.services import delivery as delivery_service
from ai_sales.services.common import FIELDS
from ai_sales.services.outbound import set_pilot_authorization
from ai_sales.services.recovery import run_recovery_drill
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy import text


def post(client: TestClient, path: str, **fields):
    token = client.get("/api/v1/workspace").json()["csrf"]
    fields["token"] = token
    file_arg = fields.pop("file", None)
    if file_arg is not None:
        bio, filename = file_arg
        return client.post(path, data=fields, files={"file": (filename, bio)})
    return client.post(path, data=fields)


def sibling(client: TestClient) -> TestClient:
    return TestClient(client.app, follow_redirects=False)


def register(client: TestClient, email: str, company: str):
    res = post(
        client,
        "/register",
        name="管理员",
        company=company,
        email=email,
        password="test-only-123",
    )
    assert res.status_code == 302, res.text
    return client.get("/api/v1/workspace").json()


def login(client: TestClient, email: str, password: str = "test-only-123"):
    res = post(client, "/login", email=email, password=password)
    assert res.status_code in (200, 302), res.text


def add_member(client: TestClient, role: str, email: str, team: str = "销售一组", name: str = "成员"):
    res = post(
        client,
        "/api/v1/team",
        name=name,
        role=role,
        team=team,
        email=email,
        password="test-only-123",
    )
    assert res.status_code == 200, res.text


def import_csv(client: TestClient, rows: list[tuple[str, str, str, str, str]]):
    lines = [",".join(FIELDS), *(",".join(r) for r in rows)]
    res = post(
        client,
        "/api/v1/import",
        file=(io.BytesIO(("\n".join(lines) + "\n").encode("utf-8")), "customers.csv"),
    )
    assert res.status_code == 200, res.text
    return res.json()


def scan(client: TestClient):
    res = post(client, "/api/v1/scan")
    assert res.status_code == 200, res.text
    return res.json()


def db_all(client: TestClient, sql: str, **params):
    with client.app.state.engine.connect() as conn, bypass_rls(conn):
        return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]


def db_one(client: TestClient, sql: str, **params):
    rows = db_all(client, sql, **params)
    assert rows, sql
    return rows[0]


def db_exec(client: TestClient, sql: str, **params):
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        return conn.execute(text(sql), params)


def customer_id_for(client: TestClient, email: str) -> int:
    return int(db_one(client, "SELECT id FROM customer WHERE email=:email", email=email)["id"])


def task_id_for(client: TestClient, email: str) -> int:
    row = db_one(
        client,
        "SELECT t.id FROM task t JOIN customer c "
        "ON c.tenant_id=t.tenant_id AND c.id=t.customer_id "
        "WHERE c.email=:email ORDER BY t.id DESC LIMIT 1",
        email=email,
    )
    return int(row["id"])


# ---------------------------------------------------------------------------
# R02 (F1 & F5): Unified Outbound Policy, 21-Concurrent Quota, Hold Constraint
# ---------------------------------------------------------------------------


def test_r02_f1_empty_whitelist_and_cap_gt_20_rejected_everywhere(client, monkeypatch):
    ws = register(client, "r02-admin@example.org", "外发统一策略企业")
    tid = ws["tenant"]
    monkeypatch.setenv("SALES_SMTP_TENANT", str(tid))
    monkeypatch.setenv("SALES_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SALES_SMTP_FROM", "pilot@example.org")

    assert post(client, "/api/v1/workflow", at_time="09:00", gap="7", live="on").status_code == 200

    # Daily limit > 20 MUST be rejected during pilot
    over_cap = post(
        client,
        "/api/v1/outbound-policy",
        daily_limit="21",
        whitelist="@pilot.example.com",
    )
    assert over_cap.status_code == 400 and "20" in over_cap.json()["message"]

    # Empty whitelist MUST block live approval (F1 fix!)
    import_csv(client, [("无白名单客户", "张总", "u1@pilot.example.com", "2020-01-01", "希望演示")])
    scan(client)
    t1 = task_id_for(client, "u1@pilot.example.com")
    blocked = post(
        client,
        f"/api/v1/tasks/{t1}/approve",
        version=1,
        subject="主题",
        body="正文",
        confirm="yes",
        sender="pilot@example.org",
    )
    assert blocked.status_code == 409 and "白名单" in blocked.json()["message"]
    assert db_one(client, "SELECT count(*) AS n FROM delivery")["n"] == 0

    # Non-empty whitelist WITHOUT pilot authorization MUST still block approval (P0-01!)
    assert post(
        client, "/api/v1/outbound-policy", daily_limit="20", whitelist="@pilot.example.com"
    ).status_code == 200
    unauth = post(
        client,
        f"/api/v1/tasks/{t1}/approve",
        version=db_one(client, "SELECT version FROM task WHERE id=:id", id=t1)["version"],
        subject="主题",
        body="正文",
        confirm="yes",
        sender="pilot@example.org",
    )
    assert unauth.status_code == 409 and "试点放行授权" in unauth.json()["message"]
    assert db_one(client, "SELECT count(*) AS n FROM delivery")["n"] == 0

    # Authorizing a DIFFERENT tenant MUST still reject this tenant!
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn,
            tenant_id=tid + 999,
            approved=True,
            mode="blind_review_approved",
            reason="其他租户授权",
            actor="op@example.org",
        )
    wrong_auth = post(
        client,
        f"/api/v1/tasks/{t1}/approve",
        version=db_one(client, "SELECT version FROM task WHERE id=:id", id=t1)["version"],
        subject="主题",
        body="正文",
        confirm="yes",
        sender="pilot@example.org",
    )
    assert wrong_auth.status_code == 409 and "试点放行授权" in wrong_auth.json()["message"]

    # Authorize THIS tenant -> approval succeeds; then clear whitelist in DB to verify Worker gate
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn,
            tenant_id=tid,
            approved=True,
            mode="blind_review_approved",
            reason="R02 统一策略单租户试点授权",
            actor="op@example.org",
        )
    assert post(
        client,
        f"/api/v1/tasks/{t1}/approve",
        version=db_one(client, "SELECT version FROM task WHERE id=:id", id=t1)["version"],
        subject="主题",
        body="正文",
        confirm="yes",
        sender="pilot@example.org",
    ).status_code == 200
    # Simulate empty whitelist directly in DB (bypassing invalidate_workspace) to verify Worker gate
    db_exec(client, "UPDATE outbound_policy SET whitelist='' WHERE tenant_id=:tid", tid=tid)
    sent: list[str] = []
    monkeypatch.setattr(delivery_service, "smtp", lambda row, **kw: sent.append(row["recipient"]))
    assert delivery_service.dispatch(client.app.state.engine) is True
    assert sent == []
    d_row = db_one(client, "SELECT status, resolution FROM delivery WHERE task_id=:tid", tid=t1)
    assert d_row["status"] == "cancelled" and "白名单" in str(d_row["resolution"])

    # Also verify revoking pilot authorization cancels queued deliveries in Worker with 0 SMTP sends
    db_exec(client, "UPDATE outbound_policy SET whitelist='@pilot.example.com' WHERE tenant_id=:tid", tid=tid)
    import_csv(client, [("撤销授权客户", "李总", "u2@pilot.example.com", "2020-01-01", "希望演示")])
    scan(client)
    t2 = task_id_for(client, "u2@pilot.example.com")
    assert post(
        client,
        f"/api/v1/tasks/{t2}/approve",
        version=db_one(client, "SELECT version FROM task WHERE id=:id", id=t2)["version"],
        subject="主题2",
        body="正文2",
        confirm="yes",
        sender="pilot@example.org",
    ).status_code == 200
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn, tenant_id=None, approved=False, reason="紧急撤销试点授权", actor="op@example.org"
        )
    assert delivery_service.dispatch(client.app.state.engine) is True
    assert sent == []
    d2 = db_one(client, "SELECT status, resolution FROM delivery WHERE task_id=:tid", tid=t2)
    assert d2["status"] == "cancelled" and "试点放行授权" in str(d2["resolution"])


def test_r02_f5_hold_default_block_explicit_override_and_post_queue_feedback(client, monkeypatch):
    ws = register(client, "r02-hold@example.org", "暂缓约束企业")
    tid = ws["tenant"]
    monkeypatch.setenv("SALES_SMTP_TENANT", str(tid))
    monkeypatch.setenv("SALES_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SALES_SMTP_FROM", "hold@example.org")
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn,
            tenant_id=tid,
            approved=True,
            mode="blind_review_approved",
            reason="暂缓约束测试试点授权",
            actor="op@example.org",
        )
    assert post(
        client, "/api/v1/outbound-policy", daily_limit="20", whitelist="@hold.example.com"
    ).status_code == 200
    assert post(client, "/api/v1/workflow", at_time="09:00", gap="7", live="on").status_code == 200

    import_csv(
        client,
        [
            ("先反馈后审批", "甲", "hold-first@hold.example.com", "2020-01-01", "演示"),
            ("先审批后反馈", "乙", "queue-then-fb@hold.example.com", "2020-01-01", "演示"),
            ("例外后新反馈", "丙", "override-then-fb@hold.example.com", "2020-01-01", "演示"),
        ],
    )
    scan(client)

    sent: list[str] = []
    monkeypatch.setattr(delivery_service, "smtp", lambda row, **kw: sent.append(row["recipient"]))

    # Case 1: Record needs_time -> approval WITHOUT explicit override MUST be rejected (409)
    t1 = task_id_for(client, "hold-first@hold.example.com")
    assert post(
        client, f"/api/v1/tasks/{t1}/feedback", verdict="accepted", feedback_type="needs_time"
    ).status_code == 200
    denied = post(
        client,
        f"/api/v1/tasks/{t1}/approve",
        version=1,
        subject="主题1",
        body="正文1",
        confirm="yes",
        sender="hold@example.org",
    )
    assert denied.status_code == 409 and "暂缓" in denied.json()["message"]

    # Explicit override WITHOUT reason is also rejected
    no_reason = post(
        client,
        f"/api/v1/tasks/{t1}/approve",
        version=1,
        subject="主题1",
        body="正文1",
        confirm="yes",
        sender="hold@example.org",
        override_hold="yes",
        override_reason="",
    )
    assert no_reason.status_code == 409

    # Explicit override WITH audited reason succeeds AND Worker honors it (excluding self delivery!)
    ok_override = post(
        client,
        f"/api/v1/tasks/{t1}/approve",
        version=1,
        subject="主题1",
        body="正文1",
        confirm="yes",
        sender="hold@example.org",
        override_hold="yes",
        override_reason="客户来电主动要求今日先发方案",
    )
    assert ok_override.status_code == 200
    aud = db_one(
        client,
        "SELECT detail FROM audit_log WHERE action='task_approve' ORDER BY id DESC LIMIT 1",
    )
    assert "hold_override=1" in aud["detail"] and "客户来电主动要求" in aud["detail"]
    assert delivery_service.dispatch(client.app.state.engine) is True
    assert sent == ["hold-first@hold.example.com"]

    # Case 2: Approve while eligible -> record needs_time AFTER queuing -> Worker MUST cancel before SMTP!
    t2 = task_id_for(client, "queue-then-fb@hold.example.com")
    assert post(
        client,
        f"/api/v1/tasks/{t2}/approve",
        version=1,
        subject="主题2",
        body="正文2",
        confirm="yes",
        sender="hold@example.org",
    ).status_code == 200
    assert post(
        client, f"/api/v1/tasks/{t2}/feedback", verdict="accepted", feedback_type="needs_time"
    ).status_code == 200
    assert delivery_service.dispatch(client.app.state.engine) is True
    assert "queue-then-fb@hold.example.com" not in sent
    d2 = db_one(client, "SELECT status, resolution FROM delivery WHERE task_id=:tid", tid=t2)
    assert d2["status"] == "cancelled" and "暂缓" in str(d2["resolution"])

    # Case 3: Override feedback #A -> record NEW feedback #B (not_interested) while queued -> Worker cancels!
    t3 = task_id_for(client, "override-then-fb@hold.example.com")
    assert post(
        client, f"/api/v1/tasks/{t3}/feedback", verdict="accepted", feedback_type="needs_time"
    ).status_code == 200
    assert post(
        client,
        f"/api/v1/tasks/{t3}/approve",
        version=1,
        subject="主题3",
        body="正文3",
        confirm="yes",
        sender="hold@example.org",
        override_hold="yes",
        override_reason="客户要求补充资料",
    ).status_code == 200
    assert post(
        client, f"/api/v1/tasks/{t3}/feedback", verdict="accepted", feedback_type="not_interested"
    ).status_code == 200
    assert delivery_service.dispatch(client.app.state.engine) is True
    assert "override-then-fb@hold.example.com" not in sent
    d3 = db_one(client, "SELECT status FROM delivery WHERE task_id=:tid", tid=t3)
    assert d3["status"] == "cancelled"


def test_r02_21_concurrent_tasks_contending_for_20_daily_slots(client, monkeypatch):
    ws = register(client, "r02-conc@example.org", "并发配额企业")
    tid = ws["tenant"]
    monkeypatch.setenv("SALES_SMTP_TENANT", str(tid))
    monkeypatch.setenv("SALES_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SALES_SMTP_FROM", "conc@example.org")
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn,
            tenant_id=tid,
            approved=True,
            mode="blind_review_approved",
            reason="并发配额测试试点授权",
            actor="op@example.org",
        )
    assert post(
        client, "/api/v1/outbound-policy", daily_limit="20", whitelist="@conc.example.com"
    ).status_code == 200
    assert post(client, "/api/v1/workflow", at_time="09:00", gap="7", live="on").status_code == 200

    rows = [
        (f"并发客户{i:02d}", f"联系{i}", f"c{i:02d}@conc.example.com", "2020-01-01", "演示")
        for i in range(1, 22)
    ]
    import_csv(client, rows)
    scan(client)
    for i in range(1, 22):
        t_id = task_id_for(client, f"c{i:02d}@conc.example.com")
        res = post(
            client,
            f"/api/v1/tasks/{t_id}/approve",
            version=1,
            subject=f"并发主题{i}",
            body=f"并发正文{i}",
            confirm="yes",
            sender="conc@example.org",
        )
        assert res.status_code == 200, res.text

    sent_lock = threading.Lock()
    sent_recipients: list[str] = []

    def fake_smtp(row, **_kw):
        with sent_lock:
            sent_recipients.append(str(row["recipient"]))

    monkeypatch.setattr(delivery_service, "smtp", fake_smtp)
    fixed_day = datetime(2026, 12, 21, 6, 0, 0, tzinfo=timezone.utc)

    def worker_drain(_idx: int) -> int:
        count = 0
        while delivery_service.dispatch(client.app.state.engine, now=fixed_day):
            count += 1
        return count

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker_drain, range(8)))

    assert len(sent_recipients) == 20
    assert len(set(sent_recipients)) == 20
    statuses = db_all(client, "SELECT status, count(*) AS n FROM delivery GROUP BY status")
    by_st = {r["status"]: int(r["n"]) for r in statuses}
    assert by_st.get("accepted") == 20
    assert by_st.get("cancelled") == 1


# ---------------------------------------------------------------------------
# R04 (F3 & F4): Multi-Tenant Monitoring Isolation & Recovery Target Protection
# ---------------------------------------------------------------------------


def test_r04_f3_two_tenant_monitoring_isolation_and_platform_scope(client):
    # Tenant A
    ws_a = register(client, "admin-a@example.org", "租户甲")
    # Tenant B
    client_b = sibling(client)
    ws_b = register(client_b, "admin-b@example.org", "租户乙")
    # Grant Tenant A operator in a third check via separate operator client
    op_client = sibling(client)
    register(op_client, "plat-op@example.org", "平台运营企业")
    op_uid = int(db_one(client, "SELECT id FROM member WHERE email='plat-op@example.org'")["id"])
    db_exec(client, "INSERT INTO operator(member_id) VALUES (:uid)", uid=op_uid)
    login(op_client, "plat-op@example.org")

    delivery_service.tick(client.app.state.engine, load_settings(), b"secret", worker_id="w-iso")

    # Tenant A baseline monitoring
    mon_a_before = client.get("/api/v1/monitoring/status").json()
    assert mon_a_before["scope"] == "tenant"
    assert mon_a_before["tenant_id"] == ws_a["tenant"]
    assert mon_a_before["workers"] == []
    assert client.get("/api/v1/monitoring/status?scope=platform").status_code == 403

    # Inject heavy operational alerts into Tenant B ONLY (unknown delivery + stale queue + pending LLM)
    import_csv(
        client_b,
        [
            ("乙未知", "一", "b-unk@example.com", "2020-01-01", "演示"),
            ("乙积压", "二", "b-q@example.com", "2020-01-01", "演示"),
        ],
    )
    scan(client_b)
    tb1 = task_id_for(client_b, "b-unk@example.com")
    tb2 = task_id_for(client_b, "b-q@example.com")
    stale_ts = datetime.now(timezone.utc) - timedelta(minutes=10)
    db_exec(
        client,
        "INSERT INTO delivery(task_id, sender, status, revision, epoch, gap, updated, reference) "
        "VALUES (:t1, 'b@e.org', 'unknown', 1, 1, 7, :now, '<b-unk@e.org>')",
        t1=tb1,
        now=stale_ts,
    )
    db_exec(
        client,
        "INSERT INTO delivery(task_id, sender, status, revision, epoch, gap, updated, reference) "
        "VALUES (:t2, 'b@e.org', 'queued', 1, 1, 7, :now, '<b-q@e.org>')",
        t2=tb2,
        now=stale_ts,
    )
    db_exec(
        client,
        "INSERT INTO llm_usage(tenant_id, call_id, model, purpose, status, created_at) "
        "VALUES (:tid, 'b-pend-1', 'mock', 'plan', 'pending', :now)",
        tid=ws_b["tenant"],
        now=stale_ts,
    )
    # Platform operator activates global pause with internal operational reason
    assert post(
        op_client, "/api/v1/platform/outbound-pause", paused="on", reason="SECRET_INTERNAL_OPS_REASON"
    ).status_code == 200

    # Tenant A's counts MUST remain completely unaffected by Tenant B, and internal reason MUST NOT leak!
    mon_a_after = client.get("/api/v1/monitoring/status").json()
    assert mon_a_after["metrics"]["unknown_deliveries"] == 0
    assert mon_a_after["metrics"]["queued_deliveries"] == 0
    assert mon_a_after["metrics"]["llm_pending_reservations"] == 0
    assert mon_a_after["metrics"]["global_outbound_paused"] is True
    assert mon_a_after["metrics"]["global_outbound_pause_reason"] == ""
    assert "SECRET_INTERNAL_OPS_REASON" not in json.dumps(mon_a_after, ensure_ascii=False)
    assert mon_a_after["workers"] == []
    # Outbound-policy endpoint MUST ALSO hide internal platform pause reason from tenant admins
    pol_a = client.get("/api/v1/outbound-policy").json()
    assert pol_a["global_paused"] is True
    assert pol_a["global_pause_reason"] == ""
    assert "SECRET_INTERNAL_OPS_REASON" not in json.dumps(pol_a, ensure_ascii=False)
    # Non-operator cannot invoke platform pilot-authorization endpoint
    assert (
        post(
            client,
            "/api/v1/platform/pilot-authorization",
            approved="on",
            tenant_id=str(ws_a["tenant"]),
            reason="越权测试",
        ).status_code
        == 403
    )
    # Operator CAN grant & revoke single-tenant pilot authorization via API
    auth_on = post(
        op_client,
        "/api/v1/platform/pilot-authorization",
        approved="on",
        tenant_id=str(ws_a["tenant"]),
        mode="blind_review_approved",
        reason="运营签核授权",
    )
    assert auth_on.status_code == 200 and auth_on.json()["authorization"]["approved"] is True
    assert client.get("/api/v1/outbound-policy").json()["pilot_authorized"] is True
    assert client_b.get("/api/v1/outbound-policy").json()["pilot_authorized"] is False
    assert (
        post(op_client, "/api/v1/platform/pilot-authorization", approved="", reason="撤销").status_code
        == 200
    )

    # Tenant B sees ONLY its own counts
    mon_b = client_b.get("/api/v1/monitoring/status").json()
    assert mon_b["scope"] == "tenant" and mon_b["tenant_id"] == ws_b["tenant"]
    assert mon_b["metrics"]["unknown_deliveries"] == 1
    assert mon_b["metrics"]["queued_deliveries"] == 1
    assert mon_b["metrics"]["llm_pending_reservations"] == 1

    # Platform operator sees global summary, worker metadata, and internal pause reason
    mon_plat = op_client.get("/api/v1/monitoring/status?scope=platform").json()
    assert mon_plat["scope"] == "platform"
    assert mon_plat["metrics"]["unknown_deliveries"] == 1
    assert mon_plat["metrics"]["queued_deliveries"] == 1
    assert mon_plat["metrics"]["llm_pending_reservations"] == 1
    assert mon_plat["metrics"]["global_outbound_pause_reason"] == "SECRET_INTERNAL_OPS_REASON"
    assert mon_plat["workers"][0]["worker_id"] == "w-iso"


def test_r04_f4_recovery_rejects_same_and_non_empty_targets_and_freezes_outbound(tmp_path):
    from ai_sales.app import create_app

    src_db = tmp_path / "source.sqlite3"
    app = create_app(src_db, testing=True)
    with TestClient(app, follow_redirects=False) as c:
        register(c, "rec@example.org", "灾备企业")
        with app.state.engine.begin() as conn, bypass_rls(conn):
            conn.execute(
                text(
                    "INSERT INTO flow(tenant_id, scheduled, at_time, gap, live) "
                    "VALUES (3, 0, '09:00', 7, 1) "
                    "ON CONFLICT(tenant_id) DO UPDATE SET live=1"
                )
            )
    app.state.engine.dispose()

    # 1. Refuses restoring onto the source file itself
    with pytest.raises(ValueError, match="相同|同一"):
        run_recovery_drill(
            f"sqlite:///{src_db}",
            tmp_path,
            restore_name="source.sqlite3",
        )

    # 2. Refuses restoring onto a pre-existing non-empty file
    non_empty = tmp_path / "existing.sqlite3"
    non_empty.write_bytes(b"non-empty-data")
    with pytest.raises(ValueError, match="非空"):
        run_recovery_drill(
            f"sqlite:///{src_db}",
            tmp_path,
            restore_name="existing.sqlite3",
        )
    assert non_empty.read_bytes() == b"non-empty-data"

    # 2b. Refuses restoring onto a target with leftover SQLite WAL/SHM sidecar files
    wal_dir = tmp_path / "wal-target"
    wal_dir.mkdir()
    (wal_dir / "target.sqlite3-wal").write_bytes(b"leftover-wal")
    with pytest.raises(ValueError, match="WAL"):
        run_recovery_drill(
            f"sqlite:///{src_db}",
            wal_dir,
            restore_name="target.sqlite3",
        )

    # 3. Succeeds into a clean isolated target, verifies 17 tables incl. system_flag, and freezes outbound!
    report = run_recovery_drill(f"sqlite:///{src_db}", tmp_path / "clean-drill")
    assert report["ok"] is True
    assert "system_flag" in report["tables_verified"]
    assert len(report["tables_verified"]) == 17
    assert report["live_tenants_before_freeze"] == [3]
    assert report["restored_live_tenants"] == []
    assert report["outbound_frozen_after_restore"] is True
    assert report["total_recovery_ms"] >= 0


# ---------------------------------------------------------------------------
# R05 (F6): Live Model Eval Credibility, Pre-Call Budget Reservation & Blinding
# ---------------------------------------------------------------------------


def test_r05_f6_eval_timeout_missing_usage_1token_budget_and_blind_isolation(tmp_path, monkeypatch):
    cfg = ModelEndpointConfig(
        name="qwen3.8-omni-flash",
        url="https://example.invalid/chat",
        model="qwen3.8-omni-flash",
        api_key="dummy",
        input_usd_per_1k=0.001,
        output_usd_per_1k=0.002,
        max_output_tokens=512,
    )

    # 1. 1-token budget MUST abort BEFORE making any call (0 attempted calls, 0 tokens!)
    calls_made = 0

    def should_not_be_called(*_a):
        nonlocal calls_made
        calls_made += 1
        return ('{"intent":"demo","tools":[]}', 100, 50)

    b_tiny = run_live_model_comparison(
        [cfg],
        authorized=True,
        rounds=1,
        max_tokens_budget=1,
        samples=ANONYMIZED_SAMPLES[:2],
        callers={cfg.name: should_not_be_called},
    )
    assert calls_made == 0
    r_tiny = b_tiny["report"]
    assert r_tiny["models"][cfg.name]["status"] == "budget_stopped"
    assert r_tiny["models"][cfg.name]["attempted_calls"] == 0
    assert r_tiny["manifest"]["settled_tokens"] == 0
    assert r_tiny["technical_quality_passed"] is False
    assert r_tiny["external_real_model_verified"] is False

    # 2. All-timeout calls MUST NEVER be marked verified or passed (fixes F6 false positive!)
    def always_timeout(*_a):
        raise requests.Timeout("simulated upstream timeout")

    b_timeout = run_live_model_comparison(
        [cfg],
        authorized=True,
        rounds=3,
        max_tokens_budget=200_000,
        samples=ANONYMIZED_SAMPLES[:2],
        callers={cfg.name: always_timeout},
    )
    r_to = b_timeout["report"]
    assert r_to["models"][cfg.name]["qualified_rate"] == 0.0
    assert r_to["models"][cfg.name]["calls_succeeded"] is False
    assert r_to["models"][cfg.name]["technical_quality_passed"] is False
    assert r_to["live_calls_succeeded"] is False
    assert r_to["external_real_model_verified"] is False

    # 3. Missing usage receipt MUST fail verification
    def missing_usage(*_a):
        return ('{"intent":"demo","tools":[]}', 0, 0)

    b_miss = run_live_model_comparison(
        [cfg],
        authorized=True,
        rounds=1,
        max_tokens_budget=50_000,
        samples=ANONYMIZED_SAMPLES[:1],
        callers={cfg.name: missing_usage},
    )
    r_miss = b_miss["report"]
    assert r_miss["models"][cfg.name]["missing_usage_calls"] >= 1
    assert r_miss["technical_quality_passed"] is False
    assert r_miss["external_real_model_verified"] is False

    # 4. Real HTTP caller sends explicit max_tokens and rejects missing usage field
    captured_payloads: list[dict] = []

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    def fake_post(_url, *, json=None, **_kw):
        captured_payloads.append(json)
        return FakeResp({"choices": [{"message": {"content": "ok"}}]})  # missing usage!

    monkeypatch.setattr(requests, "post", fake_post)
    http_caller = openai_compatible_caller(cfg)
    with pytest.raises(ValueError, match="usage"):
        http_caller("qwen", "sys", "usr", 256)
    assert captured_payloads and captured_payloads[0]["max_tokens"] == 256
    assert "enable_thinking" not in captured_payloads[0]

    # Aliyun MaaS/DashScope endpoints disable implicit thinking to prevent max_tokens truncation
    aliyun_cfg = ModelEndpointConfig(
        name="deepseek-v4.1-flash-1017",
        url="https://llm-demo.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions",
        model="deepseek-v4.1-flash-1017",
        api_key="dummy",
        max_output_tokens=512,
    )
    aliyun_caller = openai_compatible_caller(aliyun_cfg)
    with pytest.raises(ValueError, match="usage"):
        aliyun_caller("ds", "sys", "usr", 256)
    assert captured_payloads[-1]["enable_thinking"] is False
    assert captured_payloads[-1]["max_tokens"] == 256

    # 5. Export blind sheet & key refuses writing both to the same file
    same_path = tmp_path / "same.json"
    with pytest.raises(ValueError, match="同一文件"):
        export_blind_review_artifacts(b_tiny, sheet_path=same_path, key_path=same_path)
    s_out, k_out = export_blind_review_artifacts(
        b_tiny,
        sheet_path=tmp_path / "sheet.json",
        key_path=tmp_path / "key.json",
    )
    assert s_out.exists() and k_out.exists()
    assert "qwen3.8-omni-flash" not in s_out.read_text(encoding="utf-8")
    assert "qwen3.8-omni-flash" in k_out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# R06 (F7): 125-Task DB Pagination, Task Detail, Cockpit Reconciliation & 0011
# ---------------------------------------------------------------------------


def test_r06_f7_pagination_over_100_tasks_and_cockpit_reconciliation(client):
    ws = register(client, "r06-admin@example.org", "容量与口径企业")
    today = ws["today"]
    today_dt = datetime.fromisoformat(today).date()
    d_past = (today_dt - timedelta(days=5)).isoformat()

    add_member(client, "sales", "rep1@example.org", team="华东组", name="华东一")
    add_member(client, "sales", "rep2@example.org", team="华东组", name="华东二")
    add_member(client, "manager", "mgr-e@example.org", team="华东组", name="华东主管")

    rep1 = sibling(client)
    login(rep1, "rep1@example.org")
    # Create 125 overdue customers for rep1 so queue exceeds 100 items
    rows_125 = [
        (f"大队列客户{i:03d}", f"联系{i}", f"big{i:03d}@east.example.com", d_past, "常规演示跟进")
        for i in range(1, 126)
    ]
    import_csv(rep1, rows_125)
    scan(rep1)

    # Paginate across page 1 (50), page 2 (50), page 3 (25) -> all 125 unique tasks reached (#101..#125!)
    seen_ids: list[int] = []
    for p in (1, 2, 3):
        resp = rep1.get(f"/api/v1/priority-queue?bucket=all&page={p}&page_size=50&include_body=false")
        assert resp.status_code == 200
        data = resp.json()
        assert data["pagination"]["total"] == 125
        assert data["pagination"]["pages"] == 3
        for item in data["items"]:
            assert "body" not in item  # lightweight list mode omits email body
            seen_ids.append(int(item["task_id"]))
    assert len(seen_ids) == 125
    assert len(set(seen_ids)) == 125

    # On-demand task detail endpoint loads full draft for task #101
    task_101 = seen_ids[100]
    detail = rep1.get(f"/api/v1/tasks/{task_101}")
    assert detail.status_code == 200 and detail.json()["task"]["body"]

    # Set up rep2 with priority deal, waiting-review, and unknown delivery to reconcile with manager.
    rep2 = sibling(client)
    login(rep2, "rep2@example.org")
    import_csv(
        rep2,
        [
            ("高优客户", "甲", "r2-prio@east.example.com", d_past, "合同签约"),
            ("复查客户", "乙", "r2-wait@east.example.com", d_past, "内部讨论"),
            ("未知客户", "丙", "r2-unk@east.example.com", d_past, "核对发送"),
        ],
    )
    cid_prio = customer_id_for(client, "r2-prio@east.example.com")
    post(
        rep2,
        "/api/v1/deals",
        customer_id=cid_prio,
        title="华东合同",
        amount="80000",
        expected=d_past,
        note="签约",
    )
    drow = db_one(client, "SELECT id, version FROM deal WHERE customer_id=:cid", cid=cid_prio)
    for st in (1, 2, 3):
        post(
            rep2,
            "/api/v1/deals",
            customer_id=cid_prio,
            id=drow["id"],
            version=st,
            stage=st,
            amount="80000",
            expected=d_past,
            note="推进",
        )
    scan(rep2)
    t_wait = task_id_for(client, "r2-wait@east.example.com")
    fb_ok = post(
        rep2, f"/api/v1/tasks/{t_wait}/feedback", verdict="accepted", feedback_type="needs_time"
    )
    assert fb_ok.status_code == 200
    t_unk = task_id_for(client, "r2-unk@east.example.com")
    db_exec(
        client,
        "INSERT INTO delivery(task_id, sender, status, revision, epoch, gap, updated, reference) "
        "VALUES (:tid, 'e@e.org', 'unknown', 1, 1, 7, CURRENT_TIMESTAMP, '<r2-unk@e.org>')",
        tid=t_unk,
    )

    q_rep1 = rep1.get("/api/v1/priority-queue?bucket=all&page_size=1").json()["counts"]
    q_rep2 = rep2.get("/api/v1/priority-queue?bucket=all&page_size=1").json()["counts"]

    mgr = sibling(client)
    login(mgr, "mgr-e@example.org")
    cockpit = mgr.get("/api/v1/dashboard").json()["cockpit"]
    assert cockpit["scope"] == "team" and cockpit["team"] == "华东组"
    # Exact reconciliation between Manager Cockpit and sum of team reps' priority queues!
    assert cockpit["high_priority_unhandled"] == q_rep1["priority"] + q_rep2["priority"] == 1
    assert cockpit["overdue_expected_deals"] == 1
    assert cockpit["waiting_review"] == 1
    assert cockpit["unknown_deliveries"] == 1


def test_r06_migration_0010_to_0011_backfills_feedback_and_clamps_limit(tmp_path):
    from alembic import command
    from alembic.config import Config as AlembicConfig

    db = tmp_path / "up_0010.db"
    engine = create_db_engine(load_settings(), db)
    cfg = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "migrations"))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0010_outbound_monitoring")
        conn.execute(
            text("INSERT INTO outbound_policy(tenant_id, daily_limit) VALUES (1, 500)")
        )
        conn.execute(
            text(
                "INSERT INTO customer(id, tenant_id, owner, company, contact, email, due, note, blocked) "
                "VALUES (99, 1, 'demo@example.com', '迁移客户', '王', "
                "'mig@example.com', '2020-01-01', '演示', 0)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO task(id, tenant_id, customer_id, subject, body, version, state) "
                "VALUES (99, 1, 99, '主题', '正文', 1, 'pending')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO agent_feedback(tenant_id, task_id, customer_id, actor, verdict, "
                "feedback_type, reason, created_at) "
                "VALUES (1, 99, 99, 'demo@example.com', 'accepted', 'needs_time', '', "
                "'2026-12-10T02:00:00+00:00')"
            )
        )

    run_migrations(engine)
    run_migrations(engine)
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            == "0012_pilot_auth_provenance"
        )
        assert conn.execute(text("SELECT daily_limit FROM outbound_policy WHERE tenant_id=1")).scalar() == 20
        fb = conn.execute(
            text("SELECT recorded_on, review_on FROM agent_feedback WHERE task_id=99")
        ).first()
        assert fb == ("2026-12-10", "2026-12-17")
    engine.dispose()


def test_r02_pilot_check_cli_aligns_with_unified_gate(tmp_path, monkeypatch):
    db_path = tmp_path / "pilot_r02.sqlite3"
    engine = create_db_engine(load_settings(), db_path)
    run_migrations(engine)
    delivery_service.tick(engine, load_settings(), b"secret", worker_id="w1")
    engine.dispose()

    runner = CliRunner()
    # Without --tenant-id, gate 2 MUST report HOLD and target_tenant_specified=False
    r1 = runner.invoke(build_cli(str(db_path)), ["pilot-check", "--json-output"])
    assert r1.exit_code == 0, r1.output
    d1 = json.loads(r1.output)
    assert d1["gate_1_internal_simulated_trial"]["decision"] == "GO"
    g2_d1 = d1["gate_2_single_tenant_controlled_live_email_pilot"]
    assert g2_d1["decision"] == "HOLD"
    assert g2_d1["checks"]["target_tenant_specified"] is False

    # With --tenant-id 1 and mismatched SMTP tenant, unified_outbound_gate_passed MUST be False
    monkeypatch.setenv("SALES_SMTP_TENANT", "99")
    monkeypatch.setenv("SALES_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SALES_SMTP_FROM", "a@example.org")
    r2 = runner.invoke(build_cli(str(db_path)), ["pilot-check", "--tenant-id", "1", "--json-output"])
    assert r2.exit_code == 0, r2.output
    d2 = json.loads(r2.output)
    g2 = d2["gate_2_single_tenant_controlled_live_email_pilot"]["checks"]
    assert g2["unified_outbound_gate_passed"] is False
    assert g2["smtp_single_tenant_bound"] is False
    assert g2["real_model_blind_review_status"] == "unverified"

    # Create a real non-demo tenant (#3) with matching SMTP, live=1, non-empty whitelist ->
    # MUST STILL be HOLD until pilot-authorize!
    monkeypatch.setenv("SALES_SMTP_TENANT", "3")
    engine2 = create_db_engine(load_settings(), db_path)
    with engine2.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO workspace(id, name, enabled, timezone) "
                "VALUES (3, '试点企业3', 1, 'Asia/Shanghai')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO flow(tenant_id, scheduled, at_time, gap, live) "
                "VALUES (3, 0, '09:00', 7, 1) ON CONFLICT(tenant_id) DO UPDATE SET live=1"
            )
        )
        conn.execute(
            text(
                "INSERT INTO outbound_policy(tenant_id, daily_limit, whitelist, whitelist_enforced) "
                "VALUES (3, 20, '@pilot.example.com', 1) "
                "ON CONFLICT(tenant_id) DO UPDATE SET daily_limit=20, whitelist='@pilot.example.com'"
            )
        )
    engine2.dispose()

    r3 = runner.invoke(build_cli(str(db_path)), ["pilot-check", "--tenant-id", "3", "--json-output"])
    assert r3.exit_code == 0, r3.output
    d3 = json.loads(r3.output)
    g2_d3 = d3["gate_2_single_tenant_controlled_live_email_pilot"]
    assert g2_d3["decision"] == "HOLD"
    assert g2_d3["checks"]["pilot_authorization_approved"] is False
    assert "试点放行授权" in g2_d3["outbound_gate_reason"]

    # Grant audited single-tenant pilot authorization via CLI -> pilot-check transitions to GO!
    ra = runner.invoke(
        build_cli(str(db_path)),
        [
            "pilot-authorize",
            "--tenant-id",
            "3",
            "--mode",
            "blind_review_approved",
            "--actor",
            "release-owner",
            "--reason",
            "双人盲评与安全审批签核完成",
        ],
    )
    assert ra.exit_code == 0, ra.output
    r4 = runner.invoke(build_cli(str(db_path)), ["pilot-check", "--tenant-id", "3", "--json-output"])
    assert r4.exit_code == 0, r4.output
    d4 = json.loads(r4.output)
    g2_d4 = d4["gate_2_single_tenant_controlled_live_email_pilot"]
    assert g2_d4["decision"] == "GO"
    assert g2_d4["checks"]["pilot_authorization_approved"] is True
    assert g2_d4["checks"]["real_model_blind_review_completed"] is True

    # Revoke via CLI -> immediately returns to HOLD
    rv = runner.invoke(build_cli(str(db_path)), ["pilot-authorize", "--revoke", "--reason", "试点结束"])
    assert rv.exit_code == 0, rv.output
    r5 = runner.invoke(build_cli(str(db_path)), ["pilot-check", "--tenant-id", "3", "--json-output"])
    assert r5.exit_code == 0, r5.output
    assert json.loads(r5.output)["gate_2_single_tenant_controlled_live_email_pilot"]["decision"] == "HOLD"


def test_f01_local_rules_authorized_tenant_cannot_send_model_assisted_drafts(client, monkeypatch):
    """F01: A tenant authorized ONLY for local_rules_approved must never send model-assisted drafts."""
    from ai_sales.services.ai import assistant as assistant_service
    from ai_sales.services.ai import copilot as copilot_service

    ws = register(client, "f01-admin@example.org", "仅本地规则试点企业")
    tid = ws["tenant"]
    monkeypatch.setenv("SALES_SMTP_TENANT", str(tid))
    monkeypatch.setenv("SALES_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SALES_SMTP_FROM", "local@example.org")
    monkeypatch.setenv(
        "SALES_MODEL_PROVIDERS",
        json.dumps(
            {
                "mock-llm": {
                    "url": "https://example.invalid/chat",
                    "model": "mock-llm",
                    "key_env": "",
                    "max_output_tokens": 512,
                }
            }
        ),
    )

    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn,
            tenant_id=tid,
            approved=True,
            mode="local_rules_approved",
            reason="仅批准本地规则发信试点",
            actor="op@example.org",
        )
    assert post(
        client, "/api/v1/outbound-policy", daily_limit="20", whitelist="@f01.example.com"
    ).status_code == 200
    assert post(client, "/api/v1/workflow", at_time="09:00", gap="7", live="on").status_code == 200

    import_csv(
        client,
        [
            ("本地客户", "甲", "local@f01.example.com", "2020-01-01", "演示"),
            ("模型生成客户", "乙", "model-gen@f01.example.com", "2020-01-01", "演示"),
            ("模型规划客户", "丙", "model-plan@f01.example.com", "2020-01-01", "演示"),
            ("降级拦截客户", "丁", "downgrade@f01.example.com", "2020-01-01", "演示"),
            ("缺少来源客户", "戊", "unknown@f01.example.com", "2020-01-01", "演示"),
        ],
    )
    scan(client)

    sent: list[str] = []
    monkeypatch.setattr(delivery_service, "smtp", lambda row, **kw: sent.append(row["recipient"]))

    # 1. Pure local-rule draft MUST succeed under local_rules_approved
    t_local = task_id_for(client, "local@f01.example.com")
    assert post(
        client,
        f"/api/v1/tasks/{t_local}/approve",
        version=1,
        subject="本地主题",
        body="本地正文",
        confirm="yes",
        sender="local@example.org",
    ).status_code == 200
    assert delivery_service.dispatch(client.app.state.engine) is True
    assert sent == ["local@f01.example.com"]

    t_unknown = task_id_for(client, "unknown@f01.example.com")
    db_exec(client, "DELETE FROM insight WHERE task_id=:tid", tid=t_unknown)
    denied = post(
        client,
        f"/api/v1/tasks/{t_unknown}/approve",
        version=1,
        subject="缺少来源",
        body="需要重新生成",
        confirm="yes",
        sender="local@example.org",
    )
    assert denied.status_code == 409 and "来源不明" in denied.json()["message"]

    # 2. Switch workspace default model to mock-llm and regenerate t_gen -> model_assisted=1
    rev1 = int(db_one(client, "SELECT revision FROM workspace WHERE id=:id", id=tid)["revision"])
    assert post(client, "/api/v1/model", model="mock-llm", revision=rev1).status_code == 200
    monkeypatch.setattr(
        assistant_service,
        "invoke",
        lambda *_a, **_kw: json.dumps(
            {
                "subject": "模型生成主题",
                "body": "模型生成的邮件正文内容。",
                "summary": "模型摘要",
                "recommendation": "模型建议",
            },
            ensure_ascii=False,
        ),
    )
    t_gen = task_id_for(client, "model-gen@f01.example.com")
    v_gen = int(db_one(client, "SELECT version FROM task WHERE id=:id", id=t_gen)["version"])
    assert post(client, f"/api/v1/tasks/{t_gen}/generate", version=v_gen).status_code == 200
    assert (
        int(db_one(client, "SELECT model_assisted FROM task WHERE id=:id", id=t_gen)["model_assisted"])
        == 1
    )

    # Approval MUST be rejected (409) under local_rules_approved
    v_gen = int(db_one(client, "SELECT version FROM task WHERE id=:id", id=t_gen)["version"])
    blk_gen = post(
        client,
        f"/api/v1/tasks/{t_gen}/approve",
        version=v_gen,
        subject="模型生成主题",
        body="模型生成的邮件正文内容。",
        confirm="yes",
        sender="local@example.org",
    )
    assert blk_gen.status_code == 409 and "仅本地规则" in blk_gen.json()["message"]

    # Manual edit of a model-assisted draft MUST NOT clear model_assisted
    assert post(
        client,
        f"/api/v1/tasks/{t_gen}/draft",
        version=v_gen,
        subject="手动微调主题",
        body="手动微调后的模型草稿正文。",
    ).status_code == 200
    v_gen = int(db_one(client, "SELECT version FROM task WHERE id=:id", id=t_gen)["version"])
    blk_edit = post(
        client,
        f"/api/v1/tasks/{t_gen}/approve",
        version=v_gen,
        subject="手动微调主题",
        body="手动微调后的模型草稿正文。",
        confirm="yes",
        sender="local@example.org",
    )
    assert blk_edit.status_code == 409 and "仅本地规则" in blk_edit.json()["message"]

    # 3. Copilot model-assisted /plan marks task.model_assisted=1 and blocks approval
    monkeypatch.setattr(
        copilot_service,
        "invoke",
        lambda _ctx, _alias, sys_p, _usr: (
            '{"intent":"demo","tools":["knowledge"]}'
            if "销售规划员" in sys_p
            else "请问您方便下周安排产品演示吗？"
        ),
    )
    t_plan = task_id_for(client, "model-plan@f01.example.com")
    v_plan = int(db_one(client, "SELECT version FROM task WHERE id=:id", id=t_plan)["version"])
    assert post(
        client, f"/api/v1/tasks/{t_plan}/plan", version=v_plan, model="yes", goal="auto"
    ).status_code == 200
    assert (
        int(db_one(client, "SELECT model_assisted FROM task WHERE id=:id", id=t_plan)["model_assisted"])
        == 1
    )
    blk_plan = post(
        client,
        f"/api/v1/tasks/{t_plan}/approve",
        version=v_plan,
        subject="主题",
        body="正文",
        confirm="yes",
        sender="local@example.org",
    )
    assert blk_plan.status_code == 409 and "仅本地规则" in blk_plan.json()["message"]

    # 4. In-flight downgrade before Worker dispatch MUST cancel model-assisted delivery!
    t_down = task_id_for(client, "downgrade@f01.example.com")
    v_down = int(db_one(client, "SELECT version FROM task WHERE id=:id", id=t_down)["version"])
    assert post(client, f"/api/v1/tasks/{t_down}/generate", version=v_down).status_code == 200
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn,
            tenant_id=tid,
            approved=True,
            mode="blind_review_approved",
            reason="临时升级盲评授权",
            actor="op@example.org",
        )
    v_down = int(db_one(client, "SELECT version FROM task WHERE id=:id", id=t_down)["version"])
    assert post(
        client,
        f"/api/v1/tasks/{t_down}/approve",
        version=v_down,
        subject="模型主题",
        body="模型正文",
        confirm="yes",
        sender="local@example.org",
    ).status_code == 200
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn,
            tenant_id=tid,
            approved=True,
            mode="local_rules_approved",
            reason="降级为仅本地规则",
            actor="op@example.org",
        )
    assert delivery_service.dispatch(client.app.state.engine) is True
    assert "downgrade@f01.example.com" not in sent
    d_down = db_one(client, "SELECT status, resolution FROM delivery WHERE task_id=:tid", tid=t_down)
    assert d_down["status"] == "cancelled" and "仅本地规则" in str(d_down["resolution"])

    # 5. Switching back to local rules and regenerating t_gen clears model_assisted -> approval succeeds
    rev2 = int(db_one(client, "SELECT revision FROM workspace WHERE id=:id", id=tid)["revision"])
    assert post(client, "/api/v1/model", model="", revision=rev2).status_code == 200
    v_gen = int(db_one(client, "SELECT version FROM task WHERE id=:id", id=t_gen)["version"])
    assert post(client, f"/api/v1/tasks/{t_gen}/generate", version=v_gen).status_code == 200
    assert (
        int(db_one(client, "SELECT model_assisted FROM task WHERE id=:id", id=t_gen)["model_assisted"])
        == 0
    )
    v_gen = int(db_one(client, "SELECT version FROM task WHERE id=:id", id=t_gen)["version"])
    assert post(
        client,
        f"/api/v1/tasks/{t_gen}/approve",
        version=v_gen,
        subject="本地重生成主题",
        body="本地重生成正文",
        confirm="yes",
        sender="local@example.org",
    ).status_code == 200


def test_f02_legacy_blind_review_flag_never_authorizes_live_outbound(client, monkeypatch):
    """F02: Legacy blind_review_signoff='approved' or wildcard tenant_id must NEVER authorize sends."""
    from ai_sales.services.outbound import BLIND_REVIEW_SIGNOFF_FLAG, PILOT_AUTH_FLAG, get_pilot_authorization

    ws = register(client, "f02-admin@example.org", "旧标记防越权企业")
    tid = ws["tenant"]
    monkeypatch.setenv("SALES_SMTP_TENANT", str(tid))
    monkeypatch.setenv("SALES_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SALES_SMTP_FROM", "f02@example.org")
    assert post(
        client, "/api/v1/outbound-policy", daily_limit="20", whitelist="@f02.example.com"
    ).status_code == 200
    assert post(client, "/api/v1/workflow", at_time="09:00", gap="7", live="on").status_code == 200

    import_csv(client, [("旧标记客户", "张总", "legacy@f02.example.com", "2020-01-01", "演示")])
    scan(client)
    t1 = task_id_for(client, "legacy@f02.example.com")

    # 1. Inject legacy blind_review_signoff='approved' WITHOUT pilot_live_authorization
    db_exec(
        client,
        "DELETE FROM system_flag WHERE key IN (:k1, :k2)",
        k1=PILOT_AUTH_FLAG,
        k2=BLIND_REVIEW_SIGNOFF_FLAG,
    )
    db_exec(
        client,
        "INSERT INTO system_flag(key, value, reason, updated_at, updated_by) "
        "VALUES (:k, 'approved', '历史盲评通过记录', CURRENT_TIMESTAMP, 'legacy-ops')",
        k=BLIND_REVIEW_SIGNOFF_FLAG,
    )
    with client.app.state.engine.connect() as conn:
        auth = get_pilot_authorization(conn)
    assert auth["approved"] is False and auth["tenant_id"] is None
    assert client.get("/api/v1/outbound-policy").json()["pilot_authorized"] is False

    blk1 = post(
        client,
        f"/api/v1/tasks/{t1}/approve",
        version=1,
        subject="主题",
        body="正文",
        confirm="yes",
        sender="f02@example.org",
    )
    assert blk1.status_code == 409 and "试点放行授权" in blk1.json()["message"]
    assert db_one(client, "SELECT count(*) AS n FROM delivery")["n"] == 0

    # 2. Inject wildcard pilot_live_authorization (tenant_id=null) -> MUST ALSO be denied (fail-closed)
    db_exec(
        client,
        "INSERT INTO system_flag(key, value, reason, updated_at, updated_by) "
        "VALUES (:k, :v, '异常空租户授权', CURRENT_TIMESTAMP, 'legacy-ops')",
        k=PILOT_AUTH_FLAG,
        v=json.dumps({"approved": True, "tenant_id": None, "mode": "blind_review_approved"}),
    )
    with client.app.state.engine.connect() as conn:
        auth2 = get_pilot_authorization(conn)
    assert auth2["approved"] is False and auth2["tenant_id"] is None
    blk2 = post(
        client,
        f"/api/v1/tasks/{t1}/approve",
        version=1,
        subject="主题",
        body="正文",
        confirm="yes",
        sender="f02@example.org",
    )
    assert blk2.status_code == 409 and "试点放行授权" in blk2.json()["message"]

    # Non-empty strings such as "false" must never count as boolean approval.
    db_exec(
        client,
        "UPDATE system_flag SET value=:v WHERE key=:k",
        k=PILOT_AUTH_FLAG,
        v=json.dumps({"approved": "false", "tenant_id": tid, "mode": "blind_review_approved"}),
    )
    assert client.get("/api/v1/outbound-policy").json()["pilot_authorized"] is False
