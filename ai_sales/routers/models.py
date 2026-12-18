"""Tenant model selection, encrypted provider connection CRUD, and safe live model probing."""

from __future__ import annotations

from time import monotonic

import requests
from fastapi import APIRouter, Depends
from sqlalchemy import delete, update
from starlette.datastructures import FormData

from ai_sales.core.context import (
    RequestContext,
    form_int,
    form_str,
    get_ctx,
    require_csrf,
    require_roles,
)
from ai_sales.core.errors import BadRequestError, ConflictError, ForbiddenError
from ai_sales.core.metrics import observe_llm
from ai_sales.db.tables import model_connection, workspace
from ai_sales.routers.workspace import MODEL_SCENARIOS
from ai_sales.schemas import MessageResponse, ModelSettingsResponse, ModelTestResponse
from ai_sales.services.ai.assistant import draft_fields
from ai_sales.services.ai.copilot import model_plan, write_question
from ai_sales.services.ai.gateway import CircuitOpenError, RateLimitError, chat, models, providers
from ai_sales.services.ai.model_connection import (
    credentials,
    get_connection,
    normalize_base,
    save_connection,
    saved_ids,
    validate_key,
    validate_models,
)
from ai_sales.services.ai.policy import INTENTS, TOOLS
from ai_sales.services.ai.usage import (
    COMPLETION_RESERVE_TOKENS,
    BudgetExceededError,
    estimate_tokens,
    model_max_output_tokens,
    new_call_id,
    reserve_monthly_budget,
)
from ai_sales.services.audit import record_audit_ctx
from ai_sales.services.common import invalidate_workspace

router = APIRouter(prefix="/api/v1", tags=["Models"])


