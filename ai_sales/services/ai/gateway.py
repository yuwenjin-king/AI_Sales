"""Model registry, per-workspace Redis RPM limiter, circuit breaker, and resilient HTTP client."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import threading
from time import monotonic, sleep, time
from typing import Any

import redis
import requests
from sqlalchemy import Engine

from ai_sales.core.context import RequestContext
from ai_sales.core.metrics import observe_llm
from ai_sales.services.ai.model_connection import credentials, saved_ids
from ai_sales.services.ai.usage import (
    COMPLETION_RESERVE_TOKENS,
    BudgetExceededError,
    estimate_tokens,
    model_max_output_tokens,
    new_call_id,
    reserve_monthly_budget,
    settle_reservation,
)

log = logging.getLogger("sales.gateway")
_TRANSIENT_STATUS = {502, 503, 504}
_BREAKER_STATUS = {429, 500, 502, 503, 504}


class RateLimitError(ValueError):
    """Raised when a tenant exceeds its per-minute model call quota."""


class CircuitOpenError(ValueError):
    """Raised when a model endpoint's circuit breaker is open after repeated upstream failures."""


class CircuitBreaker:
    """Per-endpoint consecutive-failure circuit breaker (Redis-backed with local fallback)."""

    def __init__(self, cache: Any = None, *, threshold: int = 5, cooldown: int = 30) -> None:
        self.cache = cache
        self.threshold = max(1, threshold)
        self.cooldown = max(1, cooldown)
        self._lock = threading.Lock()
        self._state: dict[str, tuple[int, float]] = {}

    @staticmethod
    def _redis_keys(endpoint: str) -> tuple[str, str]:
        digest = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:24]
        return f"sales:cb:fail:{digest}", f"sales:cb:open:{digest}"

    def is_open(self, endpoint: str) -> bool:
        if self.cache is not None:
            _, open_key = self._redis_keys(endpoint)
            try:
                return bool(self.cache.exists(open_key))
            except redis.RedisError:
                pass
        with self._lock:
            fails, opened_until = self._state.get(endpoint, (0, 0.0))
            if opened_until > monotonic():
                return True
            if opened_until > 0.0:
                # Cooldown expired -> transition to half-open (allow probe).
                self._state[endpoint] = (max(0, fails - 1), 0.0)
            return False

    def record_success(self, endpoint: str) -> None:
        if self.cache is not None:
            fail_key, open_key = self._redis_keys(endpoint)
            with contextlib.suppress(redis.RedisError):
                self.cache.delete(fail_key, open_key)
        with self._lock:
            self._state.pop(endpoint, None)

    def record_failure(self, endpoint: str) -> None:
        if self.cache is not None:
            fail_key, open_key = self._redis_keys(endpoint)
            try:
                count = int(self.cache.incr(fail_key))
                self.cache.expire(fail_key, self.cooldown * 3)
                if count >= self.threshold:
                    self.cache.set(open_key, "1", ex=self.cooldown)
                return
            except redis.RedisError:
                pass
        with self._lock:
            fails, _ = self._state.get(endpoint, (0, 0.0))
            fails += 1
            opened_until = monotonic() + self.cooldown if fails >= self.threshold else 0.0
            self._state[endpoint] = (fails, opened_until)


def providers() -> dict[str, tuple[str, str, str]]:
    url = os.getenv("SALES_MODEL_URL", "")
    result: dict[str, tuple[str, str, str]] = {}
    if url:
        for name in os.getenv("SALES_MODELS", "").split(","):
            if name.strip():
                result[name.strip()] = (url, name.strip(), "SALES_MODEL_KEY")
    raw = os.getenv("SALES_MODEL_PROVIDERS") or "{}"
    for alias, spec in json.loads(raw).items():
        result[alias] = (spec["url"], spec["model"], spec.get("key_env", ""))
    return result


def models(ctx: RequestContext) -> list[str]:
    return list(dict.fromkeys([*saved_ids(ctx.conn, ctx.tenant), *providers()]))


