"""End-to-end business workflow test suite against the FastAPI application."""

from __future__ import annotations

import io
import json
import smtplib
from datetime import timedelta

import pytest
import requests
from ai_sales.cli import build_cli
from ai_sales.core.time import local_now, utc_now
from ai_sales.routers import models as models_router
from ai_sales.services import delivery as delivery_service
from ai_sales.services.ai import copilot as copilot_service
from ai_sales.services.common import FIELDS
from click.testing import CliRunner
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import text


def sibling(client: TestClient) -> TestClient:
    """Create another isolated browser session against the same FastAPI app."""
    return TestClient(client.app, follow_redirects=False)


def post(client: TestClient, url: str, **fields):
    ws = client.get("/api/v1/workspace")
    token = ws.json()["csrf"]
    file_arg = fields.pop("file", None)
    fields["token"] = token
    if file_arg is not None:
        bio, filename = file_arg
        return client.post(url, data=fields, files={"file": (filename, bio)})
    return client.post(url, data=fields)


def run_cli(client: TestClient, *args: str):
    runner = CliRunner()
    return runner.invoke(build_cli(client.app.state.db_url), list(args))


def query_one(client: TestClient, sql: str, **params):
    with client.app.state.engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT set_config('app.bypass_rls', 'on', true)"))
        return conn.execute(text(sql), params).fetchone()


def exec_sql(client: TestClient, sql: str, **params):
    with client.app.state.engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT set_config('app.bypass_rls', 'on', true)"))
        conn.execute(text(sql), params)


def upload(client: TestClient):
    raw = ",".join(FIELDS) + "\n测试客户,张总,test@example.com,2020-03-01,演示\n错误行,a,b,abc,c"
    return post(client, "/import", file=(io.BytesIO(raw.encode()), "test.csv"))


def prepare(client: TestClient):
    upload(client)
    post(client, "/scan")
    post(client, "/scan")


def approve(client: TestClient, version: int = 1):
    return post(
        client, "/tasks/1/approve", version=version, subject="更新版", body="重新编辑正文", confirm="yes"
    )


def register(client: TestClient, email: str = "admin@example.org"):
    resp = post(
        client,
        "/register",
        name="小云",
        company="测试企业",
        email=email,
        password="test-only-123",
    )
    assert resp.status_code == 302


def test_import_scan_approve(client):
    register(client)
    prepare(client)
    upload(client)
    assert "重复 1，错误 1" in client.get("/customers").text
    assert approve(client, 2).status_code == 409
    assert approve(client).status_code == 302
    assert approve(client).status_code == 409
    assert "重新编辑正文" in client.get("/customers").text
    assert query_one(client, "SELECT count(*) FROM task")[0] == 1
    assert tuple(query_one(client, "SELECT version, recipient FROM message")) == (2, "test@example.com")


def test_switch(client):
    prepare(client)
    # Demo/guest sessions are not logged-in sellers and cannot approve outbound content.
    assert approve(client).status_code == 403
    post(client, "/switch")
    assert "测试客户" not in client.get("/customers").text
    assert approve(client).status_code == 403
    upload(client)
    assert "测试客户" in client.get("/customers").text


@pytest.mark.parametrize("blocked", [True, False])
def test_stale_after_update(client, blocked):
    register(client)
    prepare(client)
    post(
        client, "/customers/1/update", due="2020-01-01", note="新信息", **({"block": "on"} if blocked else {})
    )
    assert approve(client).status_code in (404, 409)
    post(client, "/scan")
    assert ("新信息" in client.get("/").text) == (not blocked)


def test_excel(client):
    book = Workbook()
    book.active.append(FIELDS)
    book.active.append(["测试导入", "小王", "x@example.com", "2020-01-01", "摘要"])
    data = io.BytesIO()
    book.save(data)
    data.seek(0)
    post(client, "/import", file=(data, "test.xlsx"))
    assert "测试导入" in client.get("/customers").text


def test_confirmation(client):
    register(client)
    prepare(client)
    assert post(client, "/tasks/1/approve", version=1, subject="测试", body="正文").status_code == 400
    assert client.post("/scan").status_code == 403


def test_roles_and_deactivation(client):
    register(client)
    assert "团队管理" in client.get("/team").text
    for role, team in [("sales", "甲组"), ("manager", "乙组")]:
        post(
            client,
            "/team",
            role=role,
            team=team,
            email=role + "@example.org",
            name=role,
            password="test-only-123",
        )
    sales = sibling(client)
    manager = sibling(client)
    for member_client, role in [(sales, "sales"), (manager, "manager")]:
        post(member_client, "/login", email=role + "@example.org", password="test-only-123")
    assert sales.get("/team").status_code == 403
    assert post(sales, "/agent").status_code == 403
    assert post(manager, "/scan").status_code == 403
    assert "sales@example.org" not in manager.get("/team").text
    assert "manager@example.org" in manager.get("/team").text
    prepare(sales)
    assert "测试客户" not in client.get("/customers").text
    assert approve(client).status_code == 404
    assert post(client, "/team/2/toggle").status_code == 302
    assert sales.get("/").headers["location"] == "/login"


