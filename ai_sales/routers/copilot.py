"""Bounded Sales Copilot endpoints: customer memory, draft review, and agent planning."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import and_, delete, insert, select
from sqlalchemy.engine import Connection
from starlette.datastructures import FormData

from ai_sales.core.context import (
    RequestContext,
    form_int,
    form_str,
    get_subscription,
    require_csrf,
    require_sales_member,
)
from ai_sales.core.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from ai_sales.core.time import utc_now
from ai_sales.db import set_rls_tenant
from ai_sales.db.tables import agent_run, client_memory, customer, member, task, workspace
from ai_sales.schemas import MemoryResponse, PlanResponse, ReviewResponse
from ai_sales.services.ai.copilot import (
    MODEL_ERRORS,
    context_for,
    model_plan,
    recall,
    research,
    write_question,
)
from ai_sales.services.ai.policy import INTENTS, TOOLS, choose_tools, decide, review_draft
from ai_sales.services.common import KINDS, owned_customer

router = APIRouter(prefix="/api/v1", tags=["Copilot"])


def _load_task(ctx: RequestContext, conn: Connection, tid: int, form: FormData) -> dict[str, Any]:
    row = (
        conn.execute(
            select(customer, task.c.version, task.c.subject, task.c.body)
            .select_from(
                task.join(
                    customer,
                    and_(customer.c.id == task.c.customer_id, customer.c.tenant_id == task.c.tenant_id),
                )
            )
            .where(
                customer.c.tenant_id == ctx.tenant,
                customer.c.owner == ctx.owner,
                task.c.id == tid,
                task.c.state == "pending",
                customer.c.blocked == 0,
            )
        )
        .mappings()
        .first()
    )
    if not row or ctx.role == "manager":
        raise NotFoundError()
    if not ctx.agent["enabled"] or row["version"] != form_int(form, "version"):
        raise ConflictError("任务已变化或岗位已暂停，请刷新")
    return dict(row)


def _recheck(ctx: RequestContext, conn: Connection, tid: int, form: FormData) -> dict[str, Any]:
    set_rls_tenant(conn, ctx.tenant)
    expected_epoch = (
        ctx.user["epoch"]
        if getattr(ctx.request.state, "api_token_auth", False) and ctx.user
        else ctx.request.session.get("epoch")
    )
    if (
        ctx.user
        and not conn.execute(
            select(member.c.id).where(
                member.c.id == ctx.user["id"],
                member.c.tenant_id == ctx.tenant,
                member.c.active == 1,
                member.c.epoch == expected_epoch,
            )
        ).first()
    ):
        raise ForbiddenError()
    if get_subscription(conn, ctx.tenant)["paused"]:
        raise ForbiddenError("企业服务已暂停")
    ws = (
        conn.execute(select(workspace.c.revision, workspace.c.enabled).where(workspace.c.id == ctx.tenant))
        .mappings()
        .first()
    )
    if not ws or not ws["enabled"] or ws["revision"] != ctx.agent["revision"]:
        raise ConflictError("企业配置已更新，请刷新后重新规划")
    return _load_task(ctx, conn, tid, form)


def _draft_issues(cust: dict[str, Any], form: FormData) -> list[str]:
    subject = form_str(form, "subject", default=cust["subject"], strip=False)
    body = form_str(form, "body", default=cust["body"], strip=False)
    if len(subject) + len(body) > 100_000:
        return ["草稿超过 10 万字，未执行自动检查，请精简后重试。"]
    return review_draft(subject, body)


@router.get("/memory/{cid}", response_model=MemoryResponse)
def memory_get(cid: int, ctx: RequestContext = Depends(require_sales_member)):
    owned_customer(ctx, cid)
    return {"items": recall(ctx.conn, ctx.tenant, cid, ctx.timezone)}


@router.post("/memory/{cid}", response_model=MemoryResponse)
def memory_post(
    cid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    owned_customer(ctx, cid)
    with ctx.write_tx() as conn:
        if form_str(form, "action", default="") == "forget":
            mid = form_int(form, "id")
            result = conn.execute(
                delete(client_memory).where(
                    client_memory.c.id == mid,
                    client_memory.c.tenant_id == ctx.tenant,
                    client_memory.c.customer_id == cid,
                )
            )
            if not result.rowcount:
                raise NotFoundError()
        else:
            kind = form_str(form, "kind")
            text_val = form_str(form, "content")
            if kind not in KINDS or not 0 < len(text_val) <= 300:
                raise BadRequestError("请填写 1 至 300 字的客户记忆")
            if len(recall(conn, ctx.tenant, cid, ctx.timezone)) >= 20:
                raise ConflictError("当前客户已保存 20 条记忆，请先移除失效内容")
            conn.execute(
                insert(client_memory).values(
                    tenant_id=ctx.tenant,
                    customer_id=cid,
                    kind=kind,
                    content=text_val,
                    created=utc_now(),
                )
            )
    return {"items": recall(ctx.conn, ctx.tenant, cid, ctx.timezone)}


@router.post("/tasks/{tid}/review", response_model=ReviewResponse)
def review_task(
    tid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    return {"issues": _draft_issues(_load_task(ctx, ctx.conn, tid, form), form)}


@router.post("/tasks/{tid}/plan", response_model=PlanResponse)
def run_agent(
    tid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    cust = _load_task(ctx, ctx.conn, tid, form)
    goal = form_str(form, "goal", default="auto")
    if goal != "auto" and goal not in INTENTS:
        raise BadRequestError("请选择有效的跟进目标")
    external = form_str(form, "model", default="") == "yes"
    alias = ctx.agent["model"]
    if external and (not alias or not ctx.user):
        raise BadRequestError("未配置外部模型")

    note = cust["note"][:2000]
    context = context_for(ctx.conn, ctx.tenant, int(cust["id"]), ctx.timezone)
    proposal: str | None = None
    requested = list(TOOLS)
    source = "本地规划"

    if external and not context["hold"]:
        try:
            proposal, requested = model_plan(ctx, alias, note, goal)
            source = alias
        except MODEL_ERRORS:
            source = "模型不可用或计划无效，已回退本地"
        cust = _recheck(ctx, ctx.conn, tid, form)
        context = context_for(ctx.conn, ctx.tenant, int(cust["id"]), ctx.timezone)

    tools = choose_tools(requested, goal if goal != "auto" else proposal, context, note)
    evidence = research(ctx.conn, ctx.tenant, cust, tools, context, ctx.timezone)
    decision = decide(note, goal, proposal, context, evidence, context["today"])
    intent = decision["intent"]
    label, question = INTENTS[intent]
    checks = decision["checks"]
    if not note.strip():
        checks.append("缺少本次沟通摘要，请先确认需求。")
    if (cust["due"] or "") < context["today"]:
        checks.append("跟进已逾期，核实是否已在线下联系。")

    if context["hold"]:
        question, writer = "", "暂缓联系"
    elif decision["focus"]:
        question, writer = decision["focus"], "本地专项问句"
    elif proposal and (intent == proposal or goal != "auto"):
        # Never send goals inferred solely from private evidence back to the provider.
        try:
            question = write_question(ctx, alias, note, intent)
            writer = "模型撰写"
        except MODEL_ERRORS:
            writer = "本地撰写"
            source += " · 撰写未通过，使用本地问句"
    else:
        writer = "本地撰写"

    issues = _draft_issues(cust, form)
    trace = [
        "规划 · " + (INTENTS[proposal][0] if proposal else "本地规则"),
        f"客户研究 · 读取 {len(context['memory'])} 条记忆",
    ]
    trace += [("工具 · " if t in requested else "本地补查 · ") + TOOLS[t] for t in tools]
    trace += ["目标 · " + label, writer, f"复核 · {len(checks) + len(issues)} 项提醒", "等待销售确认"]

    with ctx.write_tx() as conn:
        cust = _recheck(ctx, conn, tid, form)
        if context_for(conn, ctx.tenant, int(cust["id"]), ctx.timezone) != context:
            raise ConflictError("跟进资料已变化，请重新规划")
        conn.execute(
            insert(agent_run).values(
                tenant_id=ctx.tenant,
                task_id=tid,
                version=cust["version"],
                created=utc_now(),
                source=source,
                intent=label,
                trace=json.dumps(trace, ensure_ascii=False),
            )
        )

    return {
        "goal": label,
        "suggestion": question,
        "actions": decision["actions"],
        "checks": checks,
        "source": source,
        "memory": context["memory"],
        "evidence": evidence,
        "trace": trace,
        "reasons": decision["reasons"],
        "hold": context["hold"],
        "writer": writer,
        "issues": issues,
        "requested": requested,
    }
