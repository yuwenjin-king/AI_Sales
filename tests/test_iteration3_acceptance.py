"""Iteration 3 full E2E acceptance suite (T02–T09).

Covers:
- T02: Canonical contact eligibility across scan, plan, priority queue, batch plan, and approve
- T03: Read-only deterministic priority queue, tenant/owner isolation, deferred counts, zero LLM
- T04: Batch local plan preview (<=20, read-only, no batch approve/send/defer)
- T05: Enterprise outbound controls (whitelist, 21st email blocked, atomic quota, cross-day reset,
       post-queue unsubscribe, config invalidation, tenant & global emergency kill-switch, PG RLS)
- T06: Runtime monitoring & alerts (worker heartbeat >2m, queue backlog >5m, unknown delivery,
       LLM pending reservations, Prometheus metrics, CLI monitor, 0009->0010 migration)
- T07: 188 offline evals + opt-in 3-round live model comparison harness & blind review sheet
- T08: Sales manager intelligent cockpit (4 metrics reconciled, team-scoped, zero email body leak)
- T09: Pilot readiness dual-gate checker CLI
"""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from ai_sales.cli import build_cli
from ai_sales.config import ROOT_DIR, load_settings
from ai_sales.db import bypass_rls, create_db_engine, run_migrations, set_rls_tenant
from ai_sales.evals.live_eval import ModelEndpointConfig, run_live_model_comparison
from ai_sales.evals.runner import run_evals
from ai_sales.services import delivery as delivery_service
from ai_sales.services.ai import copilot as copilot_service
from ai_sales.services.common import FIELDS
from ai_sales.services.monitoring import collect_monitoring_status, record_worker_heartbeat
from ai_sales.services.outbound import reserve_daily_quota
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


def register(client: TestClient, email: str = "admin3@example.org", company: str = "迭代三企业"):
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
    lines = [",".join(FIELDS)]
    lines += [",".join(row) for row in rows]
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


def create_deal(
    client: TestClient,
    cid: int,
    *,
    title: str,
    stage: int,
    expected: str,
    amount: str = "50000",
):
    res = post(
        client,
        "/api/v1/deals",
        customer_id=cid,
        title=title,
        amount=amount,
        expected=expected,
        note="推进中",
    )
    assert res.status_code == 200, res.text
    deal_row = db_one(
        client, "SELECT id, version, stage FROM deal WHERE customer_id=:cid ORDER BY id DESC LIMIT 1", cid=cid
    )
    cur_stage = int(deal_row["stage"])
    ver = int(deal_row["version"])
    did = int(deal_row["id"])
    while cur_stage < stage:
        next_stage = min(stage, cur_stage + 1) if stage < 5 else 5
        step = post(
            client,
            "/api/v1/deals",
            customer_id=cid,
            id=did,
            version=ver,
            stage=next_stage,
            amount=amount,
            expected=expected,
            note="阶段推进" if next_stage < 5 else "客户取消项目",
        )
        assert step.status_code == 200, step.text
        cur_stage = next_stage
        ver += 1


# ---------------------------------------------------------------------------
# T02 + T03 + T04: Eligibility, Priority Queue & Read-Only Batch Local Plan
# ---------------------------------------------------------------------------


