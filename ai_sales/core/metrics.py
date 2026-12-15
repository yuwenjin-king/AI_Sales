"""Prometheus metrics with bounded-cardinality labels for HTTP, LLM, auth, and email delivery."""

from __future__ import annotations

import os

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest

# When set, metric values are written to mmap'd files in this directory and the
# /api/v1/metrics endpoint aggregates across ALL Uvicorn workers instead of just
# the single process that happened to serve the scrape (the default client
# behaviour with multiple workers). Container start-up must empty the directory.
MULTIPROC_DIR = os.getenv("PROMETHEUS_MULTIPROC_DIR", "").strip()

REGISTRY = CollectorRegistry(auto_describe=True)

HTTP_REQUESTS = Counter(
    "ai_sales_http_requests_total",
    "Total HTTP requests handled by AI Sales.",
    ["method", "route", "status"],
    registry=REGISTRY,
)
HTTP_LATENCY = Histogram(
    "ai_sales_http_request_duration_seconds",
    "HTTP request latency in seconds.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0, 60.0),
    registry=REGISTRY,
)

LLM_CALLS = Counter(
    "ai_sales_llm_calls_total",
    "Total external LLM calls by model and outcome.",
    ["model", "status"],
    registry=REGISTRY,
)
LLM_LATENCY = Histogram(
    "ai_sales_llm_call_duration_seconds",
    "External LLM call duration in seconds.",
    ["model"],
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
    registry=REGISTRY,
)
LLM_TOKENS = Counter(
    "ai_sales_llm_tokens_total",
    "Total LLM tokens consumed (prompt and completion).",
    ["kind"],
    registry=REGISTRY,
)

EMAIL_DELIVERIES = Counter(
    "ai_sales_email_deliveries_total",
    "Outbound email delivery attempts by final status.",
    ["status"],
    registry=REGISTRY,
)

AUTH_EVENTS = Counter(
    "ai_sales_auth_events_total",
    "Authentication and registration security events.",
    ["event"],
    registry=REGISTRY,
)


def observe_http(method: str, route: str, status_code: int, duration_seconds: float) -> None:
    HTTP_REQUESTS.labels(method=method, route=route, status=str(status_code)).inc()
    HTTP_LATENCY.labels(method=method, route=route).observe(duration_seconds)


def observe_llm(
    model: str,
    status: str,
    duration_seconds: float,
    *,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> None:
    safe_model = (model or "unknown")[:64]
    LLM_CALLS.labels(model=safe_model, status=status).inc()
    LLM_LATENCY.labels(model=safe_model).observe(duration_seconds)
    if prompt_tokens > 0:
        LLM_TOKENS.labels(kind="prompt").inc(prompt_tokens)
    if completion_tokens > 0:
        LLM_TOKENS.labels(kind="completion").inc(completion_tokens)


def observe_delivery(status: str) -> None:
    EMAIL_DELIVERIES.labels(status=status).inc()


def observe_auth(event: str) -> None:
    AUTH_EVENTS.labels(event=event).inc()


def render_metrics() -> tuple[bytes, str]:
    if MULTIPROC_DIR:
        from prometheus_client.multiprocess import MultiProcessCollector

        scrape_registry = CollectorRegistry(auto_describe=True)
        MultiProcessCollector(scrape_registry)
        return generate_latest(scrape_registry), CONTENT_TYPE_LATEST
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
