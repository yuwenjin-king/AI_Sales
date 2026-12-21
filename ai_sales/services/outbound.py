"""Unified enterprise outbound email policy & atomic quota controls (T05 / R02).

Single source of truth shared by:
- Human approval preflight (``approve_task``)
- Background worker dispatch (``delivery.dispatch``)
- CLI pilot readiness gate (``ai_sales.cli pilot-check``)

Enforces:
- Single-tenant SMTP sender identity binding (``SALES_SMTP_TENANT`` + ``SALES_SMTP_FROM``)
- Mandatory non-empty recipient allowlist in live mode (exact email or ``@domain.tld``)
- Pilot daily send cap <= 20/day counted in workspace timezone with atomic reservation
- Subscription pause, workspace disable, tenant emergency pause, and global kill-switch
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.engine import Connection

from ai_sales.config import Settings, load_settings
from ai_sales.core.context import smtp_sender, valid_address
from ai_sales.core.time import tz_for, utc_now
from ai_sales.db import upsert
from ai_sales.db.tables import flow, outbound_policy, outbound_quota, subscription, system_flag, workspace

DEFAULT_DAILY_LIMIT = 20
MAX_DAILY_LIMIT = 20
GLOBAL_PAUSE_FLAG = "outbound_emergency_stop"
BLIND_REVIEW_SIGNOFF_FLAG = "blind_review_signoff"
PILOT_AUTH_FLAG = "pilot_live_authorization"
PILOT_AUTH_MODES = ("blind_review_approved", "local_rules_approved")

_EMAIL_RULE_RE = re.compile(r"^[^@\s,;\r\n]+@[^@\s,;\r\n]+\.[^@\s,;\r\n]+$")
_DOMAIN_RULE_RE = re.compile(r"^@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def parse_whitelist(raw: str) -> list[str]:
    """Normalize a newline/comma/semicolon-separated recipient allowlist."""
    entries: list[str] = []
    seen: set[str] = set()
    for token in re.split(r"[\s,;]+", raw or ""):
        cleaned = token.strip().lower()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        entries.append(cleaned)
    return entries


def validate_whitelist(raw: str) -> tuple[str, list[str]]:
    """Validate allowlist entries (exact email or ``@domain.tld``) and return canonical text."""
    entries = parse_whitelist(raw)
    if len(entries) > 500:
        raise ValueError("白名单最多支持 500 条规则")
    for item in entries:
        if not (_EMAIL_RULE_RE.fullmatch(item) or _DOMAIN_RULE_RE.fullmatch(item)):
            raise ValueError(f"白名单规则格式无效：{item}（仅支持完整邮箱或 @域名）")
    return "\n".join(entries), entries


def recipient_allowed(recipient: str, policy: dict[str, Any]) -> bool:
    """True ONLY when a non-empty allowlist is configured and matches ``recipient``.

    Empty allowlists are strictly denied in live outbound mode (R02 / F1).
    """
    entries = parse_whitelist(str(policy.get("whitelist") or ""))
    if not entries:
        return False
    addr = (recipient or "").strip().lower()
    if "@" not in addr or not valid_address(addr):
        return False
    domain = "@" + addr.split("@", 1)[1]
    return addr in entries or domain in entries


def get_outbound_policy(
    conn: Connection,
    tenant_id: int,
    *,
    default_limit: int = DEFAULT_DAILY_LIMIT,
) -> dict[str, Any]:
    """Read tenant outbound policy with safe pilot defaults (<=20/day, mandatory allowlist)."""
    clamped_default = max(0, min(MAX_DAILY_LIMIT, int(default_limit)))
    row = (
        conn.execute(select(outbound_policy).where(outbound_policy.c.tenant_id == tenant_id))
        .mappings()
        .first()
    )
    if not row:
        return {
            "tenant_id": tenant_id,
            "daily_limit": clamped_default,
            "whitelist": "",
            "whitelist_entries": [],
            "whitelist_enforced": True,
            "emergency_paused": False,
            "pause_reason": "",
            "updated_at": None,
            "updated_by": "",
        }
    entries = parse_whitelist(str(row["whitelist"] or ""))
    return {
        "tenant_id": int(row["tenant_id"]),
        "daily_limit": min(MAX_DAILY_LIMIT, max(0, int(row["daily_limit"]))),
        "whitelist": str(row["whitelist"] or ""),
        "whitelist_entries": entries,
        "whitelist_enforced": True,
        "emergency_paused": bool(row["emergency_paused"]),
        "pause_reason": str(row["pause_reason"] or ""),
        "updated_at": row["updated_at"],
        "updated_by": str(row["updated_by"] or ""),
    }


def save_outbound_policy(
    conn: Connection,
    tenant_id: int,
    *,
    daily_limit: int,
    whitelist: str,
    whitelist_enforced: bool = True,
    emergency_paused: bool = False,
    pause_reason: str = "",
    actor: str = "",
) -> dict[str, Any]:
    """Upsert per-tenant outbound policy with hard pilot cap (0..20/day)."""
    if not 0 <= int(daily_limit) <= MAX_DAILY_LIMIT:
        raise ValueError(f"试点期间单日真实发信上限须在 0 至 {MAX_DAILY_LIMIT} 封之间")
    clean_whitelist, _entries = validate_whitelist(whitelist)
    clean_reason = (pause_reason or "").strip()[:200]
    now = utc_now()
    conn.execute(
        upsert(
            conn,
            outbound_policy,
            {
                "tenant_id": tenant_id,
                "daily_limit": int(daily_limit),
                "whitelist": clean_whitelist,
                "whitelist_enforced": 1,
                "emergency_paused": int(bool(emergency_paused)),
                "pause_reason": clean_reason,
                "updated_at": now,
                "updated_by": actor,
            },
            index_elements=["tenant_id"],
            update_cols=[
                "daily_limit",
                "whitelist",
                "whitelist_enforced",
                "emergency_paused",
                "pause_reason",
                "updated_at",
                "updated_by",
            ],
        )
    )
    return get_outbound_policy(conn, tenant_id)


def is_global_outbound_paused(
    conn: Connection,
    *,
    settings: Settings | None = None,
) -> tuple[bool, str]:
    """Check both environment kill-switch and database platform emergency stop."""
    env_raw = os.getenv("SALES_OUTBOUND_EMERGENCY_STOP", "").strip().lower()
    if env_raw in ("1", "true", "yes", "on"):
        return True, "环境变量 SALES_OUTBOUND_EMERGENCY_STOP 已启用全局紧急暂停"
    if settings is not None and settings.outbound_emergency_stop:
        return True, "运行配置已启用全局外发紧急暂停"
    row = (
        conn.execute(
            select(system_flag.c.value, system_flag.c.reason).where(
                system_flag.c.key == GLOBAL_PAUSE_FLAG
            )
        )
        .mappings()
        .first()
    )
    if row and str(row["value"]).strip().lower() in ("1", "true", "on"):
        reason = str(row["reason"] or "").strip() or "平台运营已启用全局外发紧急暂停"
        return True, reason
    return False, ""


def set_global_outbound_pause(
    conn: Connection,
    *,
    paused: bool,
    reason: str,
    actor: str,
) -> dict[str, Any]:
    """Toggle platform-wide emergency kill-switch for all real email delivery."""
    clean_reason = (reason or "").strip()[:200]
    now = utc_now()
    conn.execute(
        upsert(
            conn,
            system_flag,
            {
                "key": GLOBAL_PAUSE_FLAG,
                "value": "on" if paused else "off",
                "reason": clean_reason,
                "updated_at": now,
                "updated_by": actor,
            },
            index_elements=["key"],
            update_cols=["value", "reason", "updated_at", "updated_by"],
        )
    )
    return {
        "paused": bool(paused),
        "reason": clean_reason,
        "updated_at": now,
        "updated_by": actor,
    }


def requires_model_authorization(
    insight_source: str | None, task_assisted: int, message_assisted: int = 0
) -> bool:
    """Only a known local draft without model involvement qualifies for a local-only pilot."""
    return insight_source != "本地规则" or bool(task_assisted) or bool(message_assisted)


def get_pilot_authorization(conn: Connection) -> dict[str, Any]:
    """Read audited single-tenant live email pilot authorization (strict default-deny).

    Reads ONLY ``system_flag['pilot_live_authorization']`` and requires an explicit
    positive ``tenant_id``. Legacy ``blind_review_signoff`` rows are NEVER treated
    as outbound pilot authorization (F02).
    """
    auth_row = (
        conn.execute(
            select(
                system_flag.c.key,
                system_flag.c.value,
                system_flag.c.reason,
                system_flag.c.updated_at,
                system_flag.c.updated_by,
            ).where(system_flag.c.key == PILOT_AUTH_FLAG)
        )
        .mappings()
        .first()
    )
    if auth_row is not None:
        try:
            payload = json.loads(str(auth_row["value"] or "{}"))
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        approved = payload.get("approved") is True
        raw_tid = payload.get("tenant_id")
        tid = (
            int(raw_tid)
            if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) and raw_tid > 0
            else None
        )
        mode = str(payload.get("mode") or "")
        # Strict single-tenant fail-closed check: approved authorization MUST bind a valid tenant_id and mode.
        if not approved or tid is None or mode not in PILOT_AUTH_MODES:
            approved = False
            tid = None
            mode = "unverified"
        return {
            "approved": approved,
            "tenant_id": tid,
            "mode": mode,
            "blind_review_completed": bool(approved and mode == "blind_review_approved"),
            "reason": str(auth_row.get("reason") or payload.get("reason") or ""),
            "updated_by": str(auth_row.get("updated_by") or ""),
            "updated_at": auth_row.get("updated_at"),
        }

    return {
        "approved": False,
        "tenant_id": None,
        "mode": "unverified",
        "blind_review_completed": False,
        "reason": "",
        "updated_by": "",
        "updated_at": None,
    }


def set_pilot_authorization(
    conn: Connection,
    *,
    tenant_id: int | None,
    approved: bool,
    mode: str = "blind_review_approved",
    reason: str = "",
    actor: str = "",
) -> dict[str, Any]:
    """Grant or revoke audited single-tenant authorization for live pilot outbound email."""
    clean_reason = (reason or "").strip()[:200]
    clean_actor = (actor or "").strip()[:120] or "operator"
    if approved:
        if tenant_id is None or int(tenant_id) <= 0:
            raise ValueError("授予真实发信试点授权必须指定单个有效的目标租户 ID")
        if mode not in PILOT_AUTH_MODES:
            raise ValueError(f"授权模式无效，仅支持：{', '.join(PILOT_AUTH_MODES)}")
        if len(clean_reason) < 3:
            raise ValueError("授予真实发信试点授权必须填写不少于 3 字的签核/授权原因")
    now = utc_now()
    payload = {
        "approved": bool(approved),
        "tenant_id": int(tenant_id) if approved and tenant_id is not None else None,
        "mode": mode if approved else "revoked",
        "reason": clean_reason,
    }
    conn.execute(
        upsert(
            conn,
            system_flag,
            {
                "key": PILOT_AUTH_FLAG,
                "value": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                "reason": clean_reason,
                "updated_at": now,
                "updated_by": clean_actor,
            },
            index_elements=["key"],
            update_cols=["value", "reason", "updated_at", "updated_by"],
        )
    )
    conn.execute(
        upsert(
            conn,
            system_flag,
            {
                "key": BLIND_REVIEW_SIGNOFF_FLAG,
                "value": "approved" if (approved and mode == "blind_review_approved") else "unverified",
                "reason": clean_reason,
                "updated_at": now,
                "updated_by": clean_actor,
            },
            index_elements=["key"],
            update_cols=["value", "reason", "updated_at", "updated_by"],
        )
    )
    return get_pilot_authorization(conn)


def workspace_local_day(tz_name: str | None, now_utc: datetime | None = None) -> str:
    stamp = now_utc or utc_now()
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=tz_for(None))
    return stamp.astimezone(tz_for(tz_name)).date().isoformat()


def current_daily_usage(
    conn: Connection,
    tenant_id: int,
    tz_name: str | None,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, int]:
    """Return ``(local_day, reserved_count)`` in the workspace timezone."""
    day = workspace_local_day(tz_name, now_utc)
    count = (
        conn.execute(
            select(outbound_quota.c.reserved_count).where(
                outbound_quota.c.tenant_id == tenant_id,
                outbound_quota.c.day == day,
            )
        ).scalar()
        or 0
    )
    return day, int(count)


def reserve_daily_quota(
    conn: Connection,
    tenant_id: int,
    tz_name: str | None,
    *,
    daily_limit: int,
    now_utc: datetime | None = None,
) -> tuple[bool, str, int]:
    """Atomically reserve one daily send slot for ``tenant_id`` in its local timezone."""
    stamp = now_utc or utc_now()
    day = workspace_local_day(tz_name, stamp)
    capped_limit = min(MAX_DAILY_LIMIT, max(0, int(daily_limit)))
    if capped_limit <= 0:
        _, current = current_daily_usage(conn, tenant_id, tz_name, now_utc=stamp)
        return False, day, current

    conn.execute(
        upsert(
            conn,
            outbound_quota,
            {
                "tenant_id": tenant_id,
                "day": day,
                "reserved_count": 0,
                "updated_at": stamp,
            },
            index_elements=["tenant_id", "day"],
            do_nothing=True,
        )
    )
    reserved = conn.execute(
        update(outbound_quota)
        .where(
            outbound_quota.c.tenant_id == tenant_id,
            outbound_quota.c.day == day,
            outbound_quota.c.reserved_count < capped_limit,
        )
        .values(
            reserved_count=outbound_quota.c.reserved_count + 1,
            updated_at=stamp,
        )
    )
    _, current = current_daily_usage(conn, tenant_id, tz_name, now_utc=stamp)
    return bool(reserved.rowcount), day, current


def release_daily_quota(conn: Connection, tenant_id: int, day: str) -> None:
    """Release one previously reserved slot when delivery fails before provider acceptance."""
    conn.execute(
        update(outbound_quota)
        .where(
            outbound_quota.c.tenant_id == tenant_id,
            outbound_quota.c.day == day,
            outbound_quota.c.reserved_count > 0,
        )
        .values(
            reserved_count=outbound_quota.c.reserved_count - 1,
            updated_at=utc_now(),
        )
    )


def evaluate_live_outbound_gate(
    conn: Connection,
    tenant_id: int,
    *,
    sender: str | None = None,
    recipient: str | None = None,
    tz_name: str | None = None,
    settings: Settings | None = None,
    now_utc: datetime | None = None,
    check_quota: bool = True,
    model_assisted: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Unified live outbound policy evaluator shared by approval, worker, and pilot-check (R02 / F1).

    Rejects missing tenant, workspace disabled, subscription paused, live mode off,
    missing/mismatched single-tenant SMTP identity, global or tenant emergency pause,
    empty allowlist, recipient outside allowlist, or daily quota (>20 or exhausted).
    """
    cfg = settings or load_settings()
    ws_row = (
        conn.execute(
            select(workspace.c.id, workspace.c.enabled, workspace.c.timezone).where(
                workspace.c.id == tenant_id
            )
        )
        .mappings()
        .first()
    )
    sub_paused = bool(
        conn.execute(
            select(subscription.c.paused).where(subscription.c.tenant_id == tenant_id)
        ).scalar()
        or 0
    )
    flow_live = bool(
        conn.execute(select(flow.c.live).where(flow.c.tenant_id == tenant_id)).scalar() or 0
    )
    resolved_tz = tz_name or (str(ws_row["timezone"]) if ws_row else "Asia/Shanghai")
    expected_sender = smtp_sender(tenant_id)
    global_paused, global_reason = is_global_outbound_paused(conn, settings=cfg)
    policy = get_outbound_policy(
        conn, tenant_id, default_limit=cfg.outbound_default_daily_limit
    )
    pilot_auth = get_pilot_authorization(conn)
    pilot_tenant_ok = bool(
        pilot_auth["approved"]
        and pilot_auth["tenant_id"] is not None
        and int(pilot_auth["tenant_id"]) == int(tenant_id)
    )
    model_draft_allowed = (not model_assisted) or (
        pilot_tenant_ok and pilot_auth["mode"] == "blind_review_approved"
    )
    day, used = current_daily_usage(conn, tenant_id, resolved_tz, now_utc=now_utc)
    daily_limit = int(policy["daily_limit"])

    checks = {
        "tenant_exists": ws_row is not None,
        "workspace_enabled": bool(ws_row and ws_row["enabled"]),
        "subscription_active": not sub_paused,
        "flow_live_enabled": flow_live,
        "global_outbound_not_paused": not global_paused,
        "tenant_outbound_not_paused": not policy["emergency_paused"],
        "smtp_single_tenant_bound": bool(expected_sender),
        "sender_identity_matched": (
            bool(expected_sender) and (sender is None or sender == expected_sender)
        ),
        "pilot_authorization_approved": pilot_tenant_ok,
        "model_draft_allowed": model_draft_allowed,
        "real_model_blind_review_completed": bool(
            pilot_tenant_ok and pilot_auth["blind_review_completed"]
        ),
        "whitelist_non_empty": bool(policy["whitelist_entries"]),
        "daily_limit_bounded_le_20": 0 < daily_limit <= MAX_DAILY_LIMIT,
        "quota_available": (not check_quota) or (0 < daily_limit <= MAX_DAILY_LIMIT and used < daily_limit),
        "recipient_whitelisted": (
            True if recipient is None else recipient_allowed(recipient, policy)
        ),
    }
    meta = {
        "tenant_id": tenant_id,
        "day": day,
        "timezone": resolved_tz,
        "used_today": used,
        "daily_limit": daily_limit,
        "expected_sender": expected_sender,
        "global_paused": global_paused,
        "global_pause_reason": global_reason,
        "tenant_paused": policy["emergency_paused"],
        "pilot_authorization": pilot_auth,
        "policy": policy,
        "checks": checks,
    }

    if not checks["tenant_exists"]:
        return False, f"目标租户 #{tenant_id} 不存在", meta
    if not checks["subscription_active"]:
        return False, "企业订阅服务已暂停，禁止真实发信", meta
    if not checks["workspace_enabled"]:
        return False, "数字员工已暂停，禁止真实发信", meta
    if not checks["global_outbound_not_paused"]:
        return False, f"真实发信已全局紧急暂停：{global_reason}", meta
    if not checks["tenant_outbound_not_paused"]:
        reason = policy["pause_reason"] or "企业管理员已启用紧急暂停"
        return False, f"当前企业真实发信已紧急暂停：{reason}", meta
    if not checks["flow_live_enabled"]:
        return False, "当前企业未开启真实邮件发送开关", meta
    if not checks["smtp_single_tenant_bound"]:
        return False, "当前企业未绑定受控单租户 SMTP 发件身份", meta
    if not checks["sender_identity_matched"]:
        return False, "发件人身份与企业绑定发件账号不一致，已拦截发送", meta
    if not checks["daily_limit_bounded_le_20"]:
        return False, f"单日真实发信配额无效（须为 1..{MAX_DAILY_LIMIT} 封）", meta
    if not checks["whitelist_non_empty"]:
        return False, "真实发信试点必须先配置非空收件人白名单，当前白名单为空已拦截", meta
    if not checks["pilot_authorization_approved"]:
        return (
            False,
            "当前企业尚未获得真实发信试点放行授权（需完成双人盲评签核或平台单租户试点授权），已默认禁止真实外发",
            meta,
        )
    if not checks["model_draft_allowed"]:
        return (
            False,
            "当前企业仅获「仅本地规则」试点授权，禁止外发模型参与或来源不明的草稿"
            "（请使用本地规则重新生成，或待双人盲评签核通过后升级授权）",
            meta,
        )
    if recipient is not None and not checks["recipient_whitelisted"]:
        return False, "收件人不在本企业真实发信白名单内，已拦截发送", meta
    if check_quota and not checks["quota_available"]:
        return (
            False,
            f"已达到本企业当日真实发信上限（{used}/{daily_limit} 封），请明日再试",
            meta,
        )
    return True, "", meta


def check_outbound_preflight(
    conn: Connection,
    tenant_id: int,
    recipient: str,
    tz_name: str | None,
    *,
    sender: str | None = None,
    settings: Settings | None = None,
    now_utc: datetime | None = None,
    model_assisted: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Non-mutating preflight check used at approval time before enqueuing live email."""
    return evaluate_live_outbound_gate(
        conn,
        tenant_id,
        sender=sender,
        recipient=recipient,
        tz_name=tz_name,
        settings=settings,
        now_utc=now_utc,
        check_quota=True,
        model_assisted=model_assisted,
    )
