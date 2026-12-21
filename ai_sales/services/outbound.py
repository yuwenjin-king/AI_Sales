"""Enterprise outbound email delivery controls (T05).

Provides:
- Per-tenant recipient allowlist (exact emails or ``@domain.com`` rules)
- Per-tenant daily send quota (default 20/day, counted in workspace timezone)
- Atomic daily quota reservation across concurrent workers
- Tenant-level and platform-global emergency kill-switch pauses
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.engine import Connection

from ai_sales.config import Settings, load_settings
from ai_sales.core.time import tz_for, utc_now
from ai_sales.db import upsert
from ai_sales.db.tables import outbound_policy, outbound_quota, system_flag

DEFAULT_DAILY_LIMIT = 20
MAX_DAILY_LIMIT = 10_000
GLOBAL_PAUSE_FLAG = "outbound_emergency_stop"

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
    """True when recipient is permitted under tenant allowlist settings."""
    entries = parse_whitelist(str(policy.get("whitelist") or ""))
    enforced = bool(policy.get("whitelist_enforced")) or bool(entries)
    if not enforced:
        return True
    if not entries:
        return False
    addr = recipient.strip().lower()
    if "@" not in addr:
        return False
    domain = "@" + addr.split("@", 1)[1]
    return addr in entries or domain in entries


def get_outbound_policy(
    conn: Connection,
    tenant_id: int,
    *,
    default_limit: int = DEFAULT_DAILY_LIMIT,
) -> dict[str, Any]:
    """Read tenant outbound policy with safe defaults (20/day, not paused)."""
    row = (
        conn.execute(select(outbound_policy).where(outbound_policy.c.tenant_id == tenant_id))
        .mappings()
        .first()
    )
    if not row:
        return {
            "tenant_id": tenant_id,
            "daily_limit": default_limit,
            "whitelist": "",
            "whitelist_entries": [],
            "whitelist_enforced": False,
            "emergency_paused": False,
            "pause_reason": "",
            "updated_at": None,
            "updated_by": "",
        }
    entries = parse_whitelist(str(row["whitelist"] or ""))
    return {
        "tenant_id": int(row["tenant_id"]),
        "daily_limit": int(row["daily_limit"]),
        "whitelist": str(row["whitelist"] or ""),
        "whitelist_entries": entries,
        "whitelist_enforced": bool(row["whitelist_enforced"]) or bool(entries),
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
    whitelist_enforced: bool,
    emergency_paused: bool,
    pause_reason: str,
    actor: str,
) -> dict[str, Any]:
    """Upsert per-tenant outbound policy."""
    if not 0 <= daily_limit <= MAX_DAILY_LIMIT:
        raise ValueError(f"单日发送上限须在 0 至 {MAX_DAILY_LIMIT} 之间")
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
                "whitelist_enforced": int(bool(whitelist_enforced)),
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
    """Atomically reserve one daily send slot for ``tenant_id`` in its local timezone.

    Uses ``INSERT ... ON CONFLICT DO NOTHING`` followed by a conditional
    ``UPDATE ... WHERE reserved_count < :limit`` so concurrent PostgreSQL or SQLite
    workers can never exceed ``daily_limit``.
    """
    stamp = now_utc or utc_now()
    day = workspace_local_day(tz_name, stamp)
    if daily_limit <= 0:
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
            outbound_quota.c.reserved_count < int(daily_limit),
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


def check_outbound_preflight(
    conn: Connection,
    tenant_id: int,
    recipient: str,
    tz_name: str | None,
    *,
    settings: Settings | None = None,
    now_utc: datetime | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Non-mutating preflight check used at approval time before enqueuing live email."""
    cfg = settings or load_settings()
    global_paused, global_reason = is_global_outbound_paused(conn, settings=cfg)
    policy = get_outbound_policy(
        conn, tenant_id, default_limit=cfg.outbound_default_daily_limit
    )
    day, used = current_daily_usage(conn, tenant_id, tz_name, now_utc=now_utc)
    meta = {
        "day": day,
        "used_today": used,
        "daily_limit": policy["daily_limit"],
        "global_paused": global_paused,
        "tenant_paused": policy["emergency_paused"],
        "policy": policy,
    }
    if global_paused:
        return False, f"真实发信已全局紧急暂停：{global_reason}", meta
    if policy["emergency_paused"]:
        reason = policy["pause_reason"] or "企业管理员已启用紧急暂停"
        return False, f"当前企业真实发信已紧急暂停：{reason}", meta
    if not recipient_allowed(recipient, policy):
        return False, "收件人不在本企业真实发信白名单内，已拦截发送", meta
    if policy["daily_limit"] <= 0 or used >= policy["daily_limit"]:
        return (
            False,
            f"已达到本企业当日真实发信上限（{used}/{policy['daily_limit']} 封），请明日再试",
            meta,
        )
    return True, "", meta
