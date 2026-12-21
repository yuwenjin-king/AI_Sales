"""CRM services: CSV/XLSX customer import with zip-bomb guard and due-customer scanning."""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime
from typing import Any
from zipfile import ZipFile

from openpyxl import load_workbook
from sqlalchemy import delete, exists, func, insert, or_, select, update
from sqlalchemy.engine import Connection

from ai_sales.core.errors import BadRequestError, NotFoundError
from ai_sales.core.time import utc_now
from ai_sales.db import upsert
from ai_sales.db.tables import (
    agent_feedback,
    client_memory,
    customer,
    deal,
    delivery,
    draft_snapshot,
    insight,
    member,
    message,
    portrait,
    task,
    unsubscribe,
    workspace,
)
from ai_sales.services.ai.assistant import local_draft
from ai_sales.services.ai.eligibility import ELIGIBLE, evaluate_customers_eligibility
from ai_sales.services.common import FIELDS, cite, invalidate_customer_contacts
from ai_sales.services.compliance import record_unsubscribe
from ai_sales.services.workbench import capture_snapshot
from ai_sales.services.workflow import assemble, plan, record


def _rows_from(data: bytes, filename: str):
    lower = filename.lower()
    if lower.endswith(".xlsx"):
        with ZipFile(io.BytesIO(data)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 30_000_000:
                raise ValueError
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            yield from book.active.values
        finally:
            book.close()
    elif lower.endswith(".csv"):
        yield from csv.reader(io.StringIO(data.decode("utf-8-sig")), strict=True)
    else:
        raise ValueError


def parse_import(data: bytes, filename: str) -> tuple[list[tuple[str, str, str, str, str]], list[int]]:
    rows = _rows_from(data, filename)
    if list(next(rows, ())) != FIELDS:
        raise ValueError
    valid: list[tuple[str, str, str, str, str]] = []
    errors: list[int] = []
    for number, row in enumerate(rows, 2):
        if number > 5001:
            raise ValueError
        if len(row) != 5:
            errors.append(number)
            continue
        company, contact, email, due, note = [str(v if v is not None else "").strip() for v in row]
        if isinstance(row[3], datetime):
            due = row[3].date().isoformat()
        try:
            due = date.fromisoformat(due).isoformat()
        except ValueError:
            errors.append(number)
            continue
        if not (company and contact and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)):
            errors.append(number)
            continue
        valid.append((company, contact, email.lower(), due, note))
    return valid, errors


