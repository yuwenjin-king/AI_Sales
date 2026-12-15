"""Enterprise append-only audit trail correlated with X-Request-ID."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, insert, select
from sqlalchemy.engine import Connection

from ai_sales.config import request_id_var
from ai_sales.core.context import RequestContext
from ai_sales.core.observability import client_ip
from ai_sales.core.responses import pagination_meta
from ai_sales.core.time import format_local, utc_now
from ai_sales.db.tables import audit_log


def record_audit(
    conn: Connection,
    *,
    tenant_id: int,
    actor: str,
    role: str,
    action: str,
    resource: str = "",
    detail: str = "",
    ip: str = "",
) -> None:
    """Append an audit entry inside the caller's active transaction."""
    conn.execute(
        insert(audit_log).values(
            tenant_id=int(tenant_id),
            actor=actor[:255],
            role=role[:32],
            action=action[:64],
            resource=resource[:120],
            detail=detail[:2000],
            ip=ip[:64],
            request_id=request_id_var.get()[:64],
            created_at=utc_now(),
        )
    )


def record_audit_ctx(
    ctx: RequestContext,
    conn: Connection,
    action: str,
    *,
    resource: str = "",
    detail: str = "",
    tenant_id: int | None = None,
) -> None:
    record_audit(
        conn,
        tenant_id=ctx.tenant if tenant_id is None else tenant_id,
        actor=ctx.owner or (ctx.user["email"] if ctx.user else "anonymous"),
        role=ctx.role,
        action=action,
        resource=resource,
        detail=detail,
        ip=client_ip(ctx.request),
    )


def query_audit(
    conn: Connection,
    *,
    tenant_id: int | None = None,
    action: str | None = None,
    page: int = 1,
    page_size: int = 50,
    tz_name: str | None = None,
) -> dict[str, Any]:
    conds = []
    if tenant_id is not None:
        conds.append(audit_log.c.tenant_id == tenant_id)
    if action:
        conds.append(audit_log.c.action == action.strip())

    total = int(conn.execute(select(func.count()).select_from(audit_log).where(*conds)).scalar() or 0)
    offset = (page - 1) * page_size
    rows = (
        conn.execute(
            select(audit_log).where(*conds).order_by(audit_log.c.id.desc()).limit(page_size).offset(offset)
        )
        .mappings()
        .all()
    )
    items = [
        {
            "id": r["id"],
            "tenant_id": r["tenant_id"],
            "actor": r["actor"],
            "role": r["role"],
            "action": r["action"],
            "resource": r["resource"],
            "detail": r["detail"],
            "ip": r["ip"],
            "request_id": r["request_id"],
            "created_at": format_local(r["created_at"], tz_name),
        }
        for r in rows
    ]
    return {
        "items": items,
        "pagination": pagination_meta(page=page, page_size=page_size, total=total),
    }
