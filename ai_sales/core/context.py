"""Request context, transaction helpers, and declarative FastAPI auth dependencies."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, FastAPI, Request
from sqlalchemy import and_, select, text, update
from sqlalchemy.engine import Connection
from starlette.datastructures import FormData, UploadFile

from ai_sales.config import DEFAULT_TIMEZONE, Settings
from ai_sales.core.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    PausedWorkspaceError,
    RedirectError,
    TooManyRequestsError,
    UnauthorizedError,
)
from ai_sales.core.security import Throttle
from ai_sales.core.session import ensure_csrf_token, verify_csrf_token
from ai_sales.core.time import utc_now
from ai_sales.db import acquire_tenant_lock, bypass_rls, set_rls_tenant
from ai_sales.db.tables import api_token, flow, member, operator, subscription, workspace

DEMO_WORKSPACES: dict[int, tuple[str, str]] = {
    1: ("云帆科技", "林晓"),
    2: ("星河软件", "陈安"),
}

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def valid_address(value: str) -> bool:
    return bool(_EMAIL_RE.fullmatch(value))


def smtp_sender(tenant_id: int) -> str:
    address = os.getenv("SALES_SMTP_FROM", "")
    if (
        tenant_id > 2
        and os.getenv("SALES_SMTP_TENANT") == str(tenant_id)
        and os.getenv("SALES_SMTP_HOST")
        and valid_address(address)
    ):
        return address
    return ""


def get_subscription(conn: Connection, tenant_id: int) -> dict[str, Any]:
    row = conn.execute(select(subscription).where(subscription.c.tenant_id == tenant_id)).mappings().first()
    return dict(row) if row else {"plan": "试用版", "seats": 10, "paused": 0}


def get_flow_settings(conn: Connection, tenant_id: int) -> dict[str, Any]:
    row = conn.execute(select(flow).where(flow.c.tenant_id == tenant_id)).mappings().first()
    return dict(row) if row else {"scheduled": 0, "at_time": "09:00", "gap": 7, "live": 0}


def policy(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Mark a FastAPI dependency callable with its declared access policy name."""

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        fn._access_policy = name  # type: ignore[attr-defined]
        return fn

    return decorator


@dataclass
class RequestContext:
    """Per-request authenticated identity, workspace state, and database connection."""

    request: Request
    app: FastAPI
    settings: Settings
    conn: Connection
    token: str
    user: dict[str, Any] | None
    tenant: int
    owner: str
    role: str
    name: str
    operator: bool
    plan: dict[str, Any]
    agent: dict[str, Any]
    company: str
    timezone: str
    flow: dict[str, Any]
    sender: str

    @property
    def scope(self) -> tuple[int, str]:
        return (self.tenant, self.owner)

    @property
    def is_api(self) -> bool:
        return self.request.url.path.startswith("/api/v1/")

    @property
    def redis(self) -> Any:
        return self.app.state.redis

    @property
    def throttle(self) -> Any:
        return self.app.state.throttle

    def release_tx(self) -> None:
        """Release any open database transaction before performing external network I/O."""
        if self.conn.in_transaction():
            self.conn.commit()

    @contextmanager
    def write_tx(self) -> Iterator[Connection]:
        """Atomic tenant-scoped write transaction with PostgreSQL per-tenant lock & RLS."""
        if self.conn.in_transaction():
            self.conn.commit()
        with self.conn.begin():
            acquire_tenant_lock(self.conn, self.tenant)
            yield self.conn
        if self.tenant > 0:
            set_rls_tenant(self.conn, self.tenant)

    @contextmanager
    def global_tx(self) -> Iterator[Connection]:
        """Atomic cross-tenant write transaction (registration, billing, platform ops)."""
        if self.conn.in_transaction():
            self.conn.commit()
        with self.conn.begin(), bypass_rls(self.conn):
            if self.conn.dialect.name == "postgresql":
                self.conn.execute(text("SELECT pg_advisory_xact_lock(0)"))
            yield self.conn
        if self.tenant > 0:
            set_rls_tenant(self.conn, self.tenant)

    @contextmanager
    def bypass_rls_read(self) -> Iterator[Connection]:
        """Cross-tenant read context for platform operators."""
        with bypass_rls(self.conn):
            yield self.conn


# --- Form parsing helpers ----------------------------------------------------


async def get_form(request: Request) -> FormData:
    cached: FormData | None = getattr(request.state, "parsed_form", None)
    if cached is not None:
        return cached
    data = await request.form()
    request.state.parsed_form = data
    return data


def form_str(
    form: FormData, key: str, *, default: str | None = None, required: bool = False, strip: bool = True
) -> str:
    if key not in form:
        if default is not None:
            return default
        raise BadRequestError("请检查必填项和文本长度")
    raw = form.get(key)
    if not isinstance(raw, str):
        raise BadRequestError("请检查表单内容")
    value = raw.strip() if strip else raw
    if required and not value:
        raise BadRequestError("请检查必填项和文本长度")
    return value