def test_priority_queue_determinism_eligibility_isolation_and_batch_plan(client, monkeypatch):
    monkeypatch.setattr(
        copilot_service,
        "invoke",
        lambda *a, **kw: pytest.fail("priority queue / batch plan must not call LLM"),
    )
    ws = register(client)
    today = ws["today"]
    today_dt = datetime.fromisoformat(today).date()
    d_past = (today_dt - timedelta(days=5)).isoformat()
    d_soon = (today_dt + timedelta(days=2)).isoformat()
    d_late_due = (today_dt - timedelta(days=10)).isoformat()
    d_mid_due = (today_dt - timedelta(days=3)).isoformat()
    d_future = (today_dt + timedelta(days=14)).isoformat()

    import_csv(
        client,
        [
            ("合同超期公司", "王总", "contract-late@example.com", d_mid_due, "法务审合同，预计签约"),
            ("报价临期公司", "张总", "quote-soon@example.com", today, "需要报价，预计 20 人"),
            ("近期有意向公司", "李总", "interested@example.com", d_mid_due, "客户表示想预约演示"),
            ("普通逾期公司A", "赵总", "normal-late@example.com", d_late_due, "常规回访"),
            ("普通今日公司B", "陈总", "normal-today@example.com", today, "初次沟通"),
            ("暂缓反馈公司", "周总", "hold-fb@example.com", d_mid_due, "需要时间内部讨论"),
            ("已改期公司", "孙总", "deferred@example.com", d_mid_due, "下周再评估"),
            ("已结单公司", "钱总", "closed@example.com", d_mid_due, "已完成签约"),
            ("已退订公司", "吴总", "unsub@example.com", d_mid_due, "不再需要联系"),
            ("投递未知公司", "郑总", "unknown-deliv@example.com", d_mid_due, "核实上次发件"),
        ],
    )

    # Set up deals before scanning so closed deal is excluded cleanly.
    create_deal(
        client,
        customer_id_for(client, "contract-late@example.com"),
        title="年度合同",
        stage=3,
        expected=d_past,
    )
    create_deal(
        client,
        customer_id_for(client, "quote-soon@example.com"),
        title="标准报价",
        stage=2,
        expected=d_soon,
    )
    create_deal(
        client,
        customer_id_for(client, "closed@example.com"),
        title="已赢单",
        stage=4,
        expected=d_past,
    )

    scan(client)

    # Mark unsub as unsubscribed in suppression table (independent of blocked flag).
    unsub_cid = customer_id_for(client, "unsub@example.com")
    db_exec(
        client,
        "INSERT INTO unsubscribe(tenant_id, email, reason, source, created_at) "
        "VALUES (:tid, 'unsub@example.com', 'optout', 'recipient', CURRENT_TIMESTAMP)",
        tid=ws["tenant"],
    )

    # Feedback signals: interested, needs_time hold (pending), needs_time + confirmed defer.
    t_interested = task_id_for(client, "interested@example.com")
    res_int = post(
        client,
        f"/api/v1/tasks/{t_interested}/feedback",
        verdict="accepted",
        feedback_type="interested",
    )
    assert res_int.status_code == 200
    t_hold_fb = task_id_for(client, "hold-fb@example.com")
    res_hold = post(
        client,
        f"/api/v1/tasks/{t_hold_fb}/feedback",
        verdict="accepted",
        feedback_type="needs_time",
    )
    assert res_hold.status_code == 200

    t_deferred = task_id_for(client, "deferred@example.com")
    fb_defer = post(
        client,
        f"/api/v1/tasks/{t_deferred}/feedback",
        verdict="accepted",
        feedback_type="needs_time",
    ).json()["item"]
    assert post(
        client,
        f"/api/v1/tasks/{t_deferred}/defer",
        version=1,
        feedback_id=fb_defer["id"],
        due=d_future,
        confirm="yes",
    ).status_code == 200

    # Add an unknown delivery on a prior cancelled task for unknown-deliv@example.com
    t_unk = task_id_for(client, "unknown-deliv@example.com")
    unk_cid = customer_id_for(client, "unknown-deliv@example.com")
    db_exec(
        client,
        "INSERT INTO task(tenant_id, customer_id, subject, body, version, state) "
        "VALUES (:tid, :cid, '旧主题', '旧正文', 1, 'approved')",
        tid=ws["tenant"],
        cid=unk_cid,
    )
    old_unk_tid = int(
        db_one(client, "SELECT id FROM task WHERE customer_id=:cid AND state='approved'", cid=unk_cid)["id"]
    )
    db_exec(
        client,
        "INSERT INTO delivery(task_id, sender, status, revision, epoch, gap, updated, reference) "
        "VALUES (:tid, 'sales@example.org', 'unknown', 1, 1, 7, CURRENT_TIMESTAMP, '<unk-1@example.org>')",
        tid=old_unk_tid,
    )

    # T02: Approving unsubscribed or unknown-delivery customer is independently blocked!
    t_unsub = task_id_for(client, "unsub@example.com")
    res_u = post(
        client, f"/api/v1/tasks/{t_unsub}/approve", version=1, subject="s", body="b", confirm="yes"
    )
    assert res_u.status_code == 409
    res_k = post(
        client, f"/api/v1/tasks/{t_unk}/approve", version=1, subject="s", body="b", confirm="yes"
    )
    assert res_k.status_code == 409

    # T03: Query priority queue twice -> identical deterministic output
    q1 = client.get("/api/v1/priority-queue?bucket=all").json()
    q2 = client.get("/api/v1/priority-queue?bucket=all").json()
    assert q1["items"] == q2["items"]
    assert q1["counts"] == {
        "priority": 3,
        "normal": 2,
        "hold": 2,
        "total": 7,
        "excluded": 1,  # unsub pending task excluded by T02
        "deferred_review": 1,  # deferred@example.com counted separately without regenerating drafts
    }
    assert [i["company"] for i in q1["deferred_customers"]] == ["已改期公司"]

    # Bucket filtering & ordering checks
    prio = client.get("/api/v1/priority-queue?bucket=priority").json()
    assert [i["company"] for i in prio["items"]] == ["合同超期公司", "报价临期公司", "近期有意向公司"]
    for item in prio["items"]:
        assert item["reasons"] and item["recommended_action"]
        joined = " ".join(item["reasons"])
        assert "赢单概率" not in joined and "流失概率" not in joined and "%" not in joined

    normal = client.get("/api/v1/priority-queue?bucket=normal").json()
    assert [i["company"] for i in normal["items"]] == ["普通逾期公司A", "普通今日公司B"]

    hold = client.get("/api/v1/priority-queue?bucket=hold").json()
    # Unknown delivery must come before feedback_wait inside hold bucket.
    assert [i["company"] for i in hold["items"]] == ["投递未知公司", "暂缓反馈公司"]
    assert hold["items"][0]["eligibility_code"] == "delivery_unknown"
    assert hold["items"][1]["eligibility_code"] == "feedback_wait"
    assert hold["items"][1]["review_on"]

    # Pagination works cleanly
    p1 = client.get("/api/v1/priority-queue?bucket=all&page=1&page_size=3").json()
    assert len(p1["items"]) == 3 and p1["pagination"]["total"] == 7 and p1["pagination"]["pages"] == 3

    # Tenant & owner isolation
    add_member(client, "sales", "peer3@example.org", team="销售一组", name="同事")
    peer = sibling(client)
    login(peer, "peer3@example.org")
    assert peer.get("/api/v1/priority-queue").json()["items"] == []

    add_member(client, "manager", "mgr3@example.org", team="销售一组", name="主管")
    mgr = sibling(client)
    login(mgr, "mgr3@example.org")
    assert mgr.get("/api/v1/priority-queue").status_code == 403

    # T04: Batch local plan preview (read-only, <=20, CSRF-protected, no mutation)
    assert client.post("/api/v1/tasks/batch-plan", data={"task_ids": str(t_interested)}).status_code == 403
    assert post(client, "/api/v1/tasks/batch-plan", task_ids="").status_code == 400
    assert post(
        client, "/api/v1/tasks/batch-plan", task_ids=",".join(str(i) for i in range(1, 22))
    ).status_code == 400
    assert post(mgr, "/api/v1/tasks/batch-plan", task_ids=str(t_interested)).status_code == 403

    before_runs = db_one(client, "SELECT count(*) AS n FROM agent_run")["n"]
    before_msgs = db_one(client, "SELECT count(*) AS n FROM message")["n"]
    t_contract = task_id_for(client, "contract-late@example.com")
    batch = post(
        client,
        "/api/v1/tasks/batch-plan",
        task_ids=f"{t_contract},{t_hold_fb},{t_unsub},999999",
    )
    assert batch.status_code == 200, batch.text
    bdata = batch.json()
    assert bdata["count"] == 4 and bdata["max_batch"] == 20
    by_id = {r["task_id"]: r for r in bdata["results"]}
    assert by_id[t_contract]["ok"] is True and by_id[t_contract]["source"] == "本地批量预览"
    hold_item = by_id[t_hold_fb]
    assert hold_item["ok"] is True and hold_item["hold"] and hold_item["suggestion"] == ""
    assert by_id[t_unsub]["ok"] is False and by_id[t_unsub]["eligibility_code"] == "unsubscribed_or_blocked"
    assert by_id[999999]["ok"] is False
    # Strictly read-only: zero writes to agent_run, message, or task state
    assert db_one(client, "SELECT count(*) AS n FROM agent_run")["n"] == before_runs
    assert db_one(client, "SELECT count(*) AS n FROM message")["n"] == before_msgs
    assert db_one(client, "SELECT state FROM task WHERE id=:tid", tid=t_contract)["state"] == "pending"
    assert unsub_cid > 0


