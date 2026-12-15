"""Pure-ASGI middlewares: Request ID & access logging, security headers, body size cap."""

from __future__ import annotations

import json
import logging
import re
import secrets
from time import monotonic
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ai_sales.config import request_id_var
from ai_sales.core.metrics import observe_http
from ai_sales.core.security import security_headers

log = logging.getLogger("sales.http")
_VALID_RID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class ObservabilityMiddleware:
    """Propagate/generate X-Request-ID and emit structured request completion logs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = ""
        for k, v in scope.get("headers", []):
            if k == b"x-request-id":
                candidate = v.decode("latin-1").strip()
                if _VALID_RID.fullmatch(candidate):
                    incoming = candidate
                break
        rid = incoming or secrets.token_hex(12)
        token = request_id_var.set(rid)
        start = monotonic()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", rid.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed = monotonic() - start
            duration_ms = round(elapsed * 1000, 1)
            path = scope.get("path", "")
            method = scope.get("method", "")
            if not path.startswith("/static/"):
                route_obj = scope.get("route")
                route_label = getattr(route_obj, "path", None) or (
                    "/studio/" if path == "/studio/" else "unmatched"
                )
                observe_http(method, route_label, status_code, elapsed)
                log.info("%s %s -> %d (%.1fms)", method, path, status_code, duration_ms)
            request_id_var.reset(token)


class SecurityHeadersMiddleware:
    """Attach baseline HTTP security headers to every response (including errors & static)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_docs = path in ("/docs", "/redoc", "/openapi.json")
        is_secure = scope.get("scheme") == "https"
        cache_static = path.startswith("/static/ui/assets/")

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                for k, v in security_headers(is_secure=is_secure, is_docs=is_docs, cache_static=cache_static):
                    if k not in existing:
                        headers.append((k, v))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


class BodySizeLimitMiddleware:
    """Enforce ``max_content_length`` on both Content-Length and chunked request bodies."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        for k, v in scope.get("headers", []):
            if k == b"content-length":
                try:
                    if int(v) > self.max_bytes:
                        await self._reject(scope, send)
                        return
                except ValueError:
                    pass
                break

        received = 0
        exceeded = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    exceeded = True
                    raise _PayloadTooLarge()
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _PayloadTooLarge:
            if exceeded:
                await self._reject(scope, send)

    async def _reject(self, scope: Scope, send: Send) -> None:
        path = scope.get("path", "")
        if path.startswith("/api/v1/"):
            body = json.dumps({"message": "提交内容过长，请精简后重试"}, ensure_ascii=False).encode("utf-8")
            ctype = b"application/json; charset=utf-8"
        else:
            body = (
                "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
                "<body class='auth'><section><strong>操作未完成</strong>"
                "<p>提交内容过长，请精简后重试</p><a href='/'>返回工作台</a></section></body></html>"
            ).encode()
            ctype = b"text/html; charset=utf-8"
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [(b"content-type", ctype), (b"content-length", str(len(body)).encode("ascii"))],
            }
        )
        await send({"type": "http.response.body", "body": body})


class _PayloadTooLarge(Exception):
    pass


def client_ip(scope_or_request: Any) -> str:
    client = getattr(scope_or_request, "client", None)
    return client.host if client and client.host else "unknown"
