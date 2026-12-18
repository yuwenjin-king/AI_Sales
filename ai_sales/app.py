"""FastAPI application factory, lifespan management, middleware stack, and error handlers."""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import redis
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from ai_sales import __version__
from ai_sales.config import ROOT_DIR, Settings, load_settings
from ai_sales.core.context import DEMO_WORKSPACES, public_access
from ai_sales.core.errors import AppError, PausedWorkspaceError, RedirectError
from ai_sales.core.keys import master_keys
from ai_sales.core.observability import (
    BodySizeLimitMiddleware,
    ObservabilityMiddleware,
    SecurityHeadersMiddleware,
)
from ai_sales.core.responses import render_template
from ai_sales.core.security import Throttle
from ai_sales.core.time import local_now
from ai_sales.db import (
    create_db_engine,
    create_migration_engine,
    run_migrations,
    runtime_role_from_url,
    set_rls_tenant,
    upsert,
    validate_runtime_role,
)
from ai_sales.db.tables import customer
from ai_sales.routers import auth, compliance, copilot, governance, health, models, sales, workflow, workspace
from ai_sales.services.ai.gateway import CircuitBreaker
from ai_sales.services.crm import scan

_DEFAULT_STATUS_MESSAGES = {
    400: "参数有误",
    401: "登录已过期，请重新登录",
    403: "权限不足或页面已过期，请刷新",
    404: "任务不存在",
    409: "任务或配置已变更，请刷新",
    413: "提交内容过长，请精简后重试",
    429: "请求过于频繁，请稍后再试",
}


def _seed_demo_customers(engine) -> None:
    today = local_now().date()
    demo_owner = DEMO_WORKSPACES[1][1]
    rows = [
        {
            "tenant_id": 1,
            "owner": demo_owner,
            "company": company,
            "contact": contact,
            "email": f"demo{idx}@example.com",
            "due": (today + timedelta(days=days)).isoformat(),
            "note": note,
        }
        for idx, (company, contact, note, days) in enumerate(
            [
                ("远山科技", "陈经理", "希望了解权限管理，约一次产品演示。", -2),
                ("南风设计", "李总", "上次讨论了团队协作，待确认参会人员。", 0),
                ("青禾制造", "周老师", "试用后收集团队意见。", 0),
                ("北辰物流", "吴经理", "下周确认试点范围。", 7),
            ]
        )
    ]
    with engine.begin() as conn:
        set_rls_tenant(conn, 1)
        conn.execute(upsert(conn, customer, rows, index_elements=["tenant_id", "email"], do_nothing=True))
        scan(conn, 1, demo_owner, today.isoformat())


