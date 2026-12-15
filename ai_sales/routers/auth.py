"""Authentication, tenant registration, demo switching, and team membership management."""

from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends
from sqlalchemy import and_, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import FormData

from ai_sales.core.context import (
    RequestContext,
    form_int,
    form_str,
    get_ctx,
    get_guest_ctx,
    require_csrf,
    require_roles,
)
from ai_sales.core.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    TooManyRequestsError,
)
from ai_sales.core.metrics import observe_auth
from ai_sales.core.observability import client_ip
from ai_sales.core.responses import present, redirect_or_json
from ai_sales.core.security import DUMMY_HASH, hash_password, login_rules, register_rules, verify_password
from ai_sales.core.session import flash
from ai_sales.db.tables import customer, member, task, workspace
from ai_sales.services.audit import record_audit, record_audit_ctx
from ai_sales.services.common import seats_full
from ai_sales.services.crm import transfer_member_customers

log = logging.getLogger("sales.auth")
router = APIRouter(tags=["Auth & Team"])

_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def _parse_account(form: FormData) -> tuple[str, str, str]:
    email = form_str(form, "email", default="").lower()
    password = form_str(form, "password", default="", strip=False)
    name = form_str(form, "name", default="")
    if not (_EMAIL_RE.fullmatch(email) and 8 <= len(password) <= 128 and 0 < len(name) <= 40):
        raise BadRequestError("请填写姓名、邮箱和 8 至 128 位密码")
    return email, name, hash_password(password)


def _sign_in(ctx: RequestContext, uid: int, epoch: int):
    ctx.request.session.clear()
    ctx.request.session.update({"uid": uid, "epoch": epoch})
    return redirect_or_json(ctx, "/", auth_endpoint=True)


@router.get("/login", include_in_schema=False)
@router.get("/api/v1/login")
def login_get(ctx: RequestContext = Depends(get_guest_ctx)):
    return present(ctx, "login.html")


@router.post("/login", include_in_schema=False)
@router.post("/api/v1/login")
def login_post(
    ctx: RequestContext = Depends(get_guest_ctx),
    form: FormData = Depends(require_csrf),
):
    email = form_str(form, "email").lower()
    password = form_str(form, "password", strip=False)
    ip = client_ip(ctx.request)
    rules = login_rules(email, ip)
    if ctx.throttle.blocked(rules):
        observe_auth("login_throttled")
        raise TooManyRequestsError("登录尝试过于频繁，请 15 分钟后再试")

    user_row = (
        ctx.conn.execute(select(member).where(member.c.email == email, member.c.active == 1))
        .mappings()
        .first()
    )
    # Hash even for unknown accounts so response time does not reveal which emails exist.
    valid = verify_password(user_row["password_hash"] if user_row else DUMMY_HASH, password)
    if user_row and valid:
        ctx.throttle.reset(rules[:1])
        observe_auth("login_success")
        with ctx.global_tx() as conn:
            record_audit(
                conn,
                tenant_id=int(user_row["tenant_id"]),
                actor=email,
                role=str(user_row["role"]),
                action="login_success",
                resource=f"member:{user_row['id']}",
                ip=ip,
            )
        return _sign_in(ctx, int(user_row["id"]), int(user_row["epoch"]))

    ctx.throttle.hit(rules)
    observe_auth("login_failed")
    if user_row:
        with ctx.global_tx() as conn:
            record_audit(
                conn,
                tenant_id=int(user_row["tenant_id"]),
                actor=email,
                role=str(user_row["role"]),
                action="login_failed",
                resource=f"member:{user_row['id']}",
                ip=ip,
            )
    log.warning("登录失败 ip=%s", ip)
    flash(ctx.request, "账号不可用或密码错误")
    return redirect_or_json(ctx, "/login", auth_endpoint=True)


@router.post("/register", include_in_schema=False)
@router.post("/api/v1/register")
def register_post(
    ctx: RequestContext = Depends(get_guest_ctx),
    form: FormData = Depends(require_csrf),
):
    if not ctx.settings.allow_self_register:
        raise ForbiddenError("当前部署已关闭自助注册，请联系平台管理员开通企业空间")
    rules = register_rules(client_ip(ctx.request))
    if ctx.throttle.blocked(rules):
        raise TooManyRequestsError("注册过于频繁，请稍后再试")
    ctx.throttle.hit(rules)

    company = form_str(form, "company")
    if not 0 < len(company) <= 60:
        raise BadRequestError()
    email, name, password_hash = _parse_account(form)
    try:
        with ctx.global_tx() as conn:
            tenant_id = int(
                conn.execute(insert(workspace).values(name=company).returning(workspace.c.id)).scalar_one()
            )
            uid = int(
                conn.execute(
                    insert(member)
                    .values(
                        tenant_id=tenant_id,
                        email=email,
                        name=name,
                        password_hash=password_hash,
                        role="admin",
                        team="销售一组",
                    )
                    .returning(member.c.id)
                ).scalar_one()
            )
            record_audit(
                conn,
                tenant_id=tenant_id,
                actor=email,
                role="admin",
                action="register",
                resource=f"workspace:{tenant_id}",
                detail=f"company={company}",
                ip=client_ip(ctx.request),
            )
        observe_auth("register")
    except IntegrityError:
        flash(ctx.request, "该邮箱已注册，请登录")
        return redirect_or_json(ctx, "/login?register=1", auth_endpoint=True)
    return _sign_in(ctx, uid, 1)