def test_workspace_and_pause(client):
    prepare(client)
    register(client)
    assert "测试客户" not in client.get("/customers").text
    assert post(client, "/switch").status_code == 403
    prepare(client)
    assert "销售跟进专员" in client.get("/agent").text
    post(client, "/agent", agent="小帆", tone="亲切", model="")
    assert post(client, "/scan").status_code == 409
    assert post(client, "/tasks/2/approve").status_code == 409
    post(client, "/agent", agent="小帆", tone="亲切", model="", enabled="on")
    assert post(client, "/tasks/2/generate", version=1).status_code == 409
    assert post(client, "/tasks/2/generate", version=3).status_code == 302
    assert "你好呀" in client.get("/").text
    second = sibling(client)
    register(second, "second@example.org")
    assert "测试客户" not in second.get("/customers").text
    assert post(second, "/tasks/2/generate", version=4).status_code == 404


def test_model(client, monkeypatch):
    monkeypatch.setenv("SALES_MODEL_URL", "https://example.invalid/chat/completions")
    monkeypatch.setenv("SALES_MODELS", "mock")
    register(client)
    post(client, "/agent", agent="小帆", tone="专业", model="mock", enabled="on")
    prepare(client)

    def fail(*args, **kwargs):
        raise requests.Timeout()

    monkeypatch.setattr(requests, "post", fail)
    post(client, "/tasks/1/generate", version=1)
    assert "已保留原稿" in client.get("/").text

    def success(url, **kwargs):
        assert kwargs["json"]["messages"][1]["content"] == "演示"
        result = dict(
            subject="演示预约", body="请问下周是否方便？", summary="想看演示", recommendation="确认时间"
        )
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()
        return response

    monkeypatch.setattr(requests, "post", success)
    post(client, "/tasks/1/generate", version=1)
    assert "想看演示" in client.get("/").text
    assert approve(client).status_code == 409
    assert approve(client, 2).status_code == 302


def test_knowledge_and_timer(client):
    register(client)
    upload(client)
    post(client, "/knowledge", title="产品手册", keyword="演示", content="支持多终端同步。")
    assert "草稿" in client.get("/knowledge").text
    post(client, "/knowledge", id=1)
    post(client, "/workflow", scheduled="on", gap=3, at_time="09:00")

    stamp = local_now().replace(hour=9, minute=0)
    delivery_service.schedule(client.app.state.engine, stamp.replace(hour=8))
    assert query_one(client, "SELECT count(*) FROM task")[0] == 0
    delivery_service.schedule(client.app.state.engine, stamp)
    delivery_service.schedule(client.app.state.engine, stamp)
    assert "新增 1 条草稿" in client.get("/workflow").text
    assert "支持多终端同步。" in client.get("/").text
    assert query_one(client, "SELECT count(*) FROM run")[0] == 1

    other = sibling(client)
    register(other, "other@example.org")
    prepare(other)
    assert "支持多终端同步。" not in other.get("/").text
    assert post(other, "/knowledge", id=1).status_code == 404
    post(client, "/knowledge", id=1)
    assert approve(client).status_code == 409
    post(client, "/scan")
    assert "支持多终端同步。" not in client.get("/").text


def queue_live(client: TestClient, monkeypatch):
    from ai_sales.services.outbound import set_pilot_authorization

    register(client)
    monkeypatch.setenv("SALES_SMTP_TENANT", "3")
    monkeypatch.setenv("SALES_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SALES_SMTP_FROM", "test@example.org")
    with client.app.state.engine.begin() as conn:
        set_pilot_authorization(
            conn,
            tenant_id=3,
            approved=True,
            mode="blind_review_approved",
            reason="测试租户受控试点授权",
            actor="test-operator",
        )
    assert (
        post(
            client,
            "/api/v1/outbound-policy",
            daily_limit="20",
            whitelist="@example.com",
            whitelist_enforced="on",
        ).status_code
        == 200
    )
    post(client, "/workflow", gap=4, at_time="10:00", live="on")
    prepare(client)
    assert approve(client).status_code == 400
    result = post(
        client,
        "/tasks/1/approve",
        version=1,
        subject="邮件",
        body="内容",
        confirm="yes",
        sender="test@example.org",
    )
    assert result.headers["location"] == "/outbox"
    assert "等待发送" in client.get("/outbox").text
    assert approve(client).status_code == 409


