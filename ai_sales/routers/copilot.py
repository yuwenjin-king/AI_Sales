"""Bounded Sales Copilot endpoints: customer memory, draft review, and agent planning."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, delete, insert, select, update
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
from ai_sales.core.responses import pagination_meta, serialize
from ai_sales.core.time import utc_now
from ai_sales.db import set_rls_tenant
from ai_sales.db.tables import agent_feedback, agent_run, client_memory, customer, member, task, workspace
from ai_sales.schemas import (
    BatchPlanResponse,
    MemoryResponse,
    MessageResponse,
    PlanResponse,
    PriorityQueueResponse,
    ReviewResponse,
)
from ai_sales.services.ai.copilot import (
    MODEL_ERRORS,
    context_for,
    knowledge_evidence,
    model_plan,
    recall,
    research,
    write_question,
)
from ai_sales.services.ai.eligibility import evaluate_customer_eligibility
from ai_sales.services.ai.followup import memory_candidates, memory_key
from ai_sales.services.ai.policy import INTENTS, TOOLS, choose_tools, decide, review_draft
from ai_sales.services.ai.priority import build_priority_queue
from ai_sales.services.audit import record_audit_ctx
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
    elig = evaluate_customer_eligibility(
        conn,
        ctx.tenant,
        int(row["id"]),
        ctx.timezone,
        contact_row={"email": row["email"], "blocked": row["blocked"]},
    )
    if elig["unsubscribed"]:
        raise ConflictError("客户已退订或标记拒收，停止生成外联建议")
    if elig["deal_closed"]:
        raise ConflictError("客户商机已结单，停止生成外联建议")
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
    with ctx.write_tx() as conn:
        cust = owned_customer(ctx, cid)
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
            if cust["blocked"]:
                raise ConflictError("已禁联客户不能添加记忆")
            existing = recall(conn, ctx.tenant, cid, ctx.timezone)
            if any(memory_key(m["content"]) == memory_key(text_val) for m in existing):
                raise ConflictError("已保存相同内容，请刷新客户记忆")
            if len(existing) >= 20:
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
        record_audit_ctx(
            ctx,
            conn,
            "memory_forget" if form.get("action") == "forget" else "memory_save",
            resource=f"customer:{cid}",
        )
    return {"items": recall(ctx.conn, ctx.tenant, cid, ctx.timezone)}


@router.post("/tasks/{tid}/defer", response_model=MessageResponse)
def defer_followup(
    tid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    if not ctx.user or getattr(ctx.request.state, "api_token_auth", False):
        raise ForbiddenError("请由销售本人在工作台确认改期")
    if form_str(form, "confirm", default="") != "yes":
        raise BadRequestError("请确认改期")
    try:
        due = date.fromisoformat(form_str(form, "due")).isoformat()
    except ValueError as exc:
        raise BadRequestError("请选择有效复查日期") from exc
    with ctx.write_tx() as conn:
        cust = _recheck(ctx, conn, tid, form)
        cid = int(cust["id"])
        context = context_for(conn, ctx.tenant, cid, ctx.timezone)
        reply = context["reply"]
        if not context["review_on"] or not reply or reply["id"] != form_int(form, "feedback_id"):
            raise ConflictError("客户反馈或联系状态已变化，请重新规划")
        if due <= context["today"]:
            raise BadRequestError("复查日期必须晚于今天")
        changed = conn.execute(
            update(task)
            .where(
                task.c.tenant_id == ctx.tenant,
                task.c.id == tid,
                task.c.version == cust["version"],
                task.c.state == "pending",
            )
            .values(state="cancelled", version=task.c.version + 1)
        )
        if not changed.rowcount:
            raise ConflictError()
        updated = conn.execute(
            update(customer)
            .where(
                customer.c.tenant_id == ctx.tenant,
                customer.c.id == cid,
                customer.c.owner == ctx.owner,
                customer.c.blocked == 0,
            )
            .values(due=due)
        )
        if not updated.rowcount:
            raise ConflictError()
        conn.execute(
            update(agent_feedback)
            .where(
                agent_feedback.c.tenant_id == ctx.tenant,
                agent_feedback.c.customer_id == cid,
                agent_feedback.c.id == reply["id"],
            )
            .values(review_on=due)
        )
        record_audit_ctx(
            ctx,
            conn,
            "followup_defer",
            resource=f"task:{tid}",
            detail=f"feedback={reply['id']} due={due} previous_due={cust['due']}",
        )
    return {"message": f"已改至 {due} 复查。到期扫描后将生成新的待审草稿。"}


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

    prompt_version = str(ctx.agent.get("prompt_version") or "v1")
    if external and not context["hold"]:
        try:
            proposal, requested = model_plan(ctx, alias, note, goal, prompt_version=prompt_version)
            source = alias
        except MODEL_ERRORS:
            source = "模型不可用或计划无效，已回退本地"
        cust = _recheck(ctx, ctx.conn, tid, form)
        context = context_for(ctx.conn, ctx.tenant, int(cust["id"]), ctx.timezone)

    tools = choose_tools(requested, goal if goal != "auto" else proposal, context, note)
    evidence = research(ctx.conn, ctx.tenant, cust, tools, context, ctx.timezone)
    knowledge = knowledge_evidence(evidence)
    conflicts = knowledge["conflicts"]
    decision = decide(
        note,
        goal,
        proposal,
        context,
        {**evidence, "conflicts": conflicts},
        context["today"],
    )
    intent = decision["intent"]
    label, question = INTENTS[intent]
    checks = decision["checks"]
    if not note.strip():
        checks.append("缺少本次沟通摘要，请先确认需求。")
    if (cust["due"] or "") < context["today"]:
        checks.append("跟进已逾期，核实是否已在线下联系。")

    if context["hold"]:
        question, writer = "", "暂缓联系"
    elif context["unsubscribed"]:
        question, writer = "", "停止外联"
    elif decision["focus"]:
        question, writer = decision["focus"], "本地专项问句"
    elif proposal and (intent == proposal or goal != "auto"):
        # Never send goals inferred solely from private evidence back to the provider.
        try:
            question = write_question(ctx, alias, note, intent, prompt_version=prompt_version)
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
    if context["reply"]:
        trace.append("本地补查 · 客户反馈")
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
        if proposal is not None or writer == "模型撰写":
            conn.execute(
                update(task)
                .where(task.c.tenant_id == ctx.tenant, task.c.id == tid)
                .values(model_assisted=1)
            )

    hold = context["hold"] or ("客户已退订或标记拒收，停止外联建议。" if context["unsubscribed"] else "")
    return {
        "goal": label,
        "suggestion": question,
        "actions": decision["actions"],
        "checks": checks,
        "source": source,
        "memory": context["memory"],
        "reply": context["reply"],
        "review_on": context["review_on"],
        "memory_candidates": memory_candidates(note, context["memory"]),
        "evidence": evidence,
        "trace": trace,
        "reasons": decision["reasons"],
        "hold": hold,
        "writer": writer,
        "issues": issues,
        "requested": requested,
        "missing_fields": decision["missing_fields"],
        "risks": decision["risks"],
        "suggested_at": decision["suggested_at"],
        "conflicts": conflicts,
        "evidence_cards": knowledge["evidence_cards"],
        "source_coverage": knowledge["source_coverage"],
        "unsubscribed": context["unsubscribed"],
        "prompt_version": prompt_version,
        "draft": {
            "subject": str(cust["subject"]),
            "body": str(cust["body"]),
            "version": int(cust["version"]),
        },
    }


@router.get("/priority-queue", response_model=PriorityQueueResponse)
def priority_queue(
    ctx: RequestContext = Depends(require_sales_member),
    bucket: str = Query(default="all", pattern="^(all|priority|normal|hold)$"),
    q: str = Query(default="", max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    include_body: bool = Query(default=True),
):
    """Read-only, deterministic, DB-paginated local priority queue (T03 / R06)."""
    queue = build_priority_queue(
        ctx.conn,
        ctx.tenant,
        ctx.owner,
        ctx.timezone,
        q=q,
        bucket=bucket,
        page=page,
        page_size=page_size,
        include_body=include_body,
    )
    return serialize(
        {
            "today": queue["today"],
            "timezone": queue["timezone"],
            "bucket": queue["bucket"],
            "counts": queue["counts"],
            "items": queue["items"],
            "pagination": pagination_meta(
                page=page, page_size=page_size, total=int(queue["total_selected"])
            ),
            "deferred_customers": queue["deferred_customers"],
        }
    )


@router.get("/tasks/{tid}")
def get_task_detail(
    tid: int,
    ctx: RequestContext = Depends(require_sales_member),
):
    """Load a single owned task's full draft body & metadata on demand (R06)."""
    row = (
        ctx.conn.execute(
            select(
                task.c.id,
                task.c.version,
                task.c.state,
                task.c.subject,
                task.c.body,
                customer.c.id.label("cid"),
                customer.c.company,
                customer.c.contact,
                customer.c.email,
                customer.c.due,
                customer.c.note,
            )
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
            )
        )
        .mappings()
        .first()
    )
    if not row:
        raise NotFoundError()
    return serialize({"task": dict(row)})


