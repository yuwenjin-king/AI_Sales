"""Centralized runtime settings backed by pydantic-settings.

Production (``SALES_ENV=production``) fails fast when required secrets or
PostgreSQL configuration are missing or unsafe.
"""

from __future__ import annotations

import json
import logging
import os
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("sales.config")

MIN_SECRET_LENGTH = 32
DEFAULT_TIMEZONE = "Asia/Shanghai"
ROOT_DIR = Path(__file__).resolve().parent.parent
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


class ConfigError(RuntimeError):
    """Raised when deployment configuration is unsafe to start."""


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raw = str(value).strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


class Settings(BaseSettings):
    """Application settings loaded from process environment."""

    model_config = SettingsConfigDict(
        env_prefix="SALES_",
        case_sensitive=False,
        extra="ignore",
        protected_namespaces=("settings_",),
    )

    env: str = Field(default="development")
    bind: str = Field(default="127.0.0.1")
    port: int = Field(default=5088)
    log_level: str = Field(default="INFO")
    log_format: str = Field(default="")

    # Database & pooling. ``db_url`` is the least-privilege runtime role;
    # ``migrate_db_url`` is a separate DDL/migration role used only by the
    # migration command (and test bootstrap).
    db_url: str = Field(default="")
    migrate_db_url: str = Field(default="")
    db_pool_size: int = Field(default=10, ge=1, le=200)
    db_max_overflow: int = Field(default=20, ge=0, le=200)
    db_pool_recycle: int = Field(default=1800, ge=60)

    # Redis & Celery
    redis_url: str = Field(default="")
    celery_broker_url: str = Field(default="")
    celery_result_backend: str = Field(default="")
    inline_worker: bool = Field(default=False)

    # Security & sessions
    secret: str = Field(default="")
    enc_key: str = Field(default="")
    enc_keys_previous: str = Field(default="")
    demo: bool | None = Field(default=None)
    allow_self_register: bool = Field(default=True)
    cookie_secure: bool | None = Field(default=None)
    trusted_proxies: int = Field(default=0, ge=0, le=20)
    forwarded_allow_ips: str = Field(default="127.0.0.1")
    session_max_age: int = Field(default=14 * 86400, ge=300)
    max_content_length: int = Field(default=10 * 1024 * 1024, ge=1024)
    openapi_enabled: bool | None = Field(default=None)

    # Web worker tuning
    web_workers: int = Field(default=4, ge=1, le=64)
    web_timeout: int = Field(default=90, ge=10, le=600)

    # Models
    model_url: str = Field(default="")
    model_key: str = Field(default="")
    models: str = Field(default="")
    model_providers: str = Field(default="")
    model_rpm: int = Field(default=30, ge=0, le=100_000)
    # Per-token request limit for API-token (Bearer) traffic, shared via Redis.
    api_token_rpm: int = Field(default=600, ge=0, le=100_000)
    model_retries: int = Field(default=2, ge=0, le=5)
    model_timeout: int = Field(default=60, ge=1, le=600)
    circuit_fail_threshold: int = Field(default=5, ge=1, le=100)
    circuit_cooldown_seconds: int = Field(default=30, ge=1, le=600)

    # Observability / Prometheus metrics
    metrics_enabled: bool = Field(default=True)
    metrics_token: str = Field(default="")

    # SMTP & compliance
    smtp_tenant: str = Field(default="")
    smtp_host: str = Field(default="")
    smtp_port: int = Field(default=465, ge=1, le=65535)
    smtp_from: str = Field(default="")
    smtp_user: str = Field(default="")
    smtp_password: str = Field(default="")
    public_base_url: str = Field(default="http://127.0.0.1:5088")
    unsubscribe_mailto: str = Field(default="")
    bounce_webhook_secret: str = Field(default="")
    outbound_emergency_stop: bool = Field(default=False)
    outbound_default_daily_limit: int = Field(default=20, ge=0, le=10000)

    @field_validator("demo", "cookie_secure", "openapi_enabled", "inline_worker", mode="before")
    @classmethod
    def _coerce_optional_bool(cls, value: Any) -> bool | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return _parse_bool(value)

    @property
    def is_production(self) -> bool:
        return self.env.strip().lower() == "production"

    @property
    def demo_enabled(self) -> bool:
        if self.demo is not None:
            return self.demo
        return not self.is_production

    @property
    def secure_cookie(self) -> bool:
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.is_production

    @property
    def docs_enabled(self) -> bool:
        if self.openapi_enabled is not None:
            return self.openapi_enabled
        return not self.is_production

    @property
    def broker_url(self) -> str:
        return self.celery_broker_url or self.redis_url

    @property
    def encryption_keys(self) -> list[str]:
        """Current encryption key first, followed by retired keys accepted for decryption."""
        current = self.enc_key.strip()
        previous = [k.strip() for k in self.enc_keys_previous.split(",") if k.strip()]
        return [k for k in [current, *previous] if k]

    def resolved_db_url(self, override: str | Path | None = None) -> str:
        target = override if override is not None else (self.db_url or ROOT_DIR / "instance" / "demo.sqlite3")
        raw = str(target)
        if raw.startswith(("postgresql://", "postgres://", "sqlite://")):
            return raw
        path = Path(raw).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{path}"

    def is_postgres(self, override: str | Path | None = None) -> bool:
        url = self.resolved_db_url(override)
        return url.startswith(("postgresql://", "postgres://"))

    @staticmethod
    def _normalize_pg_url(url: str) -> str:
        if url.startswith("postgres://"):
            return "postgresql://" + url[len("postgres://") :]
        return url

    def resolved_migrate_db_url(self, override: str | Path | None = None) -> str:
        """Resolve the DDL/migration connection URL (separate role in production).

        During local development/tests without an explicit migrate URL the runtime
        URL is reused. PostgreSQL schemas in tests may carry ``options`` query
        parameters (per-test search_path); those are inherited by the migration
        URL when it does not specify its own options.
        """
        runtime_url = self.resolved_db_url(override)
        if not runtime_url.startswith(("postgresql://", "postgres://")):
            return runtime_url
        runtime_url = self._normalize_pg_url(runtime_url)
        migrate = self.migrate_db_url.strip()
        if not migrate:
            if self.is_production:
                raise ConfigError(
                    "生产环境必须配置独立的 SALES_MIGRATE_DB_URL（迁移账号），"
                    "应用运行账号不得执行 DDL"
                )
            return runtime_url
        migrate_url = self._normalize_pg_url(migrate)
        if self.is_production and self.db_role(migrate_url) == self.db_role(runtime_url):
            raise ConfigError("SALES_MIGRATE_DB_URL 迁移账号必须与 SALES_DB_URL 运行账号分离")
        # Inherit search_path/options from an override URL (per-test schemas).
        runtime_parts = urlsplit(runtime_url)
        migrate_parts = urlsplit(migrate_url)
        runtime_query = dict(parse_qsl(runtime_parts.query, keep_blank_values=True))
        migrate_query = dict(parse_qsl(migrate_parts.query, keep_blank_values=True))
        if runtime_query.get("options") and not migrate_query.get("options"):
            migrate_query["options"] = runtime_query["options"]
            migrate_url = urlunsplit(
                (
                    migrate_parts.scheme,
                    migrate_parts.netloc,
                    migrate_parts.path,
                    urlencode(migrate_query),
                    migrate_parts.fragment,
                )
            )
        return migrate_url

    @staticmethod
    def db_role(url: str) -> str:
        """Extract the login role (username) from a PostgreSQL URL."""
        raw = url.strip()
        if not raw.startswith(("postgresql://", "postgres://")):
            return ""
        try:
            import sqlalchemy as sa

            return str(sa.engine.make_url(raw).username or "")
        except Exception:
            parts = urlsplit(raw)
            if parts.username:
                return parts.username
            return ""

    def parsed_model_providers(self) -> dict[str, dict[str, Any]]:
        if not self.model_providers.strip():
            return {}
        data = json.loads(self.model_providers)
        if not isinstance(data, dict):
            raise ConfigError("SALES_MODEL_PROVIDERS 必须是 JSON 对象")
        return data

    def validate_runtime(self, database: str | Path | None = None) -> None:
        """Fail fast on unsafe production settings; warn about weak development ones."""
        problems: list[str] = []
        secret = self.secret
        keys = self.encryption_keys
        db_url = self.resolved_db_url(database)

        # Validate provider JSON eagerly at startup
        try:
            self.parsed_model_providers()
        except (ValueError, ConfigError) as exc:
            problems.append(f"SALES_MODEL_PROVIDERS 格式无效: {exc}")

        if self.is_production:
            if len(secret) < MIN_SECRET_LENGTH:
                problems.append(f"SALES_SECRET 至少需要 {MIN_SECRET_LENGTH} 个字符")
            if not self.enc_key.strip():
                problems.append("必须设置 SALES_ENC_KEY（模型密钥加密专用）")
            elif len(self.enc_key.strip()) < MIN_SECRET_LENGTH:
                problems.append(f"SALES_ENC_KEY 至少需要 {MIN_SECRET_LENGTH} 个字符")
            if secret and secret in keys:
                problems.append("SALES_ENC_KEY 不能与 SALES_SECRET 相同")
            if not db_url.startswith(("postgresql://", "postgres://")):
                problems.append("生产环境必须通过 SALES_DB_URL 使用 PostgreSQL")
            elif self.migrate_db_url.strip():
                migrate_url = self._normalize_pg_url(self.migrate_db_url.strip())
                if self.db_role(migrate_url) == self.db_role(db_url):
                    problems.append("SALES_MIGRATE_DB_URL 迁移账号必须与 SALES_DB_URL 运行账号分离")
            if not self.redis_url:
                log.warning("未配置 SALES_REDIS_URL：登录限流和模型调用额度只在单进程内生效")
            if self.demo_enabled:
                log.warning("生产环境开启了 SALES_DEMO，匿名访客可读写演示空间")
            if problems:
                raise ConfigError("生产环境配置不安全：" + "；".join(problems))
        else:
            if problems:
                raise ConfigError("配置错误：" + "；".join(problems))
            if not secret:
                log.warning("未设置 SALES_SECRET，使用进程内随机密钥；重启后会话将失效")