@pytest.mark.parametrize("scenario", ["success", "timeout", "pause", "revoke", "blocked", "failure"])
def test_delivery(client, monkeypatch, scenario):
    calls = []

    class Mailbox:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send_message(self, msg, from_addr, to_addrs):
            calls.append(msg)
            assert from_addr == "test@example.org"
            assert to_addrs == ["test@example.com"]
            assert "List-Unsubscribe" in msg
            assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
            if scenario == "timeout":
                raise TimeoutError
            if scenario == "failure":
                raise smtplib.SMTPRecipientsRefused({})

    monkeypatch.setattr(smtplib, "SMTP_SSL", Mailbox)
    monkeypatch.delenv("SALES_SMTP_USER", raising=False)
    queue_live(client, monkeypatch)

    if scenario == "pause":
        post(client, "/agent", agent="员工", tone="专业", model="")
    if scenario == "revoke":
        post(client, "/outbox", id=1, status="cancelled")
    if scenario == "blocked":
        post(client, "/customers/1/update", due="2020-01-01", note="拒收", block="on")

    delivery_service.dispatch(
        client.app.state.engine,
        settings=client.app.state.settings,
        secret=client.app.state.secret_key,
    )
    assert not delivery_service.dispatch(
        client.app.state.engine,
        settings=client.app.state.settings,
        secret=client.app.state.secret_key,
    )
    page = client.get("/outbox").text
    if scenario in ("pause", "revoke", "blocked"):
        assert not calls and "已撤销" in page
    elif scenario == "timeout":
        assert "待核对" in page and len(calls) == 1
        post(client, "/scan")
        assert query_one(client, "SELECT count(*) FROM task")[0] == 1
        post(client, "/outbox", id=1, status="failed")
        post(client, "/scan")
        assert query_one(client, "SELECT count(*) FROM task")[0] == 2
    elif scenario == "failure":
        assert len(calls) == 1 and "发送失败" in page
    else:
        assert len(calls) == 1 and "渠道已受理" in page
        assert (
            query_one(client, "SELECT due FROM customer")[0]
            == (local_now().date() + timedelta(days=4)).isoformat()
        )


def test_editor_and_staff(client):
    register(client)
    post(client, "/specialists", name="演示顾问", keyword="演示", tone="亲切")
    assert "演示顾问" in client.get("/agent").text
    assert "跟进正文" in client.get("/builder").text
    options = dict(node=["extra", "draft"], extra="专属开场", sample="演示", revision=2)
    result = post(client, "/builder", **options, action="preview")
    assert "演示顾问" in result.text
    assert post(client, "/builder", node=["extra"], extra="内容", action="save").status_code == 400
    assert post(client, "/builder", **options, action="save").status_code == 302
    assert post(client, "/builder", **options, action="save").status_code == 409
    prepare(client)
    body = query_one(client, "SELECT body FROM task")[0]
    assert body.index("你好呀") < body.index("专属开场") < body.index("关于产品演示")
    assert "演示顾问" in client.get("/").text
    post(client, "/specialists", id=1)
    post(client, "/tasks/1/generate", version=2)
    assert "演示顾问" not in client.get("/").text


def test_dashboard_scope(client):
    register(client)
    prepare(client)
    approve(client)
    for role, team in [("manager", "甲组"), ("sales", "乙组")]:
        post(
            client,
            "/team",
            role=role,
            team=team,
            email=role + "@example.org",
            name=role,
            password="test-only-123",
        )
        other = sibling(client)
        post(other, "/login", email=role + "@example.org", password="test-only-123")
        assert "小云" not in other.get("/dashboard").text
        assert post(other, "/builder", node=["draft"], action="save").status_code == 403
        assert post(other, "/specialists", id=1).status_code == 403
    for days in (7, 14, 30):
        page = client.get("/dashboard?days=" + str(days))
        assert "小云" in page.text and "模拟发送" in page.text
    assert client.get("/dashboard?days=999").status_code == 400


def test_platform_and_pause(client, monkeypatch):
    queue_live(client, monkeypatch)
    assert client.get("/platform").status_code == 403
    ops = sibling(client)
    register(ops, "ops@example.org")
    assert run_cli(client, "operator", "ops@example.org").exit_code == 0
    ops.get("/")
    post(ops, "/login", email="ops@example.org", password="test-only-123")
    page = ops.get("/platform")
    assert "企业与席位" in page.text and "测试客户" not in page.text
    changes = dict(tenant=3, plan="团队版", seats=1, reason="临时暂停")
    assert post(ops, "/platform", **changes, paused="on").status_code == 302
    assert "临时暂停" in ops.get("/platform").text
    assert client.get("/").status_code == 403
    monkeypatch.setattr(delivery_service, "smtp", lambda *a, **kw: pytest.fail("paused"))
    assert delivery_service.dispatch(client.app.state.engine)
    assert query_one(client, "SELECT status FROM delivery")[0] == "cancelled"
    post(ops, "/platform", **changes)
    assert client.get("/").status_code == 200
    assert (
        post(
            client,
            "/team",
            role="sales",
            name="小李",
            team="销售",
            email="sales@example.org",
            password="test-only-123",
        ).status_code
        == 409
    )
    assert run_cli(client, "operator", "--revoke", "ops@example.org").exit_code == 0
    assert ops.get("/platform").status_code == 302


def deal(client: TestClient, **changes):
    data = dict(customer_id=1, title="年度采购", expected="2026-06-15", amount="1234.56")
    data.update(changes)
    return post(client, "/deals", **data)


