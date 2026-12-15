"""Production ASGI entry point.

Run with Uvicorn or Gunicorn + UvicornWorker::

    uvicorn ai_sales.asgi:app --host 0.0.0.0 --port 5088 --workers 4
    gunicorn -k uvicorn.workers.UvicornWorker -c gunicorn.conf.py ai_sales.asgi:app

Background jobs are not started here; they run in ``worker.py`` or Celery.
"""

from __future__ import annotations

from ai_sales.app import create_app
from ai_sales.config import setup_logging

setup_logging()
app = create_app()
