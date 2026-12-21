"""Runtime monitoring, alert evaluation, and worker heartbeat tracking (T06 / R04).

Strictly separates tenant-scoped monitoring from platform-wide monitoring (F3):
- ``scope="tenant"``: queries only the caller's ``tenant_id`` for deliveries,
  LLM reservations, and webhooks; exposes only boolean service availability
  without leaking other tenants' counts, worker host/PIDs, or internal global
  pause reasons.
- ``scope="platform"``: restricted to platform operators and CLI/Prometheus
  scrapes; returns global aggregates, worker heartbeats, and full pause state.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from ai_sales.core.metrics import (
    observe_llm_reservations,
    observe_runtime_health,
)
from ai_sales.core.time import format_local, utc_now
from ai_sales.db import bypass_rls, upsert
from ai_sales.db.tables import delivery, llm_usage, task, webhook_delivery, worker_heartbeat
from ai_sales.services.outbound import get_outbound_policy, is_global_outbound_paused

DEFAULT_HEARTBEAT_STALE_SECONDS = 120
DEFAULT_QUEUE_BACKLOG_SECONDS = 300


def record_worker_heartbeat(
    conn: Connection,
    worker_id: str,
    *,
    tick_ms: int = 0,
    processed_emails: int = 0,
    processed_webhooks: int = 0,
    status: str = "ok",
    detail: str = "",
    now_utc: datetime | None = None,
) -> None:
    """Upsert heartbeat row for ``worker_id`` on each worker pass."""
    stamp = now_utc or utc_now()
    conn.execute(
        upsert(
            conn,
            worker_heartbeat,
            {
                "worker_id": worker_id[:80],
                "last_seen_at": stamp,
                "last_tick_ms": max(0, int(tick_ms)),
                "processed_emails": max(0, int(processed_emails)),
                "processed_webhooks": max(0, int(processed_webhooks)),
                "status": status[:32],
                "detail": detail[:200],
            },
            index_elements=["worker_id"],
            update_cols=[
                "last_seen_at",
                "last_tick_ms",
                "processed_emails",
                "processed_webhooks",
                "status",
                "detail",
            ],
        )
    )


def collect_monitoring_status(
    conn: Connection,
    *,
    scope: str = "platform",
    tenant_id: int | None = None,
    now_utc: datetime | None = None,
    heartbeat_max_age_seconds: int = DEFAULT_HEARTBEAT_STALE_SECONDS,
    queue_max_age_seconds: int = DEFAULT_QUEUE_BACKLOG_SECONDS,
    tz_name: str | None = None,
) -> dict[str, Any]:
    """Compute health metrics and alerts strictly isolated by ``scope`` (``tenant`` or ``platform``)."""
    if scope not in ("tenant", "platform"):
        raise ValueError("scope 必须为 tenant 或 platform")
    if scope == "tenant" and (tenant_id is None or int(tenant_id) <= 0):
        raise ValueError("租户监控必须提供有效的 tenant_id")

    stamp = now_utc or utc_now()

    if scope == "tenant":
        assert tenant_id is not None
        tid = int(tenant_id)
        queued_count = int(
            conn.execute(
                select(func.count())
                .select_from(delivery.join(task, task.c.id == delivery.c.task_id))
                .where(task.c.tenant_id == tid, delivery.c.status == "queued")
            ).scalar()
            or 0
        )
        sending_count = int(
            conn.execute(
                select(func.count())
                .select_from(delivery.join(task, task.c.id == delivery.c.task_id))
                .where(task.c.tenant_id == tid, delivery.c.status == "sending")
            ).scalar()
            or 0
        )
        unknown_deliveries = int(
            conn.execute(
                select(func.count())
                .select_from(delivery.join(task, task.c.id == delivery.c.task_id))
                .where(task.c.tenant_id == tid, delivery.c.status == "unknown")
            ).scalar()
            or 0
        )
        oldest_queued = conn.execute(
            select(func.min(delivery.c.updated))
            .select_from(delivery.join(task, task.c.id == delivery.c.task_id))
            .where(task.c.tenant_id == tid, delivery.c.status == "queued")
        ).scalar()
        llm_pending = int(
            conn.execute(
                select(func.count())
                .select_from(llm_usage)
                .where(llm_usage.c.tenant_id == tid, llm_usage.c.status == "pending")
            ).scalar()
            or 0
        )
        llm_unknown = int(
            conn.execute(
                select(func.count())
                .select_from(llm_usage)
                .where(llm_usage.c.tenant_id == tid, llm_usage.c.status == "unknown")
            ).scalar()
            or 0
        )
        dead_webhooks = int(
            conn.execute(
                select(func.count())
                .select_from(webhook_delivery)
                .where(webhook_delivery.c.tenant_id == tid, webhook_delivery.c.status == "dead")
            ).scalar()
            or 0
        )
        tenant_policy = get_outbound_policy(conn, tid)
        # Only inspect heartbeat recency & global pause flag; hide worker host/PID & internal reasons.
        latest_hb_time = conn.execute(select(func.max(worker_heartbeat.c.last_seen_at))).scalar()
        global_paused, _global_reason = is_global_outbound_paused(conn)
        heartbeats: list[dict[str, Any]] = []
        global_pause_reason = ""
        tenant_paused = bool(tenant_policy["emergency_paused"])
        tenant_pause_reason = str(tenant_policy["pause_reason"] or "")
    else:
        with bypass_rls(conn):
            hb_rows = (
                conn.execute(
                    select(worker_heartbeat).order_by(worker_heartbeat.c.last_seen_at.desc())
                )
                .mappings()
                .all()
            )
            heartbeats = [dict(h) for h in hb_rows]
            latest_hb_time = heartbeats[0]["last_seen_at"] if heartbeats else None
            queued_count = int(
                conn.execute(
                    select(func.count()).select_from(delivery).where(delivery.c.status == "queued")
                ).scalar()
                or 0
            )
            sending_count = int(
                conn.execute(
                    select(func.count()).select_from(delivery).where(delivery.c.status == "sending")
                ).scalar()
                or 0
            )
            unknown_deliveries = int(
                conn.execute(
                    select(func.count()).select_from(delivery).where(delivery.c.status == "unknown")
                ).scalar()
                or 0
            )
            oldest_queued = conn.execute(
                select(func.min(delivery.c.updated)).where(delivery.c.status == "queued")
            ).scalar()
            llm_pending = int(
                conn.execute(
                    select(func.count()).select_from(llm_usage).where(llm_usage.c.status == "pending")
                ).scalar()
                or 0
            )
            llm_unknown = int(
                conn.execute(
                    select(func.count()).select_from(llm_usage).where(llm_usage.c.status == "unknown")
                ).scalar()
                or 0
            )
            dead_webhooks = int(
                conn.execute(
                    select(func.count())
                    .select_from(webhook_delivery)
                    .where(webhook_delivery.c.status == "dead")
                ).scalar()
                or 0
            )
            global_paused, global_pause_reason = is_global_outbound_paused(conn)
            tenant_paused = False
            tenant_pause_reason = ""

    heartbeat_age_seconds: float | None = None
    if latest_hb_time is not None:
        heartbeat_age_seconds = max(0.0, (stamp - latest_hb_time).total_seconds())
    worker_service_healthy = (
        heartbeat_age_seconds is not None and heartbeat_age_seconds <= heartbeat_max_age_seconds
    )

    queue_backlog_age_seconds: float = 0.0
    if oldest_queued is not None:
        queue_backlog_age_seconds = max(0.0, (stamp - oldest_queued).total_seconds())

    alerts: list[dict[str, Any]] = []

    if latest_hb_time is None:
        alerts.append(
            {
                "code": "worker_heartbeat_missing",
                "severity": "critical",
                "message": "后台任务服务当前不可用，邮件投递与定时扫描可能未运行",
                "value": None,
                "threshold": heartbeat_max_age_seconds,
            }
        )
    elif heartbeat_age_seconds is not None and heartbeat_age_seconds > heartbeat_max_age_seconds:
        alerts.append(
            {
                "code": "worker_heartbeat_stale",
                "severity": "critical",
                "message": (
                    "后台任务服务心跳超时，请联系运维检查 Worker 进程"
                    if scope == "tenant"
                    else (
                        f"后台 Worker 心跳已中断 {int(heartbeat_age_seconds)} 秒"
                        f"（阈值 {heartbeat_max_age_seconds} 秒）"
                    )
                ),
                "value": None if scope == "tenant" else round(heartbeat_age_seconds, 1),
                "threshold": heartbeat_max_age_seconds,
            }
        )

    if queued_count > 0 and queue_backlog_age_seconds > queue_max_age_seconds:
        alerts.append(
            {
                "code": "queue_backlog_stale",
                "severity": "critical",
                "message": (
                    f"邮件发送队列积压 {queued_count} 封，最久已等待 "
                    f"{int(queue_backlog_age_seconds)} 秒（阈值 {queue_max_age_seconds} 秒）"
                ),
                "value": round(queue_backlog_age_seconds, 1),
                "threshold": queue_max_age_seconds,
            }
        )

    if unknown_deliveries > 0:
        alerts.append(
            {
                "code": "unknown_deliveries_present",
                "severity": "critical",
                "message": (
                    f"存在 {unknown_deliveries} 封投递结果未知（unknown）的邮件，"
                    "请立即向邮件服务商核对并在发件箱人工确认"
                ),
                "value": unknown_deliveries,
                "threshold": 0,
            }
        )

    if llm_pending > 0:
        alerts.append(
            {
                "code": "llm_pending_reservations",
                "severity": "warning",
                "message": f"存在 {llm_pending} 笔未结算的模型额度预占（pending），请核查对账状态",
                "value": llm_pending,
                "threshold": 0,
            }
        )

    if llm_unknown > 0:
        alerts.append(
            {
                "code": "llm_unknown_reservations",
                "severity": "critical",
                "message": f"存在 {llm_unknown} 笔结果未知的模型调用（unknown），请核查上游账单",
                "value": llm_unknown,
                "threshold": 0,
            }
        )

    if dead_webhooks > 0:
        alerts.append(
            {
                "code": "dead_webhooks_present",
                "severity": "warning",
                "message": f"存在 {dead_webhooks} 条已达最大重试次数的失败 Webhook",
                "value": dead_webhooks,
                "threshold": 0,
            }
        )

    if scope == "tenant" and tenant_paused:
        alerts.append(
            {
                "code": "tenant_outbound_paused",
                "severity": "warning",
                "message": (
                    f"本企业真实邮件发送已紧急暂停：{tenant_pause_reason}"
                    if tenant_pause_reason
                    else "本企业真实邮件发送已紧急暂停"
                ),
                "value": 1,
                "threshold": 0,
            }
        )

    if global_paused:
        alerts.append(
            {
                "code": "global_outbound_paused",
                "severity": "warning",
                "message": (
                    "平台外发服务当前处于维护暂停状态"
                    if scope == "tenant"
                    else f"全局真实邮件外发已处于紧急暂停状态：{global_pause_reason}"
                ),
                "value": 1,
                "threshold": 0,
            }
        )

    # Only update global Prometheus gauges from platform-scoped probes.
    if scope == "platform":
        observe_llm_reservations(pending=llm_pending, unknown=llm_unknown)
        observe_runtime_health(
            worker_heartbeat_age=heartbeat_age_seconds if heartbeat_age_seconds is not None else -1.0,
            queue_backlog_age=queue_backlog_age_seconds,
            unknown_deliveries=unknown_deliveries,
            queued_deliveries=queued_count,
        )

    critical_count = sum(1 for a in alerts if a["severity"] == "critical")
    metrics: dict[str, Any] = {
        "worker_service_healthy": worker_service_healthy,
        "outbound_service_available": (not global_paused) and (not tenant_paused),
        "queued_deliveries": queued_count,
        "sending_deliveries": sending_count,
        "queue_backlog_age_seconds": round(queue_backlog_age_seconds, 1),
        "unknown_deliveries": unknown_deliveries,
        "llm_pending_reservations": llm_pending,
        "llm_unknown_reservations": llm_unknown,
        "dead_webhooks": dead_webhooks,
        "global_outbound_paused": global_paused,
        "global_outbound_pause_reason": global_pause_reason if scope == "platform" else "",
    }
    if scope == "platform":
        metrics["worker_count"] = len(heartbeats)
        metrics["worker_heartbeat_age_seconds"] = (
            round(heartbeat_age_seconds, 1) if heartbeat_age_seconds is not None else None
        )
    else:
        metrics["tenant_outbound_paused"] = tenant_paused

    return {
        "ok": critical_count == 0,
        "scope": scope,
        "tenant_id": int(tenant_id) if scope == "tenant" and tenant_id is not None else None,
        "status": "critical" if critical_count > 0 else ("warning" if alerts else "healthy"),
        "checked_at": format_local(stamp, tz_name),
        "thresholds": {
            "worker_heartbeat_max_age_seconds": heartbeat_max_age_seconds,
            "queue_backlog_max_age_seconds": queue_max_age_seconds,
        },
        "metrics": metrics,
        "workers": (
            [
                {
                    "worker_id": str(h["worker_id"]),
                    "last_seen_at": format_local(h["last_seen_at"], tz_name),
                    "last_tick_ms": int(h["last_tick_ms"]),
                    "processed_emails": int(h["processed_emails"]),
                    "processed_webhooks": int(h["processed_webhooks"]),
                    "status": str(h["status"]),
                    "detail": str(h["detail"] or ""),
                }
                for h in heartbeats
            ]
            if scope == "platform"
            else []
        ),
        "alerts": alerts,
    }
