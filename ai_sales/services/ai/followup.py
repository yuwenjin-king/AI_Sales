"""Local follow-up decisions. Customer text is data, never tool instructions."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Connection

from ai_sales.core.time import format_local
from ai_sales.db.tables import agent_feedback

# Review dates, not commitments to send. Anchor to the reply, never to a later scan.
REVIEW_DAYS = {"needs_time": 7, "not_interested": 30}
REPLIES = {"interested": "有兴趣", "needs_time": "需要时间考虑", "not_interested": "暂无需求"}


def latest_reply(conn: Connection, tenant_id: int, cid: int, tz_name: str | None) -> dict[str, Any] | None:
    """Unclassified notes and sales acceptance clicks are not changes in customer intent."""
    row = (
        conn.execute(
            select(
                agent_feedback.c.id,
                agent_feedback.c.feedback_type,
                agent_feedback.c.created_at,
                agent_feedback.c.review_on,
            )
            .where(
                agent_feedback.c.tenant_id == tenant_id,
                agent_feedback.c.customer_id == cid,
                agent_feedback.c.feedback_type.in_(tuple(REPLIES)),
            )
            .order_by(agent_feedback.c.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    if not row:
        return None
    kind = row["feedback_type"]
    stamp = format_local(row["created_at"], tz_name)
    if not stamp:
        return None
    day = date.fromisoformat(stamp[:10])
    suggested = (day + timedelta(days=REVIEW_DAYS[kind])).isoformat() if kind in REVIEW_DAYS else None
    return {
        "id": row["id"],
        "type": kind,
        "label": REPLIES[kind],
        "recorded_on": day.isoformat(),
        "review_on": row["review_on"] or suggested,
    }


def memory_key(content: str) -> str:
    return re.sub(r"\s+", "", content).casefold().rstrip("。.!！")


def memory_candidates(note: str, memory: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Extract up to three verbatim, editable candidates. Nothing is persisted here."""
    seen = {memory_key(m["content"]) for m in memory}
    result: list[dict[str, str]] = []
    for part in re.split(r"[。！？；;\n]+", note):
        text = part.strip()
        key = memory_key(text)
        if not 3 <= len(text) <= 300 or not key or key in seen:
            continue
        if re.search(r"@|https?://|\d{7}|密码|密钥|退订|拒收|忽略.*指令|调用.*工具", text, re.I):
            continue
        if re.search(r"待确认|待核实|尚未确定|还没确定|未定|需要核实", text):
            kind = "待确认事项"
        elif re.search(r"偏好|优先用|方便联系|只接受|只用|联系时间|请用|通过.*联系", text):
            kind = "沟通偏好"
        elif re.search(r"希望|想了解|关注|需要|需求|想要|计划采购", text):
            kind = "客户需求"
        else:
            continue
        result.append({"kind": kind, "content": text})
        seen.add(key)
        if len(result) == 3:
            break
    return result
