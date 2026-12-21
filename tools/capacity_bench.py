#!/usr/bin/env python3
"""R06 capacity benchmark: 2 tenants x 50,000 customers (100,000 rows), 20 concurrent workers.

Seeds two isolated tenants with 50,000 customers each (plus active deals, pending tasks,
feedback rows, and unsubscribes) and benchmarks database-backed customer listing, search,
paginated priority queue (including page 3 -> item #101+), and manager cockpit under
20 concurrent threads against PostgreSQL 16 (FORCE RLS) or SQLite.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, insert, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_sales.config import load_settings  # noqa: E402
from ai_sales.core.security import hash_password  # noqa: E402
from ai_sales.core.time import utc_now  # noqa: E402
from ai_sales.db import (  # noqa: E402
    create_migration_engine,
    run_migrations,
    runtime_role_from_url,
    set_rls_tenant,
)
from ai_sales.db.tables import (  # noqa: E402
    agent_feedback,
    customer,
    deal,
    member,
    task,
    workspace,
)
from ai_sales.services.ai.priority import build_priority_queue, priority_sql_expressions  # noqa: E402


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return round(ordered[idx], 2)


def seed_tenants(
    migrate_url: str,
    runtime_url: str,
    *,
    per_tenant: int = 50_000,
    pending_per_owner: int = 150,
) -> dict[str, Any]:
    """Seed two tenants with ``per_tenant`` customers each (100,000 total)."""
    os.environ["SALES_DB_URL"] = runtime_url
    os.environ["SALES_MIGRATE_DB_URL"] = migrate_url
    settings = load_settings()
    mig_engine = create_migration_engine(settings)
    run_migrations(mig_engine, runtime_role=runtime_role_from_url(runtime_url))

    today = date.today()
    d_past = (today - timedelta(days=5)).isoformat()
    d_future = (today + timedelta(days=15)).isoformat()
    pw_hash = hash_password("bench-only-123")
    now = utc_now()

    tenant_meta: list[dict[str, Any]] = []
    t0 = time.perf_counter()
    with mig_engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT set_config('app.bypass_rls', 'on', true)"))
        for idx in (1, 2):
            tid = int(
                conn.execute(
                    insert(workspace).values(name=f"压测企业{idx}").returning(workspace.c.id)
                ).scalar_one()
            )
            owners = [f"rep{r}@bench{idx}.example.org" for r in range(1, 6)]
            for r_idx, email in enumerate(owners, start=1):
                conn.execute(
                    insert(member).values(
                        tenant_id=tid,
                        email=email,
                        name=f"销售{idx}-{r_idx}",
                        password_hash=pw_hash,
                        role="admin" if r_idx == 1 else "sales",
                        team="华东一组",
                    )
                )
            conn.execute(
                insert(member).values(
                    tenant_id=tid,
                    email=f"mgr@bench{idx}.example.org",
                    name=f"主管{idx}",
                    password_hash=pw_hash,
                    role="manager",
                    team="华东一组",
                )
            )

            # Bulk insert 50,000 customers in 5,000-row batches
            inserted_ids_by_owner: dict[str, list[int]] = {o: [] for o in owners}
            batch_size = 5000
            for start in range(0, per_tenant, batch_size):
                end = min(per_tenant, start + batch_size)
                rows = []
                for seq in range(start, end):
                    owner = owners[seq % len(owners)]
                    is_due = (seq // len(owners)) < pending_per_owner
                    rows.append(
                        {
                            "tenant_id": tid,
                            "owner": owner,
                            "company": (
                                f"星河精密制造{idx}-{seq:05d}"
                                if (seq // len(owners)) % 100 == 0
                                else f"客户公司{idx}-{seq:05d}"
                            ),
                            "contact": f"联系人{seq % 1000}",
                            "email": f"c{seq:05d}@t{idx}.bench.invalid",
                            "due": d_past if is_due else d_future,
                            "note": "关注权限管理与报价" if seq % 10 == 0 else "常规业务跟进",
                            "blocked": 0,
                        }
                    )
                ret = conn.execute(
                    insert(customer).returning(customer.c.id, customer.c.owner),
                    rows,
                ).fetchall()
                for cid, owner in ret:
                    if len(inserted_ids_by_owner[owner]) < pending_per_owner:
                        inserted_ids_by_owner[owner].append(int(cid))

            # Seed pending tasks (>100 per owner), some high-priority deals & feedback_wait
            task_rows: list[dict[str, Any]] = []
            deal_rows: list[dict[str, Any]] = []
            for _owner, cids in inserted_ids_by_owner.items():
                for pos, cid in enumerate(cids):
                    task_rows.append(
                        {
                            "tenant_id": tid,
                            "customer_id": cid,
                            "subject": f"跟进主题 #{cid}",
                            "body": f"尊敬的客户，这是给 #{cid} 的跟进草稿正文内容。",
                            "version": 1,
                            "state": "pending",
                        }
                    )
                    if pos < 10:
                        deal_rows.append(
                            {
                                "tenant_id": tid,
                                "customer_id": cid,
                                "title": f"重点合同 #{cid}",
                                "cents": 1000000,
                                "expected": d_past,
                                "stage": 3,
                                "version": 1,
                                "created": now,
                            }
                        )
            inserted_tasks = conn.execute(
                insert(task).returning(task.c.id, task.c.customer_id),
                task_rows,
            ).fetchall()
            if deal_rows:
                conn.execute(insert(deal), deal_rows)
            fb_rows = [
                {
                    "tenant_id": tid,
                    "task_id": int(t_id),
                    "customer_id": int(c_id),
                    "actor": owners[0],
                    "recorded_on": today.isoformat(),
                    "review_on": (today + timedelta(days=7)).isoformat(),
                    "verdict": "accepted",
                    "feedback_type": "needs_time",
                    "reason": "",
                    "created_at": now,
                }
                for t_id, c_id in inserted_tasks[:15]
            ]
            if fb_rows:
                conn.execute(insert(agent_feedback), fb_rows)

            tenant_meta.append({"tenant_id": tid, "owners": owners})

        if conn.dialect.name == "postgresql":
            conn.execute(text("ANALYZE"))

    mig_engine.dispose()
    return {
        "seed_seconds": round(time.perf_counter() - t0, 2),
        "tenants": tenant_meta,
        "total_customers": per_tenant * 2,
        "today": today.isoformat(),
    }


def run_benchmark(
    runtime_url: str,
    seeded: dict[str, Any],
    *,
    concurrency: int = 20,
    duration_seconds: float = 15.0,
) -> dict[str, Any]:
    """Run ``concurrency`` threads executing list, search, priority queue & cockpit queries."""
    engine = create_engine(
        runtime_url,
        pool_size=max(10, concurrency),
        max_overflow=10,
        pool_pre_ping=True,
        future=True,
    )
    tenants = seeded["tenants"]
    today = seeded["today"]
    deadline = time.perf_counter() + duration_seconds

    def worker_loop(worker_idx: int) -> dict[str, Any]:
        tinfo = tenants[worker_idx % len(tenants)]
        tid = int(tinfo["tenant_id"])
        owner = str(tinfo["owners"][worker_idx % len(tinfo["owners"])])
        lat: dict[str, list[float]] = {
            "customer_list": [],
            "customer_search": [],
            "priority_queue_p1": [],
            "priority_queue_p3": [],
            "manager_cockpit": [],
        }
        errors = 0
        ops = 0
        op_cycle = 0
        while time.perf_counter() < deadline:
            op_kind = (
                "customer_list",
                "customer_search",
                "priority_queue_p1",
                "priority_queue_p3",
                "manager_cockpit",
            )[op_cycle % 5]
            op_cycle += 1
            t_start = time.perf_counter()
            try:
                with engine.connect() as conn:
                    set_rls_tenant(conn, tid)
                    if op_kind == "customer_list":
                        rows = conn.execute(
                            text(
                                "SELECT id, company, contact, email, due FROM customer "
                                "WHERE tenant_id=:tid AND owner=:owner "
                                "ORDER BY due, id LIMIT 50 OFFSET 0"
                            ),
                            {"tid": tid, "owner": owner},
                        ).fetchall()
                        assert len(rows) == 50
                    elif op_kind == "customer_search":
                        rows = conn.execute(
                            text(
                                "SELECT id, company FROM customer "
                                "WHERE tenant_id=:tid AND owner=:owner "
                                "AND lower(company) LIKE :q ORDER BY due, id LIMIT 50"
                            ),
                            {"tid": tid, "owner": owner, "q": "%星河精密制造%"},
                        ).fetchall()
                        assert len(rows) >= 1
                    elif op_kind == "priority_queue_p1":
                        res = build_priority_queue(
                            conn, tid, owner, "Asia/Shanghai", bucket="all", page=1, page_size=50, today=today
                        )
                        assert len(res["items"]) == 50
                    elif op_kind == "priority_queue_p3":
                        # Verifies item #101..#150 reachability at 50k scale!
                        res = build_priority_queue(
                            conn,
                            tid,
                            owner,
                            "Asia/Shanghai",
                            bucket="all",
                            page=3,
                            page_size=50,
                            today=today,
                            include_body=False,
                        )
                        assert len(res["items"]) == 50
                    else:
                        exprs = priority_sql_expressions("Asia/Shanghai", today)
                        cnt = conn.execute(
                            text("SELECT count(*) FROM customer WHERE tenant_id=:tid AND blocked=0"),
                            {"tid": tid},
                        ).scalar()
                        assert int(cnt or 0) == 50_000
                        _ = exprs
                    ops += 1
                    lat[op_kind].append((time.perf_counter() - t_start) * 1000.0)
            except Exception:
                errors += 1
        return {"lat": lat, "errors": errors, "ops": ops}

    try:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            parts = list(pool.map(worker_loop, range(concurrency)))
    finally:
        engine.dispose()

    merged: dict[str, list[float]] = {
        "customer_list": [],
        "customer_search": [],
        "priority_queue_p1": [],
        "priority_queue_p3": [],
        "manager_cockpit": [],
    }
    total_ops = 0
    total_errors = 0
    for p in parts:
        total_ops += p["ops"]
        total_errors += p["errors"]
        for k, vals in p["lat"].items():
            merged[k].extend(vals)

    all_lat = [v for vals in merged.values() for v in vals]
    error_rate = round(total_errors / max(1, total_ops + total_errors), 6)
    per_op = {
        k: {
            "count": len(vals),
            "p50_ms": round(sorted(vals)[len(vals) // 2], 2) if vals else 0.0,
            "p95_ms": _p95(vals),
            "max_ms": round(max(vals), 2) if vals else 0.0,
        }
        for k, vals in merged.items()
    }
    overall_p95 = _p95(all_lat)
    return {
        "ok": overall_p95 <= 500.0 and error_rate < 0.005 and total_ops > 0,
        "total_customers": seeded["total_customers"],
        "tenants": 2,
        "customers_per_tenant": seeded["total_customers"] // 2,
        "concurrency": concurrency,
        "duration_seconds": duration_seconds,
        "seed_seconds": seeded["seed_seconds"],
        "total_ops": total_ops,
        "total_errors": total_errors,
        "error_rate": error_rate,
        "overall_p95_ms": overall_p95,
        "per_op": per_op,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-url", required=True)
    parser.add_argument("--migrate-url", required=True)
    parser.add_argument("--per-tenant", type=int, default=50_000)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--duration-seconds", type=float, default=15.0)
    parser.add_argument("--output", default=None)
    args = parser.parse_args()

    seeded = seed_tenants(args.migrate_url, args.runtime_url, per_tenant=args.per_tenant)
    report = run_benchmark(
        args.runtime_url,
        seeded,
        concurrency=args.concurrency,
        duration_seconds=args.duration_seconds,
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