def test_deal_progress_and_close(client):
    register(client)
    prepare(client)
    assert deal(client, amount="3.141").status_code == 400
    assert deal(client).status_code == 302
    assert deal(client).status_code == 409
    assert approve(client).status_code == 409
    assert deal(client, id=1, stage=4, version=1).status_code == 400
    for stage in range(1, 5):
        assert deal(client, id=1, stage=stage, version=stage, note="已确认").status_code == 302
    assert deal(client, id=1, stage=4, version=4).status_code == 409
    post(client, "/scan")
    assert query_one(client, "SELECT count(*) FROM task WHERE state='pending'")[0] == 0
    assert query_one(client, "SELECT count(*) FROM milestone")[0] == 5
    assert query_one(client, "SELECT cents FROM deal")[0] == 123456
    assert "1,234.56" in client.get("/deals").text
    assert "100.0%" in client.get("/deals").text
    assert "年度采购" in client.get("/profile/1").text
    assert deal(client).status_code == 302
    latest_id = query_one(client, "SELECT max(id) FROM deal")[0]
    assert deal(client, id=latest_id, version=1, stage=5).status_code == 400
    assert deal(client, id=latest_id, version=1, stage=5, note="预算取消").status_code == 302
    assert "预算取消" in client.get("/profile/1").text
    assert "50.0%" in client.get("/deals").text


def test_profile_and_tenant(client):
    register(client)
    upload(client)
    post(client, "/profile/1", industry="零售", scale="30人", needs="团队协作", obstacle="预算未定")
    assert "优先解决已记录的阻碍" in client.get("/profile/1").text
    assert deal(client).status_code == 302
    other = sibling(client)
    register(other, "different@example.org")
    assert other.get("/profile/1").status_code == 404
    assert "年度采购" not in other.get("/deals").text
    assert deal(other).status_code == 404
    post(
        client,
        "/team",
        role="manager",
        team="另一组",
        name="张主管",
        email="lead@example.org",
        password="secret-123",
    )
    manager = sibling(client)
    post(manager, "/login", email="lead@example.org", password="secret-123")
    assert "年度采购" not in manager.get("/deals").text
    assert manager.get("/profile/1").status_code == 403
    assert deal(manager).status_code == 403


def test_billing_lifecycle(client):
    register(client)
    ops = sibling(client)
    register(ops, "billing@example.org")
    assert run_cli(client, "operator", "billing@example.org").exit_code == 0
    ops.get("/")
    post(ops, "/login", email="billing@example.org", password="test-only-123")
    data = dict(
        tenant=3, plan="试用版", seats=10, price="19.99", period=local_now().strftime("%Y-%m"), action="issue"
    )
    assert post(client, "/billing", **data).status_code == 403
    assert "测试企业" in ops.get("/billing").text
    assert post(ops, "/billing", **data).status_code == 302
    assert post(ops, "/billing", **data).status_code == 409
    assert "199.90" in client.get("/billing").text
    assert post(ops, "/billing", id=1, action="void", memo="价格有误").status_code == 302
    assert post(ops, "/billing", **data).status_code == 302
    bill_id = query_one(client, "SELECT max(id) FROM bill")[0]
    assert post(ops, "/billing", id=bill_id, action="paid", memo="offline-1").status_code == 302
    assert post(ops, "/billing", id=bill_id, action="void", memo="不允许").status_code == 409
    assert "offline-1" not in client.get("/billing").text
    assert "offline-1" in ops.get("/billing").text
    other = sibling(client)
    register(other, "unrelated@example.org")
    assert "199.90" not in other.get("/billing").text


def test_advice_input(client, monkeypatch):
    register(client)
    upload(client)
    monkeypatch.setenv("SALES_MODEL_URL", "https://example.invalid/chat/completions")
    monkeypatch.setenv("SALES_MODELS", "mock")
    post(client, "/agent", agent="顾问", tone="专业", model="mock", enabled="on")
    post(client, "/profile/1", obstacle="内部记录")
    deal(client)

    def fake(url, **kwargs):
        assert json.loads(kwargs["json"]["messages"][1]["content"]) == {
            "沟通摘要": "演示",
            "阶段": "需求确认",
        }
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"choices": [{"message": {"content": "核实演示目标"}}]}).encode()
        return response

    monkeypatch.setattr(requests, "post", fake)
    assert "核实演示目标" in post(client, "/profile/1/advice").text
    assert "核实演示目标" not in client.get("/profile/1").text


def test_api(client):
    register(client)
    prepare(client)
    data = client.get("/api/v1/workspace").json()
    assert data["tasks"][0]["email"] == "test@example.com"
    assert client.get("/api/v1/health").json()["ok"]
    assert (
        post(client, "/api/v1/model", model="", revision=data["revision"])
        .headers["content-type"]
        .startswith("application/json")
    )
    assert post(client, "/api/v1/model", model="", revision=data["revision"]).status_code == 409
    assert post(client, "/api/v1/scan").headers["content-type"].startswith("application/json")
    tid = data["tasks"][0]["id"]
    assert post(client, f"/api/v1/tasks/{tid}/generate", version=2).status_code == 200
    payload = dict(version=3, subject="新主题", body="正文", confirm="yes")
    assert (
        post(client, f"/api/v1/tasks/{tid}/approve", **payload)
        .headers["content-type"]
        .startswith("application/json")
    )
    assert post(client, f"/api/v1/tasks/{tid}/approve", **payload).status_code == 409
    assert not client.get("/api/v1/workspace").json()["tasks"]