@router.post("/model", response_model=MessageResponse)
def choose_model(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    choice = form_str(form, "model", default="", strip=False)
    if choice and choice not in models(ctx):
        raise BadRequestError()
    if form_int(form, "revision") != ctx.agent["revision"]:
        raise ConflictError("配置已更新，请刷新")
    with ctx.write_tx() as conn:
        conn.execute(update(workspace).where(workspace.c.id == ctx.tenant).values(model=choice))
        invalidate_workspace(conn, ctx.tenant)
        record_audit_ctx(
            ctx, conn, "model_select", resource=f"workspace:{ctx.tenant}", detail=f"model={choice or 'local'}"
        )
    return {"message": "企业模型已更新，已有草稿需手动重新生成。"}


@router.get("/models", response_model=ModelSettingsResponse)
def model_settings(ctx: RequestContext = Depends(get_ctx)):
    row = get_connection(ctx.conn, ctx.tenant) if ctx.role == "admin" else None
    return {"base": row["base_url"] if row else "", "ids": saved_ids(ctx.conn, ctx.tenant) if row else []}


@router.post("/models/test", response_model=ModelTestResponse)
def test_model(
    ctx: RequestContext = Depends(require_roles("admin", "demo")),
    form: FormData = Depends(require_csrf),
):
    try:
        model = validate_models([form_str(form, "model")])[0]
        if form_str(form, "stored", default="") == "yes":
            if ctx.role != "admin":
                raise ForbiddenError()
            if form_int(form, "revision") != ctx.agent["revision"]:
                raise ConflictError("配置已更新，请刷新")
            # Stored keys can only be used with the stored URL and model.
            target = credentials(
                ctx.conn,
                ctx.tenant,
                model,
                db_url=ctx.app.state.db_url,
                settings=ctx.settings,
                testing=ctx.app.state.testing,
                test_key=ctx.app.state.test_model_key,
            )
        else:
            base = normalize_base(form_str(form, "base"))
            target = (base + "/chat/completions", model, validate_key(form_str(form, "key")))
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc

    scenario = form_str(form, "scenario", default="draft")
    if scenario != "draft" and scenario not in MODEL_SCENARIOS:
        raise BadRequestError("无效的测试场景")

    ctx.release_tx()
    start = monotonic()
    error, detail, stages = "", "草稿解析通过", []
    failure = "模型未返回有效的四字段邮件草稿"

    def call(_alias: str, prompt: str, note: str) -> str:
        limit = int(ctx.agent.get("monthly_token_limit") or 0)
        max_output = model_max_output_tokens(model)
        if limit > 0 and max_output is None:
            observe_llm(model, "budget_unknown_output", 0.0)
            raise BudgetExceededError("该模型未配置最大输出 Token，硬限额下禁止调用")
        estimated = (
            estimate_tokens(prompt)
            + estimate_tokens(note)
            + int(max_output if max_output is not None else COMPLETION_RESERVE_TOKENS)
        )
        call_id = new_call_id()
        try:
            reservation = reserve_monthly_budget(
                ctx.conn,
                ctx.tenant,
                limit,
                ctx.timezone,
                estimated,
                model=model,
                purpose="probe",
                call_id=call_id,
            )
        except BudgetExceededError:
            observe_llm(model, "budget_exceeded", 0.0)
            raise
        ctx.release_tx()
        return chat(
            *target,
            prompt,
            note,
            tenant_id=ctx.tenant,
            cache=ctx.redis,
            rpm=ctx.app.state.model_rpm,
            retries=ctx.settings.model_retries,
            breaker=getattr(ctx.app.state, "circuit_breaker", None),
            engine=ctx.app.state.engine,
            purpose="probe",
            reservation=reservation,
            call_id=call_id,
            timeout=float(ctx.settings.model_timeout),
        )

    try:
        if scenario == "draft":
            draft_fields(
                lambda prompt, note: call(model, prompt, note),
                "专业",
                "示例企业试用后希望安排产品演示，重点了解团队权限管理，请先确认参会人数。",
            )
        else:
            _, note, goal, required = MODEL_SCENARIOS[scenario]
            failure = "规划结果格式错误，或工具超出允许范围"
            intent, tools = model_plan(ctx, model, note, call=call)
            stages.append("目标 · " + INTENTS[intent][0])
            stages.append("选用工具 · " + ("、".join(TOOLS[t] for t in tools) or "无"))
            if intent != goal or required not in tools:
                error = "预期目标为“" + INTENTS[goal][0] + "”，应查询" + TOOLS[required]
            else:
                failure = "问句偏离目标、格式错误或包含风险内容"
                write_question(ctx, model, note, intent, call=call)
                stages.append("问句检查通过")
                detail = "Agent 场景通过"
    except (RateLimitError, CircuitOpenError, BudgetExceededError) as exc:
        error = str(exc)
    except requests.Timeout:
        error = "连接或响应超时，请稍后重试"
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else 500
        reason = {
            401: "请检查 API Key",
            403: "请检查模型访问权限",
            404: "请检查地址与模型 ID",
            429: "请检查调用额度或稍后重试",
        }.get(status, "服务请求失败")
        error = f"HTTP {status} · {reason}"
    except requests.RequestException:
        error = "无法连接服务，请核对地址、网络和响应格式"
    except (ValueError, KeyError, TypeError, IndexError):
        error = failure

    return {
        "ok": not error,
        "detail": error or detail,
        "stages": stages,
        "seconds": round(monotonic() - start, 2),
    }


@router.post("/models/save", response_model=MessageResponse)
def save_models(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    if form_int(form, "revision") != ctx.agent["revision"]:
        raise ConflictError("配置已更新，请刷新")
    try:
        base = normalize_base(form_str(form, "base"))
        ids = validate_models(form_str(form, "ids", strip=False).splitlines())
        key = validate_key(form_str(form, "key"))
        model = form_str(form, "model")
        if model not in ids:
            raise BadRequestError("请选择新连接的默认模型。")
        if set(ids).intersection(providers()):
            raise BadRequestError("模型 ID 与服务器预设重名，请直接使用已有模型或联系部署者。")
        with ctx.write_tx() as conn:
            save_connection(
                conn,
                ctx.tenant,
                base,
                ids,
                key,
                db_url=ctx.app.state.db_url,
                settings=ctx.settings,
                testing=ctx.app.state.testing,
                test_key=ctx.app.state.test_model_key,
            )
            conn.execute(update(workspace).where(workspace.c.id == ctx.tenant).values(model=model))
            invalidate_workspace(conn, ctx.tenant)
            record_audit_ctx(
                ctx,
                conn,
                "model_connection_save",
                resource=f"workspace:{ctx.tenant}",
                detail=f"base={base} default={model} count={len(ids)}",
            )
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    except OSError as exc:
        raise BadRequestError("无法保存模型密钥，请检查服务端文件权限。") from exc
    return {"message": "企业连接已加密保存，默认模型已启用。已有草稿保持原样。"}


@router.post("/models/remove", response_model=MessageResponse)
def remove_models(
    ctx: RequestContext = Depends(require_roles("admin")),
    form: FormData = Depends(require_csrf),
):
    if form_int(form, "revision") != ctx.agent["revision"] or not get_connection(ctx.conn, ctx.tenant):
        raise ConflictError("配置已更新，请刷新")
    with ctx.write_tx() as conn:
        if ctx.agent["model"] in saved_ids(conn, ctx.tenant):
            conn.execute(update(workspace).where(workspace.c.id == ctx.tenant).values(model=""))
        conn.execute(delete(model_connection).where(model_connection.c.tenant_id == ctx.tenant))
        invalidate_workspace(conn, ctx.tenant)
        record_audit_ctx(ctx, conn, "model_connection_remove", resource=f"workspace:{ctx.tenant}")
    return {"message": "已移除企业连接及密钥。"}
