"""Outbound email delivery, daily scheduler, and background worker loop.

Supports both PostgreSQL ``FOR UPDATE SKIP LOCKED`` concurrent workers (Celery)
and single-replica polling worker execution.
"""

from __future__ import annotations

import logging
import os
import smtplib
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

from sqlalchemy import Engine, exists, insert, select, update
from sqlalchemy.engine import Connection

from ai_sales.config import Settings, load_settings
from ai_sales.core.context import smtp_sender, valid_address
from ai_sales.core.errors import ConflictError
from ai_sales.core.keys import master_keys
from ai_sales.core.metrics import observe_delivery
from ai_sales.core.time import tz_for, utc_now
from ai_sales.db import apply_for_update, bypass_rls, upsert
from ai_sales.db.tables import (
    customer,
    delivery,
    flow,
    insight,
    member,
    message,
    run,
    subscription,
    task,
    workspace,
)
from ai_sales.services.ai.eligibility import evaluate_customer_eligibility
from ai_sales.services.common import approval_content_digest, digest_text
from ai_sales.services.compliance import build_unsubscribe_headers, is_unsubscribed
from ai_sales.services.crm import scan
from ai_sales.services.integrations import deliver_pending_webhooks
from ai_sales.services.monitoring import record_worker_heartbeat
from ai_sales.services.outbound import (
    evaluate_live_outbound_gate,
    release_daily_quota,
    requires_model_authorization,
    reserve_daily_quota,
    workspace_local_day,
)

log = logging.getLogger("sales.worker")
POLL_SECONDS = 30
_SQLITE_CLAIM_LOCK = threading.Lock()