def _parse_batch_task_ids(form: FormData) -> list[int]:
    raw_values: list[str] = []
    for item in form.getlist("task_ids"):
        if isinstance(item, str):
            raw_values.extend(part.strip() for part in item.split(",") if part.strip())
    if not raw_values:
        single = form_str(form, "task_ids", default="")
        if single:
            raw_values.extend(part.strip() for part in single.split(",") if part.strip())
    if not raw_values:
        raise BadRequestError("请选择至少 1 条待办任务进行批量预览")
    seen: set[int] = set()
    parsed: list[int] = []
    for raw in raw_values:
        try:
            tid = int(raw)
        except ValueError as exc:
            raise BadRequestError("任务编号格式无效") from exc
        if tid <= 0:
            raise BadRequestError("任务编号必须为正整数")
        if tid not in seen:
            seen.add(tid)
            parsed.append(tid)
    if len(parsed) > 20:
        raise BadRequestError("单次批量预览最多支持 20 条任务")
    return parsed


@router.post("/tasks/batch-plan", response_model=BatchPlanResponse)
def batch_local_plan(
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    """Strictly read-only local batch planning preview (max 20 tasks, T04).

    Never invokes external LLMs, never modifies drafts/due dates/approvals, and
    never enqueues outbound emails.
    """
    if not ctx.agent["enabled"]:
        raise ConflictError("岗位已暂停，无法执行批量规划预览")
    task_ids = _parse_batch_task_ids(form)

    rows = (
        ctx.conn.execute(
            select(customer, task.c.id.label("tid"), task.c.version, task.c.subject, task.c.body)
            .select_from(
                task.join(
                    customer,
                    and_(customer.c.id == task.c.customer_id, customer.c.tenant_id == task.c.tenant_id),
                )
            )
            .where(
                customer.c.tenant_id == ctx.tenant,
                customer.c.owner == ctx.owner,
                task.c.state == "pending",
                task.c.id.in_(task_ids),
            )
        )
        .mappings()
        .all()
    )
    by_tid = {int(r["tid"]): dict(r) for r in rows}

    results: list[dict[str, Any]] = []
    for tid in task_ids:
        cust = by_tid.get(tid)
        if not cust:
            results.append(
                {
                    "task_id": tid,
                    "ok": False,
                    "error": "任务不存在、无权限或非待审批状态",
                }
            )
            continue

        cid = int(cust["id"])
        context = context_for(ctx.conn, ctx.tenant, cid, ctx.timezone)
        elig = context["eligibility"]
        if elig["status"] == "excluded":
            results.append(
                {
                    "task_id": tid,
                    "customer_id": cid,
                    "company": cust["company"],
                    "contact": cust["contact"],
                    "ok": False,
                    "eligibility_status": elig["status"],
                    "eligibility_code": elig["code"],
                    "error": elig["reason"],
                }
            )
            continue

        note = str(cust["note"] or "")[:2000]
        tools = choose_tools(list(TOOLS), None, context, note)
        evidence = research(ctx.conn, ctx.tenant, cust, tools, context, ctx.timezone)
        knowledge = knowledge_evidence(evidence)
        decision = decide(
            note,
            "auto",
            None,
            context,
            {**evidence, "conflicts": knowledge["conflicts"]},
            context["today"],
        )
        intent = decision["intent"]
        label, question = INTENTS[intent]
        checks = list(decision["checks"])
        if not note.strip():
            checks.append("缺少本次沟通摘要，请先确认需求。")
        if (cust["due"] or "") < context["today"]:
            checks.append("跟进已逾期，核实是否已在线下联系。")

        if context["hold"]:
            suggestion = ""
            writer = "暂缓联系"
        elif decision["focus"]:
            suggestion = decision["focus"]
            writer = "本地专项问句"
        else:
            suggestion = question
            writer = "本地撰写"

        issues = review_draft(str(cust["subject"] or ""), str(cust["body"] or ""))
        results.append(
            {
                "task_id": tid,
                "customer_id": cid,
                "version": int(cust["version"]),
                "company": cust["company"],
                "contact": cust["contact"],
                "due": cust["due"],
                "ok": True,
                "eligibility_status": elig["status"],
                "eligibility_code": elig["code"],
                "goal": label,
                "suggestion": suggestion,
                "writer": writer,
                "hold": context["hold"],
                "review_on": context["review_on"],
                "checks": checks,
                "issues": issues,
                "reasons": decision["reasons"],
                "missing_fields": decision["missing_fields"],
                "risks": decision["risks"],
                "suggested_at": decision["suggested_at"],
                "source": "本地批量预览",
            }
        )

    return {
        "count": len(results),
        "max_batch": 20,
        "results": results,
    }
