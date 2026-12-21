"""Core sales workspace: customers, import, scan, task approval, workspace state, and execution logs."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import and_, case, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import FormData

from ai_sales.core.context import (
    RequestContext,
    form_bool,
    form_file,
    form_int,
    form_str,
    get_ctx,
    get_guest_ctx,
    require_csrf,
    require_roles,
    require_sales_active_agent,
    require_sales_home,
    require_sales_member,
    valid_address,
)
from ai_sales.core.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from ai_sales.core.responses import pagination_meta, present, redirect_or_json, serialize
from ai_sales.core.session import flash
from ai_sales.core.time import local_now, today_iso, utc_now
from ai_sales.db import upsert
from ai_sales.db.tables import (
    agent_run,
    article,
    assignment,
    citation,
    customer,
    delivery,
    execution,
    insight,
    message,
    task,
)
from ai_sales.schemas import (
    DraftHistoryResponse,
    ExecutionsResponse,
    FeedbackResponse,
    WorkbenchMetricsResponse,
)
from ai_sales.services.ai.eligibility import evaluate_customer_eligibility
from ai_sales.services.ai.gateway import models
from ai_sales.services.ai.policy import INTENTS
from ai_sales.services.audit import record_audit_ctx
from ai_sales.services.common import (
    approval_content_digest,
    digest_text,
    invalidate_customer_contacts,
    invalidate_task_approvals,
)
from ai_sales.services.compliance import record_unsubscribe
from ai_sales.services.crm import (
    erase_customer_pii,
    export_customers_csv,
    parse_import,
    scan,
    transfer_customer,
)
from ai_sales.services.delivery import enqueue
from ai_sales.services.integrations import enqueue_event
from ai_sales.services.outbound import check_outbound_preflight, requires_model_authorization
from ai_sales.services.workbench import (
    capture_snapshot,
    draft_diff,
    feedback_metrics,
    record_feedback,
    task_history,
    task_snapshots,
)

router = APIRouter(tags=["Workspace"])


def _search_condition(q: str):
    term = q.strip()[:100]
    if not term:
        return None
    escaped = term.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    needle = f"%{escaped}%"
    return or_(
        *[
            func.lower(func.coalesce(column, "")).like(needle, escape="\\")
            for column in (
                customer.c.company,
                customer.c.contact,
                customer.c.email,
                customer.c.note,
            )
        ]
    )


def _owned_task_row(
    conn: Any, ctx: RequestContext, tid: int, *, include_blocked: bool = False
) -> dict[str, Any]:
    if ctx.role == "manager":
        raise NotFoundError()
    stmt = (
        select(task, customer.c.id.label("cid"), customer.c.email, customer.c.company)
        .select_from(
            task.join(
                customer,
                and_(customer.c.tenant_id == task.c.tenant_id, customer.c.id == task.c.customer_id),
            )
        )
        .where(task.c.tenant_id == ctx.tenant, customer.c.owner == ctx.owner, task.c.id == tid)
    )
    if not include_blocked:
        stmt = stmt.where(customer.c.blocked == 0)
    row = conn.execute(stmt).mappings().first()
    if not row:
        raise NotFoundError()
    return dict(row)

MODEL_SCENARIOS = {
    "quote": (
        "报价前核对商机",
        "示例企业要求报价。需要核对当前商机阶段，再确认首批采购人数和功能范围。",
        "quote",
        "deal",
    ),
    "demo": (
        "演示前查产品资料",
        "示例团队希望预约产品演示，需要依据产品资料核实权限功能，尚未约定演示时间。",
        "demo",
        "knowledge",
    ),
    "trial": (
        "试用后查联系记录",
        "示例客户刚结束试用，希望收集使用反馈，需要核实上次联系记录以免重复询问。",
        "trial",
        "history",
    ),
}


@router.get("/api/v1/workspace")
def workspace_state(
    ctx: RequestContext = Depends(get_guest_ctx),
    q: str = Query(default="", max_length=100),
) -> dict[str, Any]:
    if ctx.role == "guest":
        return {
            "role": "guest",
            "authenticated": False,
            "allow_self_register": ctx.settings.allow_self_register,
            "csrf": ctx.token,
            "company": "AI Sales",
            "name": "访客",
            "operator": False,
            "today": today_iso(ctx.timezone),
            "timezone": ctx.timezone,
            "models": [],
            "tasks": [],
        }
    data: dict[str, Any] = {
        "operator": ctx.operator,
        "tenant": ctx.tenant,
        "owner": ctx.owner,
        "team": ctx.user["team"] if ctx.user else "",
        "plan": dict(ctx.plan),
        "flow": dict(ctx.flow),
        "sender": ctx.sender,
        "tone": ctx.agent["tone"],
        "name": ctx.name,
        "company": ctx.company,
        "role": ctx.role,
        "agent": ctx.agent["agent"],
        "enabled": bool(ctx.agent["enabled"]),
        "live": bool(ctx.flow["live"]),
        "csrf": ctx.token,
        "today": today_iso(ctx.timezone),
        "timezone": ctx.timezone,
        "model": ctx.agent["model"],
        "revision": ctx.agent["revision"],
        "prompt_version": str(ctx.agent.get("prompt_version") or "v1"),
        "previous_model": str(ctx.agent.get("previous_model") or ""),
        "previous_prompt_version": str(ctx.agent.get("previous_prompt_version") or ""),
        "query": q.strip(),
        "models": models(ctx) if ctx.role == "admin" else [],
        "rpm": ctx.app.state.model_rpm if ctx.redis is not None else None,
        "agent_goals": {k: v[0] for k, v in INTENTS.items()},
    }
    if ctx.role in ("admin", "demo"):
        data["agent_scenarios"] = {k: v[0] for k, v in MODEL_SCENARIOS.items()}
    if ctx.role == "manager":
        return data

    counts = (
        ctx.conn.execute(
            select(
                func.count().label("customers"),
                func.count(case((customer.c.blocked == 1, 1))).label("blocked"),
            ).where(customer.c.tenant_id == ctx.tenant, customer.c.owner == ctx.owner)
        )
        .mappings()
        .one()
    )
    task_filters = [
        customer.c.tenant_id == ctx.tenant,
        customer.c.owner == ctx.owner,
        customer.c.blocked == 0,
        task.c.state == "pending",
    ]
    search = _search_condition(q)
    if search is not None:
        task_filters.append(search)
    pending_total = int(
        ctx.conn.execute(
            select(func.count())
            .select_from(
                task.join(
                    customer,
                    and_(customer.c.tenant_id == task.c.tenant_id, customer.c.id == task.c.customer_id),
                )
            )
            .where(*task_filters)
        ).scalar()
        or 0
    )
    tasks = (
        ctx.conn.execute(
            select(
                task.c.id,
                task.c.version,
                task.c.subject,
                task.c.body,
                customer.c.id.label("cid"),
                customer.c.company,
                customer.c.contact,
                customer.c.email,
                customer.c.due,
                customer.c.note,
                assignment.c.agent_name,
                insight.c.source,
                insight.c.recommendation,
                article.c.title.label("citation"),
                article.c.source.label("citation_source"),
                article.c.updated_at.label("citation_updated_at"),
            )
            .select_from(
                task.join(
                    customer,
                    and_(customer.c.tenant_id == task.c.tenant_id, customer.c.id == task.c.customer_id),
                )
                .outerjoin(assignment, assignment.c.task_id == task.c.id)
                .outerjoin(insight, insight.c.task_id == task.c.id)
                .outerjoin(citation, citation.c.task_id == task.c.id)
                .outerjoin(
                    article,
                    and_(article.c.id == citation.c.article_id, article.c.tenant_id == task.c.tenant_id),
                )
            )
            .where(*task_filters)
            .order_by(customer.c.due, task.c.id)
            .limit(100)
        )
        .mappings()
        .all()
    )
    data.update(dict(counts), pending_total=pending_total, tasks=[dict(row) for row in tasks])
    return data


@router.get("/", include_in_schema=False)
@router.get("/customers", include_in_schema=False)
@router.get("/api/v1/customers")
def home(
    ctx: RequestContext = Depends(require_sales_home),
    task_id: int | None = Query(default=None, alias="task"),
    q: str = Query(default="", max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
):
    offset = (page - 1) * page_size
    search = _search_condition(q)
    customer_filters = [
        customer.c.tenant_id == ctx.tenant,
        customer.c.owner == ctx.owner,
    ]
    if search is not None:
        customer_filters.append(search)
    total_customers = int(
        ctx.conn.execute(
            select(func.count()).select_from(customer).where(*customer_filters)
        ).scalar()
        or 0
    )
    customers_rows = (
        ctx.conn.execute(
            select(customer)
            .where(*customer_filters)
            .order_by(customer.c.due, customer.c.id)
            .limit(page_size)
            .offset(offset)
        )
        .mappings()
        .all()
    )
    task_filters = [
        customer.c.tenant_id == ctx.tenant,
        customer.c.owner == ctx.owner,
        task.c.state == "pending",
    ]
    message_filters = [
        customer.c.tenant_id == ctx.tenant,
        customer.c.owner == ctx.owner,
    ]
    if search is not None:
        task_filters.append(search)
        message_filters.append(search)
    tasks_rows = (
        ctx.conn.execute(
            select(
                customer,
                task.c.id.label("tid"),
                assignment.c.agent_name,
                task.c.subject,
                task.c.body,
                task.c.version,
                insight.c.summary,
                insight.c.recommendation,
                insight.c.source,
                article.c.title.label("citation"),
                article.c.source.label("citation_source"),
                article.c.updated_at.label("citation_updated_at"),
                article.c.content.label("excerpt"),
            )
            .select_from(
                task.outerjoin(assignment, assignment.c.task_id == task.c.id)
                .outerjoin(insight, insight.c.task_id == task.c.id)
                .outerjoin(citation, citation.c.task_id == task.c.id)
                .outerjoin(
                    article,
                    and_(article.c.id == citation.c.article_id, article.c.tenant_id == task.c.tenant_id),
                )
                .join(
                    customer,
                    and_(customer.c.tenant_id == task.c.tenant_id, customer.c.id == task.c.customer_id),
                )
            )
            .where(*task_filters)
            .order_by(customer.c.due, task.c.id)
            .limit(page_size)
            .offset(offset)
        )
        .mappings()
        .all()
    )
    page_cids = [int(c["id"]) for c in customers_rows]
    messages_rows = (
        ctx.conn.execute(
            select(message, task.c.customer_id, delivery.c.status)
            .select_from(
                message.outerjoin(delivery, delivery.c.task_id == message.c.task_id)
                .join(
                    task,
                    and_(message.c.task_id == task.c.id, message.c.tenant_id == task.c.tenant_id),
                )
                .join(
                    customer,
                    and_(task.c.customer_id == customer.c.id, customer.c.tenant_id == task.c.tenant_id),
                )
            )
            .where(*message_filters, customer.c.id.in_(page_cids))
            .order_by(message.c.id.desc())
            .limit(page_size * 5)
        )
        .mappings()
        .all()
        if page_cids
        else []
    )
    current = next((t for t in tasks_rows if t["tid"] == task_id), tasks_rows[0] if tasks_rows else None)
    return present(
        ctx,
        "home.html",
        customers=customers_rows,
        tasks=tasks_rows,
        messages=messages_rows,
        active=current,
        today=today_iso(ctx.timezone),
        query=q.strip(),
        pagination=pagination_meta(page=page, page_size=page_size, total=total_customers),
    )


@router.post("/import", include_in_schema=False)
@router.post("/api/v1/import")
def upload_customers(
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    try:
        upload = form_file(form, "file")
        raw_bytes = upload.file.read()
        rows, errors = parse_import(raw_bytes, upload.filename or "")
    except Exception:
        flash(ctx.request, "无法读取，请按模板上传 CSV 或 XLSX，最多 5000 行。")
        return redirect_or_json(ctx, "/customers")

    inserted_count = 0
    if rows:
        payload = [
            {
                "tenant_id": ctx.tenant,
                "owner": ctx.owner,
                "company": company,
                "contact": contact,
                "email": email,
                "due": due,
                "note": note,
            }
            for company, contact, email, due, note in rows
        ]
        with ctx.write_tx() as conn:
            inserted_ids = (
                conn.execute(
                    upsert(
                        conn,
                        customer,
                        payload,
                        index_elements=["tenant_id", "email"],
                        do_nothing=True,
                    ).returning(customer.c.id)
                )
                .scalars()
                .all()
            )
            inserted_count = len(inserted_ids)

    flash(
        ctx.request,
        f"新增 {inserted_count}，重复 {len(rows) - inserted_count}，错误 {len(errors)}。"
        + (f"请检查行号 {errors[:10]}" if errors else ""),
    )
    return redirect_or_json(ctx, "/customers")


@router.post("/scan", include_in_schema=False)
@router.post("/api/v1/scan")
def run_scan(
    ctx: RequestContext = Depends(require_sales_active_agent),
    _form: FormData = Depends(require_csrf),
):
    with ctx.write_tx() as conn:
        count = scan(conn, ctx.tenant, ctx.owner, today_iso(ctx.timezone), ctx.name, ctx.agent["tone"])
    flash(ctx.request, f"扫描完成，新增 {count} 条草稿。")
    return redirect_or_json(ctx, "/")


@router.post("/customers/{cid}/update", include_in_schema=False)
@router.post("/api/v1/customers/{cid}/update")
def update_customer(
    cid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    try:
        due = date.fromisoformat(form_str(form, "due")).isoformat()
    except ValueError as exc:
        raise BadRequestError() from exc
    note = form_str(form, "note", strip=False)
    block = form_bool(form, "block")
    requested_email = form_str(form, "email", default="").strip().lower()

    with ctx.write_tx() as conn:
        current = (
            conn.execute(
                select(customer.c.email)
                .where(
                    customer.c.tenant_id == ctx.tenant,
                    customer.c.owner == ctx.owner,
                    customer.c.id == cid,
                    customer.c.blocked == 0,
                )
            )
            .mappings()
            .first()
        )
        if not current:
            raise NotFoundError()
        new_email = requested_email or str(current["email"])
        if not valid_address(new_email):
            raise BadRequestError("请输入有效的收件邮箱")
        email_changed = new_email.lower() != str(current["email"]).lower()
        try:
            conn.execute(
                update(customer)
                .where(
                    customer.c.tenant_id == ctx.tenant,
                    customer.c.owner == ctx.owner,
                    customer.c.id == cid,
                    customer.c.blocked == 0,
                )
                .values(email=new_email, due=due, note=note, blocked=int(block))
            )
        except IntegrityError as exc:
            raise ConflictError("该邮箱已存在于企业客户档案") from exc
        invalidate_customer_contacts(conn, ctx.tenant, cid, reason="customer_changed")
        record_audit_ctx(
            ctx,
            conn,
            "customer_update",
            resource=f"customer:{cid}",
            detail=f"email_changed={int(email_changed)} blocked={int(block)}",
        )
        if block:
            record_unsubscribe(
                conn, ctx.tenant, new_email, reason="销售手动标记拒收", source="sales_block"
            )
    flash(ctx.request, "档案已更新，原待审草稿及旧审批已失效。")
    return redirect_or_json(ctx, "/customers")


@router.get("/api/v1/customers/export")
def export_customers(
    ctx: RequestContext = Depends(require_sales_member),
    scope: str = Query(default="mine"),
):
    """Export customers as formula-injection-safe UTF-8 CSV and record an audit entry."""
    if scope == "tenant" and ctx.role != "admin":
        raise BadRequestError("仅企业管理员可导出全部客户")
    stmt = select(customer).where(customer.c.tenant_id == ctx.tenant)
    if scope != "tenant":
        stmt = stmt.where(customer.c.owner == ctx.owner)
    rows = [dict(r) for r in ctx.conn.execute(stmt.order_by(customer.c.due, customer.c.id)).mappings().all()]
    with ctx.write_tx() as conn:
        record_audit_ctx(
            ctx,
            conn,
            "customer_export",
            resource=f"scope:{scope}",
            detail=f"rows={len(rows)}",
        )
    data = export_customers_csv(rows)
    return Response(
        content=data,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="customers.csv"'},
    )


@router.post("/api/v1/customers/{cid}/transfer")
def transfer_single_customer(
    cid: int,
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    target_id = form_int(form, "to_member_id")
    if not target_id:
        raise BadRequestError("请选择接收成员")
    with ctx.write_tx() as conn:
        prev_owner, target = transfer_customer(conn, ctx.tenant, cid, target_id)
        record_audit_ctx(
            ctx,
            conn,
            "customer_transfer",
            resource=f"customer:{cid}",
            detail=f"from={prev_owner} to={target['email']}",
        )
    return {"message": f"客户已交接给 {target['name']}，原待审草稿已撤销。"}


@router.post("/api/v1/customers/{cid}/erase")
def erase_customer(
    cid: int,
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    if form_str(form, "confirm", default="") != "yes":
        raise BadRequestError("请勾选确认后再执行 PIPL 数据擦除")
    with ctx.write_tx() as conn:
        erase_customer_pii(conn, ctx.tenant, cid)
        record_audit_ctx(
            ctx,
            conn,
            "customer_erasure",
            resource=f"customer:{cid}",
            detail="pipl_right_to_erasure",
        )
    return {"message": "客户个人数据已按合规要求匿名擦除，原邮箱已加入永久退订名单。"}


@router.post("/tasks/{tid}/draft", include_in_schema=False)
@router.post("/api/v1/tasks/{tid}/draft")
def save_task_draft(
    tid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    subject = form_str(form, "subject")
    body = form_str(form, "body")
    expected_version = form_int(form, "version")
    if not subject or not body or "\r" in subject or "\n" in subject:
        raise BadRequestError("请填写有效的邮件主题与正文")
    if expected_version is None:
        raise BadRequestError("任务版本无效")
    with ctx.write_tx() as conn:
        row = (
            conn.execute(
                select(
                    task.c.state,
                    task.c.version,
                    delivery.c.status.label("delivery_status"),
                )
                .select_from(
                    task.join(
                        customer,
                        and_(
                            customer.c.tenant_id == task.c.tenant_id,
                            customer.c.id == task.c.customer_id,
                        ),
                    ).outerjoin(delivery, delivery.c.task_id == task.c.id)
                )
                .where(
                    task.c.id == tid,
                    task.c.tenant_id == ctx.tenant,
                    customer.c.owner == ctx.owner,
                )
            )
            .mappings()
            .first()
        )
        if not row:
            raise NotFoundError()
        if row["version"] != expected_version:
            raise ConflictError("任务已变更，请返回工作台刷新")
        if row["state"] not in ("pending", "approved", "simulated") or row["delivery_status"] in (
            "accepted",
            "sending",
            "unknown",
        ):
            raise ConflictError("已发送或待核对的任务不能改稿")
        # The worker locks delivery independently of the tenant advisory lock.
        # Cancel only a still-queued row, then recheck after any competing claim.
        # Raising below rolls back both the cancellation and invalidation.
        invalidate_task_approvals(conn, ctx.tenant, tid, reason="draft_edited")
        status = conn.execute(
            select(delivery.c.status).where(delivery.c.task_id == tid).with_for_update()
        ).scalar_one_or_none()
        if status not in (None, "cancelled", "failed"):
            raise ConflictError("投递状态已变更，请刷新发件箱核对")
        try:
            updated = conn.execute(
                update(task)
                .where(
                    task.c.id == tid,
                    task.c.tenant_id == ctx.tenant,
                    task.c.version == expected_version,
                    task.c.state.in_(("pending", "approved", "simulated")),
                )
                .values(
                    subject=subject,
                    body=body,
                    state="pending",
                    version=task.c.version + 1,
                )
            )
        except IntegrityError as exc:
            # A scan can already have created a replacement pending task.
            if "one_pending" not in str(exc.orig) and "task.tenant_id, task.customer_id" not in str(exc.orig):
                raise
            raise ConflictError("该客户已有新的待审批任务，请编辑最新任务") from exc
        if not updated.rowcount:
            raise ConflictError("任务已变更，请返回工作台刷新")
        next_version = int(expected_version) + 1
        capture_snapshot(
            conn,
            ctx.tenant,
            tid,
            next_version,
            kind="saved",
            subject=subject,
            body=body,
            source="manual",
            author=ctx.owner,
        )
        record_audit_ctx(
            ctx,
            conn,
            "task_draft_edit",
            resource=f"task:{tid}",
            detail=f"version={int(expected_version) + 1}",
        )
    flash(ctx.request, "草稿已保存，原审批与排队发送已失效，请重新核对后批准。")
    return redirect_or_json(ctx, f"/?task={tid}")


@router.post("/tasks/{tid}/approve", include_in_schema=False)
@router.post("/api/v1/tasks/{tid}/approve")
def approve_task(
    tid: int,
    ctx: RequestContext = Depends(require_sales_active_agent),
    form: FormData = Depends(require_csrf),
):
    # Human approval is only valid from an authenticated workbench session of
    # an active salesperson/admin. API tokens, demo/guest sessions, agents and
    # background jobs cannot approve outbound content on a person's behalf.
    if (
        getattr(ctx.request.state, "api_token_auth", False)
        or ctx.role not in ("admin", "sales")
        or not ctx.user
        or "uid" not in ctx.request.session
        or ctx.user.get("id") is None
    ):
        raise ForbiddenError("仅已登录的销售本人可在工作台审批发送")
    subject = form_str(form, "subject")
    body = form_str(form, "body")
    if not subject or not body or form_str(form, "confirm", default="") != "yes":
        raise BadRequestError()

    expected_version = form_int(form, "version")
    if expected_version is None:
        raise BadRequestError("任务版本无效")
    with ctx.write_tx() as conn:
        row = (
            conn.execute(
                select(
                    task,
                    customer.c.email,
                    customer.c.id.label("cid"),
                    customer.c.owner,
                    insight.c.source.label("insight_source"),
                )
                .select_from(
                    task.join(
                        customer,
                        and_(customer.c.tenant_id == task.c.tenant_id, customer.c.id == task.c.customer_id),
                    ).outerjoin(insight, insight.c.task_id == task.c.id)
                )
                .where(
                    customer.c.tenant_id == ctx.tenant,
                    customer.c.owner == ctx.owner,
                    task.c.id == tid,
                    customer.c.blocked == 0,
                )
            )
            .mappings()
            .first()
        )
        if not row:
            raise NotFoundError()
        if row["state"] != "pending" or row["version"] != expected_version:
            raise ConflictError("任务已变更，请返回工作台刷新")
        elig = evaluate_customer_eligibility(
            conn,
            ctx.tenant,
            int(row["cid"]),
            ctx.timezone,
            contact_row={"email": row["email"], "blocked": 0},
            exclude_task_id=tid,
        )
        if elig["unsubscribed"]:
            raise ConflictError("客户已退订或标记拒收，无法批准外发")
        if elig["deal_closed"]:
            raise ConflictError("客户商机已结单，无法批准外发")
        if elig["code"] == "delivery_unknown":
            raise ConflictError("该客户存在状态未知的投递记录，请先在发件箱核实后再批准")
        if elig["code"] == "delivery_in_flight":
            raise ConflictError("该客户已有排队或发送中的邮件，请勿重复批准")

        hold_override_reason = ""
        if elig["status"] == "hold":
            override_confirmed = form_str(form, "override_hold", default="") == "yes"
            raw_override_reason = form_str(form, "override_reason", default="").strip()
            if not override_confirmed or not 3 <= len(raw_override_reason) <= 200:
                raise ConflictError(
                    f"客户当前处于暂缓联系状态（{elig['hold']}），默认禁止发送；"
                    "确需例外联系请勾选显式确认并填写 3 至 200 字原因"
                )
            hold_override_reason = raw_override_reason

        is_model_assisted = requires_model_authorization(row["insight_source"], row["model_assisted"])
        if ctx.flow["live"]:
            requested_sender = form_str(form, "sender", default="")
            if (
                not ctx.sender
                or requested_sender != ctx.sender
                or not valid_address(row["email"])
                or "\r" in subject
                or "\n" in subject
            ):
                raise BadRequestError("请核对发件账号、收件地址与主题")
            allowed, block_reason, _meta = check_outbound_preflight(
                conn,
                ctx.tenant,
                str(row["email"]),
                ctx.timezone,
                sender=requested_sender,
                settings=ctx.settings,
                model_assisted=is_model_assisted,
            )
            if not allowed:
                raise ConflictError(block_reason)
        new_version = int(row["version"]) + int((subject, body) != (row["subject"], row["body"]))
        channel = "email"
        sender = ctx.sender if ctx.flow["live"] else ""
        sender_config_revision = int(ctx.agent["revision"])
        content_digest = approval_content_digest(
            recipient=str(row["email"]), channel=channel, subject=subject, body=body
        )
        now = utc_now()
        new_state = "approved" if ctx.flow["live"] else "simulated"
        updated = conn.execute(
            update(task)
            .where(
                task.c.id == tid,
                task.c.tenant_id == ctx.tenant,
                task.c.state == "pending",
                task.c.version == expected_version,
            )
            .values(state=new_state, version=new_version)
        )
        if not updated.rowcount:
            raise ConflictError("任务已变更，请返回工作台刷新")
        approval_values = {
            "tenant_id": ctx.tenant,
            "task_id": tid,
            "customer_id": int(row["cid"]),
            "approver": ctx.owner,
            "approver_id": int(ctx.user["id"]),
            "recipient": str(row["email"]),
            "channel": channel,
            "sender": sender,
            "sender_config_revision": sender_config_revision,
            "subject": subject,
            "body": body,
            "subject_digest": digest_text(subject),
            "body_digest": digest_text(body),
            "content_digest": content_digest,
            "version": new_version,
            "approved_at": now,
            "invalidated_at": None,
            "invalidation_reason": "",
            "approved_feedback_id": elig["reply_id"],
            "hold_override_reason": hold_override_reason,
            "model_assisted": int(is_model_assisted),
        }
        existing_message = (
            conn.execute(
                select(message.c.id, message.c.invalidated_at).where(
                    message.c.tenant_id == ctx.tenant,
                    message.c.task_id == tid,
                )
            )
            .mappings()
            .first()
        )
        if existing_message is not None and existing_message["invalidated_at"] is None:
            raise ConflictError("该审批已存在，请刷新发件箱")
        try:
            if existing_message is not None:
                message_id = int(
                    conn.execute(
                        update(message)
                        .where(message.c.id == int(existing_message["id"]))
                        .values(**approval_values)
                        .returning(message.c.id)
                    ).scalar_one()
                )
            else:
                message_id = int(
                    conn.execute(
                        insert(message).values(**approval_values).returning(message.c.id)
                    ).scalar_one()
                )
        except IntegrityError as exc:
            # Concurrent double-click: only one approval version may exist.
            raise ConflictError("该审批版本已提交，请刷新发件箱") from exc
        capture_snapshot(
            conn,
            ctx.tenant,
            tid,
            new_version,
            kind="approved",
            subject=subject,
            body=body,
            source="approved",
            author=ctx.owner,
        )

        if ctx.flow["live"]:
            enqueue(
                conn,
                tid,
                ctx.sender,
                sender_config_revision,
                int(ctx.user["epoch"]),
                int(ctx.flow["gap"]),
                approval_id=message_id,
                approval_version=new_version,
                recipient=str(row["email"]),
                channel=channel,
                content_digest=content_digest,
                sender_config_version=sender_config_revision,
            )
            override_suffix = (
                f" hold_override=1 override_reason={hold_override_reason}"
                if hold_override_reason
                else ""
            )
            detail = (
                f"mode=live approval_id={message_id} version={new_version} "
                f"recipient_digest={digest_text(str(row['email']))[:16]}{override_suffix}"
            )
            record_audit_ctx(ctx, conn, "task_approve", resource=f"task:{tid}", detail=detail)
            enqueue_event(
                conn,
                ctx.tenant,
                "task.approved",
                {
                    "task_id": tid,
                    "approval_id": message_id,
                    "approval_version": new_version,
                    "mode": "live",
                    "content_digest": content_digest,
                    "recipient_digest": digest_text(str(row["email"])),
                },
            )
            flash(ctx.request, "已批准，请在发件箱核对提交结果。")
            return redirect_or_json(ctx, "/outbox")

        next_due = (local_now(ctx.timezone).date() + timedelta(days=int(ctx.flow["gap"]))).isoformat()
        conn.execute(
            update(customer)
            .where(customer.c.tenant_id == ctx.tenant, customer.c.id == int(row["cid"]))
            .values(due=next_due)
        )
        override_suffix = (
            f" hold_override=1 override_reason={hold_override_reason}"
            if hold_override_reason
            else ""
        )
        detail = (
            f"mode=simulated approval_id={message_id} version={new_version} "
            f"recipient_digest={digest_text(str(row['email']))[:16]}{override_suffix}"
        )
        record_audit_ctx(ctx, conn, "task_approve", resource=f"task:{tid}", detail=detail)
        enqueue_event(
            conn,
            ctx.tenant,
            "task.approved",
            {
                "task_id": tid,
                "approval_id": message_id,
                "approval_version": new_version,
                "mode": "simulated",
                "content_digest": content_digest,
                "recipient_digest": digest_text(str(row["email"])),
            },
        )
    flash(ctx.request, f"已模拟发送并写入档案，{ctx.flow['gap']} 天后再次提醒。未实际外发。")
    return redirect_or_json(ctx, "/")


@router.get("/api/v1/tasks/{tid}/history", response_model=DraftHistoryResponse)
def get_task_history(
    tid: int,
    ctx: RequestContext = Depends(require_sales_member),
):
    _owned_task_row(ctx.conn, ctx, tid)
    return task_history(ctx.conn, ctx.tenant, tid)


@router.post("/api/v1/tasks/{tid}/diff")
def diff_task_draft(
    tid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    row = _owned_task_row(ctx.conn, ctx, tid)
    subject = form_str(form, "subject", default=str(row["subject"]), strip=False)
    body = form_str(form, "body", default=str(row["body"]), strip=False)
    if len(subject) + len(body) > 100_000:
        raise BadRequestError("草稿超过 10 万字，请精简后再比较差异")
    snapshots = task_snapshots(ctx.conn, ctx.tenant, tid)
    generated = next((s for s in reversed(snapshots) if s["kind"] == "generated"), None)
    baseline = (
        {
            "id": generated["id"],
            "subject": generated["subject"],
            "body": generated["body"],
            "kind": generated["kind"],
            "version": generated["version"],
        }
        if generated
        else {
            "id": None,
            "subject": row["subject"],
            "body": row["body"],
            "kind": "current",
            "version": row["version"],
        }
    )
    current = {"subject": subject, "body": body}
    return {"baseline": baseline, "current": current, "diff": draft_diff(baseline, current)}


@router.post("/api/v1/tasks/{tid}/feedback", response_model=FeedbackResponse)
def record_task_feedback(
    tid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    verdict = form_str(form, "verdict")
    feedback_type = form_str(form, "feedback_type", default="")
    reason = form_str(form, "reason", default="", strip=False)
    with ctx.write_tx() as conn:
        row = _owned_task_row(conn, ctx, tid, include_blocked=True)
        actor_id = (
            int(ctx.user["id"]) if ctx.user and ctx.user.get("id") is not None else None
        )
        item = record_feedback(
            conn,
            tenant_id=ctx.tenant,
            task_id=tid,
            customer_id=int(row["cid"]),
            actor=ctx.owner,
            actor_id=actor_id,
            verdict=verdict,
            feedback_type=feedback_type,
            reason=reason,
        )
        message = "反馈已记录。"
        if feedback_type == "unsubscribed":
            record_unsubscribe(
                conn,
                ctx.tenant,
                str(row["email"]),
                reason=reason or "销售记录客户退订",
                source="sales_feedback",
            )
            message = "反馈已记录，客户已加入退订并停止后续外联。"
        elif verdict in ("rejected", "manual") and row["state"] == "pending":
            conn.execute(
                update(task)
                .where(
                    task.c.tenant_id == ctx.tenant,
                    task.c.id == tid,
                    task.c.state == "pending",
                )
                .values(state="cancelled")
            )
            invalidate_task_approvals(
                conn,
                ctx.tenant,
                tid,
                reason="agent_rejected" if verdict == "rejected" else "manual_followup",
            )
            message = (
                "已拒绝该建议并取消待审草稿。"
                if verdict == "rejected"
                else "已转为手动跟进并取消待审草稿。"
            )
        elif verdict in ("rejected", "manual"):
            message = "反馈已记录。"
        record_audit_ctx(
            ctx,
            conn,
            "task_feedback",
            resource=f"task:{tid}",
            detail=f"verdict={verdict} type={feedback_type or 'none'}",
        )
    return {"item": item, "message": message}


@router.get("/api/v1/workbench/metrics", response_model=WorkbenchMetricsResponse)
def workbench_metrics(ctx: RequestContext = Depends(get_ctx)):
    owner = None if ctx.role in ("admin", "manager") else ctx.owner
    return feedback_metrics(ctx.conn, ctx.tenant, owner)


@router.get("/api/v1/executions", response_model=ExecutionsResponse)
def executions(
    ctx: RequestContext = Depends(require_sales_member),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
):
    offset = (page - 1) * page_size
    total_exec = int(
        ctx.conn.execute(
            select(func.count())
            .select_from(
                execution.join(
                    task,
                    and_(task.c.id == execution.c.task_id, task.c.tenant_id == execution.c.tenant_id),
                ).join(
                    customer,
                    and_(customer.c.id == task.c.customer_id, customer.c.tenant_id == task.c.tenant_id),
                )
            )
            .where(execution.c.tenant_id == ctx.tenant, customer.c.owner == ctx.owner)
        ).scalar()
        or 0
    )
    exec_rows = (
        ctx.conn.execute(
            select(
                execution.c.task_id,
                execution.c.created,
                execution.c.version,
                execution.c.revision,
                execution.c.steps,
                customer.c.company,
                task.c.state,
            )
            .select_from(
                execution.join(
                    task,
                    and_(task.c.id == execution.c.task_id, task.c.tenant_id == execution.c.tenant_id),
                ).join(
                    customer,
                    and_(customer.c.id == task.c.customer_id, customer.c.tenant_id == task.c.tenant_id),
                )
            )
            .where(execution.c.tenant_id == ctx.tenant, customer.c.owner == ctx.owner)
            .order_by(execution.c.id.desc())
            .limit(page_size)
            .offset(offset)
        )
        .mappings()
        .all()
    )
    run_rows = (
        ctx.conn.execute(
            select(agent_run, customer.c.company)
            .select_from(
                agent_run.join(
                    task,
                    and_(task.c.id == agent_run.c.task_id, task.c.tenant_id == agent_run.c.tenant_id),
                ).join(
                    customer,
                    and_(customer.c.id == task.c.customer_id, customer.c.tenant_id == task.c.tenant_id),
                )
            )
            .where(agent_run.c.tenant_id == ctx.tenant, customer.c.owner == ctx.owner)
            .order_by(agent_run.c.id.desc())
            .limit(page_size)
            .offset(offset)
        )
        .mappings()
        .all()
    )
    serialized_exec = [
        {**serialize(dict(r), ctx.timezone), "steps": json.loads(r["steps"])} for r in exec_rows
    ]
    serialized_plans = [
        {**serialize(dict(r), ctx.timezone), "trace": json.loads(r["trace"])} for r in run_rows
    ]
    return {
        "rows": serialized_exec,
        "plans": serialized_plans,
        "pagination": pagination_meta(page=page, page_size=page_size, total=total_exec),
    }