def scan(
    conn: Connection,
    tenant_id: int,
    owner: str,
    today: str,
    name: str | None = None,
    tone: str = "专业",
) -> int:
    """Create pending follow-up drafts for due, non-blocked, non-unsubscribed customers."""
    latest_stage = (
        select(deal.c.stage)
        .where(deal.c.customer_id == customer.c.id, deal.c.tenant_id == customer.c.tenant_id)
        .order_by(deal.c.id.desc())
        .limit(1)
        .correlate(customer)
        .scalar_subquery()
    )
    active_task_exists = exists(
        select(task.c.id)
        .select_from(task.outerjoin(delivery, delivery.c.task_id == task.c.id))
        .where(
            task.c.customer_id == customer.c.id,
            task.c.tenant_id == customer.c.tenant_id,
            or_(task.c.state == "pending", delivery.c.status.in_(["queued", "sending", "unknown"])),
        )
    )
    unsubscribed_exists = exists(
        select(unsubscribe.c.id).where(
            unsubscribe.c.tenant_id == customer.c.tenant_id,
            func.lower(unsubscribe.c.email) == func.lower(customer.c.email),
        )
    )
    due_customers = (
        conn.execute(
            select(customer).where(
                customer.c.tenant_id == tenant_id,
                customer.c.owner == owner,
                customer.c.blocked == 0,
                customer.c.due <= today,
                func.coalesce(latest_stage, 0) < 4,
                ~active_task_exists,
                ~unsubscribed_exists,
            )
        )
        .mappings()
        .all()
    )

    ws_row = conn.execute(select(workspace).where(workspace.c.id == tenant_id)).mappings().first()
    if not ws_row:
        return 0
    default_agent = dict(ws_row)
    candidate_dicts = [dict(c_row) for c_row in due_customers]
    eligibilities, _deals, _replies = evaluate_customers_eligibility(
        conn,
        tenant_id,
        candidate_dicts,
        default_agent.get("timezone"),
        today=today,
    )
    count = 0
    for c_dict in candidate_dicts:
        elig = eligibilities.get(int(c_dict["id"]))
        if not elig or elig["status"] != ELIGIBLE:
            continue
        program = plan(conn, default_agent, c_dict)
        subject, body, topic, step = local_draft(c_dict, name or owner, program[0][2])
        body, art, steps = assemble(conn, tenant_id, c_dict["note"], body, program, "本地规则")
        inserted = conn.execute(
            upsert(
                conn,
                task,
                {
                    "tenant_id": tenant_id,
                    "customer_id": c_dict["id"],
                    "subject": subject,
                    "body": body,
                    "state": "pending",
                },
                do_nothing=True,
            ).returning(task.c.id)
        ).first()
        if inserted:
            tid = int(inserted[0])
            conn.execute(
                insert(insight).values(task_id=tid, source="本地规则", summary=topic, recommendation=step)
            )
            capture_snapshot(
                conn,
                tenant_id,
                tid,
                1,
                kind="generated",
                subject=subject,
                body=body,
                source="本地规则",
                author=name or owner,
            )
            record(conn, tenant_id, tid, 1, program, steps)
            cite(conn, tid, art)
            count += 1
    return count


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_csv_cell(value: object) -> str:
    text_val = "" if value is None else str(value)
    if text_val and text_val[0] in _FORMULA_PREFIXES:
        return "'" + text_val
    return text_val