def test_model_registry(client, monkeypatch):
    monkeypatch.setenv(
        "SALES_MODEL_PROVIDERS",
        json.dumps(
            {"测试模型": {"url": "https://example.invalid/chat", "model": "model-a", "key_env": "TEST_KEY"}}
        ),
    )
    monkeypatch.setenv("TEST_KEY", "dummy-not-real")
    assert not client.get("/api/v1/workspace").json()["models"]
    register(client)
    ws = client.get("/api/v1/workspace")
    assert "测试模型" in ws.json()["models"]
    assert "dummy-not-real" not in ws.text and "example.invalid" not in ws.text
    assert post(client, "/api/v1/model", model="测试模型", revision=1).status_code == 200
    upload(client)
    called = []

    def fake(url, **kwargs):
        called.append(kwargs["json"]["model"])
        assert url == "https://example.invalid/chat"
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"choices": [{"message": {"content": "确认计划"}}]}).encode()
        return response

    monkeypatch.setattr(requests, "post", fake)
    assert "确认计划" in post(client, "/profile/1/advice").text
    if client.app.state.redis is not None:
        client.app.state.model_rpm = 0
        assert "模型暂不可用" in post(client, "/profile/1/advice").text
    assert called == ["model-a"]


def test_react_routes_and_identity(client):
    data = dict(company="云海", name="张三", email="react@example.org", password="example-123")
    assert post(client, "/api/v1/register", **data).json()["authenticated"]
    prepare(client)
    for path in (
        "dashboard",
        "customers",
        "deals",
        "profile/1",
        "outbox",
        "agent",
        "team",
        "workflow",
        "knowledge",
        "program",
        "executions",
        "billing",
    ):
        result = client.get("/api/v1/" + path)
        assert result.headers["content-type"].startswith("application/json") and result.status_code == 200, (
            path
        )
        assert "password_hash" not in result.text
    assert client.get("/api/v1/platform").status_code == 403
    assert not post(client, "/api/v1/logout").json()["authenticated"]
    assert post(client, "/api/v1/login", email=data["email"], password="bad-password").status_code == 400
    assert post(client, "/api/v1/login", **data).json()["authenticated"]


def test_graph_execution(client):
    register(client)
    cfg = dict(
        condition="contains",
        keyword="演示",
        nodes=["extra", "draft"],
        extra="命中话术",
        tone="亲切",
        other=["draft", "extra"],
        fallback="常规话术",
        otherTone="专业",
    )
    endpoint = "/api/v1/program"
    payload = dict(config=json.dumps(cfg), revision=1)
    for note, expected in [("演示", "命中话术"), ("普通", "常规话术")]:
        result = post(client, endpoint, **payload, action="preview", sample=note).json()
        assert expected in result["body"]
    assert not client.get("/api/v1/executions").json()["rows"]
    assert post(client, endpoint, **payload, action="publish").status_code == 200
    assert post(client, endpoint, **payload, action="publish").status_code == 409
    assert (
        post(client, endpoint, action="publish", config=json.dumps(dict(cfg, nodes=["send"]))).status_code
        == 400
    )
    prepare(client)
    pending = client.get("/api/v1/workspace").json()["tasks"][0]
    assert "命中话术" in pending["body"] and "你好呀" in pending["body"]
    assert post(client, "/api/v1/tasks/1/generate", version=1).status_code == 200
    rows = client.get("/api/v1/executions").json()["rows"]
    assert [r["version"] for r in rows] == [2, 1]
    assert rows[0]["steps"][-1] == "交负责人审批"
    assert client.get("/api/v1/outbox").json()["rows"] == []
    other = sibling(client)
    register(other, "other@example.net")
    assert other.get("/api/v1/executions").json()["rows"] == []
    assert other.get(endpoint).json()["config"]["condition"] == "always"


def test_api_manager_guard(client):
    register(client)
    prepare(client)
    post(
        client,
        "/api/v1/team",
        name="主管",
        role="manager",
        team="销售一组",
        email="lead@example.org",
        password="password123",
    )
    manager = sibling(client)
    post(manager, "/api/v1/login", email="lead@example.org", password="password123")
    for name in ("customers", "outbox", "profile/1", "executions", "billing", "platform"):
        assert manager.get("/api/v1/" + name).status_code == 403
    cfg = manager.get("/api/v1/program").json()["config"]
    assert (
        post(manager, "/api/v1/program", action="publish", config=json.dumps(cfg), revision=1).status_code
        == 403
    )
    assert manager.get("/api/v1/workflow").json()["runs"] == []
    assert "tasks" not in manager.get("/api/v1/workspace").json()


def test_copilot_memory_recall_and_search(client):
    register(client)
    prepare(client)
    memo = "/api/v1/memory/1"
    endpoint = "/api/v1/tasks/1/plan"
    post(client, memo, kind="客户需求", content="关注团队权限管理")
    post(client, memo, kind="待确认事项", content="内部采购时间")
    post(client, "/knowledge", title="访问控制", keyword="RBAC", content="支持团队权限管理。")
    post(client, "/knowledge", id=1)
    result = post(client, endpoint, version=2).json()
    assert len(result["memory"]) == 2
    assert result["evidence"]["knowledge"][0]["title"] == "访问控制"
    assert not result["evidence"]["knowledge"][0]["exact"]
    assert any("未确认" in c for c in result["checks"])
    assert not client.get("/api/v1/outbox").json()["rows"]
    logs = client.get("/api/v1/executions").json()["plans"]
    assert len(logs) == 1 and "内部采购时间" not in str(logs)

    other = sibling(client)
    register(other, "other@example.org")
    assert other.get(memo).status_code == 404
    assert post(other, endpoint, version=2).status_code == 404
    assert post(other, memo, action="forget", id=1).status_code == 404
    prepare(other)
    assert post(other, "/api/v1/tasks/2/plan", version=1).json()["evidence"]["knowledge"] == []
    assert post(client, memo, action="forget", id=1).status_code == 200
    assert len(client.get(memo).json()["items"]) == 1
    post(client, "/knowledge", id=1)
    assert post(client, endpoint, version=2).status_code == 409
    assert post(client, endpoint, version=3).json()["evidence"]["knowledge"] == []


