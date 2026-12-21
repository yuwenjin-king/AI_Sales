"""Digital employees, specialists, workflows, knowledge base, outbox, dashboard, builder, and platform ops."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

import requests
from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, case, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import FormData

from ai_sales.core.context import (
    RequestContext,
    form_bool,
    form_int,
    form_str,
    get_ctx,
    get_subscription,
    require_admin_or_operator,
    require_csrf,
    require_operator,
    require_roles,
    require_sales_member,
)
from ai_sales.core.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from ai_sales.core.responses import pagination_meta, present, redirect_or_json, serialize
from ai_sales.core.session import flash
from ai_sales.core.time import (
    day_bounds_utc,
    format_local,
    local_now,
    today_iso,
    tz_for,
    utc_now,
    valid_timezone,
)
from ai_sales.db import upsert
from ai_sales.db.tables import (
    agent_feedback,
    article,
    assignment,
    branch_rule,
    citation,
    customer,
    deal,
    delivery,
    flow,
    insight,
    member,
    message,
    operation,
    pipeline,
    run,
    specialist,
    subscription,
    task,
    workspace,
)
from ai_sales.schemas import ProgramResponse
from ai_sales.services.ai.assistant import generate
from ai_sales.services.ai.followup import REVIEW_DAYS
from ai_sales.services.ai.gateway import models
from ai_sales.services.ai.priority import priority_sql_expressions
from ai_sales.services.audit import record_audit_ctx
from ai_sales.services.common import (
    CONDITIONS,
    NODES,
    cite,
    invalidate_task_approvals,
    invalidate_workspace,
)
from ai_sales.services.delivery import finish
from ai_sales.services.monitoring import collect_monitoring_status
from ai_sales.services.outbound import (
    current_daily_usage,
    get_outbound_policy,
    get_pilot_authorization,
    is_global_outbound_paused,
    save_outbound_policy,
    set_global_outbound_pause,
    set_pilot_authorization,
)
from ai_sales.services.workbench import capture_snapshot, rollback_agent_config
from ai_sales.services.workflow import (
    assemble,
    branch,
    get_pipeline,
    parse_nodes,
    plan,
    preview,
    record,
    simulate,
    validate_branch,
)

router = APIRouter(tags=["Workflow & Operations"])

_TIME_RE = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
_PROMPT_VERSION_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")


# --- Digital employee & specialists ------------------------------------------


@router.get("/agent", include_in_schema=False)
@router.get("/api/v1/agent")
def agent_get(ctx: RequestContext = Depends(get_ctx)):
    available = models(ctx) if ctx.user else []
    staff = (
        ctx.conn.execute(
            select(specialist, func.count(task.c.id).label("pending"))
            .select_from(
                specialist.outerjoin(assignment, assignment.c.specialist_id == specialist.c.id).outerjoin(
                    task,
                    and_(task.c.id == assignment.c.task_id, task.c.state == "pending"),
                )
            )
            .where(specialist.c.tenant_id == ctx.tenant)
            .group_by(specialist.c.id)
            .order_by(func.length(specialist.c.keyword).desc(), specialist.c.id.asc())
        )
        .mappings()
        .all()
    )
    return present(ctx, "agent.html", models=available, staff=staff)


@router.post("/agent", include_in_schema=False)
@router.post("/api/v1/agent")
def agent_post(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    available = models(ctx) if ctx.user else []
    name = form_str(form, "agent")
    tone = form_str(form, "tone")
    model = form_str(form, "model", default="", strip=False)
    prompt_version = form_str(
        form, "prompt_version", default=str(ctx.agent.get("prompt_version") or "v1")
    )
    tz_val = form_str(form, "timezone", default=ctx.timezone)
    if (
        not 0 < len(name) <= 40
        or tone not in ("专业", "亲切")
        or model not in ["", *available]
        or not _PROMPT_VERSION_RE.fullmatch(prompt_version)
        or not valid_timezone(tz_val)
    ):
        raise BadRequestError()

    previous_model = str(ctx.agent.get("previous_model") or "")
    previous_prompt = str(ctx.agent.get("previous_prompt_version") or "")
    if model != str(ctx.agent.get("model") or ""):
        previous_model = str(ctx.agent.get("model") or "")
    if prompt_version != str(ctx.agent.get("prompt_version") or "v1"):
        previous_prompt = str(ctx.agent.get("prompt_version") or "v1")

    with ctx.write_tx() as conn:
        conn.execute(
            update(workspace)
            .where(workspace.c.id == ctx.tenant)
            .values(
                agent=name,
                tone=tone,
                model=model,
                prompt_version=prompt_version,
                previous_model=previous_model,
                previous_prompt_version=previous_prompt,
                enabled=int(form_bool(form, "enabled")),
                timezone=tz_val,
                revision=workspace.c.revision + 1,
            )
        )
        conn.execute(
            update(task)
            .where(task.c.tenant_id == ctx.tenant, task.c.state == "pending")
            .values(version=task.c.version + 1)
        )
        record_audit_ctx(
            ctx,
            conn,
            "agent_update",
            resource=f"workspace:{ctx.tenant}",
            detail=(
                f"enabled={int(form_bool(form, 'enabled'))} model={model or 'local'} "
                f"prompt={prompt_version} tz={tz_val}"
            ),
        )
    flash(ctx.request, "设置已更新。已有草稿保留，重新生成后应用新配置。")
    return redirect_or_json(ctx, "/agent")


@router.post("/agent/rollback", include_in_schema=False)
@router.post("/api/v1/agent/rollback")
def agent_rollback(
    ctx: RequestContext = Depends(require_roles("admin")),
    _form: FormData = Depends(require_csrf),
):
    with ctx.write_tx() as conn:
        result = rollback_agent_config(conn, ctx.tenant)
        invalidate_workspace(conn, ctx.tenant)
        after = result["after"]
        record_audit_ctx(
            ctx,
            conn,
            "agent_rollback",
            resource=f"workspace:{ctx.tenant}",
            detail=(
                f"model={after['model'] or 'local'} prompt={after['prompt_version']} "
                f"previous_model={after['previous_model'] or 'local'}"
            ),
        )
    flash(ctx.request, "已回退到上一版模型与提示词配置，待审草稿已重置版本。")
    return redirect_or_json(ctx, "/agent")


@router.post("/specialists", include_in_schema=False)
@router.post("/api/v1/specialists")
def specialists_post(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    try:
        with ctx.write_tx() as conn:
            if "id" in form:
                sid = form_int(form, "id")
                result = conn.execute(
                    update(specialist)
                    .where(specialist.c.id == sid, specialist.c.tenant_id == ctx.tenant)
                    .values(enabled=1 - specialist.c.enabled)
                )
                if not result.rowcount:
                    raise NotFoundError()
            else:
                name = form_str(form, "name")
                keyword = form_str(form, "keyword")
                tone = form_str(form, "tone")
                if (
                    not 0 < len(name) <= 40
                    or not 0 < len(keyword) <= 30
                    or tone not in ("亲切", "专业")
                    or name == ctx.agent["agent"]
                ):
                    raise BadRequestError()
                conn.execute(
                    insert(specialist).values(tenant_id=ctx.tenant, name=name, keyword=keyword, tone=tone)
                )
            invalidate_workspace(conn, ctx.tenant)
        flash(ctx.request, "已更新分工。新任务或重新生成的草稿将采用新规则。")
    except IntegrityError:
        flash(ctx.request, "岗位名称或关键词已使用。")
    return redirect_or_json(ctx, "/agent")


@router.post("/tasks/{tid}/generate", include_in_schema=False)
@router.post("/api/v1/tasks/{tid}/generate")
def regenerate_task(
    tid: int,
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    row = (
        ctx.conn.execute(
            select(customer, task.c.version)
            .select_from(
                task.join(
                    customer,
                    and_(customer.c.tenant_id == task.c.tenant_id, task.c.customer_id == customer.c.id),
                )
            )
            .where(
                task.c.id == tid,
                customer.c.tenant_id == ctx.tenant,
                customer.c.owner == ctx.owner,
                customer.c.blocked == 0,
                task.c.state == "pending",
            )
        )
        .mappings()
        .first()
    )
    if not row:
        raise NotFoundError()
    version = form_int(form, "version")
    if version != row["version"] or not ctx.agent["enabled"]:
        raise ConflictError()

    row_dict = dict(row)
    program = plan(ctx.conn, ctx.agent, row_dict)
    agent_with_tone = {**ctx.agent, "tone": program[0][2]}
    try:
        subject, body, summary, step = generate(ctx, row_dict, ctx.name, agent_with_tone)
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
        flash(ctx.request, "生成失败，已保留原稿。请检查模型设置或手动编辑。")
        return redirect_or_json(ctx, f"/?task={tid}")

    with ctx.write_tx() as conn:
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
                    member.c.epoch == expected_epoch,
                    member.c.active == 1,
                )
            ).first()
        ):
            raise ForbiddenError()
        source = ctx.agent["model"] or "本地规则"
        is_model_assisted = int(bool(ctx.agent["model"]))
        assembled_body, art, steps = assemble(conn, ctx.tenant, row_dict["note"], body, program, source)
        changed = conn.execute(
            update(task)
            .where(
                task.c.tenant_id == ctx.tenant,
                task.c.id == tid,
                task.c.version == version,
                task.c.state == "pending",
            )
            .values(
                subject=subject,
                body=assembled_body,
                version=task.c.version + 1,
                model_assisted=is_model_assisted,
            )
        )
        if not changed.rowcount:
            raise ConflictError()
        invalidate_task_approvals(conn, ctx.tenant, tid, reason="draft_regenerated")
        new_version = int(row["version"]) + 1
        capture_snapshot(
            conn,
            ctx.tenant,
            tid,
            new_version,
            kind="generated",
            subject=subject,
            body=assembled_body,
            source=source,
            author=ctx.owner,
        )
        record(conn, ctx.tenant, tid, new_version, program, steps)
        cite(conn, tid, art)
        conn.execute(
            upsert(
                conn,
                insight,
                {"task_id": tid, "source": source, "summary": summary, "recommendation": step},
                index_elements=["task_id"],
                update_cols=["source", "summary", "recommendation"],
            )
        )
    return redirect_or_json(ctx, f"/?task={tid}")


# --- Workflow & Branch Program -----------------------------------------------


@router.get("/workflow", include_in_schema=False)
@router.get("/api/v1/workflow")
def workflow_get(ctx: RequestContext = Depends(get_ctx)):
    runs = (
        ctx.conn.execute(
            select(run).where(run.c.tenant_id == ctx.tenant).order_by(run.c.day.desc()).limit(10)
        )
        .mappings()
        .all()
    )
    return present(ctx, "workflow.html", runs=runs)


@router.post("/workflow", include_in_schema=False)
@router.post("/api/v1/workflow")
def workflow_post(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    at_time = form_str(form, "at_time")
    gap = form_int(form, "gap")
    live = form_bool(form, "live")
    tz_val = form_str(form, "timezone", default=ctx.timezone)
    if (
        not _TIME_RE.fullmatch(at_time)
        or not gap
        or not 1 <= gap <= 90
        or (live and not ctx.sender)
        or not valid_timezone(tz_val)
    ):
        raise BadRequestError()

    with ctx.write_tx() as conn:
        conn.execute(
            upsert(
                conn,
                flow,
                {
                    "tenant_id": ctx.tenant,
                    "scheduled": int(form_bool(form, "scheduled")),
                    "at_time": at_time,
                    "gap": gap,
                    "live": int(live),
                },
                index_elements=["tenant_id"],
                update_cols=["scheduled", "at_time", "gap", "live"],
            )
        )
        if tz_val != ctx.timezone:
            conn.execute(update(workspace).where(workspace.c.id == ctx.tenant).values(timezone=tz_val))
        invalidate_workspace(conn, ctx.tenant)
        record_audit_ctx(
            ctx,
            conn,
            "workflow_update",
            resource=f"workspace:{ctx.tenant}",
            detail=f"scheduled={int(form_bool(form, 'scheduled'))} at={at_time} gap={gap} live={int(live)}",
        )
    flash(ctx.request, "流程已更新，未提交的旧审批将被拦截。")
    return redirect_or_json(ctx, "/workflow")


@router.get("/api/v1/program", response_model=ProgramResponse)
def program_get(ctx: RequestContext = Depends(get_ctx)):
    return {"config": branch(ctx.conn, ctx.tenant), "conditions": CONDITIONS}


@router.post("/api/v1/program")
def program_post(
    ctx: RequestContext = Depends(get_ctx),
    form: FormData = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        cfg = validate_branch(json.loads(form_str(form, "config")))
    except (ValueError, TypeError) as exc:
        raise BadRequestError("检查分支条件和节点。每条路径必须包含一个正文，话术节点需要填写内容。") from exc

    action = form_str(form, "action", default="")
    if action == "preview":
        sample_customer = {
            "note": form_str(form, "sample", default="", strip=False)[:500],
            "contact": "王经理",
            "company": "示例公司",
            "due": "2000-01-01" if form_str(form, "late", default="") == "yes" else today_iso(ctx.timezone),
        }
        return simulate(ctx.conn, ctx.agent, sample_customer, cfg)

    if ctx.role != "admin":
        raise ForbiddenError()
    if action != "publish" or form_int(form, "revision") != ctx.agent["revision"]:
        raise ConflictError("版本已变化，请刷新后重新编排")

    with ctx.write_tx() as conn:
        conn.execute(
            upsert(
                conn,
                branch_rule,
                {"tenant_id": ctx.tenant, "definition": json.dumps(cfg, ensure_ascii=False)},
                index_elements=["tenant_id"],
                update_cols=["definition"],
            )
        )
        invalidate_workspace(conn, ctx.tenant)
    return {"message": "流程已发布，新建和重新生成的草稿将按新流程执行。"}


# --- Knowledge Base ----------------------------------------------------------


@router.get("/knowledge", include_in_schema=False)
@router.get("/api/v1/knowledge")
def knowledge_get(ctx: RequestContext = Depends(get_ctx)):
    stmt = select(article).where(article.c.tenant_id == ctx.tenant)
    if ctx.role != "admin":
        stmt = stmt.where(article.c.published == 1)
    rows = ctx.conn.execute(stmt.order_by(article.c.id.desc())).mappings().all()
    return present(ctx, "knowledge.html", articles=rows)


@router.post("/knowledge", include_in_schema=False)
@router.post("/api/v1/knowledge")
def knowledge_post(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    with ctx.write_tx() as conn:
        if "id" in form:
            aid = form_int(form, "id")
            source = form_str(form, "source", default="", strip=False).strip()
            if len(source) > 120:
                raise BadRequestError()
            values: dict[str, Any] = {
                "published": 1 - article.c.published,
                "updated_at": utc_now(),
            }
            if source:
                values["source"] = source
            result = conn.execute(
                update(article)
                .where(article.c.tenant_id == ctx.tenant, article.c.id == aid)
                .values(**values)
            )
            if not result.rowcount:
                raise NotFoundError()
            cited_tasks = select(citation.c.task_id).where(citation.c.article_id == aid)
            conn.execute(
                update(task)
                .where(task.c.tenant_id == ctx.tenant, task.c.state == "pending", task.c.id.in_(cited_tasks))
                .values(state="cancelled")
            )
            invalidate_workspace(conn, ctx.tenant)
        else:
            title = form_str(form, "title")
            keyword = form_str(form, "keyword")
            content = form_str(form, "content")
            source = form_str(form, "source", default="人工录入") or "人工录入"
            if not (
                0 < len(title) <= 60
                and 0 < len(keyword) <= 30
                and 0 < len(content) <= 500
                and len(source) <= 120
            ):
                raise BadRequestError()
            conn.execute(
                insert(article).values(
                    tenant_id=ctx.tenant,
                    title=title,
                    keyword=keyword,
                    content=content,
                    source=source,
                    updated_at=utc_now(),
                )
            )
    return redirect_or_json(ctx, "/knowledge")


# --- Outbox ------------------------------------------------------------------


def _outbox_base_stmt(ctx: RequestContext):
    return (
        select(
            message,
            task.c.customer_id,
            customer.c.company,
            delivery.c.status,
            delivery.c.gap,
            delivery.c.reference,
            delivery.c.sender,
            delivery.c.resolution,
        )
        .select_from(
            message.join(task, task.c.id == message.c.task_id)
            .join(customer, customer.c.id == task.c.customer_id)
            .outerjoin(delivery, delivery.c.task_id == task.c.id)
        )
        .where(message.c.tenant_id == ctx.tenant, message.c.approver == ctx.owner)
    )


@router.get("/outbox", include_in_schema=False)
@router.get("/api/v1/outbox")
def outbox_get(
    ctx: RequestContext = Depends(require_sales_member),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
):
    offset = (page - 1) * page_size
    total = int(
        ctx.conn.execute(
            select(func.count())
            .select_from(message)
            .where(message.c.tenant_id == ctx.tenant, message.c.approver == ctx.owner)
        ).scalar()
        or 0
    )
    rows = (
        ctx.conn.execute(_outbox_base_stmt(ctx).order_by(message.c.id.desc()).limit(page_size).offset(offset))
        .mappings()
        .all()
    )
    return present(
        ctx,
        "outbox.html",
        rows=rows,
        pagination=pagination_meta(page=page, page_size=page_size, total=total),
    )


@router.post("/outbox", include_in_schema=False)
@router.post("/api/v1/outbox")
def outbox_post(
    ctx: RequestContext = Depends(require_sales_member),
    form: FormData = Depends(require_csrf),
):
    tid = form_int(form, "id")
    status = form_str(form, "status")
    with ctx.write_tx() as conn:
        row = conn.execute(_outbox_base_stmt(ctx).where(task.c.id == tid)).mappings().first()
        if not row or (row["status"], status) not in {
            ("unknown", "accepted"),
            ("unknown", "failed"),
            ("queued", "cancelled"),
        }:
            raise ConflictError()
        now_utc = utc_now()
        resolution = f"{ctx.owner} · {format_local(now_utc, ctx.timezone)}"
        if not finish(conn, dict(row), status, now_utc, resolution, tz_name=ctx.timezone):
            raise ConflictError("投递状态已变更，请刷新发件箱核对")
    return redirect_or_json(ctx, "/outbox")


# --- Legacy SSR Builder ------------------------------------------------------


@router.get("/builder", include_in_schema=False)
def builder_get(ctx: RequestContext = Depends(get_ctx)):
    if ctx.conn.execute(select(branch_rule.c.tenant_id).where(branch_rule.c.tenant_id == ctx.tenant)).first():
        return redirect_or_json(ctx, "/studio/#program")
    nodes, extra = get_pipeline(ctx.conn, ctx.tenant)
    sample = "想预约一次产品演示，重点看权限管理。"
    return present(ctx, "builder.html", nodes=nodes, labels=NODES, extra=extra, sample=sample, result=None)


@router.post("/builder", include_in_schema=False)
def builder_post(
    ctx: RequestContext = Depends(get_ctx),
    form: FormData = Depends(require_csrf),
):
    if ctx.conn.execute(select(branch_rule.c.tenant_id).where(branch_rule.c.tenant_id == ctx.tenant)).first():
        return redirect_or_json(ctx, "/studio/#program")
    try:
        nodes, extra = parse_nodes(form)
    except ValueError as exc:
        raise BadRequestError("需保留一个跟进正文，节点不可重复，附加话术不能为空。") from exc

    sample = form_str(form, "sample", default="", strip=False)[:500]
    if form_str(form, "action", default="") == "save":
        if ctx.role != "admin":
            raise ForbiddenError()
        if form_int(form, "revision") != ctx.agent["revision"]:
            raise ConflictError("配置已更新，请刷新后重新编排")
        with ctx.write_tx() as conn:
            conn.execute(
                upsert(
                    conn,
                    pipeline,
                    {"tenant_id": ctx.tenant, "nodes": ",".join(nodes), "extra": extra},
                    index_elements=["tenant_id"],
                    update_cols=["nodes", "extra"],
                )
            )
            invalidate_workspace(conn, ctx.tenant)
        flash(ctx.request, "已发布，新草稿将使用此顺序。旧草稿可手动重新生成。")
        return redirect_or_json(ctx, "/builder")

    result = preview(ctx.conn, ctx.agent, sample, (nodes, extra))
    return present(ctx, "builder.html", nodes=nodes, labels=NODES, extra=extra, sample=sample, result=result)


# --- Dashboard ---------------------------------------------------------------


@router.get("/dashboard", include_in_schema=False)
@router.get("/api/v1/dashboard")
def dashboard(
    ctx: RequestContext = Depends(get_ctx),
    days: int = Query(default=7),
):
    if days not in (7, 14, 30):
        raise BadRequestError()

    tz = tz_for(ctx.timezone)
    today = local_now(ctx.timezone).date()
    dates = [(today - timedelta(days=i)).isoformat() for i in reversed(range(days))]
    start_utc, _ = day_bounds_utc(dates[0], ctx.timezone)
    _, end_utc = day_bounds_utc(dates[-1], ctx.timezone)

    scope_conds = [customer.c.tenant_id == ctx.tenant]
    if ctx.role == "manager":
        scope_conds.append(member.c.team == ctx.user["team"])  # type: ignore[index]
    elif ctx.role != "admin":
        scope_conds.append(customer.c.owner == ctx.owner)

    base_join = customer.outerjoin(
        member,
        and_(member.c.tenant_id == customer.c.tenant_id, member.c.email == customer.c.owner),
    )
    overdue_expr = func.count(case((and_(task.c.id.is_not(None), customer.c.due < dates[-1]), 1)))
    summary = (
        ctx.conn.execute(
            select(
                customer.c.owner,
                func.coalesce(member.c.name, customer.c.owner).label("name"),
                func.count().label("total"),
                func.count(task.c.id).label("pending"),
                overdue_expr.label("overdue"),
            )
            .select_from(
                base_join.outerjoin(
                    task,
                    and_(task.c.customer_id == customer.c.id, task.c.state == "pending"),
                )
            )
            .where(*scope_conds)
            .group_by(customer.c.owner, member.c.name)
            .order_by(overdue_expr.desc(), func.count(task.c.id).desc())
        )
        .mappings()
        .all()
    )

    events = (
        ctx.conn.execute(
            select(
                message.c.approved_at,
                func.coalesce(delivery.c.status, "simulated").label("status"),
            )
            .select_from(
                base_join.join(task, task.c.customer_id == customer.c.id)
                .join(message, message.c.task_id == task.c.id)
                .outerjoin(delivery, delivery.c.task_id == task.c.id)
            )
            .where(*scope_conds, message.c.approved_at >= start_utc, message.c.approved_at < end_utc)
        )
        .mappings()
        .all()
    )

    trend = dict.fromkeys(dates, 0)
    statuses: dict[str, int] = {}
    for ev in events:
        day_str = ev["approved_at"].astimezone(tz).date().isoformat()
        if day_str in trend:
            trend[day_str] += 1
        st = str(ev["status"])
        statuses[st] = statuses.get(st, 0) + 1

    # --- T08 / R06 Sales Manager Intelligent Cockpit (pure SQL aggregates; zero email content) ---
    # Reuses priority_sql_expressions so manager totals reconcile 100% with per-rep sales queues.
    today_str = today.isoformat()
    exprs = priority_sql_expressions(ctx.timezone, today_str)

    # 1. High-priority unhandled pending tasks grouped by owner (pure SQL)
    prio_rows = (
        ctx.conn.execute(
            select(customer.c.owner, func.count().label("cnt"))
            .select_from(
                base_join.join(
                    task,
                    and_(
                        task.c.tenant_id == customer.c.tenant_id,
                        task.c.customer_id == customer.c.id,
                        task.c.state == "pending",
                    ),
                )
            )
            .where(*scope_conds, exprs["bucket_expr"] == "priority")
            .group_by(customer.c.owner)
        )
        .mappings()
        .all()
    )
    high_priority_by_owner = {str(r["owner"]): int(r["cnt"]) for r in prio_rows}
    high_priority_unhandled = sum(high_priority_by_owner.values())

    # 2. Waiting-for-review customers (driven from indexed agent_feedback review_on > today)
    review_cids_subq = (
        select(agent_feedback.c.customer_id)
        .where(
            agent_feedback.c.tenant_id == ctx.tenant,
            agent_feedback.c.customer_id.is_not(None),
            agent_feedback.c.feedback_type.in_(tuple(REVIEW_DAYS)),
            agent_feedback.c.review_on.is_not(None),
            agent_feedback.c.review_on > today_str,
        )
        .distinct()
    )
    wait_rows = (
        ctx.conn.execute(
            select(customer.c.owner, func.count().label("cnt"))
            .select_from(base_join)
            .where(
                *scope_conds,
                customer.c.id.in_(review_cids_subq),
                ~exprs["is_excluded"],
                ~exprs["has_unknown_deliv"],
                ~exprs["has_inflight_deliv"],
                ~exprs["has_sent_today"],
                exprs["is_feedback_wait"],
            )
            .group_by(customer.c.owner)
        )
        .mappings()
        .all()
    )
    waiting_review_by_owner = {str(r["owner"]): int(r["cnt"]) for r in wait_rows}
    waiting_review_total = sum(waiting_review_by_owner.values())

    # 3. Overdue expected-close active deals on eligible/contactable customers
    overdue_expected_deals = int(
        ctx.conn.execute(
            select(func.count())
            .select_from(
                base_join.join(
                    deal,
                    and_(deal.c.tenant_id == customer.c.tenant_id, deal.c.customer_id == customer.c.id),
                )
            )
            .where(
                *scope_conds,
                customer.c.blocked == 0,
                ~exprs["is_unsub"],
                deal.c.stage < 4,
                deal.c.expected < today_str,
            )
        ).scalar()
        or 0
    )

    # 4. Unknown deliveries pending provider receipt verification
    unknown_rows = (
        ctx.conn.execute(
            select(customer.c.owner, func.count().label("cnt"))
            .select_from(
                base_join.join(
                    task,
                    and_(task.c.tenant_id == customer.c.tenant_id, task.c.customer_id == customer.c.id),
                ).join(delivery, delivery.c.task_id == task.c.id)
            )
            .where(*scope_conds, delivery.c.status == "unknown")
            .group_by(customer.c.owner)
        )
        .mappings()
        .all()
    )
    unknown_by_owner = {str(r["owner"]): int(r["cnt"]) for r in unknown_rows}
    unknown_deliveries = sum(unknown_by_owner.values())

    enriched_summary = [
        {
            **dict(r),
            "high_priority": high_priority_by_owner.get(str(r["owner"]), 0),
            "waiting_review": waiting_review_by_owner.get(str(r["owner"]), 0),
            "unknown_deliveries": unknown_by_owner.get(str(r["owner"]), 0),
        }
        for r in summary
    ]
    cockpit = {
        "scope": "team" if ctx.role == "manager" else ("tenant" if ctx.role == "admin" else "own"),
        "team": ctx.user["team"] if ctx.role == "manager" and ctx.user else "",
        "high_priority_unhandled": high_priority_unhandled,
        "overdue_expected_deals": overdue_expected_deals,
        "waiting_review": waiting_review_total,
        "unknown_deliveries": unknown_deliveries,
    }

    return present(
        ctx,
        "dashboard.html",
        days=days,
        trend=trend,
        summary=enriched_summary,
        statuses=statuses,
        peak=max(1, max(trend.values())),
        cockpit=cockpit,
    )


# --- Platform Operations -----------------------------------------------------


@router.get("/platform", include_in_schema=False)
@router.get("/api/v1/platform")
def platform_get(ctx: RequestContext = Depends(require_operator)):
    with ctx.bypass_rls_read():
        used_subq = (
            select(func.count())
            .select_from(member)
            .where(member.c.tenant_id == workspace.c.id, member.c.active == 1)
            .correlate(workspace)
            .scalar_subquery()
        )
        approvals_subq = (
            select(func.count())
            .select_from(message)
            .where(message.c.tenant_id == workspace.c.id)
            .correlate(workspace)
            .scalar_subquery()
        )
        rows = (
            ctx.conn.execute(
                select(
                    workspace.c.id,
                    workspace.c.name,
                    func.coalesce(subscription.c.plan, "试用版").label("plan"),
                    func.coalesce(subscription.c.seats, 10).label("seats"),
                    func.coalesce(subscription.c.paused, 0).label("paused"),
                    used_subq.label("used"),
                    approvals_subq.label("approvals"),
                )
                .select_from(workspace.outerjoin(subscription, subscription.c.tenant_id == workspace.c.id))
                .where(workspace.c.id > 2)
                .order_by(workspace.c.id)
            )
            .mappings()
            .all()
        )
        logs = ctx.conn.execute(select(operation).order_by(operation.c.id.desc()).limit(30)).mappings().all()
    return present(ctx, "platform.html", rows=rows, logs=logs)


@router.post("/platform", include_in_schema=False)
@router.post("/api/v1/platform")
def platform_post(
    ctx: RequestContext = Depends(require_operator),
    form: FormData = Depends(require_csrf),
):
    target_tenant = form_int(form, "tenant")
    seats = form_int(form, "seats")
    plan_name = form_str(form, "plan")
    reason = form_str(form, "reason")
    paused = int(form_bool(form, "paused"))
    if (
        not target_tenant
        or target_tenant <= 2
        or target_tenant == ctx.tenant
        or not seats
        or not 1 <= seats <= 10000
        or plan_name not in ("试用版", "团队版", "企业版")
        or not 0 < len(reason) <= 160
    ):
        raise BadRequestError()

    with ctx.global_tx() as conn:
        if not conn.execute(select(workspace.c.id).where(workspace.c.id == target_tenant)).first():
            raise NotFoundError()
        active = int(
            conn.execute(
                select(func.count())
                .select_from(member)
                .where(member.c.tenant_id == target_tenant, member.c.active == 1)
            ).scalar()
            or 0
        )
        if active > seats:
            raise ConflictError("席位不能低于已启用成员数量")
        old = get_subscription(conn, target_tenant)
        conn.execute(
            upsert(
                conn,
                subscription,
                {"tenant_id": target_tenant, "plan": plan_name, "seats": seats, "paused": paused},
                index_elements=["tenant_id"],
                update_cols=["plan", "seats", "paused"],
            )
        )
        if old["paused"] != paused:
            conn.execute(
                update(workspace)
                .where(workspace.c.id == target_tenant)
                .values(revision=workspace.c.revision + 1)
            )
            conn.execute(
                update(task)
                .where(task.c.tenant_id == target_tenant, task.c.state == "pending")
                .values(version=task.c.version + 1)
            )
        conn.execute(
            insert(operation).values(
                tenant_id=target_tenant,
                operator_id=ctx.user["id"],  # type: ignore[index]
                changed_at=utc_now(),
                previous=f"{old['plan']} / {old['seats']} / {old['paused']}",
                current=f"{plan_name} / {seats} / {paused}",
                reason=reason,
            )
        )
        record_audit_ctx(
            ctx,
            conn,
            "platform_update",
            resource=f"workspace:{target_tenant}",
            detail=f"{plan_name}/{seats}/paused={paused} reason={reason}",
            tenant_id=target_tenant,
        )
    flash(ctx.request, "企业设置已保存，操作已记录。")
    return redirect_or_json(ctx, "/platform")


# --- T05 Enterprise Outbound Delivery Controls -------------------------------


@router.get("/api/v1/outbound-policy")
def outbound_policy_get(ctx: RequestContext = Depends(require_roles("admin"))):
    policy = get_outbound_policy(
        ctx.conn, ctx.tenant, default_limit=ctx.settings.outbound_default_daily_limit
    )
    day, used = current_daily_usage(ctx.conn, ctx.tenant, ctx.timezone)
    global_paused, global_reason = is_global_outbound_paused(ctx.conn, settings=ctx.settings)
    pilot_auth = get_pilot_authorization(ctx.conn)
    pilot_authorized = bool(
        pilot_auth["approved"]
        and pilot_auth["tenant_id"] is not None
        and int(pilot_auth["tenant_id"]) == int(ctx.tenant)
    )
    return serialize(
        {
            "policy": policy,
            "usage": {
                "day": day,
                "timezone": ctx.timezone,
                "used_today": used,
                "daily_limit": policy["daily_limit"],
                "remaining_today": max(0, int(policy["daily_limit"]) - used),
            },
            "sender": ctx.sender,
            "live": bool(ctx.flow["live"]),
            "pilot_authorized": pilot_authorized,
            "pilot_authorization_mode": pilot_auth["mode"] if pilot_authorized else "unverified",
            "global_paused": global_paused,
            "global_pause_reason": global_reason if ctx.operator else "",
        }
    )


def _form_flag(form: FormData, key: str) -> bool:
    raw = form_str(form, key, default="").strip().lower()
    return raw in ("1", "true", "yes", "on")


@router.post("/api/v1/outbound-policy")
def outbound_policy_post(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    daily_limit = form_int(form, "daily_limit")
    if daily_limit is None:
        daily_limit = ctx.settings.outbound_default_daily_limit
    whitelist = form_str(form, "whitelist", default="", strip=False)
    whitelist_enforced = _form_flag(form, "whitelist_enforced")
    emergency_paused = _form_flag(form, "emergency_paused")
    pause_reason = form_str(form, "pause_reason", default="")
    try:
        with ctx.write_tx() as conn:
            saved = save_outbound_policy(
                conn,
                ctx.tenant,
                daily_limit=daily_limit,
                whitelist=whitelist,
                whitelist_enforced=whitelist_enforced,
                emergency_paused=emergency_paused,
                pause_reason=pause_reason,
                actor=ctx.owner,
            )
            invalidate_workspace(conn, ctx.tenant)
            record_audit_ctx(
                ctx,
                conn,
                "outbound_policy_update",
                resource=f"workspace:{ctx.tenant}",
                detail=(
                    f"daily_limit={saved['daily_limit']} "
                    f"whitelist_rules={len(saved['whitelist_entries'])} "
                    f"enforced={int(saved['whitelist_enforced'])} "
                    f"paused={int(saved['emergency_paused'])}"
                ),
            )
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    return serialize({"policy": saved, "message": "企业外发策略已保存，旧版待发队列已按新策略复核。"})


@router.post("/api/v1/platform/outbound-pause")
def platform_outbound_pause(
    ctx: RequestContext = Depends(require_operator),
    form: FormData = Depends(require_csrf),
):
    paused = _form_flag(form, "paused")
    reason = form_str(form, "reason", default="")
    if paused and not reason:
        raise BadRequestError("启用全局紧急暂停必须填写原因")
    with ctx.global_tx() as conn:
        state = set_global_outbound_pause(
            conn,
            paused=paused,
            reason=reason,
            actor=ctx.owner,
        )
        record_audit_ctx(
            ctx,
            conn,
            "platform_outbound_pause",
            resource="platform:outbound",
            detail=f"paused={int(paused)} reason={reason}",
        )
    return serialize(
        {
            "state": state,
            "message": "已启用全局真实邮件紧急暂停，所有排队外发将被拦截。"
            if paused
            else "已解除全局真实邮件紧急暂停。",
        }
    )


@router.post("/api/v1/platform/pilot-authorization")
def platform_pilot_authorization(
    ctx: RequestContext = Depends(require_operator),
    form: FormData = Depends(require_csrf),
):
    """Grant or revoke audited single-tenant authorization for live pilot outbound email."""
    approved = _form_flag(form, "approved")
    target_tenant = form_int(form, "tenant_id")
    mode = form_str(form, "mode", default="blind_review_approved")
    reason = form_str(form, "reason", default="")
    try:
        with ctx.global_tx() as conn:
            if approved:
                if target_tenant is None or target_tenant <= 0:
                    raise BadRequestError("授予真实发信试点授权必须指定有效的目标租户 ID")
                if not conn.execute(
                    select(workspace.c.id).where(workspace.c.id == target_tenant)
                ).scalar():
                    raise NotFoundError("目标企业不存在")
            state = set_pilot_authorization(
                conn,
                tenant_id=target_tenant if approved else None,
                approved=approved,
                mode=mode,
                reason=reason or ("平台运营撤销试点授权" if not approved else ""),
                actor=ctx.owner,
            )
            record_audit_ctx(
                ctx,
                conn,
                "platform_pilot_authorization",
                resource=f"workspace:{target_tenant}" if target_tenant else "platform:pilot",
                detail=f"approved={int(approved)} mode={state['mode']} reason={state['reason']}",
                tenant_id=target_tenant if approved and target_tenant else ctx.tenant,
            )
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    return serialize(
        {
            "authorization": state,
            "message": (
                f"已授予企业 #{state['tenant_id']} 受控真实发信试点授权（模式：{state['mode']}）。"
                if state["approved"]
                else "已撤销真实发信试点授权，所有企业默认禁止真实外发。"
            ),
        }
    )


# --- T06 Runtime Monitoring & Alerting ---------------------------------------


@router.get("/api/v1/monitoring/status")
def monitoring_status(
    ctx: RequestContext = Depends(require_admin_or_operator),
    scope: str | None = Query(default=None, pattern="^(tenant|platform)$"),
):
    """Monitoring status strictly isolated by scope (R04 / F3).

    - Tenant admins always receive tenant-only metrics and sanitized service status.
    - Platform operators receive platform-wide totals unless ``scope=tenant`` is requested.
    """
    resolved_scope = scope or ("platform" if ctx.operator else "tenant")
    if resolved_scope == "platform" and not ctx.operator:
        raise ForbiddenError("仅平台运营可查看全局运行监控")
    return serialize(
        collect_monitoring_status(
            ctx.conn,
            scope=resolved_scope,
            tenant_id=ctx.tenant if resolved_scope == "tenant" else None,
            tz_name=ctx.timezone,
        )
    )