def _extract_tokens(body: dict[str, Any], system: str, user: str, reply: str) -> tuple[int, int, int]:
    usage = body.get("usage")
    if isinstance(usage, dict):
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or (prompt + completion))
        if total > 0:
            return prompt, completion, total
    prompt = estimate_tokens(system + "\n" + user)
    completion = estimate_tokens(reply)
    return prompt, completion, prompt + completion


def chat(
    url: str,
    model: str,
    api_key: str | None,
    system: str,
    user: str,
    *,
    tenant_id: int = 0,
    cache: Any = None,
    rpm: int = 30,
    retries: int = 2,
    breaker: CircuitBreaker | None = None,
    engine: Engine | None = None,
    purpose: str = "chat",
    reservation: int | None = None,
    call_id: str | None = None,
    timeout: float = 60.0,
) -> str:
    call_id = call_id or new_call_id()
    endpoint_key = f"{url}|{model}"
    if breaker is not None and breaker.is_open(endpoint_key):
        observe_llm(model, "circuit_open", 0.0)
        settle_reservation(
            engine,
            reservation,
            tenant_id=tenant_id,
            model=model,
            purpose=purpose,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            latency_ms=0,
            status="circuit_open",
            call_id=call_id,
        )
        raise CircuitOpenError("模型服务连续异常已触发熔断，请稍后重试")

    if cache is not None:
        key = f"sales:rpm:{tenant_id}:{int(time() // 60)}"
        try:
            calls, _ = cache.pipeline().incr(key).expire(key, 120).execute()
        except redis.RedisError as exc:
            raise RateLimitError("无法校验调用额度") from exc
        if calls > rpm:
            observe_llm(model, "rate_limited", 0.0)
            settle_reservation(
                engine,
                reservation,
                tenant_id=tenant_id,
                model=model,
                purpose=purpose,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                latency_ms=0,
                status="rate_limited",
                call_id=call_id,
            )
            raise RateLimitError("调用超过每分钟上限")

    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }

    start = monotonic()
    attempts = max(1, retries + 1)
    for attempt in range(attempts):
        try:
            response = requests.post(
                url,
                headers=headers,
                timeout=(min(8.0, timeout), timeout),
                allow_redirects=False,
                json=payload,
            )
        except requests.Timeout:
            elapsed = monotonic() - start
            if breaker is not None:
                breaker.record_failure(endpoint_key)
            observe_llm(model, "timeout", elapsed)
            settle_reservation(
                engine,
                reservation,
                tenant_id=tenant_id,
                model=model,
                purpose=purpose,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                latency_ms=int(elapsed * 1000),
                status="timeout",
                call_id=call_id,
            )
            raise
        except requests.ConnectionError:
            if attempt + 1 < attempts:
                sleep(0.25 * (2**attempt))
                continue
            elapsed = monotonic() - start
            if breaker is not None:
                breaker.record_failure(endpoint_key)
            observe_llm(model, "error", elapsed)
            settle_reservation(
                engine,
                reservation,
                tenant_id=tenant_id,
                model=model,
                purpose=purpose,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                latency_ms=int(elapsed * 1000),
                status="connection_error",
                call_id=call_id,
            )
            raise

        if 300 <= response.status_code < 400:
            elapsed = monotonic() - start
            observe_llm(model, "error", elapsed)
            settle_reservation(
                engine,
                reservation,
                tenant_id=tenant_id,
                model=model,
                purpose=purpose,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                latency_ms=int(elapsed * 1000),
                status=f"http_{response.status_code}",
                call_id=call_id,
            )
            raise requests.HTTPError(response=response)
        if response.status_code in _TRANSIENT_STATUS and attempt + 1 < attempts:
            sleep(0.25 * (2**attempt))
            continue

        if response.status_code >= 400:
            elapsed = monotonic() - start
            if breaker is not None and response.status_code in _BREAKER_STATUS:
                breaker.record_failure(endpoint_key)
            observe_llm(model, "error", elapsed)
            settle_reservation(
                engine,
                reservation,
                tenant_id=tenant_id,
                model=model,
                purpose=purpose,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                latency_ms=int(elapsed * 1000),
                status=f"http_{response.status_code}",
                call_id=call_id,
            )
            response.raise_for_status()

        elapsed = monotonic() - start
        try:
            body = response.json()
            content = str(body["choices"][0]["message"]["content"])
        except (ValueError, KeyError, IndexError, TypeError):
            observe_llm(model, "error", elapsed)
            settle_reservation(
                engine,
                reservation,
                tenant_id=tenant_id,
                model=model,
                purpose=purpose,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                latency_ms=int(elapsed * 1000),
                status="bad_response",
                call_id=call_id,
            )
            raise
        if breaker is not None:
            breaker.record_success(endpoint_key)
        prompt_t, completion_t, total_t = _extract_tokens(body, system, user, content)
        observe_llm(model, "ok", elapsed, prompt_tokens=prompt_t, completion_tokens=completion_t)
        settle_reservation(
            engine,
            reservation,
            tenant_id=tenant_id,
            model=model,
            purpose=purpose,
            prompt_tokens=prompt_t,
            completion_tokens=completion_t,
            total_tokens=total_t,
            latency_ms=int(elapsed * 1000),
            status="ok",
            call_id=call_id,
        )
        log.debug(
            "model=%s tenant=%s ok latency=%.2fs tokens=%d",
            model,
            tenant_id,
            elapsed,
            total_t,
        )
        return content

    raise requests.HTTPError("模型服务暂不可用")