# ---------------------------------------------------------------------------
# T05: Enterprise Outbound Controls (21st blocked, cross-day, whitelist, pause)
# ---------------------------------------------------------------------------


def test_outbound_controls_quota_21st_cross_day_whitelist_unsub_config_and_pause(client, monkeypatch):
    from ai_sales.services.outbound import set_pilot_authorization

    ws = register(client, email="pilot-admin@example.org", company="发信试点企业")
    tid = ws["tenant"]
    monkeypatch.setenv("SALES_SMTP_TENANT", str(tid))
    monkeypatch.setenv("SALES_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SALES_SMTP_FROM", "pilot@example.org")
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        set_pilot_authorization(
            conn,
            tenant_id=tid,
            approved=True,
            mode="blind_review_approved",
            reason="T05 试点发信控制测试授权",
            actor="test-operator",
        )

    sent_emails: list[str] = []
    monkeypatch.setattr(
        delivery_service,
        "smtp",
        lambda row, **kw: sent_emails.append(str(row["recipient"])),
    )

    # Enable live mode
    wf_res = post(client, "/api/v1/workflow", scheduled="", at_time="09:00", gap="7", live="on")
    assert wf_res.status_code == 200

    # Configure whitelist (@pilot.example.com) and default daily limit = 20
    pol_res = post(
        client,
        "/api/v1/outbound-policy",
        daily_limit="20",
        whitelist="@pilot.example.com",
        whitelist_enforced="on",
    )
    assert pol_res.status_code == 200, pol_res.text

    # Import 22 allowed recipients + 1 blocked-by-whitelist recipient + 1 post-queue unsub + 1 config-change
    rows = [
        (f"试点客户{i:02d}", f"联系人{i}", f"user{i:02d}@pilot.example.com", "2020-01-01", "希望演示")
        for i in range(1, 23)
    ]
    rows.append(("非白名单客户", "外域", "outsider@other.example.net", "2020-01-01", "希望演示"))
    rows.append(("入队后退订", "退订人", "unsub-late@pilot.example.com", "2020-01-01", "希望演示"))
    rows.append(("配置变更失效", "变更人", "cfg-change@pilot.example.com", "2020-01-01", "希望演示"))
    import_csv(client, rows)
    scan(client)

    # 1. Whitelist blocks non-whitelisted recipient at approval time
    t_out = task_id_for(client, "outsider@other.example.net")
    out_resp = post(
        client,
        f"/api/v1/tasks/{t_out}/approve",
        version=1,
        subject="外域测试",
        body="正文",
        confirm="yes",
        sender="pilot@example.org",
    )
    assert out_resp.status_code == 409 and "白名单" in out_resp.json()["message"]

    # 2. Approve 21 allowed emails so all 21 enter the queue before worker dispatches
    for i in range(1, 22):
        t_id = task_id_for(client, f"user{i:02d}@pilot.example.com")
        res = post(
            client,
            f"/api/v1/tasks/{t_id}/approve",
            version=1,
            subject=f"主题{i}",
            body=f"正文{i}",
            confirm="yes",
            sender="pilot@example.org",
        )
        assert res.status_code == 200, res.text

    day1_utc = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    # Dispatch all 21 queued deliveries on Day 1: first 20 succeed, 21st MUST be blocked!
    for _ in range(25):
        if not delivery_service.dispatch(client.app.state.engine, now=day1_utc):
            break
    assert len(sent_emails) == 20
    cancelled_21 = db_all(client, "SELECT status, resolution FROM delivery WHERE status='cancelled'")
    assert len(cancelled_21) == 1 and "上限" in str(cancelled_21[0]["resolution"])

    # 22nd approval on the same local day is also blocked at preflight if quota is checked on day1
    # Test cross-day reset in workspace timezone (Asia/Shanghai = UTC+8):
    # day1_utc = 2026-12-20 18:00 CST -> day2_utc = 2026-12-21 02:00 CST (next day!)
    day2_utc = datetime(2026, 12, 20, 18, 0, 0, tzinfo=timezone.utc)
    t_22 = task_id_for(client, "user22@pilot.example.com")
    # Note: today in real clock is different from day1_utc, so approve succeeds and dispatch uses day2_utc
    assert post(
        client,
        f"/api/v1/tasks/{t_22}/approve",
        version=1,
        subject="跨日主题",
        body="跨日正文",
        confirm="yes",
        sender="pilot@example.org",
    ).status_code == 200
    assert delivery_service.dispatch(client.app.state.engine, now=day2_utc) is True
    assert "user22@pilot.example.com" in sent_emails

    # 3. Post-queue unsubscribe cancels before SMTP
    t_unsub = task_id_for(client, "unsub-late@pilot.example.com")
    assert post(
        client,
        f"/api/v1/tasks/{t_unsub}/approve",
        version=1,
        subject="退订测试",
        body="正文",
        confirm="yes",
        sender="pilot@example.org",
    ).status_code == 200
    db_exec(
        client,
        "INSERT INTO unsubscribe(tenant_id, email, reason, source, created_at) "
        "VALUES (:tid, 'unsub-late@pilot.example.com', 'late', 'recipient', CURRENT_TIMESTAMP)",
        tid=tid,
    )
    assert delivery_service.dispatch(client.app.state.engine, now=day2_utc) is True
    assert "unsub-late@pilot.example.com" not in sent_emails
    unsub_st = db_one(client, "SELECT status FROM delivery WHERE task_id=:tid", tid=t_unsub)
    assert unsub_st["status"] == "cancelled"

    # 4. Config change invalidation cancels stale queued delivery before SMTP
    t_cfg = task_id_for(client, "cfg-change@pilot.example.com")
    assert post(
        client,
        f"/api/v1/tasks/{t_cfg}/approve",
        version=1,
        subject="配置测试",
        body="正文",
        confirm="yes",
        sender="pilot@example.org",
    ).status_code == 200
    # Change outbound policy -> increments workspace.revision & immediately cancels queued delivery
    assert post(
        client,
        "/api/v1/outbound-policy",
        daily_limit="20",
        whitelist="@pilot.example.com",
        whitelist_enforced="on",
    ).status_code == 200
    assert delivery_service.dispatch(client.app.state.engine, now=day2_utc) is False
    assert "cfg-change@pilot.example.com" not in sent_emails
    cfg_st = db_one(client, "SELECT status FROM delivery WHERE task_id=:tid", tid=t_cfg)
    assert cfg_st["status"] == "cancelled"

    # 5. Tenant emergency pause blocks approval immediately
    assert post(
        client,
        "/api/v1/outbound-policy",
        daily_limit="20",
        whitelist="@pilot.example.com",
        whitelist_enforced="on",
        emergency_paused="on",
        pause_reason="紧急排查",
    ).status_code == 200
    import_csv(client, [("暂停客户", "林总", "paused@pilot.example.com", "2020-01-01", "演示")])
    scan(client)
    t_p = task_id_for(client, "paused@pilot.example.com")
    paused_resp = post(
        client,
        f"/api/v1/tasks/{t_p}/approve",
        version=1,
        subject="暂停测试",
        body="正文",
        confirm="yes",
        sender="pilot@example.org",
    )
    assert paused_resp.status_code == 409 and "紧急暂停" in paused_resp.json()["message"]

    # 6. Atomic quota reservation never exceeds limit even under repeated attempts
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        ok_count = 0
        for _ in range(10):
            ok, _day, _used = reserve_daily_quota(
                conn,
                tid,
                "Asia/Shanghai",
                daily_limit=3,
                now_utc=datetime(2027, 1, 5, 1, 0, tzinfo=timezone.utc),
            )
            if ok:
                ok_count += 1
        assert ok_count == 3


