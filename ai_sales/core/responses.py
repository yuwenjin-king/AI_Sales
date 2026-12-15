"""Dual HTML/JSON response presenter, serialization, role-aware field projection, and pagination."""

from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.engine import Row, RowMapping

from ai_sales.config import ROOT_DIR
from ai_sales.core.context import RequestContext
from ai_sales.core.session import pop_flashes
from ai_sales.core.time import format_local

LABEL = {
    "queued": "等待发送",
    "sending": "提交中",
    "accepted": "渠道已受理",
    "unknown": "待核对",
    "failed": "发送失败",
    "cancelled": "已撤销",
    "simulated": "模拟发送",
}


def yuan(cents: int) -> str:
    return f"{cents // 100:,}.{cents % 100:02d}"


templates = Jinja2Templates(directory=str(ROOT_DIR / "templates"))
templates.env.globals["labels"] = LABEL
templates.env.filters["yuan"] = yuan


def serialize(value: Any, tz_name: str | None = None) -> Any:
    if isinstance(value, (str, int, bool, float, type(None))):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return format_local(value, tz_name)
    if isinstance(value, RowMapping):
        return {k: serialize(v, tz_name) for k, v in value.items()}
    if isinstance(value, Row):
        return {k: serialize(v, tz_name) for k, v in value._mapping.items()}
    if isinstance(value, dict):
        return {k: serialize(v, tz_name) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialize(item, tz_name) for item in value]
    return str(value)


def pagination_meta(*, page: int, page_size: int, total: int) -> dict[str, int]:
    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": max(1, math.ceil(total / page_size)) if page_size > 0 else 1,
    }


def render_template(request: Request, template: str, *, status_code: int = 200, **values: Any) -> Response:
    ctx_map = {
        "request": request,
        "get_flashed_messages": lambda: pop_flashes(request),
        **values,
    }
    return templates.TemplateResponse(request, template, ctx_map, status_code=status_code)


def present(ctx: RequestContext, template: str, *, status_code: int = 200, **values: Any) -> Response:
    """Serve the same authorized view data to Jinja SSR and the React JSON client."""
    if not ctx.is_api:
        rendered = serialize(values, ctx.timezone)
        return render_template(ctx.request, template, status_code=status_code, g=ctx, **rendered)

    if template == "paused.html":
        return JSONResponse(
            {"message": "企业服务已暂停，请联系平台运营。", "paused": True, "csrf": ctx.token},
            status_code=status_code,
        )
    if template == "error.html":
        return JSONResponse(serialize(values, ctx.timezone), status_code=status_code)

    if template == "home.html":
        payload: dict[str, Any] = {
            "customers": values["customers"],
            "messages": values["messages"],
        }
        if "pagination" in values:
            payload["pagination"] = values["pagination"]
        values = payload

    if template == "workflow.html" and ctx.role != "admin":
        values["runs"] = []

    data = serialize(values, ctx.timezone)

    if template == "billing.html" and not ctx.operator:
        for bill in data.get("bills", []):
            for key in ("issuer", "operator_id", "memo"):
                bill.pop(key, None)

    if template == "agent.html" and ctx.role != "admin":
        data["models"] = []
        for staff in data.get("staff", []):
            staff.pop("pending", None)

    if template == "deals.html":
        active = data.pop("active", [])
        late = data.get("late", [])
        data["open_cents"] = sum(d["cents"] for d in active)
        data["late"] = len(late)

    if ctx.request.method == "POST":
        data["message"] = " ".join(pop_flashes(ctx.request))

    return JSONResponse(data, status_code=status_code)


def redirect_or_json(ctx: RequestContext, location: str, *, auth_endpoint: bool = False) -> Response:
    """Return a 302 redirect for SSR pages or a consistent JSON response for /api/v1/*."""
    if not ctx.is_api:
        return RedirectResponse(location, status_code=302)

    notice = " ".join(pop_flashes(ctx.request))
    if auth_endpoint:
        return JSONResponse(
            {"message": notice or "账号状态已更新", "authenticated": "uid" in ctx.request.session},
            status_code=400 if notice else 200,
        )
    if location == "/login":
        return JSONResponse({"message": "登录已过期，请重新登录"}, status_code=401)
    return JSONResponse({"message": notice or "操作已完成", "location": location}, status_code=200)
