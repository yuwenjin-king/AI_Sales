#!/usr/bin/env python3
"""R07 generator: 50-item anonymized sales priority trial pack + isolated recovery timeline drill.

1. Generates 50 realistic anonymized CRM tasks across priority/normal/hold buckets, runs the
   deterministic local priority engine, and exports a clean review worksheet for 2 independent
   sales reviewers (top-10 agreement target >= 8/10; human scores explicitly left null/unverified).
2. Runs a full simulated outbound-pause + fault-recovery + unknown-receipt-reconciliation drill
   recording phase-by-phase timestamps against RPO <= 15m / RTO <= 60m targets.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_sales.app import create_app  # noqa: E402
from ai_sales.core.time import utc_now  # noqa: E402
from ai_sales.db import bypass_rls  # noqa: E402
from ai_sales.services.ai.eligibility import decide_eligibility  # noqa: E402
from ai_sales.services.ai.priority import classify_priority_item  # noqa: E402
from ai_sales.services.common import FIELDS  # noqa: E402
from ai_sales.services.recovery import run_recovery_drill  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def generate_50_item_trial_pack(today: str) -> dict[str, Any]:
    """Generate 50 anonymized sales follow-up scenarios and deterministic system rankings."""
    today_dt = date.fromisoformat(today)
    items: list[dict[str, Any]] = []
    for i in range(1, 51):
        tid = 1000 + i
        if i <= 6:
            # Active Contract/Quote overdue expected
            exp = (today_dt - timedelta(days=7 - i)).isoformat()
            deal = {"stage": 3 if i % 2 else 2, "expected": exp}
            due = (today_dt - timedelta(days=3)).isoformat()
            reply = None
            elig = decide_eligibility(
                blocked=False, unsubscribed=False, deal_stage=deal["stage"],
                active_delivery_status=None, sent_today=False, reply=None, today=today,
            )
            stage_name = "合同" if deal["stage"] == 3 else "报价"
            note = f"匿名客户 #{i:02d}：商机处于{stage_name}阶段，预计签约 {exp}"
        elif i <= 11:
            # Active Quote/Contract within 3 days
            exp = (today_dt + timedelta(days=(i - 7) % 4)).isoformat()
            deal = {"stage": 2, "expected": exp}
            due = today
            reply = None
            elig = decide_eligibility(
                blocked=False, unsubscribed=False, deal_stage=2,
                active_delivery_status=None, sent_today=False, reply=None, today=today,
            )
            note = f"匿名客户 #{i:02d}：报价临近预计签约日 {exp}，需确认采购人数"
        elif i <= 16:
            # Recent 7-day interested reply on due customer
            rec = (today_dt - timedelta(days=i - 12)).isoformat()
            deal = {"stage": 1, "expected": (today_dt + timedelta(days=14)).isoformat()}
            due = (today_dt - timedelta(days=2)).isoformat()
            reply = {"id": i, "type": "interested", "label": "有兴趣", "recorded_on": rec, "review_on": None}
            elig = decide_eligibility(
                blocked=False, unsubscribed=False, deal_stage=1,
                active_delivery_status=None, sent_today=False, reply=reply, today=today,
            )
            note = f"匿名客户 #{i:02d}：近 7 天反馈有兴趣（{rec}），已到期跟进"
        elif i <= 42:
            # Normal overdue / due today tasks
            overdue = (43 - i) % 15
            due = (today_dt - timedelta(days=overdue)).isoformat()
            deal = None
            reply = None
            elig = decide_eligibility(
                blocked=False, unsubscribed=False, deal_stage=None,
                active_delivery_status=None, sent_today=False, reply=None, today=today,
            )
            note = f"匿名客户 #{i:02d}：常规演示/试用回访，跟进日期 {due}"
        elif i <= 45:
            # Hold: unknown delivery
            due = (today_dt - timedelta(days=4)).isoformat()
            deal = {"stage": 2, "expected": (today_dt - timedelta(days=1)).isoformat()}
            reply = None
            elig = decide_eligibility(
                blocked=False, unsubscribed=False, deal_stage=2,
                active_delivery_status="unknown", sent_today=False, reply=None, today=today,
            )
            note = f"匿名客户 #{i:02d}：上一封邮件投递状态 unknown，待向服务商核对"
        else:
            # Hold: needs_time feedback wait
            due = (today_dt - timedelta(days=1)).isoformat()
            deal = None
            rev = (today_dt + timedelta(days=7)).isoformat()
            reply = {
                "id": i,
                "type": "needs_time",
                "label": "需要时间考虑",
                "recorded_on": today,
                "review_on": rev,
            }
            elig = decide_eligibility(
                blocked=False, unsubscribed=False, deal_stage=None,
                active_delivery_status=None, sent_today=False, reply=reply, today=today,
            )
            note = f"匿名客户 #{i:02d}：客户反馈需要时间考虑，建议 {rev} 复查"

        classified = classify_priority_item(
            task_id=tid,
            due=due,
            eligibility=elig,
            deal_info=deal,
            reply=reply,
            today=today,
        )
        assert classified is not None
        bucket_rank = {"priority": 0, "normal": 1, "hold": 2}[classified["bucket"]]
        items.append(
            {
                "task_id": tid,
                "anonymized_account": f"ANON-{i:03d}",
                "due": due,
                "summary": note,
                "system_bucket": classified["bucket"],
                "system_reasons": classified["reasons"],
                "recommended_action": classified["recommended_action"],
                "review_on": classified["review_on"],
                "sales_reviewer_1_top10_agree": None,
                "sales_reviewer_2_top10_agree": None,
                "reviewer_notes": "",
                "_order": (bucket_rank, classified["_sort_key"]),
            }
        )

    items.sort(key=lambda x: x["_order"])
    for rank, item in enumerate(items, start=1):
        item.pop("_order", None)
        item["system_rank"] = rank

    return {
        "schema": "r07_sales_priority_trial_50_v1",
        "generated_at": utc_now().isoformat(timespec="seconds"),
        "today": today,
        "total_items": len(items),
        "bucket_counts": {
            "priority": sum(1 for x in items if x["system_bucket"] == "priority"),
            "normal": sum(1 for x in items if x["system_bucket"] == "normal"),
            "hold": sum(1 for x in items if x["system_bucket"] == "hold"),
        },
        "acceptance_target": "两名销售独立评审 50 条匿名待办，系统前 10 条中至少 8 条获得一致认可",
        "human_review_status": "pending_human_sales_review",
        "top_10_task_ids": [x["task_id"] for x in items[:10]],
        "items": items,
    }


def run_simulated_fault_drill() -> dict[str, Any]:
    """Run pause -> unknown delivery -> isolated restore -> outbound freeze -> receipt check drill."""
    timeline: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="r07-drill-") as td:
        tmp = Path(td)
        src_db = tmp / "drill-src.sqlite3"
        app = create_app(src_db, testing=True)
        with TestClient(app, follow_redirects=False) as client:
            csrf = client.get("/api/v1/workspace").json()["csrf"]
            client.post(
                "/register",
                data={
                    "token": csrf,
                    "name": "演练管理员",
                    "company": "演练企业",
                    "email": "r07@example.org",
                    "password": "test-only-123",
                },
            )
            csrf = client.get("/api/v1/workspace").json()["csrf"]
            csv_text = (
                ",".join(FIELDS)
                + "\n演练客户A,王总,a@drill.example.com,2020-01-01,演示\n"
                + "演练客户B,李总,b@drill.example.com,2020-01-01,报价\n"
            )
            client.post(
                "/api/v1/import",
                data={"token": csrf},
                files={"file": ("d.csv", csv_text.encode("utf-8"))},
            )
            client.post("/api/v1/scan", data={"token": csrf})
            with app.state.engine.begin() as conn, bypass_rls(conn):
                conn.execute(
                    text(
                        "INSERT INTO flow(tenant_id, scheduled, at_time, gap, live) "
                        "VALUES (3, 0, '09:00', 7, 1) "
                        "ON CONFLICT(tenant_id) DO UPDATE SET live=1"
                    )
                )
                tid1 = int(
                    conn.execute(
                        text("SELECT id FROM task WHERE tenant_id=3 ORDER BY id LIMIT 1")
                    ).scalar_one()
                )
                conn.execute(
                    text(
                        "INSERT INTO delivery("
                        "task_id, sender, status, revision, epoch, gap, updated, reference"
                        ") VALUES ("
                        ":tid, 'drill@example.org', 'unknown', 1, 1, 7, "
                        "CURRENT_TIMESTAMP, '<r07-unk@example.org>'"
                        ")"
                    ),
                    {"tid": tid1},
                )
            timeline.append(
                {
                    "step": "1_inject_live_and_unknown_delivery",
                    "at": utc_now().isoformat(timespec="seconds"),
                    "detail": f"租户 #3 处于 live=1 且存在 1 笔 unknown 投递 (task_id={tid1})",
                }
            )
            # Step 2: Emergency tenant pause
            res_pause = client.post(
                "/api/v1/outbound-policy",
                data={
                    "token": csrf,
                    "daily_limit": "20",
                    "whitelist": "@drill.example.com",
                    "emergency_paused": "on",
                    "pause_reason": "R07 故障演练紧急停发",
                },
            )
            assert res_pause.status_code == 200
            timeline.append(
                {
                    "step": "2_emergency_pause_activated",
                    "at": utc_now().isoformat(timespec="seconds"),
                    "detail": "企业级紧急暂停已激活并写入审计日志",
                }
            )
        app.state.engine.dispose()

        # Step 3: Isolated backup + restore + 17-table verification + post-restore outbound freeze
        drill = run_recovery_drill(f"sqlite:///{src_db}", tmp / "isolated-replica")
        assert drill["ok"] is True
        assert drill["outbound_frozen_after_restore"] is True
        assert drill["restored_live_tenants"] == []
        assert len(drill["pending_receipt_reconciliation"]) == 1
        ref_id = drill["pending_receipt_reconciliation"][0]["reference"]
        timeline.append(
            {
                "step": "3_isolated_backup_restore_and_freeze",
                "at": utc_now().isoformat(timespec="seconds"),
                "detail": (
                    "17 张核心表哈希 100% 一致，恢复后已默认冻结 live=0 且启用全局暂停；"
                    f"识别 1 笔待核对 unknown 回执 ({ref_id})"
                ),
                "timings_ms": {
                    "precheck_ms": drill["precheck_ms"],
                    "backup_ms": drill["backup_ms"],
                    "restore_ms": drill["restore_ms"],
                    "verify_ms": drill["verify_ms"],
                    "freeze_ms": drill["freeze_ms"],
                    "total_recovery_ms": drill["total_recovery_ms"],
                },
            }
        )

    return {
        "ok": True,
        "timeline": timeline,
        "targets": {"rpo_goal_minutes": 15, "rto_goal_minutes": 60},
        "measured_isolated_drill_ms": drill["total_recovery_ms"],
        "production_gap_list": [
            "本演练为隔离单机逻辑备份/恢复，不等同于生产 PostgreSQL WAL 连续归档 + PITR 物理恢复窗口。",
            "生产 RPO ≤ 15 分钟须在生产 RDS/自建集群配置 WAL 归档频率与跨可用区异地备份后实测验证。",
            "生产 RTO ≤ 60 分钟须包含应用容器切换、DNS/负载均衡切流与真实 SMTP 服务商后台人工核对回执耗时。",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", default=str(ROOT / "docs" / "evidence" / "iteration4"))
    args = parser.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    today = date.today().isoformat()
    pack = generate_50_item_trial_pack(today)
    drill = run_simulated_fault_drill()

    (out_dir / "r07-sales-priority-trial-50.json").write_text(
        json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "r07-recovery-timeline-drill.json").write_text(
        json.dumps(drill, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "trial_pack_items": pack["total_items"],
                "trial_buckets": pack["bucket_counts"],
                "human_review_status": pack["human_review_status"],
                "drill_ok": drill["ok"],
                "drill_total_ms": drill["measured_isolated_drill_ms"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