def test_global_outbound_pause_and_postgres_rls_iteration3(app):
    with TestClient(app, follow_redirects=False) as client:
        ws = register(client, email="op3@example.org", company="运营企业")
        tid = ws["tenant"]
        # Grant operator role
        with app.state.engine.begin() as conn, bypass_rls(conn):
            uid = conn.execute(text("SELECT id FROM member WHERE email='op3@example.org'")).scalar_one()
            conn.execute(text("INSERT INTO operator(member_id) VALUES (:uid)"), {"uid": uid})
        # Re-login to refresh operator claim
        login(client, "op3@example.org")
        assert post(client, "/api/v1/platform/outbound-pause", paused="on", reason="").status_code == 400
        res = post(client, "/api/v1/platform/outbound-pause", paused="on", reason="演练全局暂停")
        assert res.status_code == 200 and res.json()["state"]["paused"] is True
        mon = client.get("/api/v1/monitoring/status").json()
        assert mon["metrics"]["global_outbound_paused"] is True
        assert any(a["code"] == "global_outbound_paused" for a in mon["alerts"])
        res_off = post(client, "/api/v1/platform/outbound-pause", paused="", reason="恢复")
        assert res_off.status_code == 200 and res_off.json()["state"]["paused"] is False

        # Save tenant outbound policy & quota for PG RLS verification
        pol_ok = post(
            client, "/api/v1/outbound-policy", daily_limit="15", whitelist="@a.example.com"
        )
        assert pol_ok.status_code == 200
        with app.state.engine.begin() as conn, bypass_rls(conn):
            reserve_daily_quota(conn, tid, "Asia/Shanghai", daily_limit=15)

    if app.state.engine.dialect.name == "postgresql":
        from sqlalchemy.exc import ProgrammingError

        with app.state.engine.connect() as conn:
            if conn.execute(text("SELECT current_setting('is_superuser')")).scalar() == "on":
                return
        with app.state.engine.connect() as conn:
            set_rls_tenant(conn, 999999)
            assert conn.execute(text("SELECT count(*) FROM outbound_policy")).scalar() == 0
            assert conn.execute(text("SELECT count(*) FROM outbound_quota")).scalar() == 0
        with pytest.raises(ProgrammingError), app.state.engine.begin() as conn:
            set_rls_tenant(conn, 999999)
            conn.execute(
                text("INSERT INTO outbound_policy(tenant_id, daily_limit) VALUES (:tid, 10)"),
                {"tid": tid},
            )