def load_settings() -> Settings:
    """Load fresh settings from environment (honoring PORT fallback for bind port)."""
    port_env = os.getenv("PORT")
    kwargs: dict[str, Any] = {}
    if port_env and not os.getenv("SALES_PORT"):
        try:
            kwargs["port"] = int(port_env)
        except ValueError as exc:
            raise ConfigError("PORT 必须是整数") from exc
    if os.getenv("SALES_TRUSTED_PROXIES"):
        try:
            val = int(os.environ["SALES_TRUSTED_PROXIES"])
            if val < 0:
                raise ValueError
        except ValueError as exc:
            raise ConfigError("SALES_TRUSTED_PROXIES 必须是非负整数") from exc
    return Settings(**kwargs)


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "time": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "pid": record.process,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(level: str | None = None, log_format: str | None = None) -> None:
    """Configure process-wide logging (JSON in production, readable text in development)."""
    resolved = (level or os.getenv("SALES_LOG_LEVEL") or "INFO").upper()
    is_prod = os.getenv("SALES_ENV", "development").strip().lower() == "production"
    fmt_mode = (log_format or os.getenv("SALES_LOG_FORMAT") or "").strip().lower() or (
        "json" if is_prod else "text"
    )
    handler = logging.StreamHandler()
    handler.addFilter(_RequestIdFilter())
    if fmt_mode == "json":
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s [%(process)d] [%(request_id)s] %(name)s: %(message)s"
            )
        )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(resolved)
