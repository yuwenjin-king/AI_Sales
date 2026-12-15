"""Marketing email compliance: RFC 8058 one-click unsubscribe & bounce/complaint suppression."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.engine import Connection

from ai_sales.config import Settings
from ai_sales.core.security import make_unsubscribe_token
from ai_sales.core.time import utc_now
from ai_sales.db import upsert
from ai_sales.db.tables import bounce_event, customer, delivery, task, unsubscribe


def build_unsubscribe_headers(
    settings: Settings, secret: bytes | str | Sequence[bytes | str], tenant_id: int, email: str
) -> dict[str, str]:
    """Build RFC 2369 / RFC 8058 ``List-Unsubscribe`` headers for outbound emails."""
    token = make_unsubscribe_token(secret, tenant_id, email)
    base = settings.public_base_url.rstrip("/")
    links = [f"<{base}/unsubscribe/{token}>"]
    if settings.unsubscribe_mailto.strip():
        links.append(f"<mailto:{settings.unsubscribe_mailto.strip()}?subject=unsubscribe>")
    return {
        "List-Unsubscribe": ", ".join(links),
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


def is_unsubscribed(conn: Connection, tenant_id: int, email: str) -> bool:
    row = conn.execute(
        select(unsubscribe.c.id).where(
            unsubscribe.c.tenant_id == tenant_id,
            func.lower(unsubscribe.c.email) == email.strip().lower(),
        )
    ).first()
    return row is not None


def record_unsubscribe(
    conn: Connection,
    tenant_id: int,
    email: str,
    *,
    reason: str = "",
    source: str = "recipient",
) -> int:
    """Suppress an email for a tenant, block matching customer records, and cancel pending sends."""
    normalized = email.strip().lower()
    now = utc_now()
    conn.execute(
        upsert(
            conn,
            unsubscribe,
            {
                "tenant_id": tenant_id,
                "email": normalized,
                "reason": reason[:200],
                "source": source[:40],
                "created_at": now,
            },
            index_elements=["tenant_id", "email"],
            do_nothing=True,
        )
    )
    affected = (
        conn.execute(
            select(customer.c.id).where(
                customer.c.tenant_id == tenant_id,
                func.lower(customer.c.email) == normalized,
            )
        )
        .scalars()
        .all()
    )
    if affected:
        conn.execute(
            update(customer)
            .where(customer.c.tenant_id == tenant_id, customer.c.id.in_(affected))
            .values(blocked=1)
        )
        conn.execute(
            update(task)
            .where(
                task.c.tenant_id == tenant_id,
                task.c.customer_id.in_(affected),
                task.c.state == "pending",
            )
            .values(state="cancelled")
        )
        task_ids = select(task.c.id).where(task.c.tenant_id == tenant_id, task.c.customer_id.in_(affected))
        conn.execute(
            update(delivery)
            .where(delivery.c.status == "queued", delivery.c.task_id.in_(task_ids))
            .values(status="cancelled", updated=now)
        )
    return len(affected)


def record_bounce(
    conn: Connection,
    *,
    tenant_id: int,
    email: str,
    event_type: str,
    task_id: int | None = None,
    detail: str = "",
) -> dict[str, Any]:
    """Record a bounce or spam complaint; auto-suppress on hard_bounce and complaint."""
    normalized = email.strip().lower()
    now = utc_now()
    conn.execute(
        insert(bounce_event).values(
            tenant_id=tenant_id,
            task_id=task_id,
            email=normalized,
            event_type=event_type,
            detail=detail[:2000],
            created_at=now,
        )
    )
    suppressed = 0
    if event_type in ("hard_bounce", "complaint"):
        suppressed = record_unsubscribe(
            conn,
            tenant_id,
            normalized,
            reason=detail[:200] or event_type,
            source=event_type,
        )
    return {"recorded": True, "suppressed_customers": suppressed}