def enqueue(
    conn: Connection,
    tid: int,
    address: str,
    revision: int,
    epoch: int,
    gap: int,
    *,
    approval_id: int | None = None,
    approval_version: int | None = None,
    recipient: str = "",
    channel: str = "email",
    content_digest: str = "",
    sender_config_version: int | None = None,
) -> None:
    domain = address.split("@")[1] if "@" in address else "localhost"
    # A task has at most one delivery row; re-approval after an edit revives the
    # cancelled row with the new approval binding instead of inserting a second.
    values = {
        "task_id": tid,
        "sender": address,
        "status": "queued",
        "revision": revision,
        "epoch": epoch,
        "gap": gap,
        "updated": utc_now(),
        "reference": make_msgid(domain=domain),
        "resolution": None,
        "approval_id": approval_id,
        "approval_version": approval_version,
        "recipient": recipient,
        "channel": channel,
        "content_digest": content_digest,
        "sender_config_version": sender_config_version,
    }
    inserted = conn.execute(
        upsert(conn, delivery, values, index_elements=["task_id"], do_nothing=True)
    )
    if not inserted.rowcount:
        revived = conn.execute(
            update(delivery)
            .where(delivery.c.task_id == tid, delivery.c.status.in_(("cancelled", "failed")))
            .values(**values)
        )
        if not revived.rowcount:
            raise ConflictError("投递已开始或状态已变更，不能重复排队")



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
) -> bool:
    changed = conn.execute(
        update(delivery)
        .where(
            delivery.c.task_id == row["task_id"],
            delivery.c.status == row["status"],
            delivery.c.reference == row["reference"],
        )
        .values(status=status, updated=stamp, resolution=resolution)
    )
    if not changed.rowcount:
        return False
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
    return True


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
    now: datetime | None = None,
) -> bool:
    """Claim one queued delivery, re-validate tenant/user/compliance/quota invariants, and send via SMTP."""
    cfg = settings or load_settings()

    def _claim(conn: Connection) -> tuple[dict[str, Any] | None, bool]:
        with bypass_rls(conn):
            now_utc = now if now is not None else utc_now()
            conn.execute(
                update(delivery)
                .where(
                    delivery.c.status == "sending",
                    delivery.c.updated < now_utc - timedelta(minutes=5),
                )
                .values(status="unknown", updated=now_utc)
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
                        delivery.c.task_id,
                        delivery.c.sender.label("delivery_sender"),
                        delivery.c.status,
                        delivery.c.revision,
                        delivery.c.epoch,
                        delivery.c.gap,
                        delivery.c.reference,
                        delivery.c.resolution,
                        delivery.c.updated,
                        delivery.c.approval_id,
                        delivery.c.approval_version,
                        delivery.c.recipient.label("delivery_recipient"),
                        delivery.c.channel.label("delivery_channel"),
                        delivery.c.content_digest.label("delivery_digest"),
                        delivery.c.sender_config_version.label("delivery_sender_version"),
                        message.c.id.label("message_id"),
                        message.c.version.label("message_version"),
                        message.c.customer_id.label("message_customer_id"),
                        message.c.approver,
                        message.c.approver_id,
                        message.c.recipient.label("message_recipient"),
                        message.c.channel.label("message_channel"),
                        message.c.sender.label("message_sender"),
                        message.c.sender_config_revision,
                        message.c.subject,
                        message.c.body,
                        message.c.subject_digest,
                        message.c.body_digest,
                        message.c.content_digest.label("message_digest"),
                        message.c.invalidated_at,
                        message.c.approved_feedback_id,
                        message.c.hold_override_reason,
                        message.c.model_assisted.label("message_model_assisted"),
                        task.c.customer_id,
                        task.c.tenant_id,
                        task.c.state.label("task_state"),
                        task.c.version.label("task_version"),
                        task.c.model_assisted.label("task_model_assisted"),
                        insight.c.source.label("insight_source"),
                        workspace.c.enabled,
                        workspace.c.revision.label("current_revision"),
                        workspace.c.timezone,
                        customer.c.blocked,
                        customer.c.email,
                        customer.c.owner.label("customer_owner"),
                        member.c.id.label("member_id"),
                        member.c.active,
                        member.c.epoch.label("current_epoch"),
                        member.c.email.label("member_email"),
                    )
                    .select_from(
                        delivery.join(message, message.c.task_id == delivery.c.task_id)
                        .join(task, task.c.id == delivery.c.task_id)
                        .join(workspace, workspace.c.id == task.c.tenant_id)
                        .join(customer, customer.c.id == task.c.customer_id)
                        .outerjoin(insight, insight.c.task_id == task.c.id)
                        .outerjoin(member, member.c.id == message.c.approver_id)
                    )
                    .where(delivery.c.task_id == claimed_id)
                )
                .mappings()
                .first()
            )
            if not row:
                return None, False
            row_dict = dict(row)
            # smtp()/finish() consume canonical keys; keep the labelled binding
            # columns intact for the validation below while exposing the
            # approved snapshot as sender/recipient for delivery.
            row_dict["sender"] = row_dict["message_sender"]
            row_dict["recipient"] = row_dict["message_recipient"]
            tenant_id = int(row_dict["tenant_id"])
            expected_digest = approval_content_digest(
                recipient=row_dict["message_recipient"],
                channel=row_dict["message_channel"],
                subject=row_dict["subject"],
                body=row_dict["body"],
            )
            current_sender = smtp_sender(tenant_id)
            paused = conn.execute(
                select(subscription.c.tenant_id).where(
                    subscription.c.tenant_id == tenant_id,
                    subscription.c.paused == 1,
                )
            ).first()
            valid_binding = (
                row_dict["message_id"] is not None
                and row_dict["invalidated_at"] is None
                and row_dict["task_state"] == "approved"
                and row_dict["approval_id"] == row_dict["message_id"]
                and row_dict["approval_version"]
                == row_dict["message_version"]
                == row_dict["task_version"]
                and row_dict["message_customer_id"] == row_dict["customer_id"]
                and row_dict["delivery_channel"] == "email"
                and valid_address(str(row_dict["message_recipient"]))
                and row_dict["delivery_recipient"]
                == row_dict["message_recipient"]
                == row_dict["email"]
                and row_dict["delivery_channel"] == row_dict["message_channel"] == "email"
                and row_dict["message_digest"] == expected_digest
                and row_dict["delivery_digest"] == expected_digest
                and row_dict["subject_digest"] == digest_text(row_dict["subject"])
                and row_dict["body_digest"] == digest_text(row_dict["body"])
                and row_dict["message_sender"] == row_dict["delivery_sender"] == current_sender
                and bool(current_sender)
                and row_dict["sender_config_revision"] == row_dict["current_revision"]
                and row_dict["delivery_sender_version"] == row_dict["current_revision"]
                and row_dict["approver"] == row_dict["customer_owner"]
                and row_dict["approver_id"] is not None
                and row_dict["member_id"] == row_dict["approver_id"]
                and bool(row_dict["active"])
                and row_dict["member_email"] == row_dict["customer_owner"]
                and row_dict["member_id"] is not None
            )
            if (
                paused
                or not row_dict["enabled"]
                or not valid_binding
                or row_dict["blocked"]
                or is_unsubscribed(conn, tenant_id, row_dict["delivery_recipient"])
                or row_dict["epoch"] != row_dict["current_epoch"]
                or row_dict["revision"] != row_dict["current_revision"]
            ):
                finish(conn, row_dict, "cancelled", now_utc, resolution="发送前复核未通过")
                return None, True

            is_model_assisted = requires_model_authorization(
                row_dict["insight_source"],
                row_dict["task_model_assisted"],
                row_dict["message_model_assisted"],
            )
            gate_ok, gate_reason, gate_meta = evaluate_live_outbound_gate(
                conn,
                tenant_id,
                sender=str(row_dict["delivery_sender"]),
                recipient=str(row_dict["delivery_recipient"]),
                tz_name=row_dict["timezone"],
                settings=cfg,
                now_utc=now_utc,
                check_quota=False,
                model_assisted=is_model_assisted,
            )
            if not gate_ok:
                finish(conn, row_dict, "cancelled", now_utc, resolution=gate_reason)
                return None, True

            # Re-evaluate canonical contact eligibility excluding this delivery itself (R02 / F5).
            local_today = workspace_local_day(row_dict["timezone"], now_utc)
            elig = evaluate_customer_eligibility(
                conn,
                tenant_id,
                int(row_dict["customer_id"]),
                row_dict["timezone"],
                today=local_today,
                contact_row={"email": row_dict["email"], "blocked": row_dict["blocked"]},
                exclude_task_id=int(claimed_id),
            )
            if elig["status"] == "excluded" or elig["code"] in ("delivery_unknown", "delivery_in_flight"):
                finish(
                    conn,
                    row_dict,
                    "cancelled",
                    now_utc,
                    resolution=f"发送前联系资格复核拦截：{elig['reason'] or elig['code']}",
                )
                return None, True
            if elig["status"] == "hold":
                override_reason = str(row_dict.get("hold_override_reason") or "").strip()
                approved_fb_id = row_dict.get("approved_feedback_id")
                if elig["code"] == "feedback_wait":
                    # Only permitted if this exact feedback id was explicitly overridden at approval.
                    if not override_reason or elig["reply_id"] != approved_fb_id:
                        finish(
                            conn,
                            row_dict,
                            "cancelled",
                            now_utc,
                            resolution="入队后客户处于暂缓复查期且未获针对性例外确认，已拦截发送",
                        )
                        return None, True
                elif not override_reason:
                    finish(
                        conn,
                        row_dict,
                        "cancelled",
                        now_utc,
                        resolution="同日已有受理邮件且未获例外确认，暂缓重复发送",
                    )
                    return None, True

            policy = gate_meta["policy"]
            reserved, quota_day, _used = reserve_daily_quota(
                conn,
                tenant_id,
                row_dict["timezone"],
                daily_limit=int(policy["daily_limit"]),
                now_utc=now_utc,
            )
            if not reserved:
                finish(
                    conn,
                    row_dict,
                    "cancelled",
                    now_utc,
                    resolution=f"已达到当日外发上限（{policy['daily_limit']} 封），拦截发送",
                )
                return None, True

            if not finish(conn, row_dict, "sending", now_utc):
                release_daily_quota(conn, tenant_id, quota_day)
                return None, True
            row_dict["status"] = "sending"
            row_dict["_quota_day"] = quota_day
            return row_dict, True

    def _finalize(conn: Connection, row_dict: dict[str, Any], status: str) -> None:
        with bypass_rls(conn):
            final_stamp = now if now is not None else utc_now()
            finish(conn, row_dict, status, final_stamp)
            if status == "failed" and row_dict.get("_quota_day"):
                release_daily_quota(conn, int(row_dict["tenant_id"]), str(row_dict["_quota_day"]))

    is_sqlite = (
        engine_or_conn.dialect.name == "sqlite"
    )
    if isinstance(engine_or_conn, Engine):
        if is_sqlite:
            with _SQLITE_CLAIM_LOCK, engine_or_conn.begin() as conn:
                row_dict, did_work = _claim(conn)
        else:
            with engine_or_conn.begin() as conn:
                row_dict, did_work = _claim(conn)
    else:
        if engine_or_conn.in_transaction():
            engine_or_conn.commit()
        if is_sqlite:
            with _SQLITE_CLAIM_LOCK, engine_or_conn.begin():
                row_dict, did_work = _claim(engine_or_conn)
        else:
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
    except (TimeoutError, OSError, ValueError, KeyError, smtplib.SMTPException):
        # The provider may or may not have accepted the message. Never auto-resend;
        # leave it in manual review (``unknown``) until a human resolves it.
        status = "unknown"

    if isinstance(engine_or_conn, Engine):
        if is_sqlite:
            with _SQLITE_CLAIM_LOCK, engine_or_conn.begin() as conn:
                _finalize(conn, row_dict, status)
        else:
            with engine_or_conn.begin() as conn:
                _finalize(conn, row_dict, status)
    else:
        if is_sqlite:
            with _SQLITE_CLAIM_LOCK, engine_or_conn.begin():
                _finalize(engine_or_conn, row_dict, status)
        else:
            with engine_or_conn.begin():
                _finalize(engine_or_conn, row_dict, status)
    return True