def form_int(form: FormData, key: str, *, default: int | None = None) -> int | None:
    raw = form.get(key)
    if raw is None or not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def form_bool(form: FormData, key: str) -> bool:
    return key in form


def form_file(form: FormData, key: str = "file") -> UploadFile:
    item = form.get(key)
    if not isinstance(item, UploadFile) or not item.filename:
        raise BadRequestError("无法读取，请按模板上传 CSV 或 XLSX，最多 5000 行。")
    return item


# --- Core context builder & access-policy dependencies -----------------------


def _extract_bearer_api_token(request: Request) -> str | None:
    if not request.url.path.startswith("/api/v1/"):
        return None
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    raw = auth[7:].strip()
    if raw.startswith("ais_") and len(raw) >= 24:
        return raw
    return None


def _resolve_api_token(request: Request, conn: Connection) -> dict[str, Any] | None:
    """Authenticate ``Authorization: Bearer ais_...`` and cache result on request.state."""
    cached: dict[str, Any] | None = getattr(request.state, "api_token_record", None)
    if cached is not None:
        return cached
    raw = _extract_bearer_api_token(request)
    if raw is None:
        return None
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    with bypass_rls(conn):
        row = (
            conn.execute(
                select(
                    api_token.c.id.label("token_id"),
                    api_token.c.scopes,
                    member,
                )
                .select_from(
                    api_token.join(
                        member,
                        and_(
                            member.c.id == api_token.c.member_id,
                            member.c.tenant_id == api_token.c.tenant_id,
                        ),
                    )
                )
                .where(
                    api_token.c.token_hash == digest,
                    api_token.c.revoked_at.is_(None),
                    member.c.active == 1,
                )
            )
            .mappings()
            .first()
        )
    if not row:
        raise UnauthorizedError("无效或已吊销的 API Token")
    scopes = {s.strip() for s in str(row["scopes"]).split(",") if s.strip()}
    if request.method not in ("GET", "HEAD", "OPTIONS") and "write" not in scopes:
        raise ForbiddenError("该 API Token 仅限只读访问")

    # Per-token request throttling (login/register style fixed window, Redis-backed).
    throttle: Throttle = request.app.state.throttle
    limit = int(getattr(request.app.state.settings, "api_token_rpm", 600))
    rules = [("api-token", f"id:{row['token_id']}", limit, 60)]
    if throttle.blocked(rules):
        raise TooManyRequestsError("该 API Token 请求过于频繁，请稍后再试")
    throttle.hit(rules)

    record = dict(row)
    request.state.api_token_record = record
    request.state.api_token_auth = True
    # Best-effort last_used_at update on an isolated connection so we never disturb caller tx.
    try:
        with request.app.state.engine.begin() as touch_conn, bypass_rls(touch_conn):
            touch_conn.execute(
                update(api_token).where(api_token.c.id == record["token_id"]).values(last_used_at=utc_now())
            )
    except Exception:
        pass
    return record


def _build_context(
    request: Request, conn: Connection, *, allow_guest: bool, allow_paused: bool
) -> RequestContext:
    app: FastAPI = request.app
    settings: Settings = app.state.settings
    demo_mode: bool = app.state.demo
    token = ensure_csrf_token(request)
    session = request.session

    user_row: dict[str, Any] | None = None
    bearer_record = _resolve_api_token(request, conn)
    if bearer_record is not None:
        user_row = {k: v for k, v in bearer_record.items() if k not in ("token_id", "scopes")}
        tenant_id = int(user_row["tenant_id"])
        owner = str(user_row["email"])
        role = str(user_row["role"])
        name = str(user_row["name"])
    elif "uid" in session:
        uid = session.get("uid")
        epoch = session.get("epoch")
        row = (
            conn.execute(
                select(member).where(member.c.id == uid, member.c.active == 1, member.c.epoch == epoch)
            )
            .mappings()
            .first()
        )
        if not row:
            session.clear()
            raise RedirectError("/login", api_status=401, api_message="登录已过期，请重新登录")
        user_row = dict(row)
        tenant_id = int(user_row["tenant_id"])
        owner = str(user_row["email"])
        role = str(user_row["role"])
        name = str(user_row["name"])
    else:
        if not demo_mode:
            if not allow_guest:
                raise RedirectError("/login", api_status=401, api_message="登录已过期，请重新登录")
            return RequestContext(
                request=request,
                app=app,
                settings=settings,
                conn=conn,
                token=token,
                user=None,
                tenant=0,
                owner="",
                role="guest",
                name="",
                operator=False,
                plan={"plan": "试用版", "seats": 10, "paused": 0},
                agent={
                    "id": 0,
                    "name": "AI Sales",
                    "agent": "",
                    "tone": "专业",
                    "enabled": 0,
                    "model": "",
                    "revision": 0,
                    "timezone": DEFAULT_TIMEZONE,
                },
                company="AI Sales",
                timezone=DEFAULT_TIMEZONE,
                flow={"scheduled": 0, "at_time": "09:00", "gap": 7, "live": 0},
                sender="",
            )
        tenant_id = int(session.get("tenant", 1))
        if tenant_id not in DEMO_WORKSPACES:
            raise ForbiddenError()
        role = "demo"
        name = owner = DEMO_WORKSPACES[tenant_id][1]

    # Bind PostgreSQL RLS to this tenant for all subsequent queries in the transaction.
    set_rls_tenant(conn, tenant_id)

    is_operator = bool(
        user_row
        and conn.execute(select(operator.c.member_id).where(operator.c.member_id == user_row["id"])).first()
    )
    plan_data = get_subscription(conn, tenant_id)
    if plan_data["paused"] and not allow_paused:
        raise PausedWorkspaceError(token)

    ws_row = conn.execute(select(workspace).where(workspace.c.id == tenant_id)).mappings().first()
    if not ws_row:
        raise ForbiddenError()
    agent_data = dict(ws_row)
    tz_name = str(agent_data.get("timezone") or DEFAULT_TIMEZONE)
    flow_data = get_flow_settings(conn, tenant_id)

    return RequestContext(
        request=request,
        app=app,
        settings=settings,
        conn=conn,
        token=token,
        user=user_row,
        tenant=tenant_id,
        owner=owner,
        role=role,
        name=name,
        operator=is_operator,
        plan=plan_data,
        agent=agent_data,
        company=str(agent_data["name"]),
        timezone=tz_name,
        flow=flow_data,
        sender=smtp_sender(tenant_id),
    )


