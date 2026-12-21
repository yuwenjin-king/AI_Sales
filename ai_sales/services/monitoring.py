"""Runtime monitoring, alert evaluation, and worker heartbeat tracking (T06).

Monitors:
- Worker heartbeat freshness (alert if missing or stale > 2 minutes)
- Outbound queue backlog age (alert if oldest queued email > 5 minutes)
- Unknown deliveries (immediate critical alert when count > 0)
- Pending/unknown LLM budget reservations (reconciliation alerts)
- Dead webhook deliveries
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
from ai_sales.db.tables import delivery, llm_usage, webhook_delivery, worker_heartbeat
from ai_sales.services.outbound import is_global_outbound_paused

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
    now_utc: datetime | None = None,
    heartbeat_max_age_seconds: int = DEFAULT_HEARTBEAT_STALE_SECONDS,
    queue_max_age_seconds: int = DEFAULT_QUEUE_BACKLOG_SECONDS,
    tz_name: str | None = None,
) -> dict[str, Any]:
    """Compute system-wide health metrics and structured operational alerts."""
    stamp = now_utc or utc_now()
    with bypass_rls(conn):
        heartbeats = (
            conn.execute(
                select(worker_heartbeat).order_by(worker_heartbeat.c.last_seen_at.desc())
            )
            .mappings()
            .all()
        )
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

    latest_hb = dict(heartbeats[0]) if heartbeats else None
    heartbeat_age_seconds: float | None = None
    if latest_hb and latest_hb.get("last_seen_at") is not None:
        heartbeat_age_seconds = max(0.0, (stamp - latest_hb["last_seen_at"]).total_seconds())

    queue_backlog_age_seconds: float = 0.0
    if oldest_queued is not None:
        queue_backlog_age_seconds = max(0.0, (stamp - oldest_queued).total_seconds())

    alerts: list[dict[str, Any]] = []

    if latest_hb is None:
        alerts.append(
            {
                "code": "worker_heartbeat_missing",
                "severity": "critical",
                "message": "未检测到后台 Worker 心跳，邮件与定时扫描可能未运行",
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
                    f"后台 Worker 心跳已中断 {int(heartbeat_age_seconds)} 秒"
                    f"（阈值 {heartbeat_max_age_seconds} 秒）"
                ),
                "value": round(heartbeat_age_seconds, 1),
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

    if global_paused:
        alerts.append(
            {
                "code": "global_outbound_paused",
                "severity": "warning",
                "message": f"全局真实邮件外发已处于紧急暂停状态：{global_pause_reason}",
                "value": 1,
                "threshold": 0,
            }
        )

    observe_llm_reservations(pending=llm_pending, unknown=llm_unknown)
    observe_runtime_health(
        worker_heartbeat_age=heartbeat_age_seconds if heartbeat_age_seconds is not None else -1.0,
        queue_backlog_age=queue_backlog_age_seconds,
        unknown_deliveries=unknown_deliveries,
        queued_deliveries=queued_count,
    )

    critical_count = sum(1 for a in alerts if a["severity"] == "critical")
    return {
        "ok": critical_count == 0,
        "status": "critical" if critical_count > 0 else ("warning" if alerts else "healthy"),
        "checked_at": format_local(stamp, tz_name),
        "thresholds": {
            "worker_heartbeat_max_age_seconds": heartbeat_max_age_seconds,
            "queue_backlog_max_age_seconds": queue_max_age_seconds,
        },
        "metrics": {
            "worker_count": len(heartbeats),
            "worker_heartbeat_age_seconds": (
                round(heartbeat_age_seconds, 1) if heartbeat_age_seconds is not None else None
            ),
            "queued_deliveries": queued_count,
            "sending_deliveries": sending_count,
            "queue_backlog_age_seconds": round(queue_backlog_age_seconds, 1),
            "unknown_deliveries": unknown_deliveries,
            "llm_pending_reservations": llm_pending,
            "llm_unknown_reservations": llm_unknown,
            "dead_webhooks": dead_webhooks,
            "global_outbound_paused": global_paused,
            "global_outbound_pause_reason": global_pause_reason,
        },
        "workers": [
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
        ],
        "alerts": alerts,
    }
