"""Timezone-aware clock and formatting helpers.

All timestamps are persisted as UTC (TIMESTAMPTZ on PostgreSQL, UTC ISO-8601 on
SQLite) and projected into the workspace's configured IANA timezone for display
and daily boundary calculations.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ai_sales.config import DEFAULT_TIMEZONE


def valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return False


def tz_for(name: str | None = None) -> ZoneInfo:
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass
    return ZoneInfo(DEFAULT_TIMEZONE)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def local_now(tz_name: str | None = None) -> datetime:
    return datetime.now(tz_for(tz_name))


def today_iso(tz_name: str | None = None) -> str:
    return local_now(tz_name).date().isoformat()


def format_local(value: datetime | str | None, tz_name: str | None = None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return value
    else:
        dt = value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz_for(tz_name)).isoformat(timespec="seconds")


def day_bounds_utc(day_iso: str, tz_name: str | None = None) -> tuple[datetime, datetime]:
    """Return ``[start_utc, end_utc)`` covering a local calendar date in ``tz_name``."""
    tz = tz_for(tz_name)
    d = date.fromisoformat(day_iso)
    start = datetime.combine(d, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(d + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc)
    return start, end