def invoke(ctx: RequestContext, alias: str, system: str, user: str, *, purpose: str = "chat") -> str:
    limit = int(ctx.agent.get("monthly_token_limit") or 0)
    max_output = model_max_output_tokens(alias)
    if alias in providers():
        resolved_model = providers()[alias][1]
        max_output = max_output or model_max_output_tokens(resolved_model)
    if limit > 0 and max_output is None:
        observe_llm(alias, "budget_unknown_output", 0.0)
        raise BudgetExceededError("该模型未配置最大输出 Token，硬限额下禁止调用")
    estimated = (
        estimate_tokens(system)
        + estimate_tokens(user)
        + int(max_output if max_output is not None else COMPLETION_RESERVE_TOKENS)
    )
    call_id = new_call_id()
    try:
        # Atomic reservation: concurrent requests cannot both pass the budget check.
        reservation = reserve_monthly_budget(
            ctx.conn,
            ctx.tenant,
            limit,
            ctx.timezone,
            estimated,
            model=alias,
            purpose=purpose,
            call_id=call_id,
        )
    except BudgetExceededError:
        observe_llm(alias, "budget_exceeded", 0.0)
        raise

    api_key: str | None
    if alias in saved_ids(ctx.conn, ctx.tenant):
        url, model_id, api_key = credentials(
            ctx.conn,
            ctx.tenant,
            alias,
            db_url=ctx.app.state.db_url,
            settings=ctx.settings,
            testing=ctx.app.state.testing,
            test_key=ctx.app.state.test_model_key,
        )
    else:
        url, model_id, key_env = providers()[alias]
        api_key = os.getenv(key_env) if key_env else None
    # Release any open DB transaction before external HTTP I/O.
    ctx.release_tx()
    return chat(
        url,
        model_id,
        api_key,
        system,
        user,
        tenant_id=ctx.tenant,
        cache=ctx.redis,
        rpm=ctx.app.state.model_rpm,
        retries=ctx.settings.model_retries,
        breaker=getattr(ctx.app.state, "circuit_breaker", None),
        engine=ctx.app.state.engine,
        purpose=purpose,
        reservation=reservation,
        call_id=call_id,
        timeout=float(ctx.settings.model_timeout),
    )