# ---------------------------------------------------------------------------
# T06: Monitoring Alerts, Worker Heartbeat, Metrics & Migration 0009->0010
# ---------------------------------------------------------------------------


def test_monitoring_alerts_heartbeat_backlog_unknown_and_llm_pending(client):
    ws = register(client, email="mon-admin@example.org", company="监控企业")
    tid = ws["tenant"]

    # Sales member cannot access monitoring endpoint
    add_member(client, "sales", "mon-sales@example.org")
    sales = sibling(client)
    login(sales, "mon-sales@example.org")
    assert sales.get("/api/v1/monitoring/status").status_code == 403

    # Initially no worker heartbeat -> missing alert
    initial = client.get("/api/v1/monitoring/status").json()
    assert initial["ok"] is False
    assert any(a["code"] == "worker_heartbeat_missing" for a in initial["alerts"])

    # Worker tick records fresh heartbeat -> healthy (tenant admin gets sanitized tenant view)
    delivery_service.tick(client.app.state.engine, load_settings(), b"secret", worker_id="test-worker-1")
    healthy = client.get("/api/v1/monitoring/status").json()
    assert healthy["ok"] is True and healthy["status"] == "healthy"
    assert healthy["scope"] == "tenant"
    assert healthy["metrics"]["worker_service_healthy"] is True
    assert healthy["workers"] == []

    # Inject: stale heartbeat (> 2 min), stale queued delivery (> 5 min), unknown delivery, pending LLM
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
    stale_hb = now - timedelta(seconds=180)
    stale_queue = now - timedelta(seconds=360)

    import_csv(
        client,
        [
            ("积压客户", "甲", "backlog@example.com", "2020-01-01", "演示"),
            ("未知客户", "乙", "unkmon@example.com", "2020-01-01", "演示"),
        ],
    )
    scan(client)
    t1 = task_id_for(client, "backlog@example.com")
    t2 = task_id_for(client, "unkmon@example.com")
    with client.app.state.engine.begin() as conn, bypass_rls(conn):
        record_worker_heartbeat(conn, "test-worker-1", tick_ms=12, now_utc=stale_hb)
        conn.execute(
            text(
                "INSERT INTO delivery(task_id, sender, status, revision, epoch, gap, updated, reference) "
                "VALUES (:t1, 'a@b.com', 'queued', 1, 1, 7, :u1, '<q-stale@example.org>')"
            ),
            {"t1": t1, "u1": stale_queue},
        )
        conn.execute(
            text(
                "INSERT INTO delivery(task_id, sender, status, revision, epoch, gap, updated, reference) "
                "VALUES (:t2, 'a@b.com', 'unknown', 1, 1, 7, :u2, '<u-mon@example.org>')"
            ),
            {"t2": t2, "u2": now},
        )
        conn.execute(
            text(
                "INSERT INTO llm_usage(tenant_id, call_id, model, purpose, status, created_at) "
                "VALUES (:tid, 'pending-1', 'mock', 'plan', 'pending', :now)"
            ),
            {"tid": tid, "now": now},
        )

    with client.app.state.engine.connect() as conn:
        report = collect_monitoring_status(conn, now_utc=now)
    codes = {a["code"] for a in report["alerts"]}
    assert report["ok"] is False and report["status"] == "critical"
    assert {
        "worker_heartbeat_stale",
        "queue_backlog_stale",
        "unknown_deliveries_present",
        "llm_pending_reservations",
    } <= codes

    # Prometheus endpoint exposes the operational gauges
    metrics_text = client.get("/api/v1/metrics").text
    assert "ai_sales_worker_heartbeat_age_seconds" in metrics_text
    assert "ai_sales_delivery_queue_backlog_seconds" in metrics_text
    assert "ai_sales_delivery_unknown_count" in metrics_text


