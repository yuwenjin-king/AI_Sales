"""Sales profile, AI strategy advice, deal pipeline/funnel, and internal subscription billing."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

import requests
from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, case, exists, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import FormData

from ai_sales.core.context import (
    RequestContext,
    form_int,
    form_str,
    get_ctx,
    get_subscription,
    require_admin_or_operator,
    require_csrf,
    require_operator,
    require_sales_member,
)
from ai_sales.core.errors import BadRequestError, ConflictError, NotFoundError
from ai_sales.core.responses import pagination_meta, present, redirect_or_json
from ai_sales.core.session import flash
from ai_sales.core.time import local_now, today_iso, utc_now
from ai_sales.db import upsert
from ai_sales.db.tables import (
    bill,
    customer,
    deal,
    insight,
    member,
    milestone,
    portrait,
    subscription,
    task,
    workspace,
)
from ai_sales.services.ai.assistant import analyse, sales_advice
from ai_sales.services.audit import record_audit_ctx
from ai_sales.services.common import ACTIONS, STAGES, invalidate_customer_contacts, owned_customer
from ai_sales.services.integrations import dispatch_event

router = APIRouter(tags=["Sales & Billing"])

_MONEY_RE = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,2})?")


def _parse_money(form: FormData, key: str) -> int:
    raw = form_str(form, key, default="")
    if not _MONEY_RE.fullmatch(raw):
        raise BadRequestError("金额必须为非负数字，最多两位小数")
    return int(Decimal(raw) * 100)


def _parse_field(form: FormData, key: str, limit: int, *, required: bool = False) -> str:
    value = form_str(form, key, default="")
    if (required and not value) or len(value) > limit:
        raise BadRequestError("请检查必填项和文本长度")
    return value


def _render_profile(ctx: RequestContext, cid: int, *, with_advice: bool = False):
    cust = owned_customer(ctx, cid)
    info = (
        ctx.conn.execute(
            select(portrait).where(portrait.c.tenant_id == ctx.tenant, portrait.c.customer_id == cid)
        )
        .mappings()
        .first()
    )
    deals_rows = (
        ctx.conn.execute(
            select(deal)
            .where(deal.c.tenant_id == ctx.tenant, deal.c.customer_id == cid)
            .order_by(deal.c.id.desc())
        )
        .mappings()
        .all()
    )
    history = (
        ctx.conn.execute(
            select(milestone, deal.c.title)
            .select_from(milestone.join(deal, deal.c.id == milestone.c.deal_id))
            .where(deal.c.tenant_id == ctx.tenant, deal.c.customer_id == cid)
            .order_by(milestone.c.id.desc())
        )
        .mappings()
        .all()
    )
    ins = (
        ctx.conn.execute(
            select(insight, task.c.id.label("tid"))
            .select_from(task.join(insight, insight.c.task_id == task.c.id))
            .where(task.c.tenant_id == ctx.tenant, task.c.customer_id == cid, task.c.state == "pending")
        )
        .mappings()
        .first()
    )
    latest = deals_rows[0] if deals_rows else None
    tips: list[str] = []
    today = today_iso(ctx.timezone)
    if cust["blocked"]:
        tips.append("客户已拒收，请勿联系。")
    elif latest and latest["stage"] >= 4:
        tips.append(ACTIONS[latest["stage"]])
    else:
        if latest and latest["expected"] < today:
            tips.append("预计签约日已过，先核实项目是否继续，再更新日期。")
        if info and info["obstacle"]:
            tips.append("优先解决已记录的阻碍：" + info["obstacle"])
        if latest:
            tips.append(ACTIONS[latest["stage"]])
        if not info or not info["needs"]:
            tips.append("补充客户的核心需求与成功标准。")
        if (cust["due"] or "") <= today:
            tips.append("跟进已到期，请核对工作台待办。")

    advice_text = None
    if with_advice:
        if (
            cust["blocked"]
            or not ctx.agent["enabled"]
            or not ctx.agent["model"]
            or (latest and latest["stage"] >= 4)
        ):
            raise ConflictError("当前客户或模型不可用")
        try:
            advice_text = sales_advice(
                ctx,
                ctx.agent["model"],
                cust["note"],
                STAGES[latest["stage"]] if latest else "未建商机",
            )
        except (ValueError, TypeError, KeyError, IndexError, requests.RequestException):
            flash(ctx.request, "模型暂不可用，请参考本地建议。")

    return present(
        ctx,
        "profile.html",
        advice=advice_text,
        c=cust,
        info=info or {},
        latest=latest,
        history=history,
        tips=tips,
        stages=STAGES,
        insight=ins,
        topic=analyse(cust["note"])[0],
    )


@router.get("/profile/{cid}", include_in_schema=False)
@router.get("/api/v1/profile/{cid}")
def profile_get(cid: int, ctx: RequestContext = Depends(require_sales_member)):
    return _render_profile(ctx, cid, with_advice=False)


@router.post("/profile/{cid}", include_in_schema=False)
@router.post("/api/v1/profile/{cid}")
def profile_post(
    cid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    owned_customer(ctx, cid)
    values = {
        k: _parse_field(form, k, limit)
        for k, limit in [("industry", 50), ("scale", 50), ("needs", 500), ("obstacle", 300)]
    }
    with ctx.write_tx() as conn:
        conn.execute(
            upsert(
                conn,
                portrait,
                {"tenant_id": ctx.tenant, "customer_id": cid, **values},
                index_elements=["customer_id"],
                update_cols=["tenant_id", "industry", "scale", "needs", "obstacle"],
            )
        )
    flash(ctx.request, "客户画像已保存，仅作内部参考。")
    return redirect_or_json(ctx, f"/profile/{cid}")


@router.post("/profile/{cid}/advice", include_in_schema=False)
@router.post("/api/v1/profile/{cid}/advice")
def profile_advice(
    cid: int,
    ctx: RequestContext = Depends(require_sales_member),
    _form: FormData = Depends(require_csrf),
):
    return _render_profile(ctx, cid, with_advice=True)


@router.post("/deals", include_in_schema=False)
@router.post("/api/v1/deals")
def save_deal(
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    cid = form_int(form, "customer_id")
    cust = owned_customer(ctx, cid)
    ident = form_int(form, "id")
    amount = _parse_money(form, "amount")
    try:
        expected = date.fromisoformat(form_str(form, "expected")).isoformat()
    except ValueError as exc:
        raise BadRequestError() from exc

    stamp = utc_now()
    with ctx.write_tx() as conn:
        if "id" not in form:
            if cust["blocked"]:
                raise ConflictError("已禁联客户不能新建商机")
            title = _parse_field(form, "title", 80, required=True)
            stage = 0
            try:
                ident = int(
                    conn.execute(
                        insert(deal)
                        .values(
                            tenant_id=ctx.tenant,
                            customer_id=cid,
                            title=title,
                            cents=amount,
                            expected=expected,
                            created=stamp,
                        )
                        .returning(deal.c.id)
                    ).scalar_one()
                )
            except IntegrityError as exc:
                raise ConflictError("已有进行中的商机") from exc
        else:
            row = (
                conn.execute(
                    select(deal).where(
                        deal.c.id == ident,
                        deal.c.tenant_id == ctx.tenant,
                        deal.c.customer_id == cid,
                    )
                )
                .mappings()
                .first()
            )
            if not row:
                raise NotFoundError()
            stage = form_int(form, "stage") or 0
            if row["version"] != form_int(form, "version") or row["stage"] >= 4:
                raise ConflictError("商机已变更，请刷新后检查")
            if stage not in (row["stage"], row["stage"] + 1, 5):
                raise BadRequestError("请按顺序推进或标记输单")
            conn.execute(
                update(deal)
                .where(deal.c.id == ident)
                .values(stage=stage, cents=amount, expected=expected, version=deal.c.version + 1)
            )
        note = _parse_field(form, "note", 300, required=stage == 5)
        conn.execute(
            insert(milestone).values(
                deal_id=ident,
                stage=stage,
                cents=amount,
                expected=expected,
                actor=ctx.owner,
                stamp=stamp,
                note=note,
            )
        )
        invalidate_customer_contacts(conn, ctx.tenant, int(cid))  # type: ignore[arg-type]

    dispatch_event(
        ctx.app.state.engine,
        ctx.app.state.master_keys,
        ctx.tenant,
        "deal.updated",
        {"deal_id": ident, "customer_id": cid, "stage": stage, "cents": amount},
    )
    flash(
        ctx.request,
        "商机已结单，停止常规跟进。"
        if stage >= 4
        else "商机已保存。旧待审和排队邮件已撤销，请重新扫描到期客户。",
    )
    return redirect_or_json(ctx, f"/profile/{cid}")


@router.get("/deals", include_in_schema=False)
@router.get("/api/v1/deals")
def deals_funnel(
    ctx: RequestContext = Depends(get_ctx),
    stage: str = Query(default="all"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
):
    if stage not in ("all", "active", "late", "0", "1", "2", "3", "4", "5"):
        raise BadRequestError()

    reached_subq = (
        select(func.max(milestone.c.stage))
        .where(milestone.c.deal_id == deal.c.id, milestone.c.stage < 5)
        .correlate(deal)
        .scalar_subquery()
    )
    stmt = (
        select(
            deal,
            customer.c.company,
            customer.c.owner,
            func.coalesce(member.c.name, customer.c.owner).label("person"),
            reached_subq.label("reached"),
        )
        .select_from(
            deal.join(
                customer,
                and_(customer.c.id == deal.c.customer_id, customer.c.tenant_id == deal.c.tenant_id),
            ).outerjoin(
                member,
                and_(member.c.email == customer.c.owner, member.c.tenant_id == customer.c.tenant_id),
            )
        )
        .where(deal.c.tenant_id == ctx.tenant)
    )
    if ctx.role == "manager":
        stmt = stmt.where(member.c.team == ctx.user["team"])  # type: ignore[index]
    elif ctx.role != "admin":
        stmt = stmt.where(customer.c.owner == ctx.owner)

    stmt = stmt.order_by(case((deal.c.stage >= 4, 1), else_=0), deal.c.expected, deal.c.id)
    rows = ctx.conn.execute(stmt).mappings().all()

    today = today_iso(ctx.timezone)
    active = [r for r in rows if r["stage"] < 4]
    late = [r for r in active if r["expected"] < today]
    visible = {"all": rows, "active": active, "late": late}.get(
        stage, [r for r in rows if str(r["stage"]) == stage]
    )
    total_visible = len(visible)
    offset = (page - 1) * page_size
    paged_visible = visible[offset : offset + page_size]

    counts = [sum((r["reached"] or 0) >= i for r in rows) for i in range(5)]
    closed = len(rows) - len(active)

    eligible_customers: Sequence[Any] = []
    if ctx.role != "manager":
        open_deal = exists(select(deal.c.id).where(deal.c.customer_id == customer.c.id, deal.c.stage < 4))
        eligible_customers = (
            ctx.conn.execute(
                select(customer.c.id, customer.c.company)
                .where(
                    customer.c.tenant_id == ctx.tenant,
                    customer.c.owner == ctx.owner,
                    customer.c.blocked == 0,
                    ~open_deal,
                )
                .order_by(customer.c.company)
            )
            .mappings()
            .all()
        )

    return present(
        ctx,
        "deals.html",
        rows=paged_visible,
        active=active,
        late=late,
        stages=STAGES,
        counts=counts,
        closed=closed,
        selected=stage,
        today=today,
        won=sum(r["cents"] for r in rows if r["stage"] == 4),
        customers=eligible_customers,
        pagination=pagination_meta(page=page, page_size=page_size, total=total_visible),
    )


@router.get("/billing", include_in_schema=False)
@router.get("/api/v1/billing")
def billing_get(
    ctx: RequestContext = Depends(require_admin_or_operator),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
):
    month = local_now(ctx.timezone).strftime("%Y-%m")
    offset = (page - 1) * page_size

    def _query():
        bill_stmt = (
            select(bill, workspace.c.name)
            .select_from(bill.join(workspace, workspace.c.id == bill.c.tenant_id))
            .order_by(bill.c.id.desc())
        )
        if not ctx.operator:
            bill_stmt = bill_stmt.where(bill.c.tenant_id == ctx.tenant)
        all_bills = ctx.conn.execute(bill_stmt).mappings().all()

        totals = {
            s: sum(r["price"] * r["seats"] for r in all_bills if r["state"] == s and r["period"] == month)
            for s in ("open", "paid")
        }
        targets: Sequence[Any] = []
        if ctx.operator:
            has_bill = exists(
                select(bill.c.id).where(
                    bill.c.tenant_id == workspace.c.id,
                    bill.c.period == month,
                    bill.c.state != "void",
                )
            )
            targets = (
                ctx.conn.execute(
                    select(
                        workspace.c.name,
                        workspace.c.id,
                        func.coalesce(subscription.c.plan, "试用版").label("plan"),
                        func.coalesce(subscription.c.seats, 10).label("seats"),
                    )
                    .select_from(
                        workspace.outerjoin(subscription, subscription.c.tenant_id == workspace.c.id)
                    )
                    .where(workspace.c.id > 2, workspace.c.id != ctx.tenant, ~has_bill)
                )
                .mappings()
                .all()
            )
        return all_bills, totals, targets

    if ctx.operator:
        with ctx.bypass_rls_read():
            all_bills, totals, targets = _query()
    else:
        all_bills, totals, targets = _query()

    return present(
        ctx,
        "billing.html",
        month=month,
        bills=all_bills[offset : offset + page_size],
        targets=targets,
        totals=totals,
        pagination=pagination_meta(page=page, page_size=page_size, total=len(all_bills)),
    )


@router.post("/billing", include_in_schema=False)
@router.post("/api/v1/billing")
def billing_post(
    ctx: RequestContext = Depends(require_operator),
    form: FormData = Depends(require_csrf),
):
    month = local_now(ctx.timezone).strftime("%Y-%m")
    stamp = utc_now()
    action = form_str(form, "action")
    with ctx.global_tx() as conn:
        if action == "issue":
            target_tenant = form_int(form, "tenant")
            if (
                not target_tenant
                or target_tenant <= 2
                or target_tenant == ctx.tenant
                or not conn.execute(select(workspace.c.id).where(workspace.c.id == target_tenant)).first()
            ):
                raise BadRequestError()
            plan = get_subscription(conn, target_tenant)
            price = _parse_money(form, "price")
            if (
                plan["seats"] != form_int(form, "seats")
                or plan["plan"] != form_str(form, "plan")
                or form_str(form, "period") != month
            ):
                raise ConflictError("套餐、席位或账期已变化，请刷新后重试")
            try:
                conn.execute(
                    insert(bill).values(
                        tenant_id=target_tenant,
                        period=month,
                        plan=plan["plan"],
                        seats=plan["seats"],
                        price=price,
                        state="open",
                        issued=stamp,
                        issuer=ctx.user["id"],  # type: ignore[index]
                    )
                )
                record_audit_ctx(
                    ctx,
                    conn,
                    "bill_issue",
                    resource=f"workspace:{target_tenant}",
                    detail=f"period={month} seats={plan['seats']} price={price}",
                    tenant_id=target_tenant,
                )
            except IntegrityError as exc:
                raise ConflictError("该企业本月已有有效账单") from exc
        elif action in ("paid", "void"):
            memo = _parse_field(form, "memo", 120, required=True)
            bid = form_int(form, "id")
            result = conn.execute(
                update(bill)
                .where(bill.c.id == bid, bill.c.state == "open", bill.c.tenant_id != ctx.tenant)
                .values(state=action, memo=memo, updated=stamp, operator_id=ctx.user["id"])  # type: ignore[index]
                .returning(bill.c.tenant_id)
            ).scalar()
            if result is None:
                raise ConflictError("该账单不可变更")
            record_audit_ctx(
                ctx,
                conn,
                f"bill_{action}",
                resource=f"bill:{bid}",
                detail=memo,
                tenant_id=int(result),
            )
        else:
            raise BadRequestError()
    flash(ctx.request, "已更新内部账单，没有执行扣款。")
    return redirect_or_json(ctx, "/billing")
