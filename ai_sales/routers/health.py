"""Liveness, readiness, and health endpoints."""

from __future__ import annotations

import hmac

import redis
from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import text
from sqlalchemy.engine import Connection

from ai_sales.core.context import get_db_conn, public_access
from ai_sales.core.errors import ForbiddenError, NotFoundError
from ai_sales.core.metrics import render_metrics
from ai_sales.schemas import HealthResponse, LivezResponse

router = APIRouter(prefix="/api/v1", tags=["Health"])


@router.get("/livez", response_model=LivezResponse, dependencies=[Depends(public_access)])
def livez() -> LivezResponse:
    """Process liveness probe (no external I/O)."""
    return LivezResponse(ok=True)


@router.get("/readyz", response_model=HealthResponse, dependencies=[Depends(public_access)])
@router.get("/health", response_model=HealthResponse, dependencies=[Depends(public_access)])
def health(request: Request, conn: Connection = Depends(get_db_conn)):
    """Readiness and dependency health check (Database + optional Redis)."""
    try:
        conn.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse({"ok": False, "database": "offline", "redis": "unknown"}, status_code=503)

    cache = request.app.state.redis
    try:
        if cache is not None:
            cache.ping()
    except redis.RedisError:
        return JSONResponse({"ok": False, "redis": "offline"}, status_code=503)

    db_kind = "PostgreSQL" if conn.dialect.name == "postgresql" else "SQLite"
    return {
        "ok": True,
        "database": db_kind,
        "redis": "online" if cache is not None else "disabled",
    }


@router.get("/metrics", include_in_schema=False, dependencies=[Depends(public_access)])
def prometheus_metrics(
    request: Request,
    authorization: str | None = Header(default=None),
):
    """Prometheus scrape endpoint. Protect with ``SALES_METRICS_TOKEN`` in production."""
    settings = request.app.state.settings
    if not settings.metrics_enabled:
        raise NotFoundError("指标接口未启用")
    expected = settings.metrics_token.strip()
    if expected:
        token = ""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        if not token or not hmac.compare_digest(token, expected):
            raise ForbiddenError("无效的监控抓取凭据")
    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)
