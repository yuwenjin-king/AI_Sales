"""Enterprise governance APIs: audit trail inspection, LLM usage analytics, and token budgets."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select, update
from starlette.datastructures import FormData

from ai_sales.core.context import (
    RequestContext,
    form_int,
    form_str,
    require_admin_or_operator,
    require_csrf,
    require_roles,
)
from ai_sales.core.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from ai_sales.db.tables import llm_usage, workspace
from ai_sales.evals.runner import run_evals
from ai_sales.schemas import (
    ApiTokenCreateResponse,
    ApiTokenListResponse,
    AuditLogResponse,
    EvalReportResponse,
    MessageResponse,
    UsageSummaryResponse,
    WebhookCreateResponse,
    WebhookListResponse,
    WebhookTestResponse,
)
from ai_sales.services.ai.usage import refresh_reservation_metrics, usage_summary
from ai_sales.services.audit import query_audit, record_audit_ctx
from ai_sales.services.integrations import (
    WEBHOOK_EVENTS,
    create_api_token,
    create_webhook,
    delete_webhook,
    list_api_tokens,
    list_webhooks,
    revoke_api_token,
    test_webhook_endpoint,
    toggle_webhook,
)

router = APIRouter(prefix="/api/v1", tags=["Governance"])


@router.get("/evals/report", response_model=EvalReportResponse)
def eval_report(ctx: RequestContext = Depends(require_roles("admin", "manager"))):
    """Return the deterministic offline evaluation report and model comparison status."""
    report = run_evals()
    return {
        "report": report,
        "comparison": report["comparison"],
        "release_gates": report["release_gates"],
    }


@router.get("/audit", response_model=AuditLogResponse)
def list_audit_logs(
    ctx: RequestContext = Depends(require_admin_or_operator),
    action: str | None = Query(default=None, max_length=64),
    tenant_id: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
):
    if tenant_id is not None and not ctx.operator and tenant_id != ctx.tenant:
        raise ForbiddenError()

    if ctx.operator:
        with ctx.bypass_rls_read():
            return query_audit(
                ctx.conn,
                tenant_id=tenant_id,
                action=action,
                page=page,
                page_size=page_size,
                tz_name=ctx.timezone,
            )
    return query_audit(
        ctx.conn,
        tenant_id=ctx.tenant,
        action=action,
        page=page,
        page_size=page_size,
        tz_name=ctx.timezone,
    )


@router.get("/usage", response_model=UsageSummaryResponse)
def get_llm_usage(
    ctx: RequestContext = Depends(require_admin_or_operator),
    tenant_id: int | None = Query(default=None, ge=1),
):
    target_tenant = ctx.tenant
    monthly_limit = int(ctx.agent.get("monthly_token_limit") or 0)
    tz_name = ctx.timezone

    if tenant_id is not None and tenant_id != ctx.tenant:
        if not ctx.operator:
            raise ForbiddenError()
        target_tenant = tenant_id
        with ctx.bypass_rls_read():
            ws = (
                ctx.conn.execute(
                    select(workspace.c.monthly_token_limit, workspace.c.timezone).where(
                        workspace.c.id == target_tenant
                    )
                )
                .mappings()
                .first()
            )
            if not ws:
                raise NotFoundError()
            monthly_limit = int(ws["monthly_token_limit"] or 0)
            tz_name = str(ws["timezone"] or ctx.timezone)
            return usage_summary(ctx.conn, target_tenant, tz_name=tz_name, monthly_limit=monthly_limit)

    return usage_summary(ctx.conn, target_tenant, tz_name=tz_name, monthly_limit=monthly_limit)


@router.get("/usage/unresolved")
def unresolved_usage(ctx: RequestContext = Depends(require_roles("admin"))):
    rows = ctx.conn.execute(
        select(
            llm_usage.c.id,
            llm_usage.c.model,
            llm_usage.c.call_id,
            llm_usage.c.created_at,
            llm_usage.c.total_tokens,
            llm_usage.c.purpose,
        )
        .where(llm_usage.c.tenant_id == ctx.tenant, llm_usage.c.status == "unknown")
        .order_by(llm_usage.c.id)
        .limit(50)
    )
    return {"items": [dict(row) for row in rows.mappings()]}


@router.post("/usage/{usage_id}/reconcile", response_model=MessageResponse)
def reconcile_usage(
    usage_id: int,
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    if getattr(ctx.request.state, "api_token_auth", False):
        raise ForbiddenError()
    prompt = form_int(form, "prompt_tokens")
    completion = form_int(form, "completion_tokens")
    if (
        prompt is None
        or completion is None
        or min(prompt, completion) < 0
        or prompt + completion > 100_000_000
    ):
        raise BadRequestError("请按供应商账单填写输入和输出 Token 数")
    with ctx.write_tx() as conn:
        changed = conn.execute(
            update(llm_usage)
            .where(
                llm_usage.c.tenant_id == ctx.tenant,
                llm_usage.c.id == usage_id,
                llm_usage.c.status == "unknown",
            )
            .values(
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=prompt + completion,
                status="reconciled",
            )
        )
        if not changed.rowcount:
            raise ConflictError("记录已处理或不可用，请刷新后重试")
        record_audit_ctx(
            ctx,
            conn,
            "usage_reconcile",
            resource=f"llm_usage:{usage_id}",
            detail=f"prompt={prompt} completion={completion}",
        )
        refresh_reservation_metrics(conn, ctx.tenant)
    return {"message": "已按账单核对，额度计入原调用月份。"}


@router.post("/usage/budget", response_model=MessageResponse)
def set_monthly_budget(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    limit = form_int(form, "monthly_token_limit")
    if limit is None or not 0 <= limit <= 100_000_000:
        raise BadRequestError("月度 Token 上限必须为 0 至 100,000,000 的整数（0 表示不限）")
    with ctx.write_tx() as conn:
        conn.execute(update(workspace).where(workspace.c.id == ctx.tenant).values(monthly_token_limit=limit))
        record_audit_ctx(
            ctx,
            conn,
            "budget_update",
            resource=f"workspace:{ctx.tenant}",
            detail=f"monthly_token_limit={limit}",
        )
    return {"message": "月度模型 Token 限额已更新。"}


# --- Open API Tokens ---------------------------------------------------------


@router.get("/tokens", response_model=ApiTokenListResponse)
def get_api_tokens(ctx: RequestContext = Depends(require_roles("admin"))):
    return {"items": list_api_tokens(ctx.conn, ctx.tenant, ctx.timezone)}


@router.post("/tokens", response_model=ApiTokenCreateResponse)
def create_token(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    name = form_str(form, "name")
    scopes = [str(v) for v in form.getlist("scopes")] or form_str(form, "scopes", default="read,write").split(
        ","
    )
    with ctx.write_tx() as conn:
        item, plaintext = create_api_token(
            conn,
            ctx.tenant,
            int(ctx.user["id"]),  # type: ignore[index]
            name,
            scopes,
            ctx.timezone,
        )
        record_audit_ctx(
            ctx,
            conn,
            "api_token_create",
            resource=f"token:{item['id']}",
            detail=f"name={item['name']} scopes={','.join(item['scopes'])}",
        )
    return {"item": item, "token": plaintext, "message": "API Token 已创建，明文仅展示一次，请妥善保存。"}


@router.post("/tokens/{token_id}/revoke", response_model=MessageResponse)
def revoke_token(
    token_id: int,
    ctx: RequestContext = Depends(require_roles("admin")),
    _form: FormData = Depends(require_csrf),
):
    with ctx.write_tx() as conn:
        revoke_api_token(conn, ctx.tenant, token_id)
        record_audit_ctx(ctx, conn, "api_token_revoke", resource=f"token:{token_id}")
    return {"message": "API Token 已吊销，立即失效。"}


# --- Outbound Event Webhooks -------------------------------------------------


@router.get("/webhooks", response_model=WebhookListResponse)
def get_webhooks(ctx: RequestContext = Depends(require_roles("admin"))):
    return {
        "items": list_webhooks(ctx.conn, ctx.tenant, ctx.timezone),
        "available_events": list(WEBHOOK_EVENTS),
    }


@router.post("/webhooks", response_model=WebhookCreateResponse)
def add_webhook(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    url = form_str(form, "url")
    events = [str(v) for v in form.getlist("events")] or form_str(form, "events", default="").split(",")
    with ctx.write_tx() as conn:
        item, signing_secret = create_webhook(
            conn,
            ctx.tenant,
            url,
            events,
            ctx.app.state.master_keys,
            ctx.timezone,
        )
        record_audit_ctx(
            ctx,
            conn,
            "webhook_create",
            resource=f"webhook:{item['id']}",
            detail=f"url={item['url']} events={','.join(item['events'])}",
        )
    return {
        "item": item,
        "signing_secret": signing_secret,
        "message": "Webhook 已创建，签名密钥仅展示一次，请配置到接收端验证 X-AISales-Signature。",
    }


@router.post("/webhooks/{wid}/toggle", response_model=MessageResponse)
def toggle_webhook_route(
    wid: int,
    ctx: RequestContext = Depends(require_roles("admin")),
    _form: FormData = Depends(require_csrf),
):
    with ctx.write_tx() as conn:
        enabled = toggle_webhook(conn, ctx.tenant, wid)
        record_audit_ctx(
            ctx,
            conn,
            "webhook_toggle",
            resource=f"webhook:{wid}",
            detail=f"enabled={int(enabled)}",
        )
    return {"message": "Webhook 已启用。" if enabled else "Webhook 已停用。"}


@router.post("/webhooks/{wid}/delete", response_model=MessageResponse)
def delete_webhook_route(
    wid: int,
    ctx: RequestContext = Depends(require_roles("admin")),
    _form: FormData = Depends(require_csrf),
):
    with ctx.write_tx() as conn:
        delete_webhook(conn, ctx.tenant, wid)
        record_audit_ctx(ctx, conn, "webhook_delete", resource=f"webhook:{wid}")
    return {"message": "Webhook 已删除。"}


@router.post("/webhooks/{wid}/test", response_model=WebhookTestResponse)
def test_webhook_route(
    wid: int,
    ctx: RequestContext = Depends(require_roles("admin")),
    _form: FormData = Depends(require_csrf),
):
    ctx.release_tx()
    return test_webhook_endpoint(ctx.app.state.engine, ctx.app.state.master_keys, ctx.tenant, wid)