def create_app(database: str | Path | None = None, *, testing: bool = False) -> FastAPI:
    """Build and configure a FastAPI application instance."""
    settings: Settings = load_settings()
    if database is None:
        settings.validate_runtime(database)

    db_url = settings.resolved_db_url(database)
    engine = create_db_engine(settings, database)

    # Production deployments run migrations in a dedicated job/container using
    # SALES_MIGRATE_DB_URL. Development and tests auto-migrate for convenience.
    auto_default = "0" if settings.is_production else "1"
    auto_migrate = os.getenv("SALES_AUTO_MIGRATE", auto_default).strip().lower() not in (
        "0",
        "false",
        "no",
    )
    if auto_migrate:
        migration_engine = create_migration_engine(settings, database)
        try:
            run_migrations(
                migration_engine,
                runtime_role=runtime_role_from_url(db_url),
            )
        finally:
            migration_engine.dispose()

    # Fail fast if the runtime role still has DDL/ownership/RLS-bypass rights.
    try:
        validate_runtime_role(engine)
    except Exception:
        engine.dispose()
        raise

    if database is None and settings.demo_enabled:
        _seed_demo_customers(engine)

    cache = (
        redis.Redis.from_url(settings.redis_url, socket_timeout=2, socket_connect_timeout=2)
        if settings.redis_url
        else None
    )
    secret_str = settings.secret or secrets.token_hex(32)
    secret_bytes = secret_str.encode("utf-8")

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if cache is not None:
                with suppress(Exception):
                    cache.close()
            engine.dispose()

    app = FastAPI(
        title="AI Sales Enterprise API",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )

    app.state.settings = settings
    app.state.engine = engine
    app.state.db_url = db_url
    app.state.redis = cache
    app.state.throttle = Throttle(cache)
    app.state.circuit_breaker = CircuitBreaker(
        cache,
        threshold=settings.circuit_fail_threshold,
        cooldown=settings.circuit_cooldown_seconds,
    )
    app.state.demo = settings.demo_enabled
    app.state.testing = testing
    app.state.model_rpm = settings.model_rpm
    app.state.secret_key = secret_bytes
    # Master key hierarchy for webhook secrets & unsubscribe tokens (not session-bound).
    app.state.master_keys = master_keys(settings) or [secret_bytes]
    app.state.test_model_key = os.urandom(32)

    # --- Middleware stack (registered innermost -> outermost) ----------------
    session_cookie_name = "sales_pg_session" if settings.is_postgres(database) else "session"
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_str,
        session_cookie=session_cookie_name,
        max_age=settings.session_max_age,
        same_site="strict",
        https_only=settings.secure_cookie,
    )
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_content_length)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(ObservabilityMiddleware)
    if settings.trusted_proxies > 0:
        trusted = [h.strip() for h in settings.forwarded_allow_ips.split(",") if h.strip()]
        app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=trusted or ["127.0.0.1"])  # type: ignore[arg-type]

    # --- Unified exception handlers ------------------------------------------
    @app.exception_handler(AppError)
    async def _handle_app_error(request: Request, exc: AppError):
        if request.url.path.startswith("/api/v1/"):
            body = {"message": exc.message, **(exc.payload or {})}
            return JSONResponse(body, status_code=exc.status_code)
        return render_template(request, "error.html", status_code=exc.status_code, message=exc.message)

    @app.exception_handler(PausedWorkspaceError)
    async def _handle_paused(request: Request, exc: PausedWorkspaceError):
        if request.url.path.startswith("/api/v1/"):
            return JSONResponse(
                {"message": "企业服务已暂停，请联系平台运营。", "paused": True, "csrf": exc.csrf},
                status_code=403,
            )
        return render_template(
            request,
            "paused.html",
            status_code=403,
            g=SimpleNamespace(token=exc.csrf),
        )

    @app.exception_handler(RedirectError)
    async def _handle_redirect(request: Request, exc: RedirectError):
        if request.url.path.startswith("/api/v1/"):
            return JSONResponse({"message": exc.api_message}, status_code=exc.api_status)
        return RedirectResponse(exc.location, status_code=302)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation(request: Request, _exc: RequestValidationError):
        if request.url.path.startswith("/api/v1/"):
            return JSONResponse({"message": "参数有误"}, status_code=400)
        return render_template(request, "error.html", status_code=400, message="请检查表单内容")

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exc(request: Request, exc: StarletteHTTPException):
        detail = str(exc.detail) if exc.detail and not str(exc.detail).isascii() else None
        msg = detail or _DEFAULT_STATUS_MESSAGES.get(exc.status_code, "服务暂不可用")
        if request.url.path.startswith("/api/v1/"):
            return JSONResponse({"message": msg}, status_code=exc.status_code)
        return render_template(request, "error.html", status_code=exc.status_code, message=msg)

    # --- Static assets & React Studio SPA ------------------------------------
    app.mount("/static", StaticFiles(directory=str(ROOT_DIR / "static")), name="static")

    @app.get("/studio/", include_in_schema=False, dependencies=[Depends(public_access)])
    def studio() -> FileResponse:
        return FileResponse(ROOT_DIR / "static" / "ui" / "index.html")

    # --- Domain routers ------------------------------------------------------
    app.include_router(health.router)
    app.include_router(compliance.router)
    app.include_router(auth.router)
    app.include_router(workspace.router)
    app.include_router(sales.router)
    app.include_router(workflow.router)
    app.include_router(models.router)
    app.include_router(copilot.router)
    app.include_router(governance.router)

    return app