def test_copilot_model_limits(client, monkeypatch):
    register(client)
    monkeypatch.setenv("SALES_MODEL_URL", "https://example.invalid/chat")
    monkeypatch.setenv("SALES_MODELS", "mock")
    post(client, "/agent", agent="小帆", tone="专业", model="mock", enabled="on")
    prepare(client)
    post(client, "/api/v1/memory/1", kind="沟通偏好", content="私密信息")
    calls = []
    answers = iter(
        [
            '{"intent":"demo","tools":["send"]}',
            '{"intent":"demo","tools":["deal"]}',
            "是否接受五折优惠？",
            '{"intent":"trial","tools":["history"]}',
            "您试用后有什么反馈？",
        ]
    )

    def invoke(ctx, alias, system, user):
        assert "私密信息" not in user and "test@example.com" not in user
        calls.append(user)
        return next(answers)

    monkeypatch.setattr(copilot_service, "invoke", invoke)
    endpoint = "/api/v1/tasks/1/plan"
    result = post(client, endpoint, version=1, model="yes").json()
    assert "回退" in result["source"] and len(calls) == 1
    result = post(client, endpoint, version=1, model="yes").json()
    assert list(result["evidence"]) == ["deal"] and "优惠" not in result["suggestion"]
    result = post(client, endpoint, version=1, model="yes").json()
    assert result["suggestion"] == "您试用后有什么反馈？" and len(calls) == 5
    assert approve(client).status_code == 302
    assert post(client, endpoint, version=1).status_code == 404


BASE = "https://llm-example.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
QWEN = "qwen3.8-omni-flash"
DEEPSEEK = "deepseek-v4.1-flash-1017"
CONFIG = dict(base=BASE, model=DEEPSEEK, ids=QWEN + "\n" + DEEPSEEK, key="test-credential", revision=1)


def mock_drafts(monkeypatch):
    calls = []

    def respond(url, **kwargs):
        assert not kwargs["allow_redirects"]
        assert kwargs["timeout"][1] >= 60
        calls.append(
            (
                url,
                kwargs["headers"]["Authorization"],
                kwargs["json"]["model"],
                kwargs["json"]["messages"][1]["content"],
            )
        )
        draft = dict(subject="演示", body="多少人参会？", summary="确认人数", recommendation="确认时间")
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"choices": [{"message": {"content": json.dumps(draft)}}]}).encode()
        return response

    monkeypatch.setattr(requests, "post", respond)
    return calls


def test_demo_model_probe(client, monkeypatch):
    calls = mock_drafts(monkeypatch)
    for name in [QWEN, DEEPSEEK]:
        result = post(
            client, "/api/v1/models/test", base=BASE + "/chat/completions/", key="test-key", model=name
        )
        assert result.json()["ok"] and "test-key" not in result.text
        assert calls[-1][:3] == (BASE + "/chat/completions", "Bearer test-key", name)
        assert "示例企业" in calls[-1][3]
    assert post(client, "/api/v1/models/save", **CONFIG).status_code == 403
    assert post(client, "/api/v1/models/test", stored="yes", model=QWEN).status_code == 403
    assert not client.get("/api/v1/models").json()["ids"]
    for table in ("model_connection", "message", "task"):
        assert query_one(client, f"SELECT count(*) FROM {table}")[0] == 0


def test_model_connection_lifecycle(client, monkeypatch):
    calls = mock_drafts(monkeypatch)
    register(client)
    prepare(client)
    assert post(client, "/api/v1/models/save", **CONFIG).status_code == 200
    assert post(client, "/api/v1/models/save", **CONFIG).status_code == 409
    assert not calls
    meta = client.get("/api/v1/models")
    assert meta.json() == {"base": BASE, "ids": [QWEN, DEEPSEEK]}
    workspace = client.get("/api/v1/workspace")
    assert workspace.json()["model"] == DEEPSEEK
    assert "test-credential" not in meta.text + workspace.text
    encrypted = query_one(client, "SELECT encrypted_key FROM model_connection")[0]
    assert encrypted and "test-credential" not in encrypted
    assert approve(client, 1).status_code == 409
    assert post(
        client,
        "/api/v1/models/test",
        stored="yes",
        model=QWEN,
        revision=2,
        base="https://api.openai.com/v1",
    ).json()["ok"]
    assert calls[-1][:3] == (BASE + "/chat/completions", "Bearer test-credential", QWEN)
    post(client, "/api/v1/tasks/1/generate", version=2)
    assert calls[-1][2:] == (DEEPSEEK, "演示")

    other = sibling(client)
    register(other, "other@example.org")
    assert other.get("/api/v1/models").json() == {"base": "", "ids": []}
    assert post(other, "/api/v1/models/test", stored="yes", model=QWEN, revision=1).status_code == 400
    assert post(other, "/api/v1/model", model=QWEN, revision=1).status_code == 400
    assert post(client, "/api/v1/model", model=QWEN, revision=2).status_code == 200
    assert client.get("/api/v1/workspace").json()["model"] == QWEN
    assert post(client, "/api/v1/models/remove", revision=2).status_code == 409
    assert post(client, "/api/v1/models/remove", revision=3).status_code == 200
    assert not client.get("/api/v1/workspace").json()["model"]
    assert query_one(client, "SELECT * FROM model_connection") is None


