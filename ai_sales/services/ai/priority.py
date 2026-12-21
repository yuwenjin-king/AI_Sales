"""Deterministic, read-only, DB-first sales priority queue ranking (T03 / R06).

Fixes F7:
- Filters by ``tenant_id`` and ``owner`` (or authorized team scope) in SQL first.
- Classifies eligibility/priority buckets, aggregates counts, sorts
  deterministically, and paginates (``LIMIT``/``OFFSET``) directly in SQL
  WITHOUT loading all pending email bodies into memory.
- Hydrates full details (reasons, memories, portrait, citations) ONLY for the
  ``<= page_size`` task IDs on the requested page.
- Exposes shared SQL expressions so Manager Cockpit (T08 / R06) reconciles
  100% identically against per-rep sales queues.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import and_, case, exists, func, literal, or_, select
from sqlalchemy.engine import Connection

from ai_sales.core.time import day_bounds_utc, today_iso
from ai_sales.db.tables import (
    agent_feedback,
    article,
    assignment,
    citation,
    client_memory,
    customer,
    deal,
    delivery,
    insight,
    portrait,
    task,
    unsubscribe,
)
from ai_sales.services.ai.eligibility import (
    ELIGIBLE,
    EXCLUDED,
    HOLD,
    evaluate_customers_eligibility,
)
from ai_sales.services.ai.followup import REPLIES, REVIEW_DAYS
from ai_sales.services.common import STAGES

# Hold bucket display ordering: unknown deliveries require immediate verification first.
_HOLD_ORDER = {
    "delivery_unknown": 0,
    "delivery_in_flight": 1,
    "sent_today": 2,
    "feedback_wait": 3,
}


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def classify_priority_item(
    *,
    task_id: int,
    due: str | None,
    eligibility: dict[str, Any],
    deal_info: dict[str, Any] | None,
    reply: dict[str, Any] | None,
    today: str,
    pending_memories: list[str] | None = None,
    obstacle: str = "",
) -> dict[str, Any] | None:
    """Pure deterministic priority classifier for a single pending task.

    Returns ``None`` if the customer is excluded (unsubscribed/blocked/closed deal),
    or a structured priority descriptor with bucket, sort_key, reasons, and recommended_action.
    """
    if eligibility["status"] == EXCLUDED:
        return None

    today_dt = date.fromisoformat(today)
    due_dt = _parse_iso_date(due)
    overdue_days = max(0, (today_dt - due_dt).days) if due_dt else 0
    is_due = due_dt is not None and due_dt <= today_dt

    # 1. Hold bucket (delivery anomalies, same-day accepted, active feedback review wait)
    if eligibility["status"] == HOLD:
        code = str(eligibility["code"])
        reasons = [eligibility["reason"]] if eligibility.get("reason") else []
        if overdue_days > 0:
            reasons.append(f"原跟进日期 {due} 已逾期 {overdue_days} 天（当前处于暂缓状态）")
        return {
            "bucket": "hold",
            "priority": "hold",
            "tier": 9,
            "overdue_days": overdue_days,
            "eligibility_code": code,
            "hold": eligibility["hold"],
            "review_on": eligibility["review_on"],
            "reasons": reasons,
            "recommended_action": eligibility["recommended_action"],
            "_sort_key": (
                _HOLD_ORDER.get(code, 9),
                str(eligibility["review_on"] or "9999-12-31"),
                int(task_id),
            ),
        }

    # 2. Eligible tasks -> priority vs normal
    reasons = []
    bucket = "normal"
    priority = "normal"
    tier = 3
    recommended_action = "审阅草稿并按计划推进"
    expected_sort = "9999-12-31"

    stage = int(deal_info["stage"]) if deal_info and deal_info.get("stage") is not None else None
    expected_str = str(deal_info.get("expected") or "") if deal_info else ""
    expected_dt = _parse_iso_date(expected_str)

    # Rule A: Active Quote (2) or Contract (3) deal past expected or within 3 days
    if stage in (2, 3) and expected_dt is not None:
        days_to_expected = (expected_dt - today_dt).days
        stage_label = STAGES[stage]
        if days_to_expected < 0:
            bucket = "priority"
            priority = "high"
            tier = 1
            expected_sort = expected_str
            reasons.append(
                f"活跃商机处于「{stage_label}」阶段，预计签约日 {expected_str} "
                f"已超期 {abs(days_to_expected)} 天"
            )
            recommended_action = "优先推进合同签约确认" if stage == 3 else "优先核实报价并推进签约"
        elif days_to_expected <= 3:
            bucket = "priority"
            priority = "high"
            tier = 1
            expected_sort = expected_str
            when = "今天到期" if days_to_expected == 0 else f"仅剩 {days_to_expected} 天"
            reasons.append(
                f"活跃商机处于「{stage_label}」阶段，距预计签约日 {expected_str} {when}"
            )
            recommended_action = "优先推进合同签约确认" if stage == 3 else "优先核实报价并推进签约"

    # Rule B: Recent 7-day 'interested' customer feedback on a due customer
    if reply and reply.get("type") == "interested" and is_due:
        recorded_dt = _parse_iso_date(reply.get("recorded_on"))
        if recorded_dt is not None and 0 <= (today_dt - recorded_dt).days <= 7:
            reasons.append(
                f"近 7 天客户反馈「有兴趣」（{reply['recorded_on']}），当前已到期跟进"
            )
            if bucket != "priority":
                bucket = "priority"
                priority = "high"
                tier = 2
                recommended_action = "客户近期明确有兴趣，优先确认下一步演示或报价"

    # Supplemental traceable CRM facts (never fabricated probabilities)
    if overdue_days > 0:
        reasons.append(f"跟进日期 {due} 已逾期 {overdue_days} 天")
    elif due == today:
        reasons.append(f"今日到期跟进（{today}）")

    if stage is not None and stage < 4 and tier != 1:
        suffix = f"（预计签约 {expected_str}）" if expected_str else ""
        reasons.append(f"活跃商机处于「{STAGES[stage]}」阶段{suffix}")

    if pending_memories:
        reasons.append(f"存在待确认事项：{pending_memories[0][:40]}")
        if bucket == "normal":
            recommended_action = "优先在邮件中核实待确认事项后再发送"
    if obstacle:
        reasons.append(f"成交阻碍：{obstacle[:40]}")

    if not reasons:
        reasons.append("已进入常规待审跟进队列")

    if bucket == "priority":
        sort_key: tuple[Any, ...] = (
            tier,
            expected_sort,
            -overdue_days,
            str(due or "9999-12-31"),
            int(task_id),
        )
    else:
        sort_key = (
            -overdue_days,
            str(due or "9999-12-31"),
            int(task_id),
        )

    return {
        "bucket": bucket,
        "priority": priority,
        "tier": tier,
        "overdue_days": overdue_days,
        "eligibility_code": ELIGIBLE,
        "hold": "",
        "review_on": None,
        "reasons": reasons,
        "recommended_action": recommended_action,
        "_sort_key": sort_key,
    }


def priority_sql_expressions(tz_name: str | None, today: str) -> dict[str, Any]:
    """Build correlated SQLAlchemy Core expressions for DB-side bucket classification and ordering.

    Shared by both ``build_priority_queue`` and Manager Cockpit (``dashboard``) so
    counts and ordering reconcile identically without loading rows into Python.
    """
    today_dt = date.fromisoformat(today)
    soon_cutoff = (today_dt + timedelta(days=3)).isoformat()
    interested_cutoff = (today_dt - timedelta(days=7)).isoformat()
    start_utc, end_utc = day_bounds_utc(today, tz_name)

    is_unsub = exists(
        select(literal(1)).where(
            unsubscribe.c.tenant_id == customer.c.tenant_id,
            func.lower(unsubscribe.c.email) == func.lower(customer.c.email),
        )
    )
    latest_deal_stage = (
        select(deal.c.stage)
        .where(deal.c.tenant_id == customer.c.tenant_id, deal.c.customer_id == customer.c.id)
        .order_by(deal.c.id.desc())
        .limit(1)
        .correlate(customer)
        .scalar_subquery()
    )
    latest_deal_expected = (
        select(deal.c.expected)
        .where(deal.c.tenant_id == customer.c.tenant_id, deal.c.customer_id == customer.c.id)
        .order_by(deal.c.id.desc())
        .limit(1)
        .correlate(customer)
        .scalar_subquery()
    )

    t_sub = task.alias("t_elig")
    d_sub = delivery.alias("d_elig")
    has_unknown_deliv = exists(
        select(literal(1))
        .select_from(t_sub.join(d_sub, d_sub.c.task_id == t_sub.c.id))
        .where(
            t_sub.c.tenant_id == customer.c.tenant_id,
            t_sub.c.customer_id == customer.c.id,
            d_sub.c.status == "unknown",
        )
    )
    has_inflight_deliv = exists(
        select(literal(1))
        .select_from(t_sub.join(d_sub, d_sub.c.task_id == t_sub.c.id))
        .where(
            t_sub.c.tenant_id == customer.c.tenant_id,
            t_sub.c.customer_id == customer.c.id,
            d_sub.c.status.in_(["queued", "sending"]),
        )
    )
    has_sent_today = exists(
        select(literal(1))
        .select_from(t_sub.join(d_sub, d_sub.c.task_id == t_sub.c.id))
        .where(
            t_sub.c.tenant_id == customer.c.tenant_id,
            t_sub.c.customer_id == customer.c.id,
            d_sub.c.status == "accepted",
            d_sub.c.updated >= start_utc,
            d_sub.c.updated < end_utc,
        )
    )

    af_sub = agent_feedback.alias("af_elig")
    latest_fb_type = (
        select(af_sub.c.feedback_type)
        .where(
            af_sub.c.tenant_id == customer.c.tenant_id,
            af_sub.c.customer_id == customer.c.id,
            af_sub.c.feedback_type.in_(tuple(REPLIES)),
        )
        .order_by(af_sub.c.id.desc())
        .limit(1)
        .correlate(customer)
        .scalar_subquery()
    )
    latest_fb_recorded_on = (
        select(af_sub.c.recorded_on)
        .where(
            af_sub.c.tenant_id == customer.c.tenant_id,
            af_sub.c.customer_id == customer.c.id,
            af_sub.c.feedback_type.in_(tuple(REPLIES)),
        )
        .order_by(af_sub.c.id.desc())
        .limit(1)
        .correlate(customer)
        .scalar_subquery()
    )
    latest_fb_review_on = (
        select(af_sub.c.review_on)
        .where(
            af_sub.c.tenant_id == customer.c.tenant_id,
            af_sub.c.customer_id == customer.c.id,
            af_sub.c.feedback_type.in_(tuple(REPLIES)),
        )
        .order_by(af_sub.c.id.desc())
        .limit(1)
        .correlate(customer)
        .scalar_subquery()
    )

    is_excluded = or_(
        customer.c.blocked == 1,
        is_unsub,
        func.coalesce(latest_deal_stage, 0) >= 4,
    )
    is_feedback_wait = and_(
        latest_fb_type.in_(tuple(REVIEW_DAYS)),
        latest_fb_review_on.is_not(None),
        latest_fb_review_on > today,
    )
    is_hold = or_(has_unknown_deliv, has_inflight_deliv, has_sent_today, is_feedback_wait)
    is_tier1 = and_(
        latest_deal_stage.in_((2, 3)),
        latest_deal_expected.is_not(None),
        latest_deal_expected <= soon_cutoff,
    )
    is_tier2 = and_(
        latest_fb_type == "interested",
        latest_fb_recorded_on.is_not(None),
        latest_fb_recorded_on >= interested_cutoff,
        latest_fb_recorded_on <= today,
        customer.c.due.is_not(None),
        customer.c.due <= today,
    )

    bucket_expr = case(
        (is_excluded, "excluded"),
        (is_hold, "hold"),
        (or_(is_tier1, is_tier2), "priority"),
        else_="normal",
    )
    bucket_rank = case(
        (bucket_expr == "priority", 0),
        (bucket_expr == "normal", 1),
        (bucket_expr == "hold", 2),
        else_=3,
    )
    tier_rank = case(
        (and_(~is_excluded, ~is_hold, is_tier1), 1),
        (and_(~is_excluded, ~is_hold, is_tier2), 2),
        (bucket_expr == "normal", 3),
        else_=9,
    )
    hold_rank = case(
        (has_unknown_deliv, 0),
        (has_inflight_deliv, 1),
        (has_sent_today, 2),
        (is_feedback_wait, 3),
        else_=9,
    )
    expected_sort = case(
        (and_(~is_excluded, ~is_hold, is_tier1), func.coalesce(latest_deal_expected, "9999-12-31")),
        else_="9999-12-31",
    )
    review_sort = case(
        (
            and_(~is_excluded, ~has_unknown_deliv, ~has_inflight_deliv, ~has_sent_today, is_feedback_wait),
            func.coalesce(latest_fb_review_on, "9999-12-31"),
        ),
        else_="9999-12-31",
    )
    due_sort = func.coalesce(customer.c.due, "9999-12-31")

    return {
        "is_unsub": is_unsub,
        "is_excluded": is_excluded,
        "is_feedback_wait": is_feedback_wait,
        "is_hold": is_hold,
        "has_unknown_deliv": has_unknown_deliv,
        "has_inflight_deliv": has_inflight_deliv,
        "has_sent_today": has_sent_today,
        "latest_deal_stage": latest_deal_stage,
        "latest_fb_type": latest_fb_type,
        "latest_fb_review_on": latest_fb_review_on,
        "bucket_expr": bucket_expr,
        "bucket_rank": bucket_rank,
        "tier_rank": tier_rank,
        "hold_rank": hold_rank,
        "expected_sort": expected_sort,
        "review_sort": review_sort,
        "due_sort": due_sort,
    }


def _search_condition(q: str):
    term = q.strip()[:100]
    if not term:
        return None
    escaped = term.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    needle = f"%{escaped}%"
    return or_(
        *[
            func.lower(func.coalesce(col, "")).like(needle, escape="\\")
            for col in (
                customer.c.company,
                customer.c.contact,
                customer.c.email,
                customer.c.note,
            )
        ]
    )


def count_deferred_customers(
    conn: Connection,
    tenant_id: int,
    *,
    owner: str | None = None,
    owners: list[str] | None = None,
    tz_name: str | None = None,
    today: str | None = None,
    limit: int = 50,
    include_list: bool = True,
) -> tuple[int, list[dict[str, Any]]]:
    """Pure-SQL count and bounded preview of confirmed deferred customers awaiting review.

    Strictly read-only; never loads all customers into Python and never creates tasks.
    """
    day_str = today or today_iso(tz_name)
    # Drive the query from indexed agent_feedback(tenant_id, review_on, customer_id) so
    # 50k-customer tenants touch only the small subset of customers with active review_on > today.
    review_candidate_cids = (
        select(agent_feedback.c.customer_id)
        .where(
            agent_feedback.c.tenant_id == tenant_id,
            agent_feedback.c.customer_id.is_not(None),
            agent_feedback.c.feedback_type.in_(tuple(REVIEW_DAYS)),
            agent_feedback.c.review_on.is_not(None),
            agent_feedback.c.review_on > day_str,
        )
        .distinct()
    )
    exprs = priority_sql_expressions(tz_name, day_str)
    pending_exists = exists(
        select(literal(1)).where(
            task.c.tenant_id == customer.c.tenant_id,
            task.c.customer_id == customer.c.id,
            task.c.state == "pending",
        )
    )
    filters = [
        customer.c.tenant_id == tenant_id,
        customer.c.id.in_(review_candidate_cids),
        customer.c.blocked == 0,
        customer.c.due > day_str,
        ~pending_exists,
        ~exprs["is_excluded"],
        ~exprs["has_unknown_deliv"],
        ~exprs["has_inflight_deliv"],
        ~exprs["has_sent_today"],
        exprs["is_feedback_wait"],
    ]
    if owner is not None:
        filters.append(customer.c.owner == owner)
    elif owners is not None:
        if not owners:
            return 0, []
        filters.append(customer.c.owner.in_(owners))

    total = int(
        conn.execute(select(func.count()).select_from(customer).where(*filters)).scalar() or 0
    )
    if not include_list or total == 0 or limit <= 0:
        return total, []

    rows = (
        conn.execute(
            select(
                customer.c.id,
                customer.c.company,
                customer.c.contact,
                customer.c.due,
                exprs["latest_fb_review_on"].label("review_on"),
                exprs["latest_fb_type"].label("reply_type"),
            )
            .where(*filters)
            .order_by(customer.c.due.asc(), customer.c.id.asc())
            .limit(limit)
        )
        .mappings()
        .all()
    )
    deferred = [
        {
            "customer_id": int(r["id"]),
            "company": r["company"],
            "contact": r["contact"],
            "due": r["due"],
            "review_on": r["review_on"],
            "reply_label": REPLIES.get(str(r["reply_type"] or ""), ""),
        }
        for r in rows
    ]
    return total, deferred


def build_priority_queue(
    conn: Connection,
    tenant_id: int,
    owner: str,
    tz_name: str | None = None,
    *,
    q: str = "",
    bucket: str = "all",
    page: int = 1,
    page_size: int = 50,
    today: str | None = None,
    include_body: bool = True,
) -> dict[str, Any]:
    """Build deterministic, DB-filtered, DB-sorted, DB-paginated priority queue (R06 / F7)."""
    day_str = today or today_iso(tz_name)
    exprs = priority_sql_expressions(tz_name, day_str)

    filters = [
        task.c.tenant_id == tenant_id,
        task.c.state == "pending",
        customer.c.tenant_id == tenant_id,
        customer.c.owner == owner,
    ]
    search = _search_condition(q)
    if search is not None:
        filters.append(search)

    join_base = task.join(
        customer,
        and_(customer.c.tenant_id == task.c.tenant_id, customer.c.id == task.c.customer_id),
    )

    # 1. Pure SQL aggregate counts across buckets (never fetches email bodies)
    bucket_col = exprs["bucket_expr"].label("bucket")
    count_rows = (
        conn.execute(
            select(bucket_col, func.count().label("cnt"))
            .select_from(join_base)
            .where(*filters)
            .group_by(exprs["bucket_expr"])
        )
        .mappings()
        .all()
    )
    bucket_counts = {"priority": 0, "normal": 0, "hold": 0, "excluded": 0}
    for cr in count_rows:
        key = str(cr["bucket"])
        if key in bucket_counts:
            bucket_counts[key] = int(cr["cnt"])

    deferred_count, deferred_customers = count_deferred_customers(
        conn, tenant_id, owner=owner, tz_name=tz_name, today=day_str, limit=50
    )

    # 2. Pure SQL deterministic ordering & LIMIT/OFFSET pagination over task IDs ONLY
    page_filters = list(filters)
    if bucket in ("priority", "normal", "hold"):
        page_filters.append(exprs["bucket_expr"] == bucket)
        total_selected = bucket_counts[bucket]
    else:
        page_filters.append(exprs["bucket_expr"] != "excluded")
        total_selected = bucket_counts["priority"] + bucket_counts["normal"] + bucket_counts["hold"]

    offset = (page - 1) * page_size
    page_task_ids = [
        int(tid)
        for tid in conn.execute(
            select(task.c.id)
            .select_from(join_base)
            .where(*page_filters)
            .order_by(
                exprs["bucket_rank"].asc(),
                exprs["tier_rank"].asc(),
                exprs["hold_rank"].asc(),
                exprs["expected_sort"].asc(),
                exprs["review_sort"].asc(),
                exprs["due_sort"].asc(),
                task.c.id.asc(),
            )
            .limit(page_size)
            .offset(offset)
        ).scalars()
    ]

    if not page_task_ids:
        return {
            "today": day_str,
            "timezone": tz_name or "Asia/Shanghai",
            "bucket": bucket,
            "counts": {
                "priority": bucket_counts["priority"],
                "normal": bucket_counts["normal"],
                "hold": bucket_counts["hold"],
                "total": bucket_counts["priority"] + bucket_counts["normal"] + bucket_counts["hold"],
                "excluded": bucket_counts["excluded"],
                "deferred_review": deferred_count,
            },
            "items": [],
            "total_selected": total_selected,
            "deferred_customers": deferred_customers,
        }

    # 3. Hydrate full task details ONLY for the <= page_size IDs on this page
    select_cols: list[Any] = [
        task.c.id.label("task_id"),
        task.c.version,
        task.c.subject,
        customer.c.id.label("customer_id"),
        customer.c.company,
        customer.c.contact,
        customer.c.email,
        customer.c.due,
        customer.c.note,
        customer.c.blocked,
        assignment.c.agent_name,
        insight.c.source,
        insight.c.recommendation,
        article.c.title.label("citation"),
        article.c.source.label("citation_source"),
        article.c.updated_at.label("citation_updated_at"),
    ]
    if include_body:
        select_cols.append(task.c.body)

    hydrated_rows = (
        conn.execute(
            select(*select_cols)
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
            .where(task.c.tenant_id == tenant_id, task.c.id.in_(page_task_ids))
        )
        .mappings()
        .all()
    )
    by_tid = {int(r["task_id"]): dict(r) for r in hydrated_rows}
    ordered_rows = [by_tid[tid] for tid in page_task_ids if tid in by_tid]

    customer_stubs = [
        {
            "id": int(r["customer_id"]),
            "email": r["email"],
            "blocked": r["blocked"],
        }
        for r in ordered_rows
    ]
    eligibilities, latest_deals, latest_replies = evaluate_customers_eligibility(
        conn, tenant_id, customer_stubs, tz_name, today=day_str
    )

    cids = sorted({int(r["customer_id"]) for r in ordered_rows})
    pending_memories_by_cid: dict[int, list[str]] = {}
    obstacles_by_cid: dict[int, str] = {}
    if cids:
        mem_rows = (
            conn.execute(
                select(client_memory.c.customer_id, client_memory.c.content)
                .where(
                    client_memory.c.tenant_id == tenant_id,
                    client_memory.c.customer_id.in_(cids),
                    client_memory.c.kind == "待确认事项",
                )
                .order_by(client_memory.c.id.desc())
            )
            .mappings()
            .all()
        )
        for m in mem_rows:
            pending_memories_by_cid.setdefault(int(m["customer_id"]), []).append(str(m["content"]))

        port_rows = (
            conn.execute(
                select(portrait.c.customer_id, portrait.c.obstacle).where(
                    portrait.c.tenant_id == tenant_id,
                    portrait.c.customer_id.in_(cids),
                )
            )
            .mappings()
            .all()
        )
        for p in port_rows:
            if p["obstacle"]:
                obstacles_by_cid[int(p["customer_id"])] = str(p["obstacle"])

    page_items: list[dict[str, Any]] = []
    for row in ordered_rows:
        cid = int(row["customer_id"])
        tid = int(row["task_id"])
        elig = eligibilities[cid]
        deal_info = latest_deals.get(cid)
        reply = latest_replies.get(cid)
        classified = classify_priority_item(
            task_id=tid,
            due=row["due"],
            eligibility=elig,
            deal_info=deal_info,
            reply=reply,
            today=day_str,
            pending_memories=pending_memories_by_cid.get(cid),
            obstacle=obstacles_by_cid.get(cid, ""),
        )
        if classified is None:
            continue
        item: dict[str, Any] = {
            "id": tid,
            "task_id": tid,
            "cid": cid,
            "customer_id": cid,
            "version": int(row["version"]),
            "company": row["company"],
            "contact": row["contact"],
            "email": row["email"],
            "due": row["due"],
            "note": row["note"],
            "subject": row["subject"],
            "agent_name": row["agent_name"],
            "source": row["source"],
            "recommendation": row["recommendation"],
            "citation": row["citation"],
            "citation_source": row["citation_source"],
            "citation_updated_at": row["citation_updated_at"],
            "bucket": classified["bucket"],
            "priority": classified["priority"],
            "tier": classified["tier"],
            "overdue_days": classified["overdue_days"],
            "eligibility_code": classified["eligibility_code"],
            "hold": classified["hold"],
            "review_on": classified["review_on"],
            "reasons": classified["reasons"],
            "recommended_action": classified["recommended_action"],
            "deal": (
                {
                    "stage": int(deal_info["stage"]),
                    "label": STAGES[int(deal_info["stage"])],
                    "expected": deal_info["expected"],
                }
                if deal_info
                else None
            ),
            "reply": reply,
        }
        if include_body:
            item["body"] = row["body"]
        page_items.append(item)

    return {
        "today": day_str,
        "timezone": tz_name or "Asia/Shanghai",
        "bucket": bucket,
        "counts": {
            "priority": bucket_counts["priority"],
            "normal": bucket_counts["normal"],
            "hold": bucket_counts["hold"],
            "total": bucket_counts["priority"] + bucket_counts["normal"] + bucket_counts["hold"],
            "excluded": bucket_counts["excluded"],
            "deferred_review": deferred_count,
        },
        "items": page_items,
        "total_selected": total_selected,
        "deferred_customers": deferred_customers,
    }
