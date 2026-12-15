"""Typed domain and HTTP exceptions handled uniformly by FastAPI exception handlers."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """Base application exception translated to JSON (/api/v1/*) or HTML (SSR)."""

    default_status = 400
    default_message = "请检查表单内容"

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code if status_code is not None else self.default_status
        self.message = message or self.default_message
        self.payload = payload
        super().__init__(self.message)


class BadRequestError(AppError):
    default_status = 400
    default_message = "请检查表单内容"


class UnauthorizedError(AppError):
    default_status = 401
    default_message = "登录已过期，请重新登录"


class ForbiddenError(AppError):
    default_status = 403
    default_message = "当前账号没有访问权限"


class NotFoundError(AppError):
    default_status = 404
    default_message = "任务不存在"


class ConflictError(AppError):
    default_status = 409
    default_message = "数据已变更，请刷新后重试"


class TooManyRequestsError(AppError):
    default_status = 429
    default_message = "请求过于频繁，请稍后再试"


class ServiceUnavailableError(AppError):
    default_status = 503
    default_message = "服务暂不可用"


class RedirectError(Exception):
    """Control-flow redirect raised inside dependencies (converted to 401/403 on API routes)."""

    def __init__(
        self, location: str, *, api_status: int = 401, api_message: str = "登录已过期，请重新登录"
    ) -> None:
        self.location = location
        self.api_status = api_status
        self.api_message = api_message
        super().__init__(location)


class PausedWorkspaceError(Exception):
    """Raised when a tenant workspace is suspended by platform operations."""

    def __init__(self, csrf: str) -> None:
        self.csrf = csrf
        super().__init__("企业服务已暂停，请联系平台运营。")