def test_model_connection_boundaries(client, monkeypatch):
    calls = mock_drafts(monkeypatch)
    register(client)
    for base in [
        "http://127.0.0.1/v1",
        BASE + "?token=x",
        BASE + "#a",
        BASE.replace("https://", "https://x@"),
        BASE.replace(".com/", ".com.example.org/"),
    ]:
        payload = dict(CONFIG, base=base)
        for path in ("test", "save"):
            assert post(client, "/api/v1/models/" + path, **payload).status_code == 400
    post(client, "/api/v1/models/save", **CONFIG)
    post(
        client,
        "/team",
        role="sales",
        team="销售",
        email="sales@example.org",
        name="小李",
        password="test-only-123",
    )
    sales = sibling(client)
    post(sales, "/login", email="sales@example.org", password="test-only-123")
    assert not sales.get("/api/v1/models").json()["base"]
    for path in ("test", "save", "remove"):
        assert post(sales, "/api/v1/models/" + path, **CONFIG).status_code == 403
    assert not calls
    prepare(sales)
    post(sales, "/api/v1/tasks/1/generate", version=1)
    assert calls[-1][2:] == (DEEPSEEK, "演示")


def test_model_probe_errors(client, monkeypatch):
    status = 200

    def respond(*args, **kwargs):
        response = requests.Response()
        response.status_code = status
        response._content = b'{"choices":[],"error":"test-credential"}'
        return response

    monkeypatch.setattr(requests, "post", respond)
    for status in (200, 302, 401, 429):
        result = post(client, "/api/v1/models/test", **CONFIG)
        assert not result.json()["ok"] and "test-credential" not in result.text
        assert ("四字段" if status == 200 else str(status)) in result.json()["detail"]


def test_agent_goal_and_current_draft(client):
    prepare(client)
    endpoint = "/api/v1/tasks/1/"
    assert post(client, endpoint + "plan", version=1, goal="send").status_code == 400
    result = post(
        client,
        endpoint + "plan",
        version=1,
        goal="contract",
        subject="保证免费",
        body="内部编辑内容 {{姓名}}",
    ).json()
    assert result["goal"] == "核对签约安排" and "审批" in result["suggestion"]
    assert len(result["issues"]) == 2 and "销售指定" in result["reasons"][0]
    assert post(client, endpoint + "review", version=2).status_code == 409
    assert (
        post(client, endpoint + "review", version=1, subject="工作安排", body="方便沟通吗？").json()["issues"]
        == []
    )
    duplicate = "请问您何时方便？" * 2
    assert "重复" in post(client, endpoint + "review", version=1, body=duplicate).json()["issues"][0]
    assert len(client.get("/api/v1/executions").json()["plans"]) == 1
    assert "内部编辑内容" not in client.get("/api/v1/executions").text
    assert "内部编辑内容" not in client.get("/api/v1/workspace").text
    assert not client.get("/api/v1/outbox").json()["rows"]


def test_agent_stage_beats_incomplete_plan(client, monkeypatch):
    register(client)
    post(client, "/api/v1/models/save", **CONFIG)
    upload(client)
    deal(client)
    for stage in (1, 2):
        deal(client, id=1, stage=stage, version=stage)
    post(client, "/scan")
    calls = []

    def invoke(ctx, alias, system, user):
        calls.append(user)
        return '{"intent":"demo","tools":[]}'

    monkeypatch.setattr(copilot_service, "invoke", invoke)
    result = post(client, "/api/v1/tasks/1/plan", model="yes", version=1).json()
    assert result["evidence"]["deal"]["label"] == "商务报价"
    assert "本地补查 · 商机进度" in result["trace"]
    assert result["goal"] == "核实报价范围" and "使用人数" in result["suggestion"]
    assert calls == ["演示"]
    result = post(client, "/api/v1/tasks/1/plan", goal="trial", version=1).json()
    assert result["goal"] == "收集试用反馈" and any("阶段不同" in c for c in result["checks"])


