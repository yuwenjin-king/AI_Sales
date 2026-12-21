"""Deterministic, read-only sales priority queue ranking (T03).

Strictly local rule-based prioritization grounded in CRM facts:
- Never calls external LLMs per customer.
- Never fabricates win-rate or churn probability percentages.
- Filters strictly by ``tenant_id`` and ``owner`` (or authorized team scope) in DB.
- Uses T02 canonical contact eligibility before ranking.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.engine import Connection

from ai_sales.core.time import today_iso
from ai_sales.db.tables import (
    article,
    assignment,
    citation,
    client_memory,
    customer,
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
) -> tuple[int, list[dict[str, Any]]]:
    """Count and list confirmed deferred customers (due > today, no pending task, active review_on > today).

    Strictly read-only; never creates tasks or drafts.
    """
    day_str = today or today_iso(tz_name)
    pending_exists = exists(
        select(task.c.id).where(
            task.c.tenant_id == customer.c.tenant_id,
            task.c.customer_id == customer.c.id,
            task.c.state == "pending",
        )
    )
    unsub_exists = exists(
        select(unsubscribe.c.id).where(
            unsubscribe.c.tenant_id == customer.c.tenant_id,
            func.lower(unsubscribe.c.email) == func.lower(customer.c.email),
        )
    )
    filters = [
        customer.c.tenant_id == tenant_id,
        customer.c.blocked == 0,
        customer.c.due > day_str,
        ~pending_exists,
        ~unsub_exists,
    ]
    if owner is not None:
        filters.append(customer.c.owner == owner)
    elif owners is not None:
        if not owners:
            return 0, []
        filters.append(customer.c.owner.in_(owners))

    candidates = (
        conn.execute(
            select(
                customer.c.id,
                customer.c.company,
                customer.c.contact,
                customer.c.email,
                customer.c.owner,
                customer.c.due,
                customer.c.blocked,
            )
            .where(*filters)
            .order_by(customer.c.due.asc(), customer.c.id.asc())
        )
        .mappings()
        .all()
    )
    if not candidates:
        return 0, []

    rows = [dict(r) for r in candidates]
    eligibilities, _deals, replies = evaluate_customers_eligibility(
        conn, tenant_id, rows, tz_name, today=day_str
    )
    deferred: list[dict[str, Any]] = []
    for row in rows:
        cid = int(row["id"])
        elig = eligibilities.get(cid)
        rep = replies.get(cid)
        if elig and elig["code"] == "feedback_wait" and rep and rep.get("review_on"):
            deferred.append(
                {
                    "customer_id": cid,
                    "company": row["company"],
                    "contact": row["contact"],
                    "due": row["due"],
                    "review_on": rep["review_on"],
                    "reply_label": rep["label"],
                }
            )
    return len(deferred), deferred[:limit]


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
) -> dict[str, Any]:
    """Build deterministic, DB-scoped, read-only priority queue for a sales owner."""
    day_str = today or today_iso(tz_name)
    filters = [
        customer.c.tenant_id == tenant_id,
        customer.c.owner == owner,
        task.c.state == "pending",
    ]
    search = _search_condition(q)
    if search is not None:
        filters.append(search)

    rows = (
        conn.execute(
            select(
                task.c.id.label("task_id"),
                task.c.version,
                task.c.subject,
                task.c.body,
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
            .where(*filters)
            .order_by(task.c.id.asc())
        )
        .mappings()
        .all()
    )

    task_rows = [dict(r) for r in rows]
    customer_stubs = [
        {
            "id": int(r["customer_id"]),
            "email": r["email"],
            "blocked": r["blocked"],
        }
        for r in task_rows
    ]
    eligibilities, latest_deals, latest_replies = evaluate_customers_eligibility(
        conn, tenant_id, customer_stubs, tz_name, today=day_str
    )

    cids = sorted({int(r["customer_id"]) for r in task_rows})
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

    buckets: dict[str, list[dict[str, Any]]] = {"priority": [], "normal": [], "hold": []}
    excluded_count = 0

    for row in task_rows:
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
            excluded_count += 1
            continue
        item = {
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
            "body": row["body"],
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
            "_sort_key": classified["_sort_key"],
        }
        buckets[classified["bucket"]].append(item)

    for key in ("priority", "normal", "hold"):
        buckets[key].sort(key=lambda x: x["_sort_key"])
        for x in buckets[key]:
            x.pop("_sort_key", None)

    deferred_count, deferred_customers = count_deferred_customers(
        conn, tenant_id, owner=owner, tz_name=tz_name, today=day_str
    )

    if bucket in ("priority", "normal", "hold"):
        selected = buckets[bucket]
    else:
        selected = [*buckets["priority"], *buckets["normal"], *buckets["hold"]]

    total_selected = len(selected)
    offset = (page - 1) * page_size
    page_items = selected[offset : offset + page_size]

    return {
        "today": day_str,
        "timezone": tz_name or "Asia/Shanghai",
        "bucket": bucket,
        "counts": {
            "priority": len(buckets["priority"]),
            "normal": len(buckets["normal"]),
            "hold": len(buckets["hold"]),
            "total": len(buckets["priority"]) + len(buckets["normal"]) + len(buckets["hold"]),
            "excluded": excluded_count,
            "deferred_review": deferred_count,
        },
        "items": page_items,
        "total_selected": total_selected,
        "deferred_customers": deferred_customers,
    }
