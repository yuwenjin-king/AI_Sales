"""Standalone background worker: daily scans and outbound email delivery.

Supports graceful SIGTERM / SIGINT shutdown so in-flight email deliveries finish
cleanly before exit. For multi-replica horizontal scaling, run Celery via
``celery -A ai_sales.workers.celery_app worker`` instead.
"""

from __future__ import annotations

import logging
import signal
import threading

from ai_sales.config import load_settings, setup_logging
from ai_sales.db import create_db_engine, validate_runtime_role
from ai_sales.services.delivery import run_worker

log = logging.getLogger("sales.worker")


def main() -> None:
    settings = load_settings()
    setup_logging(settings.log_level)
    settings.validate_runtime()
    engine = create_db_engine(settings)
    try:
        validate_runtime_role(engine)
    except Exception:
        engine.dispose()
        raise
    stop = threading.Event()

    def shutdown(signum: int, _frame: object) -> None:
        log.info("收到信号 %s，处理完当前任务后退出", signum)
        stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log.info("后台任务进程已启动")
    try:
        run_worker(engine, settings, settings.secret.encode("utf-8"), stop)
    finally:
        engine.dispose()
    log.info("后台任务进程已退出")


if __name__ == "__main__":
    main()
