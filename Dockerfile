# syntax=docker/dockerfile:1
# Stage 1: build the React workspace so the image never depends on a prebuilt static/ui.
FROM node:20-alpine AS ui
WORKDIR /ui
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# Stage 2: Python ASGI runtime (FastAPI + Uvicorn + SQLAlchemy + Alembic).
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SALES_ENV=production
WORKDIR /srv/sales
COPY requirements.txt .
RUN pip install --disable-pip-version-check --no-cache-dir -r requirements.txt
COPY ai_sales ai_sales
COPY migrations migrations
COPY alembic.ini pyproject.toml app.py worker.py ./
COPY templates templates
COPY static static
COPY --from=ui /static/ui static/ui
RUN test -s static/ui/index.html && useradd --create-home --uid 10001 sales
USER sales
EXPOSE 5088
# Web ASGI server. Background jobs run in a separate container (`python worker.py` or Celery).
CMD ["sh", "-c", "if [ -n \"$PROMETHEUS_MULTIPROC_DIR\" ]; then rm -rf \"$PROMETHEUS_MULTIPROC_DIR\"; mkdir -p \"$PROMETHEUS_MULTIPROC_DIR\"; fi; exec uvicorn ai_sales.asgi:app --host 0.0.0.0 --port ${PORT:-5088} --workers ${SALES_WEB_WORKERS:-4} --timeout-keep-alive 5 --no-access-log"]