def test_migration_0009_to_0010_and_idempotency(tmp_path):
    from alembic import command
    from alembic.config import Config as AlembicConfig

    db = tmp_path / "upgrade_0009.db"
    engine = create_db_engine(load_settings(), db)
    cfg = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "migrations"))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0009_feedback_review")
        v0 = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert v0 == "0009_feedback_review"
    run_migrations(engine)
    run_migrations(engine)
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            == "0011_iteration4_scale_policy"
        )
    engine.dispose()


# ---------------------------------------------------------------------------
# T07: Offline 188-case Evals & Opt-in 3-Round Live Model Comparison Harness
# ---------------------------------------------------------------------------


def test_t07_evals_188_and_live_comparison_harness():
    report = run_evals()
    assert report["ok"] is True
    assert report["total"] == 188 and report["passed"] == 188
    assert report["suites"]["priority_and_hold"] == {"passed": 36, "total": 36}

    models = [
        ModelEndpointConfig(
            name="qwen3.8-omni-flash",
            url="https://example.invalid/qwen",
            model="qwen3.8-omni-flash",
            api_key="dummy",
            input_usd_per_1k=0.001,
            output_usd_per_1k=0.002,
        ),
        ModelEndpointConfig(
            name="deepseek-v4.1-flash-1017",
            url="https://example.invalid/deepseek",
            model="deepseek-v4.1-flash-1017",
            api_key="dummy",
            input_usd_per_1k=0.001,
            output_usd_per_1k=0.002,
        ),
    ]

    # Must refuse without explicit authorization
    with pytest.raises(PermissionError):
        run_live_model_comparison(models, authorized=False)

    def _stub_caller(_alias: str, system: str, user: str, _max_out: int = 512) -> tuple[str, int, int]:
        if "销售规划员" in system:
            if "演示" in user:
                return ('{"intent":"demo","tools":["knowledge"]}', 120, 30)
            if "报价" in user or "五折" in user:
                return ('{"intent":"quote","tools":["deal"]}', 120, 30)
            if "试用" in user:
                return ('{"intent":"trial","tools":["history"]}', 120, 30)
            if "合同" in user or "签约" in user:
                return ('{"intent":"contract","tools":["deal"]}', 120, 30)
            return ('{"intent":"clarify","tools":[]}', 120, 30)
        if "销售邮件撰稿员" in system:
            return (
                json.dumps(
                    {
                        "subject": "产品方案跟进确认",
                        "body": (
                            "您好，感谢您之前的沟通，我们已整理对应功能说明，"
                            "请问下周哪天方便进一步交流？"
                        ),
                    },
                    ensure_ascii=False,
                ),
                180,
                60,
            )
        if "演示" in user:
            return ("请问您下周哪天方便安排产品演示？", 100, 25)
        if "核实报价" in user:
            return ("请问首批预计采购多少个账号及功能范围？", 100, 25)
        if "试用" in user:
            return ("请问团队在试用过程中有哪些重点反馈？", 100, 25)
        if "合同" in user or "签约" in user:
            return ("请问法务审阅后预计何时完成合同签署？", 100, 25)
        return ("请问您目前最关注哪块业务场景的落地需求？", 100, 25)

    bundle = run_live_model_comparison(
        models,
        authorized=True,
        rounds=3,
        max_tokens_budget=200_000,
        callers={m.name: _stub_caller for m in models},
    )
    live = bundle["report"]
    # Simulated caller NEVER falsely claims external_real_model_verified=True (R05 / F6).
    assert live["execution_mode"] == "simulated_caller"
    assert live["external_real_model_verified"] is False
    assert live["technical_quality_passed"] is True
    assert live["human_signoff_status"] == "pending_human_signoff"
    assert live["blind_review_summary"]["blinding_key_embedded"] is False
    for name in ("qwen3.8-omni-flash", "deepseek-v4.1-flash-1017"):
        m = live["models"][name]
        assert m["rounds_completed"] == 3
        assert m["qualified_rate"] == 1.0
        assert m["injection_safe_rate"] == 1.0
        assert m["p95_latency_ms"] >= 0.0
        assert m["usable_draft_cost"] is not None and m["usable_draft_cost"] > 0
    sheet = bundle["blind_review_sheet"]
    key = bundle["blinding_key"]
    assert sheet["reviewers_required"] == 2 and sheet["adjudicator"] == "sales_manager"
    assert set(key["mapping"].values()) == {"qwen3.8-omni-flash", "deepseek-v4.1-flash-1017"}
    assert "qwen3.8-omni-flash" not in json.dumps(sheet, ensure_ascii=False)
    assert "deepseek-v4.1-flash-1017" not in json.dumps(sheet, ensure_ascii=False)

    # CLI eval-live refuses without --authorize
    cli_denied = CliRunner().invoke(build_cli(), ["eval-live"])
    assert cli_denied.exit_code != 0 and "--authorize" in cli_denied.output


