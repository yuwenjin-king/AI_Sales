"""Canonical customer contact eligibility evaluation (T02).

Single source of truth for deciding whether a customer is eligible for outreach,
should be held temporarily, or must be excluded from automated follow-ups.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.engine import Connection

from ai_sales.core.time import day_bounds_utc, format_local, today_iso
from ai_sales.db.tables import agent_feedback, customer, deal, delivery, task, unsubscribe
from ai_sales.services.ai.followup import REPLIES, REVIEW_DAYS, latest_reply
from ai_sales.services.compliance import is_unsubscribed

ELIGIBLE = "eligible"
HOLD = "hold"
EXCLUDED = "excluded"


def decide_eligibility(
    *,
    blocked: bool,
    unsubscribed: bool,
    deal_stage: int | None,
    active_delivery_status: str | None,
    sent_today: bool,
    reply: dict[str, Any] | None,
    today: str,
) -> dict[str, Any]:
    """Pure deterministic eligibility decision given normalized CRM signals.

    Precedence order:
    1. Unsubscribed / blocked -> excluded
    2. Closed deal (won/lost, stage >= 4) -> excluded
    3. Unknown delivery -> hold (requires provider verification)
    4. In-flight delivery (queued/sending) -> hold
    5. Same-day accepted delivery -> hold
    6. Active feedback review window (needs_time / not_interested, review_on > today) -> hold
    7. Otherwise -> eligible
    """
    is_suppressed = bool(blocked or unsubscribed)
    is_closed = deal_stage is not None and int(deal_stage) >= 4
    reply_review_on = str(reply["review_on"]) if reply and reply.get("review_on") else None
    reply_id = int(reply["id"]) if reply and reply.get("id") is not None else None

    if is_suppressed:
        return {
            "status": EXCLUDED,
            "code": "unsubscribed_or_blocked",
            "hold": "",
            "review_on": None,
            "reply_id": reply_id,
            "unsubscribed": True,
            "deal_closed": is_closed,
            "delivery_status": active_delivery_status or ("accepted" if sent_today else None),
            "reason": "客户已退订或标记拒收，停止一切外联。",
            "recommended_action": "停止联系",
        }

    if is_closed:
        return {
            "status": EXCLUDED,
            "code": "deal_closed",
            "hold": "",
            "review_on": None,
            "reply_id": reply_id,
            "unsubscribed": False,
            "deal_closed": True,
            "delivery_status": active_delivery_status or ("accepted" if sent_today else None),
            "reason": "客户最近商机已结单（赢单/输单），不进入待办跟进。",
            "recommended_action": "商机已结单，停止跟进",
        }

    if active_delivery_status == "unknown":
        return {
            "status": HOLD,
            "code": "delivery_unknown",
            "hold": "上一封邮件状态待核对（投递结果未知），请先向邮件服务商核对，暂缓联系。",
            "review_on": None,
            "reply_id": reply_id,
            "unsubscribed": False,
            "deal_closed": False,
            "delivery_status": "unknown",
            "reason": "存在投递状态未知（unknown）的邮件，核实前严禁重复发送。",
            "recommended_action": "前往发件箱向邮件服务商核对投递结果",
        }

    if active_delivery_status in ("queued", "sending"):
        return {
            "status": HOLD,
            "code": "delivery_in_flight",
            "hold": "上一封邮件仍在发送或状态待核对，建议暂缓联系。",
            "review_on": None,
            "reply_id": reply_id,
            "unsubscribed": False,
            "deal_closed": False,
            "delivery_status": active_delivery_status,
            "reason": f"上一封邮件处于排队/发送中（{active_delivery_status}），避免并发重复触达。",
            "recommended_action": "等待当前邮件投递完成或撤销排队",
        }

    if sent_today:
        return {
            "status": HOLD,
            "code": "sent_today",
            "hold": "今天已有邮件被渠道受理，建议暂缓重复联系。",
            "review_on": None,
            "reply_id": reply_id,
            "unsubscribed": False,
            "deal_closed": False,
            "delivery_status": "accepted",
            "reason": "今天已有邮件被渠道受理，同日不建议重复发送。",
            "recommended_action": "今日已受理外发，暂缓重复联系",
        }

    if (
        reply
        and reply.get("type") in REVIEW_DAYS
        and reply_review_on
        and reply_review_on > today
    ):
        label = str(reply.get("label") or reply["type"])
        return {
            "status": HOLD,
            "code": "feedback_wait",
            "hold": f"客户反馈「{label}」，建议 {reply_review_on} 再评估，暂不生成外联问句。",
            "review_on": reply_review_on,
            "reply_id": reply_id,
            "unsubscribed": False,
            "deal_closed": False,
            "delivery_status": None,
            "reason": f"客户反馈「{label}」，复查日期 {reply_review_on} 尚未到达。",
            "recommended_action": f"暂缓外联，建议延后至 {reply_review_on} 复查",
        }

    return {
        "status": ELIGIBLE,
        "code": "eligible",
        "hold": "",
        "review_on": None,
        "reply_id": reply_id,
        "unsubscribed": False,
        "deal_closed": False,
        "delivery_status": None,
        "reason": "",
        "recommended_action": "",
    }


def evaluate_customer_eligibility(
    conn: Connection,
    tenant_id: int,
    cid: int,
    tz_name: str | None = None,
    *,
    today: str | None = None,
    contact_row: dict[str, Any] | None = None,
    deal_row: dict[str, Any] | None = None,
    reply: dict[str, Any] | None = None,
    load_reply: bool = True,
    exclude_task_id: int | None = None,
) -> dict[str, Any]:
    """Evaluate canonical contact eligibility for a single customer."""
    day_str = today or today_iso(tz_name)
    start_utc, end_utc = day_bounds_utc(day_str, tz_name)

    if contact_row is None:
        raw_contact = (
            conn.execute(
                select(customer.c.email, customer.c.blocked).where(
                    customer.c.tenant_id == tenant_id,
                    customer.c.id == cid,
                )
            )
            .mappings()
            .first()
        )
        contact_row = dict(raw_contact) if raw_contact else {"email": "", "blocked": 1}

    email_str = str(contact_row.get("email") or "").strip().lower()
    blocked = bool(contact_row.get("blocked"))
    unsub = bool(email_str and is_unsubscribed(conn, tenant_id, email_str))

    if deal_row is None:
        raw_deal = (
            conn.execute(
                select(deal.c.stage, deal.c.expected)
                .where(deal.c.tenant_id == tenant_id, deal.c.customer_id == cid)
                .order_by(deal.c.id.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        deal_row = dict(raw_deal) if raw_deal else None

    deliv_conds = [
        task.c.tenant_id == tenant_id,
        task.c.customer_id == cid,
        or_(
            delivery.c.status.in_(["queued", "sending", "unknown"]),
            and_(
                delivery.c.status == "accepted",
                delivery.c.updated >= start_utc,
                delivery.c.updated < end_utc,
            ),
        ),
    ]
    if exclude_task_id is not None:
        deliv_conds.append(task.c.id != int(exclude_task_id))

    deliv_rows = (
        conn.execute(
            select(delivery.c.status)
            .select_from(task.join(delivery, delivery.c.task_id == task.c.id))
            .where(*deliv_conds)
            .order_by(delivery.c.updated.desc())
        )
        .scalars()
        .all()
    )
    statuses = [str(s) for s in deliv_rows]
    active_delivery: str | None = None
    if "unknown" in statuses:
        active_delivery = "unknown"
    elif "sending" in statuses:
        active_delivery = "sending"
    elif "queued" in statuses:
        active_delivery = "queued"
    sent_today = "accepted" in statuses

    if reply is None and load_reply:
        reply = latest_reply(conn, tenant_id, cid, tz_name)

    return decide_eligibility(
        blocked=blocked,
        unsubscribed=unsub,
        deal_stage=int(deal_row["stage"]) if deal_row else None,
        active_delivery_status=active_delivery,
        sent_today=sent_today,
        reply=reply,
        today=day_str,
    )


def evaluate_customers_eligibility(
    conn: Connection,
    tenant_id: int,
    customer_rows: list[dict[str, Any]],
    tz_name: str | None = None,
    *,
    today: str | None = None,
) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
    """Batch-evaluate eligibility, latest deals, and latest replies for customers.

    Returns ``(eligibilities_by_cid, latest_deals_by_cid, latest_replies_by_cid)``
    using bounded indexed queries without N+1 roundtrips.
    """
    if not customer_rows:
        return {}, {}, {}

    day_str = today or today_iso(tz_name)
    start_utc, end_utc = day_bounds_utc(day_str, tz_name)
    cids = sorted({int(r["id"]) for r in customer_rows})
    emails = sorted({str(r["email"]).strip().lower() for r in customer_rows if r.get("email")})

    # 1. Unsubscribed emails
    unsub_emails: set[str] = set()
    if emails:
        unsub_rows = (
            conn.execute(
                select(func.lower(unsubscribe.c.email)).where(
                    unsubscribe.c.tenant_id == tenant_id,
                    func.lower(unsubscribe.c.email).in_(emails),
                )
            )
            .scalars()
            .all()
        )
        unsub_emails = {str(e).strip().lower() for e in unsub_rows}

    # 2. Latest deal per customer
    latest_deals: dict[int, dict[str, Any]] = {}
    deal_rows = (
        conn.execute(
            select(deal.c.id, deal.c.customer_id, deal.c.stage, deal.c.expected, deal.c.title, deal.c.cents)
            .where(deal.c.tenant_id == tenant_id, deal.c.customer_id.in_(cids))
            .order_by(deal.c.customer_id.asc(), deal.c.id.desc())
        )
        .mappings()
        .all()
    )
    for d in deal_rows:
        cid = int(d["customer_id"])
        if cid not in latest_deals:
            latest_deals[cid] = dict(d)

    # 3. Active / same-day accepted deliveries per customer
    deliv_by_cid: dict[int, set[str]] = {}
    deliv_rows = (
        conn.execute(
            select(task.c.customer_id, delivery.c.status)
            .select_from(task.join(delivery, delivery.c.task_id == task.c.id))
            .where(
                task.c.tenant_id == tenant_id,
                task.c.customer_id.in_(cids),
                or_(
                    delivery.c.status.in_(["queued", "sending", "unknown"]),
                    and_(
                        delivery.c.status == "accepted",
                        delivery.c.updated >= start_utc,
                        delivery.c.updated < end_utc,
                    ),
                ),
            )
        )
        .mappings()
        .all()
    )
    for row in deliv_rows:
        cid = int(row["customer_id"])
        deliv_by_cid.setdefault(cid, set()).add(str(row["status"]))

    # 4. Latest classified reply per customer
    latest_replies: dict[int, dict[str, Any]] = {}
    fb_rows = (
        conn.execute(
            select(
                agent_feedback.c.id,
                agent_feedback.c.customer_id,
                agent_feedback.c.feedback_type,
                agent_feedback.c.created_at,
                agent_feedback.c.review_on,
            )
            .where(
                agent_feedback.c.tenant_id == tenant_id,
                agent_feedback.c.customer_id.in_(cids),
                agent_feedback.c.feedback_type.in_(tuple(REPLIES)),
            )
            .order_by(agent_feedback.c.customer_id.asc(), agent_feedback.c.id.desc())
        )
        .mappings()
        .all()
    )
    for fb in fb_rows:
        cid = int(fb["customer_id"])
        if cid in latest_replies:
            continue
        kind = str(fb["feedback_type"])
        stamp = format_local(fb["created_at"], tz_name)
        if not stamp:
            continue
        recorded_day = date.fromisoformat(stamp[:10])
        suggested = (
            (recorded_day + timedelta(days=REVIEW_DAYS[kind])).isoformat()
            if kind in REVIEW_DAYS
            else None
        )
        latest_replies[cid] = {
            "id": int(fb["id"]),
            "type": kind,
            "label": REPLIES[kind],
            "recorded_on": recorded_day.isoformat(),
            "review_on": fb["review_on"] or suggested,
        }

    # 5. Evaluate every customer with the canonical pure decision rule
    eligibilities: dict[int, dict[str, Any]] = {}
    for cust_row in customer_rows:
        cid = int(cust_row["id"])
        email_key = str(cust_row.get("email") or "").strip().lower()
        statuses = deliv_by_cid.get(cid, set())
        active_delivery: str | None = None
        if "unknown" in statuses:
            active_delivery = "unknown"
        elif "sending" in statuses:
            active_delivery = "sending"
        elif "queued" in statuses:
            active_delivery = "queued"
        sent_today = "accepted" in statuses
        deal_info = latest_deals.get(cid)
        eligibilities[cid] = decide_eligibility(
            blocked=bool(cust_row.get("blocked")),
            unsubscribed=email_key in unsub_emails,
            deal_stage=int(deal_info["stage"]) if deal_info else None,
            active_delivery_status=active_delivery,
            sent_today=sent_today,
            reply=latest_replies.get(cid),
            today=day_str,
        )

    return eligibilities, latest_deals, latest_replies