def tick(
    engine: Engine,
    settings: Settings,
    secret: bytes | str,
    stop: threading.Event | None = None,
    *,
    worker_id: str | None = None,
) -> None:
    """Run one scheduler pass: daily scans, queued emails, webhook deliveries, and heartbeat."""
    started = time.monotonic()
    resolved_worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
    processed_emails = 0
    processed_webhooks = 0
    status = "ok"
    detail = ""
    try:
        schedule(engine)
        for _ in range(20):
            if (stop and stop.is_set()) or not dispatch(engine, settings=settings, secret=secret):
                break
            processed_emails += 1
        webhook_key_list = master_keys(settings) or (
            [secret.encode("utf-8") if isinstance(secret, str) else secret]
            if secret
            else [b"dev-webhook-key"]
        )
        processed_webhooks = int(deliver_pending_webhooks(engine, webhook_key_list) or 0)
    except Exception as exc:
        status = "error"
        detail = str(exc)[:200]
        log.exception("后台任务异常")
    finally:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        try:
            with engine.begin() as conn:
                record_worker_heartbeat(
                    conn,
                    resolved_worker_id,
                    tick_ms=elapsed_ms,
                    processed_emails=processed_emails,
                    processed_webhooks=processed_webhooks,
                    status=status,
                    detail=detail,
                )
        except Exception:
            log.exception("写入 Worker 心跳失败")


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
