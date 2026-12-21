"""Sales workbench telemetry: draft snapshots/diffs, feedback, adoption and trial metrics."""

from __future__ import annotations

import difflib
import re
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.engine import Connection

from ai_sales.core.errors import BadRequestError
from ai_sales.core.time import format_local, utc_now
from ai_sales.db.tables import (
    agent_feedback,
    agent_run,
    bounce_event,
    draft_snapshot,
    task,
    unsubscribe,
    workspace,
)
from ai_sales.services.ai.followup import REVIEW_DAYS

VERDICTS = ("accepted", "edited", "rejected", "manual")
FEEDBACK_TYPES = ("", "interested", "needs_time", "not_interested", "unsubscribed", "other")
SNAPSHOT_KINDS = ("generated", "saved", "approved")
ADOPTION_SIMILARITY = 0.6


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text or "").casefold()


def draft_similarity(left_subject: str, left_body: str, right_subject: str, right_body: str) -> float:
    """Similarity ratio of subject+body used to measure draft retention/rewrite."""
    left = _normalize(left_subject) + "\n" + _normalize(left_body)
    right = _normalize(right_subject) + "\n" + _normalize(right_body)
    return round(difflib.SequenceMatcher(None, left, right).ratio(), 4)


def draft_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Structured diff between two draft snapshots (safe for UI rendering)."""
    old_lines = (str(before.get("subject") or "") + "\n" + str(before.get("body") or "")).splitlines()
    new_lines = (str(after.get("subject") or "") + "\n" + str(after.get("body") or "")).splitlines()
    ops: list[dict[str, str]] = []
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            ops.append(
                {
                    "op": "equal",
                    "old": "\n".join(old_lines[i1:i2]),
                    "new": "\n".join(new_lines[j1:j2]),
                }
            )
        else:
            if i2 > i1:
                ops.append({"op": "remove", "old": "\n".join(old_lines[i1:i2]), "new": ""})
            if j2 > j1:
                ops.append({"op": "add", "old": "", "new": "\n".join(new_lines[j1:j2])})
    similarity = draft_similarity(
        str(before.get("subject") or ""),
        str(before.get("body") or ""),
        str(after.get("subject") or ""),
        str(after.get("body") or ""),
    )
    return {
        "changed": (
            str(before.get("subject") or "") != str(after.get("subject") or "")
            or str(before.get("body") or "") != str(after.get("body") or "")
        ),
        "similarity": similarity,
        "subject_changed": str(before.get("subject") or "") != str(after.get("subject") or ""),
        "body_changed": str(before.get("body") or "") != str(after.get("body") or ""),
        "ops": ops,
        "summary": "内容一致" if similarity >= 0.999 else f"相似度 {round(similarity * 100)}%",
    }


def capture_snapshot(
    conn: Connection,
    tenant_id: int,
    task_id: int,
    version: int,
    *,
    kind: str,
    subject: str,
    body: str,
    source: str = "",
    author: str = "",
) -> int | None:
    """Persist a draft snapshot; skip exact duplicate consecutive snapshot."""
    if kind not in SNAPSHOT_KINDS:
        raise BadRequestError("无效的草稿快照类型")
    last = (
        conn.execute(
            select(draft_snapshot)
            .where(draft_snapshot.c.tenant_id == tenant_id, draft_snapshot.c.task_id == task_id)
            .order_by(draft_snapshot.c.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    if last and (last["subject"], last["body"], last["kind"]) == (subject, body, kind):
        return int(last["id"])
    return int(
        conn.execute(
            insert(draft_snapshot)
            .values(
                tenant_id=tenant_id,
                task_id=task_id,
                version=int(version),
                kind=kind,
                subject=subject,
                body=body,
                source=source[:200],
                author=author[:255],
                created_at=utc_now(),
            )
            .returning(draft_snapshot.c.id)
        ).scalar_one()
    )


def record_feedback(
    conn: Connection,
    *,
    tenant_id: int,
    task_id: int,
    customer_id: int | None,
    actor: str,
    actor_id: int | None,
    verdict: str,
    feedback_type: str = "",
    reason: str = "",
) -> dict[str, Any]:
    if verdict not in VERDICTS:
        raise BadRequestError("请选择有效的反馈结论")
    if feedback_type not in FEEDBACK_TYPES:
        raise BadRequestError("无效的客户反馈类型")
    if len(reason) > 500:
        raise BadRequestError("反馈原因最多 500 字")
    now = utc_now()
    tz_name = conn.execute(
        select(workspace.c.timezone).where(workspace.c.id == tenant_id)
    ).scalar()
    local_stamp = format_local(now, str(tz_name) if tz_name else None) or now.date().isoformat()
    recorded_day = date.fromisoformat(local_stamp[:10])
    recorded_on = recorded_day.isoformat()
    default_review_on = (
        (recorded_day + timedelta(days=REVIEW_DAYS[feedback_type])).isoformat()
        if feedback_type in REVIEW_DAYS
        else None
    )
    row = (
        conn.execute(
            insert(agent_feedback)
            .values(
                tenant_id=tenant_id,
                task_id=task_id,
                customer_id=customer_id,
                actor=actor[:255],
                actor_id=actor_id,
                recorded_on=recorded_on,
                review_on=default_review_on,
                verdict=verdict,
                feedback_type=feedback_type,
                reason=reason,
                created_at=now,
            )
            .returning(
                agent_feedback.c.id,
                agent_feedback.c.verdict,
                agent_feedback.c.feedback_type,
                agent_feedback.c.recorded_on,
                agent_feedback.c.review_on,
            )
        )
        .mappings()
        .one()
    )
    return dict(row)


def task_snapshots(conn: Connection, tenant_id: int, task_id: int) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            select(draft_snapshot)
            .where(draft_snapshot.c.tenant_id == tenant_id, draft_snapshot.c.task_id == task_id)
            .order_by(draft_snapshot.c.id)
        ).mappings()
    ]


def _match_generated(snapshots: list[dict[str, Any]], approved: dict[str, Any]) -> dict[str, Any] | None:
    generated = [s for s in snapshots if s["kind"] == "generated"]
    if not generated:
        return None
    # Compare against the generated version immediately preceding approval.
    before = [s for s in generated if int(s["id"]) < int(approved["id"])]
    baseline = before[-1] if before else generated[-1]
    similarity = draft_similarity(
        str(baseline["subject"]), str(baseline["body"]), str(approved["subject"]), str(approved["body"])
    )
    return {
        "baseline_snapshot_id": int(baseline["id"]),
        "similarity": similarity,
        "retains_generated": similarity >= ADOPTION_SIMILARITY,
    }


def task_history(conn: Connection, tenant_id: int, task_id: int) -> dict[str, Any]:
    snapshots = task_snapshots(conn, tenant_id, task_id)
    diffs: list[dict[str, Any]] = []
    for previous, current in zip(snapshots, snapshots[1:], strict=False):
        diffs.append(
            {
                "from_id": previous["id"],
                "to_id": current["id"],
                "from_kind": previous["kind"],
                "to_kind": current["kind"],
                "from_version": previous["version"],
                "to_version": current["version"],
                **draft_diff(previous, current),
            }
        )
    approved = next((s for s in reversed(snapshots) if s["kind"] == "approved"), None)
    generated = next((s for s in reversed(snapshots) if s["kind"] == "generated"), None)
    retention = _match_generated(snapshots, approved) if approved else None
    latest_diff = (
        draft_diff(generated, approved)
        if generated and approved and generated["id"] != approved["id"]
        else None
    )
    return {
        "snapshots": snapshots,
        "diffs": diffs,
        "latest_generated": generated,
        "approved": approved,
        "approved_diff": latest_diff,
        "retention": retention,
    }


def feedback_metrics(
    conn: Connection,
    tenant_id: int,
    owner: str | None = None,
) -> dict[str, Any]:
    """Aggregate adoption, rewrite, unsubscribe and complaint metrics for trial reporting."""
    from ai_sales.db.tables import customer

    owned_ids: set[int] | None = None
    if owner:
        owned_ids = set(
            conn.execute(
                select(customer.c.id).where(
                    customer.c.tenant_id == tenant_id, customer.c.owner == owner
                )
            ).scalars()
        )
    query = (
        select(draft_snapshot)
        .select_from(draft_snapshot.join(task, task.c.id == draft_snapshot.c.task_id))
        .where(draft_snapshot.c.tenant_id == tenant_id)
        .order_by(draft_snapshot.c.id)
    )
    snapshots = [dict(row) for row in conn.execute(query).mappings()]
    if owned_ids is not None:
        owned_customer_task_ids = set(
            conn.execute(
                select(task.c.id).where(
                    task.c.tenant_id == tenant_id, task.c.customer_id.in_(owned_ids)
                )
            ).scalars()
        )
        snapshots = [s for s in snapshots if int(s["task_id"]) in owned_customer_task_ids]
    by_task: dict[int, list[dict[str, Any]]] = {}
    for snap in snapshots:
        by_task.setdefault(int(snap["task_id"]), []).append(snap)
    reviewed_tasks = {int(s["task_id"]) for s in snapshots if s["kind"] == "generated"}
    run_query = (
        select(agent_run.c.task_id)
        .select_from(agent_run.join(task, task.c.id == agent_run.c.task_id))
        .where(agent_run.c.tenant_id == tenant_id)
    )
    if owned_ids is not None:
        run_query = run_query.where(task.c.customer_id.in_(owned_ids))
    reviewed_tasks |= {int(r) for r in conn.execute(run_query).scalars()}

    feedback_query = select(agent_feedback).where(agent_feedback.c.tenant_id == tenant_id)
    feedback_rows = [dict(row) for row in conn.execute(feedback_query).mappings()]
    if owned_ids is not None:
        feedback_rows = [f for f in feedback_rows if f.get("customer_id") in owned_ids]

    approved_tasks = {int(s["task_id"]) for s in snapshots if s["kind"] == "approved"}
    adopted_tasks: set[int] = set()
    for tid, snaps in by_task.items():
        approved = next((s for s in reversed(snaps) if s["kind"] == "approved"), None)
        if not approved:
            continue
        match = _match_generated(snaps, approved)
        if match and match["retains_generated"]:
            adopted_tasks.add(tid)

    verdicts = {v: 0 for v in VERDICTS}
    feedback_types: dict[str, int] = {}
    for row in feedback_rows:
        verdict = str(row["verdict"])
        verdicts[verdict] = verdicts.get(verdict, 0) + 1
        if row.get("feedback_type"):
            key = str(row["feedback_type"])
            feedback_types[key] = feedback_types.get(key, 0) + 1

    reviewed_count = len(reviewed_tasks)
    adopted_count = len(adopted_tasks)
    approved_reviewed = len(approved_tasks & reviewed_tasks)
    unsubscribe_query = (
        select(func.count()).select_from(unsubscribe).where(unsubscribe.c.tenant_id == tenant_id)
    )
    complaint_query = (
        select(func.count())
        .select_from(bounce_event)
        .where(bounce_event.c.tenant_id == tenant_id, bounce_event.c.event_type == "complaint")
    )
    unsub_count = int(conn.execute(unsubscribe_query).scalar() or 0)
    complaint_count = int(conn.execute(complaint_query).scalar() or 0)
    if owned_ids is not None:
        emails = [
            str(e).lower()
            for e in conn.execute(
                select(customer.c.email).where(
                    customer.c.tenant_id == tenant_id, customer.c.owner == owner
                )
            ).scalars()
        ]
        if emails:
            unsub_count = int(
                conn.execute(
                    select(func.count())
                    .select_from(unsubscribe)
                    .where(
                        unsubscribe.c.tenant_id == tenant_id,
                        func.lower(unsubscribe.c.email).in_(emails),
                    )
                ).scalar()
                or 0
            )
            complaint_count = int(
                conn.execute(
                    select(func.count())
                    .select_from(bounce_event)
                    .where(
                        bounce_event.c.tenant_id == tenant_id,
                        bounce_event.c.event_type == "complaint",
                        func.lower(bounce_event.c.email).in_(emails),
                    )
                ).scalar()
                or 0
            )

    rewrite_tasks = max(0, approved_reviewed - adopted_count)
    return {
        "scope": "own" if owner else "tenant",
        "reviewed_tasks": reviewed_count,
        "adopted_tasks": adopted_count,
        "adoption_rate": round(adopted_count / reviewed_count, 4) if reviewed_count else None,
        "approved_reviewed_tasks": approved_reviewed,
        "rewrite_tasks": rewrite_tasks,
        "rewrite_rate": round(rewrite_tasks / approved_reviewed, 4) if approved_reviewed else None,
        "feedback_count": len(feedback_rows),
        "verdicts": verdicts,
        "feedback_types": feedback_types,
        "unsubscribes": unsub_count,
        "complaints": complaint_count,
        "sample_sufficient": reviewed_count >= 50,
        "notes": "样本不足时仅记录观察值，不据此声称采纳率达标。",
    }


def update_model_setting(
    conn: Connection, tenant_id: int, current_model: str, new_model: str
) -> None:
    """Change the default model and retain the previous one for rollback."""
    if current_model == new_model:
        return
    conn.execute(
        update(workspace)
        .where(workspace.c.id == tenant_id)
        .values(model=new_model, previous_model=current_model)
    )


def rollback_agent_config(conn: Connection, tenant_id: int) -> dict[str, Any]:
    """Swap current model/prompt version with the retained previous config."""
    row = (
        conn.execute(select(workspace).where(workspace.c.id == tenant_id)).mappings().first()
    )
    if not row:
        raise BadRequestError("企业配置不存在")
    before = {
        "model": str(row["model"] or ""),
        "prompt_version": str(row["prompt_version"] or "v1"),
        "previous_model": str(row["previous_model"] or ""),
        "previous_prompt_version": str(row["previous_prompt_version"] or ""),
    }
    after = {
        "model": before["previous_model"],
        "prompt_version": before["previous_prompt_version"] or before["prompt_version"],
        "previous_model": before["model"],
        "previous_prompt_version": before["prompt_version"],
    }
    conn.execute(
        update(workspace)
        .where(workspace.c.id == tenant_id)
        .values(
            model=after["model"],
            prompt_version=after["prompt_version"],
            previous_model=after["previous_model"],
            previous_prompt_version=after["previous_prompt_version"],
        )
    )
    return {"before": before, "after": after}
