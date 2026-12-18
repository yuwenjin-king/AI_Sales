"""Pydantic v2 API response and webhook schemas for OpenAPI documentation and validation."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class LivezResponse(BaseModel):
    ok: bool = True


class HealthResponse(BaseModel):
    ok: bool
    database: str | None = None
    redis: str


class MessageResponse(BaseModel):
    message: str
    location: str | None = None


class AuthResponse(BaseModel):
    message: str
    authenticated: bool


class PaginationMeta(BaseModel):
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
    total: int = Field(ge=0)
    pages: int = Field(ge=1)


class ModelSettingsResponse(BaseModel):
    base: str
    ids: list[str]


class ModelTestResponse(BaseModel):
    ok: bool
    detail: str
    stages: list[str]
    seconds: float


class ProgramResponse(BaseModel):
    config: dict[str, Any]
    conditions: dict[str, str]


class ExecutionsResponse(BaseModel):
    rows: list[dict[str, Any]]
    plans: list[dict[str, Any]]
    pagination: PaginationMeta


class MemoryResponse(BaseModel):
    items: list[dict[str, Any]]


class ReviewResponse(BaseModel):
    issues: list[str]


class PlanResponse(BaseModel):
    goal: str
    suggestion: str
    actions: list[str]
    checks: list[str]
    source: str
    memory: list[dict[str, Any]]
    evidence: dict[str, Any]
    trace: list[str]
    reasons: list[str]
    hold: str
    writer: str
    issues: list[str]
    requested: list[str]


class BounceWebhookPayload(BaseModel):
    tenant_id: int = Field(gt=0)
    email: str = Field(min_length=3, max_length=255)
    event_type: Literal["hard_bounce", "soft_bounce", "complaint"]
    task_id: int | None = None
    detail: str = Field(default="", max_length=2000)


class BounceWebhookResponse(BaseModel):
    recorded: bool
    suppressed_customers: int


class UnsubscribeResponse(BaseModel):
    ok: bool
    email: str
    message: str


class AuditEntry(BaseModel):
    id: int
    tenant_id: int
    actor: str
    role: str
    action: str
    resource: str
    detail: str
    ip: str
    request_id: str
    created_at: str | None


class AuditLogResponse(BaseModel):
    items: list[AuditEntry]
    pagination: PaginationMeta


class ModelUsageBreakdown(BaseModel):
    model: str
    calls: int
    errors: int
    total_tokens: int
    avg_latency_ms: float


class UsageSummaryResponse(BaseModel):
    month: str
    monthly_limit: int
    remaining_tokens: int | None
    calls: int
    errors: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    avg_latency_ms: float
    pending_reservations: int = 0
    unknown_reservations: int = 0
    by_model: list[ModelUsageBreakdown]
    recent: list[dict[str, Any]]


class ApiTokenItem(BaseModel):
    id: int
    name: str
    prefix: str
    scopes: list[str]
    active: bool
    last_used_at: str | None
    revoked_at: str | None
    created_at: str | None


class ApiTokenListResponse(BaseModel):
    items: list[ApiTokenItem]


class ApiTokenCreateResponse(BaseModel):
    item: ApiTokenItem
    token: str
    message: str


class WebhookItem(BaseModel):
    id: int
    url: str
    events: list[str]
    enabled: bool
    last_status: int | None
    last_error: str
    created_at: str | None


class WebhookListResponse(BaseModel):
    items: list[WebhookItem]
    available_events: list[str]


class WebhookCreateResponse(BaseModel):
    item: WebhookItem
    signing_secret: str
    message: str


class WebhookTestResponse(BaseModel):
    ok: bool
    status: int | None
    error: str
