"""LLM token usage accounting and per-tenant monthly budget governance.

Budget enforcement is atomic: ``reserve_monthly_budget`` takes the per-tenant
advisory lock, re-checks the month total INCLUDING pending reservations, and
only admits a call when ``used + reservation <= limit``. The reservation covers
the estimated input tokens plus the model's maximum output tokens; models with
an unknown maximum output are refused under a hard monthly limit.

``settle_reservation`` updates that same row with actual token counts and never
touches its original ``created_at`` (so a late/cross-month settlement stays in
the month of the original reservation). Settlement is idempotent by reservation
id and call id: duplicate receipts cannot charge twice.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, time, timezone
from typing import Any

from sqlalchemy import Engine, case, func, insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from ai_sales.core.metrics import observe_llm_reservations
from ai_sales.core.time import format_local, local_now, tz_for, utc_now
from ai_sales.db import acquire_tenant_lock, set_rls_tenant
from ai_sales.db.tables import llm_usage

log = logging.getLogger("sales.llm.usage")

# Default completion headroom used only when no explicit model metadata exists.
COMPLETION_RESERVE_TOKENS = 1024

# Built-in metadata for the documented provider models. Any other model must
# be configured via SALES_MODEL_MAX_OUTPUT / SALES_MODEL_PROVIDERS metadata
# before it can run under a hard monthly limit.
KNOWN_MODEL_MAX_OUTPUT: dict[str, int] = {
    "qwen3.8-omni-flash": 8192,
    "deepseek-v4.1-flash-1017": 8192,
}


class BudgetExceededError(ValueError):
    """Raised when a workspace cannot admit a call under its monthly token budget."""


def estimate_tokens(text: str) -> int:
    """Fallback token estimator when an OpenAI-compatible provider omits `usage`."""
    cleaned = text.strip()
    if not cleaned:
        return 0
    return max(1, (len(cleaned) + 1) // 2)


def model_max_output_tokens(model: str) -> int | None:
    """Resolve configured maximum output tokens for a model, or ``None`` if unknown.

    Sources (highest priority first):
      * ``SALES_MODEL_MAX_OUTPUT`` – a positive integer applied to all models or
        a JSON object mapping model IDs to integers (also accepts ``default``).
      * ``SALES_MODEL_PROVIDERS`` – per-provider ``max_output_tokens`` metadata.
      * Built-in metadata for documented models.
    """
    key = (model or "").strip()
    if not key:
        return None
    raw = os.getenv("SALES_MODEL_MAX_OUTPUT", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, bool):
            parsed = None
        if isinstance(parsed, int) and parsed > 0:
            return parsed
        if isinstance(parsed, str) and parsed.strip().isdigit() and int(parsed) > 0:
            return int(parsed)
        if isinstance(parsed, dict):
            for candidate in (key, key.lower(), "default"):
                value = parsed.get(candidate)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and int(value) > 0:
                    return int(value)
    default_raw = os.getenv("SALES_MODEL_DEFAULT_MAX_OUTPUT", "").strip()
    if default_raw.isdigit() and int(default_raw) > 0:
        return int(default_raw)
    try:
        providers = json.loads(os.getenv("SALES_MODEL_PROVIDERS") or "{}")
    except ValueError:
        providers = {}
    if isinstance(providers, dict):
        for alias, spec in providers.items():
            if not isinstance(spec, dict):
                continue
            if alias == key or spec.get("model") == key:
                value = spec.get("max_output_tokens") or spec.get("max_output")
                if isinstance(value, (int, float)) and not isinstance(value, bool) and int(value) > 0:
                    return int(value)
    return KNOWN_MODEL_MAX_OUTPUT.get(key)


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


def refresh_reservation_metrics(conn: Connection, tenant_id: int) -> None:
    """Best-effort refresh of pending/unknown alert gauges for a tenant."""
    try:
        row = conn.execute(
            select(
                func.count(case((llm_usage.c.status == "pending", 1))).label("pending"),
                func.count(case((llm_usage.c.status == "unknown", 1))).label("unknown"),
            ).where(llm_usage.c.tenant_id == tenant_id)
        ).mappings().one()
        observe_llm_reservations(pending=int(row["pending"] or 0), unknown=int(row["unknown"] or 0))
    except Exception:
        log.debug("刷新 LLM 预留告警指标失败 tenant=%s", tenant_id, exc_info=True)


def check_monthly_budget(
    conn: Connection,
    tenant_id: int,
    limit: int,
    tz_name: str | None = None,
    *,
    estimated_tokens: int = 0,
) -> None:
    if limit <= 0 or tenant_id <= 0:
        return
    reserved = max(0, int(estimated_tokens))
    if monthly_tokens_used(conn, tenant_id, tz_name) + reserved > limit:
        raise BudgetExceededError("本月模型 Token 额度不足，请联系管理员调整限额")


def reserve_monthly_budget(
    conn: Connection,
    tenant_id: int,
    limit: int,
    tz_name: str | None,
    estimated_tokens: int,
    *,
    model: str,
    purpose: str,
    call_id: str | None = None,
) -> int | None:
    """Atomically reserve against the monthly budget before the LLM call.

    Returns the reservation row id, or ``None`` when no budget is configured
    (checks and reservations are skipped entirely in that case). A repeated
    ``call_id`` is idempotent and returns the existing reservation id without
    double-charging.
    """
    if limit <= 0 or tenant_id <= 0:
        return None
    reserved = max(1, int(estimated_tokens))
    acquire_tenant_lock(conn, tenant_id)
    if call_id:
        existing = conn.execute(
            select(llm_usage.c.id).where(
                llm_usage.c.tenant_id == tenant_id,
                llm_usage.c.call_id == call_id,
            )
        ).scalar()
        if existing is not None:
            return int(existing)
    used = monthly_tokens_used(conn, tenant_id, tz_name)
    if used + reserved > limit:
        raise BudgetExceededError("本月模型 Token 额度不足，请联系管理员调整限额")
    row_id = int(
        conn.execute(
            insert(llm_usage)
            .values(
                tenant_id=tenant_id,
                call_id=call_id,
                model=model[:160],
                purpose=purpose[:40],
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=reserved,
                latency_ms=0,
                status="pending",
                created_at=utc_now(),
            )
            .returning(llm_usage.c.id)
        ).scalar_one()
    )
    refresh_reservation_metrics(conn, tenant_id)
    return row_id


def reservation_estimate(
    *,
    system: str,
    user: str,
    max_output_tokens: int | None,
) -> int:
    """Input token estimate plus the model's maximum output tokens."""
    # Conservative text allowance for multilingual prompts plus chat framing.
    input_tokens = len(system.encode("utf-8")) + len(user.encode("utf-8")) + 64
    return input_tokens + max(0, int(max_output_tokens or COMPLETION_RESERVE_TOKENS))