def test_agent_private_evidence_guides_question(client, monkeypatch):
    register(client)
    post(client, "/api/v1/models/save", **CONFIG)
    prepare(client)
    post(client, "/profile/1", needs="权限管理", obstacle="内部预算限制")
    post(client, "/api/v1/memory/1", kind="待确认事项", content="参会人数未定，内部备注")
    post(client, "/knowledge", title="权限设置", keyword="权限管理", content="仅供内部查阅")
    post(client, "/knowledge", id=1)
    calls = []

    def invoke(ctx, alias, system, user):
        calls.append(user)
        return '{"intent":"demo","tools":[]}'

    monkeypatch.setattr(copilot_service, "invoke", invoke)
    result = post(
        client,
        "/api/v1/tasks/1/plan",
        version=2,
        model="yes",
        subject="内部编辑",
        body="内部未保存的折扣",
    ).json()
    assert calls == ["演示"]
    assert result["evidence"]["knowledge"][0]["title"] == "权限设置"
    assert "多少人" in result["suggestion"] and "内部" not in result["suggestion"]
    assert any("权限设置" in a for a in result["actions"])
    assert any("内部预算限制" in a for a in result["actions"])
    assert "折扣" in result["issues"][0]
    assert "内部" not in client.get("/api/v1/executions").text


def test_agent_hold_even_without_history_tool(client, monkeypatch):
    register(client)
    post(client, "/api/v1/models/save", **CONFIG)
    prepare(client)
    approve(client)
    post(client, "/customers/1/update", due="2020-01-01", note="希望演示")
    post(client, "/scan")
    exec_sql(
        client,
        "INSERT INTO delivery(task_id,sender,status,updated,reference) "
        "VALUES(1,'example@example.org','accepted',:ts,'fake')",
        ts=utc_now().isoformat(timespec="microseconds"),
    )
    exec_sql(client, "UPDATE message SET approved_at='2001-01-01T00:00:00+00:00' WHERE task_id=1")
    monkeypatch.setattr(copilot_service, "invoke", lambda *args: pytest.fail("unnecessary model request"))
    result = post(client, "/api/v1/tasks/2/plan", version=1, model="yes").json()
    assert "受理" in result["hold"] and not result["suggestion"]
    assert result["evidence"]["history"][0]["status"] == "accepted"


def test_agent_rechecks_between_calls_and_before_save(client, monkeypatch):
    register(client)
    post(client, "/api/v1/models/save", **CONFIG)
    prepare(client)
    calls = []

    def invoke(ctx, alias, system, user):
        calls.append(user)
        if len(calls) == 2:
            exec_sql(
                client,
                "INSERT INTO client_memory(tenant_id,customer_id,kind,content,created) "
                "SELECT tenant_id,id,'待确认事项','参会人数','2026-12-01T00:00:00+00:00' "
                "FROM customer WHERE id=1",
            )
        if len(calls) == 3:
            exec_sql(client, "UPDATE task SET version=version+1 WHERE id=1")
        return "请问何时方便演示？" if len(calls) == 2 else '{"intent":"demo","tools":[]}'

    monkeypatch.setattr(copilot_service, "invoke", invoke)
    for expected in (2, 3):
        assert post(client, "/api/v1/tasks/1/plan", version=1, model="yes").status_code == 409
        assert len(calls) == expected
    assert not client.get("/api/v1/executions").json()["plans"]


@pytest.mark.parametrize(
    "scenario,tool,question",
    [
        ("quote", "deal", "请问采购范围如何确定？"),
        ("demo", "knowledge", "请问何时方便演示？"),
        ("trial", "history", "请问试用体验如何？"),
    ],
)
def test_agent_model_scenarios(client, monkeypatch, scenario, tool, question):
    calls = []
    outputs = iter(
        [
            json.dumps(dict(intent=scenario, tools=[tool])),
            question,
            json.dumps(dict(intent=scenario, tools=[])),
            json.dumps(dict(intent=scenario, tools=["send"])),
            json.dumps(dict(intent=scenario, tools=[tool])),
            "保证五折优惠可以吗？",
        ]
    )

    def fake_chat(url, model, key, system, user, **kwargs):
        calls.append(user)
        return next(outputs)

    monkeypatch.setattr(models_router, "chat", fake_chat)
    path = "/api/v1/models/test"
    assert post(client, path, **CONFIG, scenario="unknown").status_code == 400
    result = post(client, path, **CONFIG, scenario=scenario).json()
    assert result["ok"] and len(result["stages"]) == 3
    assert not post(client, path, **CONFIG, scenario=scenario).json()["ok"]
    assert "工具" in post(client, path, **CONFIG, scenario=scenario).json()["detail"]
    assert "问句" in post(client, path, **CONFIG, scenario=scenario).json()["detail"]
    assert len(calls) == 6 and all("示例" in note for note in calls)
    assert not client.get("/api/v1/executions").json()["plans"]


def test_review_long_draft_and_mixed_question_marks(client):
    prepare(client)
    path = "/api/v1/tasks/1/review"
    text_body = "长" * 80000 + "。请问哪些同事参会？\n 请问哪些同事参会?"
    token = client.get("/api/v1/workspace").json()["csrf"]
    issues = client.post(
        path,
        data={"version": "1", "body": text_body, "token": token},
        files={"_noop": ("", b"")},  # force multipart/form-data
    ).json()["issues"]
    assert len(issues) == 1 and "重复" in issues[0]
    assert "未执行" in post(client, path, version=1, body="a" * 100001).json()["issues"][0]
