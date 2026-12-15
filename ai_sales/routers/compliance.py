"""Email compliance routes: RFC 8058 one-click unsubscribe and signed bounce webhooks."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError
from sqlalchemy.engine import Connection

from ai_sales.core.context import get_db_conn, public_access
from ai_sales.core.errors import BadRequestError, ForbiddenError, ServiceUnavailableError
from ai_sales.core.observability import client_ip
from ai_sales.core.security import verify_unsubscribe_token, verify_webhook_signature
from ai_sales.db import bypass_rls
from ai_sales.schemas import BounceWebhookPayload, BounceWebhookResponse, UnsubscribeResponse
from ai_sales.services.audit import record_audit
from ai_sales.services.compliance import record_bounce, record_unsubscribe
from ai_sales.services.integrations import dispatch_event

router = APIRouter(tags=["Compliance"])


def _handle_unsubscribe(request: Request, conn: Connection, token: str):
    parsed = verify_unsubscribe_token(request.app.state.master_keys, token)
    if not parsed:
        raise BadRequestError("退订链接无效或已失效")
    tenant_id, email = parsed
    if conn.in_transaction():
        conn.commit()
    with conn.begin(), bypass_rls(conn):
        record_unsubscribe(conn, tenant_id, email, reason="收件人自助退订", source="recipient")
        record_audit(
            conn,
            tenant_id=tenant_id,
            actor=email,
            role="recipient",
            action="customer_unsubscribe",
            resource=email,
            ip=client_ip(request),
        )
    dispatch_event(
        request.app.state.engine,
        request.app.state.master_keys,
        tenant_id,
        "customer.unsubscribed",
        {"email": email, "source": "recipient"},
    )
    accept = request.headers.get("accept", "")
    if "application/json" in accept or request.method == "POST":
        return JSONResponse(
            UnsubscribeResponse(ok=True, email=email, message="已退订后续营销跟进邮件。").model_dump()
        )
    html = (
        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>AI Sales · 退订确认</title><link rel='stylesheet' href='/static/style.css'>"
        "<body class='auth'><section><strong>退订已完成</strong>"
        "<p>我们已将您的邮箱加入退订名单，不会再向该地址发送跟进邮件。</p></section></body></html>"
    )
    return HTMLResponse(html)


@router.get("/unsubscribe/{token}", dependencies=[Depends(public_access)])
def unsubscribe_get(token: str, request: Request, conn: Connection = Depends(get_db_conn)):
    return _handle_unsubscribe(request, conn, token)


@router.post("/unsubscribe/{token}", dependencies=[Depends(public_access)])
def unsubscribe_post(token: str, request: Request, conn: Connection = Depends(get_db_conn)):
    """RFC 8058 one-click unsubscribe endpoint invoked directly by email providers."""
    return _handle_unsubscribe(request, conn, token)


@router.post(
    "/api/v1/webhooks/bounce",
    response_model=BounceWebhookResponse,
    dependencies=[Depends(public_access)],
)
async def bounce_webhook(
    request: Request,
    x_webhook_signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
    conn: Connection = Depends(get_db_conn),
):
    """HMAC-signed webhook for SMTP provider hard bounces, soft bounces, and spam complaints."""
    secret = request.app.state.settings.bounce_webhook_secret
    if not secret:
        raise ServiceUnavailableError("未配置退信 Webhook 密钥")
    raw_body = await request.body()
    if not verify_webhook_signature(secret, raw_body, x_webhook_signature):
        raise ForbiddenError("Webhook 签名校验失败")
    try:
        payload = BounceWebhookPayload.model_validate(json.loads(raw_body.decode("utf-8")))
    except (ValueError, ValidationError) as exc:
        raise BadRequestError("退信事件格式无效") from exc

    if conn.in_transaction():
        conn.commit()
    with conn.begin(), bypass_rls(conn):
        result = record_bounce(
            conn,
            tenant_id=payload.tenant_id,
            email=payload.email,
            event_type=payload.event_type,
            task_id=payload.task_id,
            detail=payload.detail,
        )
        record_audit(
            conn,
            tenant_id=payload.tenant_id,
            actor="smtp-webhook",
            role="system",
            action="bounce_received",
            resource=payload.email,
            detail=f"type={payload.event_type} suppressed={result['suppressed_customers']}",
            ip=client_ip(request),
        )
    return BounceWebhookResponse(**result)