@router.post("/logout", include_in_schema=False)
@router.post("/api/v1/logout")
def logout_post(
    ctx: RequestContext = Depends(get_guest_ctx),
    _form: FormData = Depends(require_csrf),
):
    ctx.request.session.clear()
    return redirect_or_json(ctx, "/login", auth_endpoint=True)


@router.post("/switch", include_in_schema=False)
@router.post("/api/v1/switch")
def switch_demo(
    ctx: RequestContext = Depends(get_ctx),
    _form: FormData = Depends(require_csrf),
):
    if ctx.user:
        raise ForbiddenError()
    ctx.request.session.clear()
    ctx.request.session["tenant"] = 3 - ctx.tenant
    return redirect_or_json(ctx, "/")


@router.get("/team", include_in_schema=False)
@router.get("/api/v1/team")
def team_get(ctx: RequestContext = Depends(require_roles("admin", "manager"))):
    stmt = (
        select(
            member.c.id,
            member.c.name,
            member.c.email,
            member.c.role,
            member.c.active,
            member.c.team,
            func.count(customer.c.id).label("total"),
            func.count(task.c.id).label("pending"),
        )
        .select_from(
            member.outerjoin(
                customer,
                and_(customer.c.tenant_id == member.c.tenant_id, customer.c.owner == member.c.email),
            ).outerjoin(
                task,
                and_(
                    task.c.tenant_id == customer.c.tenant_id,
                    task.c.customer_id == customer.c.id,
                    task.c.state == "pending",
                ),
            )
        )
        .where(member.c.tenant_id == ctx.tenant)
    )
    if ctx.role != "admin":
        stmt = stmt.where(member.c.team == ctx.user["team"])  # type: ignore[index]
    stmt = stmt.group_by(member.c.id).order_by(member.c.team, member.c.id)
    members = ctx.conn.execute(stmt).mappings().all()
    return present(ctx, "team.html", members=members)


@router.post("/team", include_in_schema=False)
@router.post("/api/v1/team")
def team_post(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    role = form_str(form, "role")
    group = form_str(form, "team")
    if role not in ("sales", "manager") or not 0 < len(group) <= 40:
        raise BadRequestError()
    email, name, password_hash = _parse_account(form)
    try:
        with ctx.write_tx() as conn:
            if seats_full(conn, ctx.tenant):
                raise ConflictError("席位已满，请先停用成员或调整套餐")
            conn.execute(
                insert(member).values(
                    tenant_id=ctx.tenant,
                    email=email,
                    name=name,
                    password_hash=password_hash,
                    role=role,
                    team=group,
                )
            )
            record_audit_ctx(
                ctx,
                conn,
                "member_create",
                resource=email,
                detail=f"role={role} team={group}",
            )
        flash(ctx.request, "已添加成员")
    except IntegrityError:
        flash(ctx.request, "该邮箱已被使用")
    return redirect_or_json(ctx, "/team")


@router.post("/team/{uid}/toggle", include_in_schema=False)
@router.post("/api/v1/team/{uid}/toggle")
def team_toggle(
    uid: int,
    ctx: RequestContext = Depends(require_roles("admin")),
    _form: FormData = Depends(require_csrf),
):
    with ctx.write_tx() as conn:
        inactive = conn.execute(
            select(member.c.id).where(
                member.c.tenant_id == ctx.tenant, member.c.id == uid, member.c.active == 0
            )
        ).first()
        if inactive and seats_full(conn, ctx.tenant):
            raise ConflictError("席位已满")
        result = conn.execute(
            update(member)
            .where(member.c.tenant_id == ctx.tenant, member.c.id == uid, member.c.role != "admin")
            .values(active=1 - member.c.active, epoch=member.c.epoch + 1)
        )
        if not result.rowcount:
            raise NotFoundError()
        record_audit_ctx(
            ctx,
            conn,
            "member_toggle",
            resource=f"member:{uid}",
            detail="reactivated" if inactive else "deactivated",
        )
    return redirect_or_json(ctx, "/team")


@router.post("/team/{uid}/transfer", include_in_schema=False)
@router.post("/api/v1/team/{uid}/transfer")
def team_transfer(
    uid: int,
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    target_id = form_int(form, "to_member_id")
    if not target_id:
        raise BadRequestError("请选择接收成员")
    with ctx.write_tx() as conn:
        count, source, target = transfer_member_customers(conn, ctx.tenant, uid, target_id)
        record_audit_ctx(
            ctx,
            conn,
            "team_handoff",
            resource=f"member:{uid}",
            detail=f"from={source['email']} to={target['email']} count={count}",
        )
    flash(
        ctx.request, f"已将 {source['name']} 名下 {count} 位客户交接给 {target['name']}，原待审草稿已撤销。"
    )
    return redirect_or_json(ctx, "/team")
