"""Celery application for scheduled daily scans and concurrent outbound email delivery.

Start worker + beat alongside the FastAPI web service::

    celery -A ai_sales.workers.celery_app worker --loglevel=info --concurrency=4
    celery -A ai_sales.workers.celery_app beat --loglevel=info
"""

from __future__ import annotations

import logging
from typing import Any

from celery import Celery

from ai_sales.config import load_settings, setup_logging
from ai_sales.core.keys import master_keys
from ai_sales.db import create_db_engine, validate_runtime_role
from ai_sales.services.delivery import dispatch, schedule
from ai_sales.services.integrations import deliver_pending_webhooks

log = logging.getLogger("sales.celery")

_settings = load_settings()
celery_app = Celery(
    "ai_sales",
    broker=_settings.broker_url or "redis://localhost:6379/0",
    backend=_settings.celery_result_backend or _settings.broker_url or "redis://localhost:6379/0",
)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    beat_schedule={
        "daily-scans": {
            "task": "ai_sales.run_scheduled_scans",
            "schedule": 60.0,
        },
        "dispatch-emails": {
            "task": "ai_sales.dispatch_queued_deliveries",
            "schedule": 15.0,
        },
        "dispatch-webhooks": {
            "task": "ai_sales.deliver_queued_webhooks",
            "schedule": 15.0,
        },
    },
)

_engine_cache: dict[str, Any] = {}


def _get_runtime():
    settings = load_settings()
    url = settings.resolved_db_url()
    if _engine_cache.get("url") != url:
        setup_logging(settings.log_level)
        if _engine_cache.get("engine") is not None:
            _engine_cache["engine"].dispose()
        engine = create_db_engine(settings)
        try:
            validate_runtime_role(engine)
        except Exception:
            engine.dispose()
            raise
        _engine_cache["engine"] = engine
        _engine_cache["url"] = url
    return _engine_cache["engine"], settings


@celery_app.task(name="ai_sales.run_scheduled_scans", ignore_result=True)
def run_scheduled_scans() -> int:
    engine, _ = _get_runtime()
    return schedule(engine)


@celery_app.task(name="ai_sales.dispatch_queued_deliveries", ignore_result=True)
def dispatch_queued_deliveries(batch_size: int = 20) -> int:
    engine, settings = _get_runtime()
    processed = 0
    for _ in range(batch_size):
        if not dispatch(engine, settings=settings, secret=settings.secret.encode("utf-8")):
            break
        processed += 1
    return processed


@celery_app.task(name="ai_sales.deliver_queued_webhooks", ignore_result=True)
def deliver_queued_webhooks(batch_size: int = 20) -> int:
    """Drain due durable webhook deliveries (same queue as the polling worker)."""
    engine, settings = _get_runtime()
    keys = master_keys(settings) or [settings.secret.encode("utf-8")]
    processed = 0
    for _ in range(batch_size):
        if not deliver_pending_webhooks(engine, keys):
            break
        processed += 1
    return processed
