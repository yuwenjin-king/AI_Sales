"""Shared domain constants and SQLAlchemy Core helper queries."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.engine import Connection

from ai_sales.core.context import RequestContext, get_subscription
from ai_sales.core.errors import ForbiddenError, NotFoundError
from ai_sales.core.time import utc_now
from ai_sales.db.tables import citation, customer, delivery, member, message, task, workspace

STAGES = ("需求确认", "方案演示", "商务报价", "签约洽谈", "赢单", "输单")
ACTIONS = (
    "确认使用场景、决策人及采购时间。",
    "约定演示时间，核对验收标准和参与人员。",
    "核对采购范围、预算和报价有效期。",
    "确认合同审批节点及预计签约时间。",
    "安排交付交接，停止售前跟进。",
    "记录流失原因，停止常规跟进。",
)
FIELDS = ["公司", "联系人", "邮箱", "跟进日期", "沟通摘要"]
NODES = {"draft": "跟进正文", "knowledge": "引用产品说明", "extra": "附加话术"}
CONDITIONS = {"contains": "摘要包含", "empty": "未填写摘要", "overdue": "已逾期", "always": "所有到期客户"}
KINDS = ("沟通偏好", "客户需求", "待确认事项")


def seats_full(conn: Connection, tenant_id: int) -> bool:
    active_count = (
        conn.execute(
            select(func.count())
            .select_from(member)
            .where(member.c.tenant_id == tenant_id, member.c.active == 1)
        ).scalar()
        or 0
    )
    return int(active_count) >= int(get_subscription(conn, tenant_id)["seats"])


def digest_text(value: str) -> str:
    """Stable SHA-256 hex digest for an approval-bound text field."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def approval_content_digest(*, recipient: str, channel: str, subject: str, body: str) -> str:
    """Digest of the exact outbound content approved by a salesperson."""
    canonical = json.dumps(
        [recipient, channel, subject, body], ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def invalidate_workspace(conn: Connection, tenant_id: int) -> None:
    """Bump workspace revision and invalidate stale drafts/approvals and queued sends."""
    now = utc_now()
    conn.execute(
        update(workspace).where(workspace.c.id == tenant_id).values(revision=workspace.c.revision + 1)
    )
    conn.execute(
        update(task)
        .where(task.c.tenant_id == tenant_id, task.c.state == "pending")
        .values(version=task.c.version + 1)
    )
    conn.execute(
        update(message)
        .where(
            message.c.tenant_id == tenant_id,
            message.c.invalidated_at.is_(None),
        )
        .values(invalidated_at=now, invalidation_reason="workspace_changed")
    )
    task_ids = select(task.c.id).where(task.c.tenant_id == tenant_id)
    conn.execute(
        update(delivery)
        .where(delivery.c.status == "queued", delivery.c.task_id.in_(task_ids))
        .values(status="cancelled", updated=now, resolution="工作区配置已变更")
    )


def invalidate_customer_contacts(
    conn: Connection, tenant_id: int, cid: int, *, reason: str = "customer_changed"
) -> None:
    """Cancel pending drafts/queued deliveries and invalidate old approvals for a customer."""
    now = utc_now()
    conn.execute(
        update(task)
        .where(task.c.tenant_id == tenant_id, task.c.customer_id == cid, task.c.state == "pending")
        .values(state="cancelled")
    )
    task_ids = select(task.c.id).where(task.c.tenant_id == tenant_id, task.c.customer_id == cid)
    conn.execute(
        update(message)
        .where(
            message.c.tenant_id == tenant_id,
            message.c.task_id.in_(task_ids),
            message.c.invalidated_at.is_(None),
        )
        .values(invalidated_at=now, invalidation_reason=reason[:120])
    )
    conn.execute(
        update(delivery)
        .where(delivery.c.status == "queued", delivery.c.task_id.in_(task_ids))
        .values(status="cancelled", updated=now)
    )


def invalidate_task_approvals(
    conn: Connection,
    tenant_id: int,
    task_id: int,
    *,
    reason: str = "draft_changed",
) -> None:
    """Invalidate every approval for one task and cancel its queued delivery."""
    now = utc_now()
    conn.execute(
        update(message)
        .where(
            message.c.tenant_id == tenant_id,
            message.c.task_id == task_id,
            message.c.invalidated_at.is_(None),
        )
        .values(invalidated_at=now, invalidation_reason=reason[:120])
    )
    conn.execute(
        update(delivery)
        .where(delivery.c.task_id == task_id, delivery.c.status == "queued")
        .values(
            status="cancelled",
            updated=now,
            resolution="审批内容已变更",
        )
    )


def owned_customer(ctx: RequestContext, cid: int | None) -> dict[str, Any]:
    if ctx.role == "manager":
        raise ForbiddenError()
    if cid is None:
        raise NotFoundError()
    row = (
        ctx.conn.execute(
            select(customer).where(
                customer.c.tenant_id == ctx.tenant,
                customer.c.owner == ctx.owner,
                customer.c.id == cid,
            )
        )
        .mappings()
        .first()
    )
    if not row:
        raise NotFoundError()
    return dict(row)


def cite(conn: Connection, tid: int, article_row: dict[str, Any] | None) -> None:
    conn.execute(delete(citation).where(citation.c.task_id == tid))
    if article_row:
        conn.execute(insert(citation).values(task_id=tid, article_id=article_row["id"]))
