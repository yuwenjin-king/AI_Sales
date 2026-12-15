"""Development entry point for ``python app.py`` (Uvicorn ASGI server)."""

from __future__ import annotations

import os

import uvicorn

from ai_sales.app import create_app
from ai_sales.config import load_settings, setup_logging
from ai_sales.services.delivery import start_worker

__all__ = ["create_app"]


def main() -> None:
    settings = load_settings()
    setup_logging(settings.log_level)
    app = create_app()
    if os.getenv("SALES_INLINE_WORKER", "1").strip().lower() in ("1", "true", "yes", "on"):
        start_worker(app.state.engine, app.state.settings, app.state.secret_key)
    uvicorn.run(app, host=settings.bind, port=settings.port, log_config=None)


if __name__ == "__main__":
    main()