@policy("public")
def public_access() -> None:
    """Explicit marker for unauthenticated public endpoints (health probes, unsubscribe, webhooks)."""


def get_db_conn(request: Request) -> Iterator[Connection]:
    """Raw SQLAlchemy connection for public endpoints that need DB access without workspace auth."""
    conn = request.app.state.engine.connect()
    try:
        yield conn
    finally:
        conn.close()


@policy("guest_or_auth")
def get_guest_ctx(request: Request) -> Iterator[RequestContext]:
    """Context for auth endpoints (/login, /register, /logout) and /api/v1/workspace."""
    conn = request.app.state.engine.connect()
    try:
        allow_paused = request.url.path in ("/login", "/logout", "/api/v1/login", "/api/v1/logout")
        yield _build_context(request, conn, allow_guest=True, allow_paused=allow_paused)
    finally:
        conn.close()


@policy("workspace")
def get_ctx(request: Request) -> Iterator[RequestContext]:
    """Standard authenticated/demo workspace context (rejects guest and suspended workspaces)."""
    conn = request.app.state.engine.connect()
    try:
        yield _build_context(request, conn, allow_guest=False, allow_paused=False)
    finally:
        conn.close()


def require_csrf(request: Request, form: FormData = Depends(get_form)) -> FormData:
    """Validate CSRF token on every state-changing POST route.

    Verified ``Authorization: Bearer ais_...`` API tokens are exempt from cookie CSRF
    because browsers never attach Authorization headers automatically cross-site.
    """
    if _extract_bearer_api_token(request) is not None:
        with request.app.state.engine.connect() as conn:
            _resolve_api_token(request, conn)
        return form
    raw = form.get("token")
    verify_csrf_token(request, raw if isinstance(raw, str) else None)
    return form


@policy("sales_member")
def require_sales_member(ctx: RequestContext = Depends(get_ctx)) -> RequestContext:
    """Allow admin, sales, and demo; deny manager with 403."""
    if ctx.role == "manager":
        raise ForbiddenError()
    return ctx


@policy("sales_home")
def require_sales_home(ctx: RequestContext = Depends(get_ctx)) -> RequestContext:
    """Workspace home/customers: redirect managers to /team on SSR GET, 403 on API."""
    if ctx.role == "manager":
        if ctx.request.method == "GET" and not ctx.is_api:
            raise RedirectError("/team", api_status=403, api_message="当前账号没有访问权限")
        raise ForbiddenError()
    return ctx


@policy("sales_member_active_agent")
def require_sales_active_agent(ctx: RequestContext = Depends(require_sales_member)) -> RequestContext:
    """Allow non-manager workspace member only when the digital employee is enabled."""
    if not ctx.agent["enabled"]:
        raise ConflictError("数字员工已暂停")
    return ctx


def require_roles(*roles: str) -> Callable[..., RequestContext]:
    """Factory for declarative role-based access dependencies."""

    @policy("roles:" + ",".join(roles))
    def _guard(ctx: RequestContext = Depends(get_ctx)) -> RequestContext:
        if ctx.role not in roles:
            raise ForbiddenError()
        return ctx

    return _guard


@policy("operator")
def require_operator(ctx: RequestContext = Depends(get_ctx)) -> RequestContext:
    if not ctx.operator:
        raise ForbiddenError()
    return ctx


@policy("admin_or_operator")
def require_admin_or_operator(ctx: RequestContext = Depends(get_ctx)) -> RequestContext:
    if not ctx.operator and ctx.role != "admin":
        raise ForbiddenError()
    return ctx
