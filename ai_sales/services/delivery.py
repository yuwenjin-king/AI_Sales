"""Outbound email delivery, daily scheduler, and background worker loop.

Supports both PostgreSQL ``FOR UPDATE SKIP LOCKED`` concurrent workers (Celery)
and single-replica polling worker execution.
"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
import threading
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

from sqlalchemy import Engine, and_, exists, insert, select, update
from sqlalchemy.engine import Connection

from ai_sales.config import Settings, load_settings
from ai_sales.core.context import smtp_sender
from ai_sales.core.keys import master_keys
from ai_sales.core.metrics import observe_delivery
from ai_sales.core.time import tz_for, utc_now
from ai_sales.db import apply_for_update, bypass_rls
from ai_sales.db.tables import customer, delivery, flow, member, message, run, subscription, task, workspace
from ai_sales.services.compliance import build_unsubscribe_headers, is_unsubscribed
from ai_sales.services.crm import scan
from ai_sales.services.integrations import deliver_pending_webhooks

log = logging.getLogger("sales.worker")
POLL_SECONDS = 30


def enqueue(conn: Connection, tid: int, address: str, revision: int, epoch: int, gap: int) -> None:
    conn.execute(
        insert(delivery).values(
            task_id=tid,
            sender=address,
            status="queued",
            revision=revision,
            epoch=epoch,
            gap=gap,
            updated=utc_now(),
            reference=make_msgid(domain=address.split("@")[1]),
        )
    )


def smtp(row: dict[str, Any], *, settings: Settings | None = None, secret: bytes | str = b"") -> None:
    cfg = settings or load_settings()
    mail = EmailMessage()
    mail["From"] = row["sender"]
    mail["To"] = row["recipient"]
    mail["Subject"] = row["subject"]
    mail["Message-ID"] = row["reference"]
    # Attach RFC 8058 List-Unsubscribe headers on every outbound marketing email.
    # Sign with the master key hierarchy (SALES_ENC_KEY first) so links keep
    # verifying after a session-secret rotation; legacy keys stay accepted.
    keys = master_keys(cfg) or (
        [secret.encode("utf-8") if isinstance(secret, str) else secret]
        if secret
        else [b"dev-unsubscribe-key"]
    )
    for header_name, header_val in build_unsubscribe_headers(
        cfg, keys, int(row["tenant_id"]), row["recipient"]
    ).items():
        mail[header_name] = header_val
    mail.set_content(row["body"])
    port = int(os.getenv("SALES_SMTP_PORT", str(cfg.smtp_port)))
    with smtplib.SMTP_SSL(
        os.environ["SALES_SMTP_HOST"],
        port,
        timeout=15,
        context=ssl.create_default_context(),
    ) as conn:
        if os.getenv("SALES_SMTP_USER"):
            conn.login(os.environ["SALES_SMTP_USER"], os.environ["SALES_SMTP_PASSWORD"])
        conn.send_message(mail, from_addr=row["sender"], to_addrs=[row["recipient"]])


def finish(
    conn: Connection,
    row: dict[str, Any],
    status: str,
    stamp: datetime,
    resolution: str | None = None,
    tz_name: str | None = None,
) -> None:
    conn.execute(
        update(delivery)
        .where(delivery.c.task_id == row["task_id"])
        .values(status=status, updated=stamp, resolution=resolution)
    )
    if status in ("accepted", "failed", "unknown", "cancelled"):
        observe_delivery(status)
    if status == "accepted":
        local_today = stamp.astimezone(tz_for(tz_name or row.get("timezone"))).date()
        next_due = (local_today + timedelta(days=int(row["gap"]))).isoformat()
        conn.execute(
            update(customer)
            .where(
                customer.c.id == row["customer_id"],
                customer.c.blocked == 0,
                customer.c.due <= local_today.isoformat(),
            )
            .values(due=next_due)
        )


def schedule(engine_or_conn: Engine | Connection, stamp: datetime | None = None) -> int:
    """Run daily due-customer scans for all scheduled, non-paused workspaces whose local time has arrived."""
    now_utc = stamp if stamp is not None else utc_now()
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=tz_for(None))
    total_created = 0

    def _run(conn: Connection) -> int:
        nonlocal total_created
        with bypass_rls(conn):
            paused_exists = exists(
                select(subscription.c.tenant_id).where(
                    subscription.c.tenant_id == workspace.c.id,
                    subscription.c.paused == 1,
                )
            )
            candidates = (
                conn.execute(
                    select(workspace.c.id, workspace.c.tone, workspace.c.timezone, flow.c.at_time)
                    .select_from(workspace.join(flow, flow.c.tenant_id == workspace.c.id))
                    .where(workspace.c.enabled == 1, flow.c.scheduled == 1, ~paused_exists)
                )
                .mappings()
                .all()
            )
            for ws in candidates:
                tid = int(ws["id"])
                local_dt = now_utc.astimezone(tz_for(ws["timezone"]))
                day = local_dt.date().isoformat()
                hhmm = local_dt.strftime("%H:%M")
                if ws["at_time"] > hhmm:
                    continue
                already = conn.execute(
                    select(run.c.tenant_id).where(run.c.tenant_id == tid, run.c.day == day)
                ).first()
                if already:
                    continue
                members = (
                    conn.execute(
                        select(member.c.name, member.c.email).where(
                            member.c.active == 1,
                            member.c.role != "manager",
                            member.c.tenant_id == tid,
                        )
                    )
                    .mappings()
                    .all()
                )
                created = sum(scan(conn, tid, m["email"], day, m["name"], ws["tone"]) for m in members)
                conn.execute(insert(run).values(tenant_id=tid, day=day, started=hhmm, created=created))
                total_created += created
        return total_created

    if isinstance(engine_or_conn, Engine):
        with engine_or_conn.begin() as conn:
            return _run(conn)
    if engine_or_conn.in_transaction():
        engine_or_conn.commit()
    with engine_or_conn.begin():
        return _run(engine_or_conn)


def dispatch(
    engine_or_conn: Engine | Connection,
    *,
    settings: Settings | None = None,
    secret: bytes | str = b"",
) -> bool:
    """Claim one queued delivery, re-validate tenant/user/compliance invariants, and send via SMTP."""

    def _claim(conn: Connection) -> tuple[dict[str, Any] | None, bool]:
        with bypass_rls(conn):
            now_utc = utc_now()
            conn.execute(
                update(delivery)
                .where(delivery.c.status == "sending", delivery.c.updated < now_utc - timedelta(minutes=5))
                .values(status="unknown")
            )
            queued_stmt = (
                select(delivery.c.task_id)
                .where(delivery.c.status == "queued")
                .order_by(delivery.c.updated.asc())
                .limit(1)
            )
            queued_stmt = apply_for_update(queued_stmt, conn, skip_locked=True)
            claimed_id = conn.execute(queued_stmt).scalar()
            if claimed_id is None:
                return None, False

            row = (
                conn.execute(
                    select(
                        delivery,
                        message.c.recipient,
                        message.c.subject,
                        message.c.body,
                        task.c.customer_id,
                        task.c.tenant_id,
                        workspace.c.enabled,
                        workspace.c.revision.label("current_revision"),
                        workspace.c.timezone,
                        customer.c.blocked,
                        customer.c.email,
                        member.c.active,
                        member.c.epoch.label("current_epoch"),
                    )
                    .select_from(
                        delivery.join(message, message.c.task_id == delivery.c.task_id)
                        .join(task, task.c.id == delivery.c.task_id)
                        .join(workspace, workspace.c.id == task.c.tenant_id)
                        .join(customer, customer.c.id == task.c.customer_id)
                        .outerjoin(
                            member,
                            and_(
                                member.c.tenant_id == workspace.c.id,
                                member.c.email == customer.c.owner,
                                member.c.email == message.c.approver,
                            ),
                        )
                    )
                    .where(delivery.c.task_id == claimed_id)
                )
                .mappings()
                .first()
            )
            if not row:
                return None, False
            row_dict = dict(row)
            paused = conn.execute(
                select(subscription.c.tenant_id).where(
                    subscription.c.tenant_id == row_dict["tenant_id"],
                    subscription.c.paused == 1,
                )
            ).first()
            if (
                paused
                or not row_dict["enabled"]
                or not row_dict["active"]
                or row_dict["blocked"]
                or is_unsubscribed(conn, int(row_dict["tenant_id"]), row_dict["recipient"])
                or row_dict["email"] != row_dict["recipient"]
                or row_dict["epoch"] != row_dict["current_epoch"]
                or row_dict["revision"] != row_dict["current_revision"]
                or smtp_sender(int(row_dict["tenant_id"])) != row_dict["sender"]
            ):
                finish(conn, row_dict, "cancelled", now_utc)
                return None, True
            finish(conn, row_dict, "sending", now_utc)
            return row_dict, True

    def _finalize(conn: Connection, row_dict: dict[str, Any], status: str) -> None:
        with bypass_rls(conn):
            still_sending = conn.execute(
                select(delivery.c.task_id).where(
                    delivery.c.task_id == row_dict["task_id"],
                    delivery.c.status == "sending",
                )
            ).first()
            if still_sending:
                finish(conn, row_dict, status, utc_now())

    if isinstance(engine_or_conn, Engine):
        with engine_or_conn.begin() as conn:
            row_dict, did_work = _claim(conn)
    else:
        if engine_or_conn.in_transaction():
            engine_or_conn.commit()
        with engine_or_conn.begin():
            row_dict, did_work = _claim(engine_or_conn)

    if row_dict is None:
        return did_work

    try:
        smtp(row_dict, settings=settings, secret=secret)
        status = "accepted"
    except (
        smtplib.SMTPRecipientsRefused,
        smtplib.SMTPAuthenticationError,
        smtplib.SMTPSenderRefused,
        smtplib.SMTPDataError,
    ):
        status = "failed"
    except (OSError, ValueError, KeyError):
        status = "unknown"

    if isinstance(engine_or_conn, Engine):
        with engine_or_conn.begin() as conn:
            _finalize(conn, row_dict, status)
    else:
        with engine_or_conn.begin():
            _finalize(engine_or_conn, row_dict, status)
    return True


def tick(
    engine: Engine,
    settings: Settings,
    secret: bytes | str,
    stop: threading.Event | None = None,
) -> None:
    """Run one scheduler pass: daily scans, queued emails, and due webhook deliveries."""
    try:
        schedule(engine)
        for _ in range(20):
            if (stop and stop.is_set()) or not dispatch(engine, settings=settings, secret=secret):
                break
        webhook_key_list = master_keys(settings) or (
            [secret.encode("utf-8") if isinstance(secret, str) else secret]
            if secret
            else [b"dev-webhook-key"]
        )
        deliver_pending_webhooks(engine, webhook_key_list)
    except Exception:
        log.exception("后台任务异常")


def run_worker(
    engine: Engine,
    settings: Settings,
    secret: bytes | str,
    stop: threading.Event | None = None,
    interval: int = POLL_SECONDS,
) -> None:
    """Blocking loop for the standalone worker process; returns once ``stop`` is set."""
    stop_event = stop or threading.Event()
    while not stop_event.is_set():
        tick(engine, settings, secret, stop_event)
        stop_event.wait(interval)


def start_worker(engine: Engine, settings: Settings, secret: bytes | str) -> threading.Event:
    """Development only: run the background loop inside the web process."""
    stop = threading.Event()
    threading.Thread(
        target=run_worker, args=(engine, settings, secret, stop), daemon=True, name="sales-worker"
    ).start()
    return stop