def export_customers_csv(rows: list[dict[str, Any]]) -> bytes:
    """Serialize customer rows to UTF-8 BOM CSV with spreadsheet formula-injection protection."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([*FIELDS, "负责人", "状态"])
    for row in rows:
        writer.writerow(
            [
                _safe_csv_cell(row["company"]),
                _safe_csv_cell(row["contact"]),
                _safe_csv_cell(row["email"]),
                _safe_csv_cell(row["due"] or ""),
                _safe_csv_cell(row["note"]),
                _safe_csv_cell(row["owner"]),
                "已禁联" if row["blocked"] else "正常",
            ]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _resolve_handoff_target(conn: Connection, tenant_id: int, target_member_id: int) -> dict[str, Any]:
    target = (
        conn.execute(
            select(member).where(
                member.c.tenant_id == tenant_id,
                member.c.id == target_member_id,
                member.c.active == 1,
                member.c.role != "manager",
            )
        )
        .mappings()
        .first()
    )
    if not target:
        raise BadRequestError("接收人必须是本企业已启用的管理员或销售成员")
    return dict(target)


def transfer_customer(
    conn: Connection, tenant_id: int, cid: int, target_member_id: int
) -> tuple[str, dict[str, Any]]:
    """Reassign a single customer to another active sales/admin member and cancel stale drafts."""
    target = _resolve_handoff_target(conn, tenant_id, target_member_id)
    existing = (
        conn.execute(select(customer).where(customer.c.tenant_id == tenant_id, customer.c.id == cid))
        .mappings()
        .first()
    )
    if not existing:
        raise NotFoundError()
    previous_owner = str(existing["owner"])
    if previous_owner == target["email"]:
        raise BadRequestError("客户已归属该成员")
    conn.execute(
        update(customer)
        .where(customer.c.tenant_id == tenant_id, customer.c.id == cid)
        .values(owner=target["email"])
    )
    invalidate_customer_contacts(conn, tenant_id, cid)
    return previous_owner, target


def transfer_member_customers(
    conn: Connection,
    tenant_id: int,
    source_member_id: int,
    target_member_id: int,
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    """Batch-transfer all customers from a departing member to an active colleague."""
    if source_member_id == target_member_id:
        raise BadRequestError("交接来源与接收成员不能相同")
    source = (
        conn.execute(select(member).where(member.c.tenant_id == tenant_id, member.c.id == source_member_id))
        .mappings()
        .first()
    )
    if not source:
        raise NotFoundError()
    target = _resolve_handoff_target(conn, tenant_id, target_member_id)
    cids = (
        conn.execute(
            select(customer.c.id).where(
                customer.c.tenant_id == tenant_id,
                customer.c.owner == source["email"],
            )
        )
        .scalars()
        .all()
    )
    if cids:
        conn.execute(
            update(customer)
            .where(customer.c.tenant_id == tenant_id, customer.c.id.in_(cids))
            .values(owner=target["email"])
        )
        conn.execute(
            update(task)
            .where(task.c.tenant_id == tenant_id, task.c.customer_id.in_(cids), task.c.state == "pending")
            .values(state="cancelled")
        )
        task_ids = select(task.c.id).where(task.c.tenant_id == tenant_id, task.c.customer_id.in_(cids))
        conn.execute(
            update(message)
            .where(
                message.c.tenant_id == tenant_id,
                message.c.task_id.in_(task_ids),
                message.c.invalidated_at.is_(None),
            )
            .values(invalidated_at=utc_now(), invalidation_reason="customer_transfer")
        )
        conn.execute(
            update(delivery)
            .where(delivery.c.status == "queued", delivery.c.task_id.in_(task_ids))
            .values(status="cancelled", updated=utc_now())
        )
    return len(cids), dict(source), target


def erase_customer_pii(conn: Connection, tenant_id: int, cid: int) -> None:
    """PIPL Right-to-Erasure: anonymize customer PII, clear memories/portrait, preserve opt-out."""
    row = (
        conn.execute(select(customer).where(customer.c.tenant_id == tenant_id, customer.c.id == cid))
        .mappings()
        .first()
    )
    if not row:
        raise NotFoundError()

    original_email = str(row["email"])
    placeholder_email = f"erased-{cid}@deleted.invalid"
    if not original_email.endswith("@deleted.invalid"):
        record_unsubscribe(conn, tenant_id, original_email, reason="PIPL 合规擦除", source="pipl_erasure")

    invalidate_customer_contacts(conn, tenant_id, cid)
    conn.execute(
        delete(client_memory).where(
            client_memory.c.tenant_id == tenant_id, client_memory.c.customer_id == cid
        )
    )
    conn.execute(delete(portrait).where(portrait.c.tenant_id == tenant_id, portrait.c.customer_id == cid))
    task_ids = select(task.c.id).where(task.c.tenant_id == tenant_id, task.c.customer_id == cid)
    # Draft history and free-text replies can contain copies of the original CRM data.
    conn.execute(
        delete(draft_snapshot).where(
            draft_snapshot.c.tenant_id == tenant_id, draft_snapshot.c.task_id.in_(task_ids)
        )
    )
    conn.execute(
        update(agent_feedback)
        .where(agent_feedback.c.tenant_id == tenant_id, agent_feedback.c.task_id.in_(task_ids))
        .values(reason="", recorded_on=None, review_on=None)
    )
    conn.execute(
        update(task)
        .where(task.c.tenant_id == tenant_id, task.c.customer_id == cid)
        .values(subject="[已擦除]", body="[已按合规要求擦除]")
    )
    conn.execute(
        update(delivery).where(delivery.c.task_id.in_(task_ids))
        .values(recipient=placeholder_email, content_digest="")
    )
    conn.execute(
        update(message)
        .where(message.c.tenant_id == tenant_id, message.c.task_id.in_(task_ids))
        .values(
            recipient=placeholder_email,
            subject="[已擦除]",
            body="[已按合规要求擦除]",
            content_digest="",
            subject_digest="",
            body_digest="",
        )
    )
    conn.execute(
        update(customer)
        .where(customer.c.tenant_id == tenant_id, customer.c.id == cid)
        .values(company="[已注销]", contact="[已删除]", email=placeholder_email, note="", blocked=1)
    )
