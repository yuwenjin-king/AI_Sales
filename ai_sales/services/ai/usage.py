"""LLM token usage accounting and per-tenant monthly budget governance."""

from __future__ import annotations

import logging
from datetime import datetime, time, timezone
from typing import Any

from sqlalchemy import Engine, case, func, insert, select
from sqlalchemy.engine import Connection

from ai_sales.core.time import format_local, local_now, tz_for, utc_now
from ai_sales.db import set_rls_tenant
from ai_sales.db.tables import llm_usage

log = logging.getLogger("sales.llm.usage")


class BudgetExceededError(ValueError):
    """Raised when a workspace has exhausted its monthly LLM token budget."""


def estimate_tokens(text: str) -> int:
    """Fallback token estimator when an OpenAI-compatible provider omits `usage`."""
    cleaned = text.strip()
    if not cleaned:
        return 0
    return max(1, (len(cleaned) + 1) // 2)


def month_bounds_utc(tz_name: str | None = None) -> tuple[datetime, datetime]:
    tz = tz_for(tz_name)
    now_local = local_now(tz_name)
    start_local = datetime.combine(now_local.date().replace(day=1), time.min, tzinfo=tz)
    if now_local.month == 12:
        next_month = now_local.date().replace(year=now_local.year + 1, month=1, day=1)
    else:
        next_month = now_local.date().replace(month=now_local.month + 1, day=1)
    end_local = datetime.combine(next_month, time.min, tzinfo=tz)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def monthly_tokens_used(conn: Connection, tenant_id: int, tz_name: str | None = None) -> int:
    start_utc, end_utc = month_bounds_utc(tz_name)
    total = conn.execute(
        select(func.coalesce(func.sum(llm_usage.c.total_tokens), 0)).where(
            llm_usage.c.tenant_id == tenant_id,
            llm_usage.c.created_at >= start_utc,
            llm_usage.c.created_at < end_utc,
        )
    ).scalar()
    return int(total or 0)


def check_monthly_budget(conn: Connection, tenant_id: int, limit: int, tz_name: str | None = None) -> None:
    if limit <= 0 or tenant_id <= 0:
        return
    if monthly_tokens_used(conn, tenant_id, tz_name) >= limit:
        raise BudgetExceededError("本月模型 Token 额度已用完，请联系管理员调整限额")


def record_usage(
    engine: Engine | None,
    *,
    tenant_id: int,
    model: str,
    purpose: str,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    latency_ms: int,
    status: str,
) -> None:
    """Persist an LLM call telemetry record in an isolated short transaction."""
    if engine is None or tenant_id <= 0:
        return
    try:
        with engine.begin() as conn:
            set_rls_tenant(conn, tenant_id)
            conn.execute(
                insert(llm_usage).values(
                    tenant_id=tenant_id,
                    model=model[:160],
                    purpose=purpose[:40],
                    prompt_tokens=max(0, int(prompt_tokens)),
                    completion_tokens=max(0, int(completion_tokens)),
                    total_tokens=max(0, int(total_tokens)),
                    latency_ms=max(0, int(latency_ms)),
                    status=status[:24],
                    created_at=utc_now(),
                )
            )
    except Exception:
        log.exception("写入 LLM 用量记录失败 tenant=%s model=%s", tenant_id, model)


def usage_summary(
    conn: Connection,
    tenant_id: int,
    *,
    tz_name: str | None = None,
    monthly_limit: int = 0,
    limit_recent: int = 30,
) -> dict[str, Any]:
    start_utc, end_utc = month_bounds_utc(tz_name)
    agg = (
        conn.execute(
            select(
                func.count().label("calls"),
                func.count(case((llm_usage.c.status != "ok", 1))).label("errors"),
                func.coalesce(func.sum(llm_usage.c.prompt_tokens), 0).label("prompt_tokens"),
                func.coalesce(func.sum(llm_usage.c.completion_tokens), 0).label("completion_tokens"),
                func.coalesce(func.sum(llm_usage.c.total_tokens), 0).label("total_tokens"),
                func.coalesce(func.avg(llm_usage.c.latency_ms), 0).label("avg_latency_ms"),
            ).where(
                llm_usage.c.tenant_id == tenant_id,
                llm_usage.c.created_at >= start_utc,
                llm_usage.c.created_at < end_utc,
            )
        )
        .mappings()
        .one()
    )
    by_model_rows = (
        conn.execute(
            select(
                llm_usage.c.model,
                func.count().label("calls"),
                func.count(case((llm_usage.c.status != "ok", 1))).label("errors"),
                func.coalesce(func.sum(llm_usage.c.total_tokens), 0).label("total_tokens"),
                func.coalesce(func.avg(llm_usage.c.latency_ms), 0).label("avg_latency_ms"),
            )
            .where(
                llm_usage.c.tenant_id == tenant_id,
                llm_usage.c.created_at >= start_utc,
                llm_usage.c.created_at < end_utc,
            )
            .group_by(llm_usage.c.model)
            .order_by(func.sum(llm_usage.c.total_tokens).desc())
        )
        .mappings()
        .all()
    )
    recent_rows = (
        conn.execute(
            select(llm_usage)
            .where(llm_usage.c.tenant_id == tenant_id)
            .order_by(llm_usage.c.id.desc())
            .limit(limit_recent)
        )
        .mappings()
        .all()
    )

    total_tokens = int(agg["total_tokens"] or 0)
    remaining = max(0, monthly_limit - total_tokens) if monthly_limit > 0 else None
    return {
        "month": local_now(tz_name).strftime("%Y-%m"),
        "monthly_limit": monthly_limit,
        "remaining_tokens": remaining,
        "calls": int(agg["calls"] or 0),
        "errors": int(agg["errors"] or 0),
        "prompt_tokens": int(agg["prompt_tokens"] or 0),
        "completion_tokens": int(agg["completion_tokens"] or 0),
        "total_tokens": total_tokens,
        "avg_latency_ms": round(float(agg["avg_latency_ms"] or 0.0), 1),
        "by_model": [
            {
                "model": r["model"],
                "calls": int(r["calls"]),
                "errors": int(r["errors"]),
                "total_tokens": int(r["total_tokens"]),
                "avg_latency_ms": round(float(r["avg_latency_ms"] or 0.0), 1),
            }
            for r in by_model_rows
        ],
        "recent": [
            {
                "id": r["id"],
                "model": r["model"],
                "purpose": r["purpose"],
                "prompt_tokens": r["prompt_tokens"],
                "completion_tokens": r["completion_tokens"],
                "total_tokens": r["total_tokens"],
                "latency_ms": r["latency_ms"],
                "status": r["status"],
                "created_at": format_local(r["created_at"], tz_name),
            }
            for r in recent_rows
        ],
    }
