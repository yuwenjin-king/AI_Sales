"""Acyclic follow-up program & builder pipeline. No step has access to the delivery adapter."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, insert, select
from sqlalchemy.engine import Connection

from ai_sales.core.time import today_iso, utc_now
from ai_sales.db import upsert
from ai_sales.db.tables import article, assignment, branch_rule, execution, pipeline, specialist, workspace
from ai_sales.services.ai.assistant import local_draft
from ai_sales.services.common import CONDITIONS, NODES


def get_pipeline(conn: Connection, tenant_id: int) -> tuple[list[str], str]:
    row = conn.execute(select(pipeline).where(pipeline.c.tenant_id == tenant_id)).mappings().first()
    return (row["nodes"].split(","), row["extra"]) if row else (["draft", "knowledge"], "")


def parse_nodes(form: Any) -> tuple[list[str], str]:
    nodes = [str(v) for v in form.getlist("node")]
    extra = str(form.get("extra", "")).strip()
    if (
        "draft" not in nodes
        or len(nodes) != len(set(nodes))
        or not set(nodes) <= NODES.keys()
        or len(extra) > 300
        or ("extra" in nodes and not extra)
    ):
        raise ValueError
    return nodes, extra


def route(
    conn: Connection, tenant_id: int, note: str, default: dict[str, Any]
) -> tuple[int | None, str, str]:
    """Match the longest-keyword enabled specialist (portable casefold match)."""
    needle = note.casefold()
    rows = (
        conn.execute(
            select(specialist)
            .where(specialist.c.tenant_id == tenant_id, specialist.c.enabled == 1)
            .order_by(func.length(specialist.c.keyword).desc(), specialist.c.id.asc())
        )
        .mappings()
        .all()
    )
    for match in rows:
        if match["keyword"] and match["keyword"].casefold() in needle:
            return int(match["id"]), str(match["name"]), str(match["tone"])
    return None, str(default["agent"]), str(default["tone"])


def compose(
    conn: Connection,
    tenant_id: int,
    note: str,
    body: str,
    config: tuple[list[str], str] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    nodes, extra = config or get_pipeline(conn, tenant_id)
    matched_article: dict[str, Any] | None = None
    if "knowledge" in nodes:
        needle = note.casefold()
        articles = (
            conn.execute(
                select(article)
                .where(article.c.tenant_id == tenant_id, article.c.published == 1)
                .order_by(func.length(article.c.keyword).desc(), article.c.id.desc())
            )
            .mappings()
            .all()
        )
        for art in articles:
            if art["keyword"] and art["keyword"].casefold() in needle:
                matched_article = dict(art)
                break
    greeting, _, middle = body.partition("\n\n")
    text_body, _, signature = middle.rpartition("\n\n")
    parts = {
        "draft": text_body,
        "knowledge": matched_article["content"] if matched_article else "",
        "extra": extra,
    }
    assembled = "\n\n".join(v for v in [greeting, *(parts[n] for n in nodes), signature] if v)
    return assembled, matched_article


def preview(
    conn: Connection,
    agent: dict[str, Any],
    note: str,
    config: tuple[list[str], str],
) -> tuple[str, str, dict[str, Any] | None]:
    tenant_id = int(agent["id"])
    _, name, tone = route(conn, tenant_id, note, agent)
    _, body, _, _ = local_draft({"note": note, "contact": "王经理", "company": "示例公司"}, "销售顾问", tone)
    result, art = compose(conn, tenant_id, note, body, config)
    return name, result, art


def assign(conn: Connection, tid: int, selected: tuple[int | None, str, str]) -> None:
    conn.execute(
        upsert(
            conn,
            assignment,
            {"task_id": tid, "agent_name": selected[1], "specialist_id": selected[0]},
            index_elements=["task_id"],
            update_cols=["agent_name", "specialist_id"],
        )
    )


def branch(conn: Connection, tenant_id: int) -> dict[str, Any]:
    row = conn.execute(select(branch_rule.c.definition).where(branch_rule.c.tenant_id == tenant_id)).first()
    if row:
        return dict(json.loads(row[0]))
    nodes, extra = get_pipeline(conn, tenant_id)
    return {
        "condition": "always",
        "keyword": "",
        "nodes": nodes,
        "extra": extra,
        "tone": "",
        "other": ["draft"],
        "fallback": "",
        "otherTone": "",
    }


def validate_branch(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict) or not all(
        isinstance(config.get(k), str)
        for k in ("condition", "keyword", "extra", "fallback", "tone", "otherTone")
    ):
        raise ValueError
    if config["condition"] not in CONDITIONS or any(
        config[k] not in ("", "专业", "亲切") for k in ("tone", "otherTone")
    ):
        raise ValueError
    keyword = config["keyword"].strip()
    if len(keyword) > 50 or (config["condition"] == "contains" and not keyword):
        raise ValueError
    for path, field in [("nodes", "extra"), ("other", "fallback")]:
        nodes = config.get(path)
        if (
            not isinstance(nodes, list)
            or not all(isinstance(k, str) for k in nodes)
            or nodes.count("draft") != 1
            or len(set(nodes)) != len(nodes)
            or not set(nodes) <= NODES.keys()
            or len(config[field]) > 300
            or ("extra" in nodes and not config[field].strip())
        ):
            raise ValueError
    return {
        k: config[k]
        for k in ("condition", "keyword", "nodes", "extra", "tone", "other", "fallback", "otherTone")
    }


def plan(
    conn: Connection,
    agent: dict[str, Any],
    customer: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> tuple[tuple[int | None, str, str], tuple[list[str], str], list[str]]:
    cfg = config or branch(conn, int(agent["id"]))
    note = customer["note"].strip()
    test = cfg["condition"]
    today = today_iso(agent.get("timezone"))
    matched = {
        "contains": cfg["keyword"].strip().casefold() in note.casefold(),
        "empty": not note,
        "overdue": (customer.get("due") or "") < today,
        "always": True,
    }[test]
    sid, name, tone = route(conn, int(agent["id"]), note, agent)
    tone = cfg["tone" if matched else "otherTone"] or tone
    chosen_cfg = (cfg["nodes"], cfg["extra"]) if matched else (cfg["other"], cfg["fallback"])
    trace = [
        "分配给 " + name,
        CONDITIONS[test]
        + ("「" + cfg["keyword"] + "」" if test == "contains" else "")
        + (" · 命中" if matched else " · 未命中"),
        tone + "语气",
    ]
    return (sid, name, tone), chosen_cfg, trace


def assemble(
    conn: Connection,
    tenant_id: int,
    note: str,
    body: str,
    program: tuple[tuple[int | None, str, str], tuple[list[str], str], list[str]],
    source: str,
) -> tuple[str, dict[str, Any] | None, list[str]]:
    _, cfg, trace = program
    body, art = compose(conn, tenant_id, note, body, cfg)
    steps = trace + [source + "生成"]
    for node in cfg[0]:
        if node == "knowledge":
            steps.append("引用 " + art["title"] if art else "无匹配资料，跳过引用")
        else:
            steps.append(NODES[node])
    return body, art, steps + ["交负责人审批"]


def record(
    conn: Connection,
    tenant_id: int,
    tid: int,
    version: int,
    program: tuple[tuple[int | None, str, str], tuple[list[str], str], list[str]],
    steps: list[str],
) -> None:
    assign(conn, tid, program[0])
    rev = conn.execute(select(workspace.c.revision).where(workspace.c.id == tenant_id)).scalar_one()
    conn.execute(
        insert(execution).values(
            tenant_id=tenant_id,
            task_id=tid,
            version=version,
            revision=rev,
            created=utc_now(),
            steps=json.dumps(steps, ensure_ascii=False),
        )
    )


def simulate(
    conn: Connection,
    agent: dict[str, Any],
    customer: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    program = plan(conn, agent, customer, config)
    subject, body, _, _ = local_draft(customer, "销售顾问", program[0][2])
    body, _, steps = assemble(conn, int(agent["id"]), customer["note"], body, program, "本地规则")
    return {"subject": subject, "body": body, "steps": steps}