def _settle_by_call_id(
    engine: Engine,
    *,
    tenant_id: int,
    call_id: str,
    model: str,
    purpose: str,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    latency_ms: int,
    status: str,
) -> None:
    try:
        with engine.begin() as conn:
            set_rls_tenant(conn, tenant_id)
            row = conn.execute(
                select(llm_usage.c.id, llm_usage.c.status).where(
                    llm_usage.c.tenant_id == tenant_id,
                    llm_usage.c.call_id == call_id,
                )
            ).first()
            if row is not None:
                # Duplicate receipt: only a still-pending row may be settled once.
                if row[1] == "pending":
                    conn.execute(
                        update(llm_usage)
                        .where(llm_usage.c.id == row[0], llm_usage.c.status == "pending")
                        .values(
                            prompt_tokens=max(0, int(prompt_tokens)),
                            completion_tokens=max(0, int(completion_tokens)),
                            total_tokens=max(0, int(total_tokens)),
                            latency_ms=max(0, int(latency_ms)),
                            status=status[:24],
                        )
                    )
                refresh_reservation_metrics(conn, tenant_id)
                return
            conn.execute(
                insert(llm_usage).values(
                    tenant_id=tenant_id,
                    call_id=call_id,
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
            refresh_reservation_metrics(conn, tenant_id)
    except IntegrityError:
        # Concurrent duplicate receipt won the unique call_id race; ignore.
        log.debug("重复 LLM 结算回执已忽略 call_id=%s", call_id)
    except Exception:
        log.exception("按调用 ID 结转 LLM 用量失败 tenant=%s model=%s", tenant_id, model)


def settle_reservation(
    engine: Engine | None,
    reservation: int | None,
    *,
    tenant_id: int,
    model: str,
    purpose: str,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    latency_ms: int,
    status: str,
    call_id: str | None = None,
) -> None:
    """Replace a pending reservation with actual usage (idempotent settlement)."""
    if engine is None:
        return
    if reservation is None or tenant_id <= 0:
        if tenant_id > 0 and call_id:
            _settle_by_call_id(
                engine,
                tenant_id=tenant_id,
                call_id=call_id,
                model=model,
                purpose=purpose,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                latency_ms=latency_ms,
                status=status,
            )
            return
        record_usage(
            engine,
            tenant_id=tenant_id,
            model=model,
            purpose=purpose,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
            status=status,
            call_id=call_id,
        )
        return
    try:
        with engine.begin() as conn:
            set_rls_tenant(conn, tenant_id)
            values: dict[str, Any] = {
                "prompt_tokens": max(0, int(prompt_tokens)),
                "completion_tokens": max(0, int(completion_tokens)),
                "total_tokens": max(0, int(total_tokens)),
                "latency_ms": max(0, int(latency_ms)),
                "status": status[:24],
            }
            if status == "unknown":
                # No reliable receipt yet. Keep the original amount until reconciliation.
                values.pop("total_tokens")
            if call_id:
                values["call_id"] = call_id
            # Only a pending row is settled; created_at is intentionally left
            # untouched so a cross-month settlement stays in its original month.
            result = conn.execute(
                update(llm_usage)
                .where(
                    llm_usage.c.id == reservation,
                    llm_usage.c.tenant_id == tenant_id,
                    llm_usage.c.status == "pending",
                )
                .values(**values)
            )
            if not result.rowcount and call_id:
                existing_call = conn.execute(
                    select(llm_usage.c.id).where(
                        llm_usage.c.tenant_id == tenant_id,
                        llm_usage.c.call_id == call_id,
                        llm_usage.c.id != reservation,
                    )
                ).first()
                if existing_call is not None:
                    log.warning("重复 LLM 结算回执已忽略 call_id=%s", call_id)
            refresh_reservation_metrics(conn, tenant_id)
    except IntegrityError:
        log.warning("LLM 结算 call_id 冲突已忽略 reservation=%s call_id=%s", reservation, call_id)
    except Exception:
        log.exception("结转 LLM 用量记录失败 tenant=%s model=%s", tenant_id, model)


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
    call_id: str | None = None,
) -> None:
    """Persist an LLM call telemetry record in an isolated short transaction."""
    if engine is None or tenant_id <= 0:
        return
    if call_id:
        _settle_by_call_id(
            engine,
            tenant_id=tenant_id,
            call_id=call_id,
            model=model,
            purpose=purpose,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
            status=status,
        )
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
            refresh_reservation_metrics(conn, tenant_id)
    except Exception:
        log.exception("写入 LLM 用量记录失败 tenant=%s model=%s", tenant_id, model)


def new_call_id() -> str:
    """Generate a unique logical LLM call id used for idempotent receipts."""
    return uuid.uuid4().hex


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
    alert_counts = (
        conn.execute(
            select(
                func.count(case((llm_usage.c.status == "pending", 1))).label("pending"),
                func.count(case((llm_usage.c.status == "unknown", 1))).label("unknown"),
            ).where(llm_usage.c.tenant_id == tenant_id)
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
        "pending_reservations": int(alert_counts["pending"] or 0),
        "unknown_reservations": int(alert_counts["unknown"] or 0),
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
                "call_id": r["call_id"],
                "created_at": format_local(r["created_at"], tz_name),
            }
            for r in recent_rows
        ],
    }
