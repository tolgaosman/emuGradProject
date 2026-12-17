# Stage 1 — Build React frontend
FROM node:22-alpine AS frontend-build
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Stage 2 — Python API + static SPA server (Coolify :4002)
FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=4002 \
    APP_PORT=4002 \
    PLAGCHECK_PUBLIC_DEPLOY=1 \
    FRONTEND_DIST=/app/frontend/dist \
    PLAGCHECK_OUTPUT_DIR=/app/backend/output \
    AUDIT_LOG_PATH=/app/backend/output/plagcheck.log

WORKDIR /app
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY backend/ /app/backend/
COPY --from=frontend-build /app/frontend/dist /app/frontend/dist

RUN mkdir -p /app/backend/output && useradd --create-home appuser && chown -R appuser:appuser /app
USER appuser

VOLUME ["/app/backend/output"]
EXPOSE 4002

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; p = os.environ.get('PORT', '4002'); urllib.request.urlopen(f'http://127.0.0.1:{p}/api/status', timeout=4)"

CMD ["sh", "-c", "gunicorn --preload --chdir /app/backend --bind 0.0.0.0:${PORT:-4002} --workers 2 --threads 4 --timeout 600 app:app"]