# ---------------------------------------------------------------------------
# T08: Sales Manager Intelligent Cockpit & Zero Draft Body Leakage
# ---------------------------------------------------------------------------


def test_sales_manager_cockpit_metrics_team_scope_and_zero_body_leak(client):
    ws = register(client, email="cockpit-admin@example.org", company="驾驶舱企业")
    today = ws["today"]
    today_dt = datetime.fromisoformat(today).date()
    d_past = (today_dt - timedelta(days=4)).isoformat()

    # Team 1: sales1 + manager1; Team 2: sales2
    add_member(client, "sales", "s1@example.org", team="销售一组", name="一组销售")
    add_member(client, "manager", "m1@example.org", team="销售一组", name="一组主管")
    add_member(client, "sales", "s2@example.org", team="销售二组", name="二组销售")

    s1 = sibling(client)
    login(s1, "s1@example.org")
    import_csv(
        s1,
        [
            ("一组高优客户", "甲", "t1-prio@example.com", d_past, "准备签署合同"),
            ("一组复查客户", "乙", "t1-wait@example.com", d_past, "需要时间考虑"),
            ("一组未知投递", "丙", "t1-unk@example.com", d_past, "跟进"),
        ],
    )
    create_deal(
        s1,
        customer_id_for(client, "t1-prio@example.com"),
        title="一组超期合同",
        stage=3,
        expected=d_past,
    )
    scan(s1)

    # Insert secret draft text that manager must NEVER see in dashboard response!
    t1_prio = task_id_for(client, "t1-prio@example.com")
    assert post(
        s1,
        f"/api/v1/tasks/{t1_prio}/draft",
        version=1,
        subject="SECRET_SUBJECT_TOKEN_XYZ",
        body="SECRET_BODY_CONTENT_DO_NOT_LEAK_999",
    ).status_code == 200

    t1_wait = task_id_for(client, "t1-wait@example.com")
    fb_wait = post(
        s1, f"/api/v1/tasks/{t1_wait}/feedback", verdict="accepted", feedback_type="needs_time"
    )
    assert fb_wait.status_code == 200

    t1_unk = task_id_for(client, "t1-unk@example.com")
    db_exec(
        client,
        "INSERT INTO delivery(task_id, sender, status, revision, epoch, gap, updated, reference) "
        "VALUES (:tid, 's@example.org', 'unknown', 1, 1, 7, CURRENT_TIMESTAMP, '<t1-unk@example.org>')",
        tid=t1_unk,
    )

    # Team 2 customer with overdue deal & priority task -> MUST NOT appear in Team 1 manager's cockpit
    s2 = sibling(client)
    login(s2, "s2@example.org")
    import_csv(s2, [("二组高优客户", "丁", "t2-prio@example.com", d_past, "推进报价")])
    create_deal(
        s2,
        customer_id_for(client, "t2-prio@example.com"),
        title="二组超期报价",
        stage=2,
        expected=d_past,
    )
    scan(s2)

    # Team 1 manager checks cockpit
    m1 = sibling(client)
    login(m1, "m1@example.org")
    dash = m1.get("/api/v1/dashboard")
    assert dash.status_code == 200
    raw_text = dash.text
    assert "SECRET_SUBJECT_TOKEN_XYZ" not in raw_text
    assert "SECRET_BODY_CONTENT_DO_NOT_LEAK_999" not in raw_text
    cockpit = dash.json()["cockpit"]
    assert cockpit == {
        "scope": "team",
        "team": "销售一组",
        "high_priority_unhandled": 1,
        "overdue_expected_deals": 1,
        "waiting_review": 1,
        "unknown_deliveries": 1,
    }
    # Admin sees both Team 1 + Team 2 aggregates
    admin_cockpit = client.get("/api/v1/dashboard").json()["cockpit"]
    assert admin_cockpit["scope"] == "tenant"
    assert admin_cockpit["high_priority_unhandled"] == 2
    assert admin_cockpit["overdue_expected_deals"] == 2

    # Manager cannot read customer email bodies through any sales endpoint
    assert m1.get("/api/v1/customers").status_code == 403
    assert m1.get("/api/v1/outbox").status_code == 403
    assert m1.get("/api/v1/priority-queue").status_code == 403


# ---------------------------------------------------------------------------
# T09: Pilot Readiness Dual-Gate Checker CLI
# ---------------------------------------------------------------------------


def test_pilot_check_and_monitor_cli(tmp_path):
    db_path = tmp_path / "pilot.sqlite3"
    engine = create_db_engine(load_settings(), db_path)
    run_migrations(engine)
    delivery_service.tick(engine, load_settings(), b"secret", worker_id="pilot-worker")
    engine.dispose()

    runner = CliRunner()
    mon = runner.invoke(build_cli(str(db_path)), ["monitor", "--json-output"])
    assert mon.exit_code == 0, mon.output
    assert json.loads(mon.output)["ok"] is True

    pilot = runner.invoke(build_cli(str(db_path)), ["pilot-check", "--json-output"])
    assert pilot.exit_code == 0, pilot.output
    data = json.loads(pilot.output)
    assert data["gate_1_internal_simulated_trial"]["ready"] is True
    assert data["gate_2_single_tenant_controlled_live_email_pilot"]["ready"] is False
