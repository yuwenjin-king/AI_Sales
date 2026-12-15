"""Session flash messages and CSRF token helpers on top of Starlette SessionMiddleware."""

from __future__ import annotations

import hmac
import secrets

from fastapi import Request

from ai_sales.core.errors import ForbiddenError

FLASH_KEY = "_flashes"


def ensure_csrf_token(request: Request) -> str:
    token = request.session.get("token")
    if not isinstance(token, str) or len(token) < 32:
        token = secrets.token_hex(24)
        request.session["token"] = token
    return token


def verify_csrf_token(request: Request, submitted: str | None) -> None:
    expected = ensure_csrf_token(request)
    if not submitted or not hmac.compare_digest(str(submitted), expected):
        raise ForbiddenError("页面已过期，请刷新后重试")


def flash(request: Request, message: str) -> None:
    messages = list(request.session.get(FLASH_KEY, []))
    messages.append(message)
    request.session[FLASH_KEY] = messages


def pop_flashes(request: Request) -> list[str]:
    messages = request.session.pop(FLASH_KEY, [])
    return list(messages) if isinstance(messages, list) else []
