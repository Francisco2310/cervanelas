# Stage 1: build Tailwind CSS and copy local fonts/icons/JS assets
FROM node:20-alpine AS assets
WORKDIR /build

COPY package.json package-lock.json tailwind.app.config.js ./
COPY scripts/copy_assets.mjs ./scripts/copy_assets.mjs
COPY app/static/src ./app/static/src
COPY app/templates ./app/templates

RUN npm ci && npm run build

# Stage 2: lightweight Python 3.12 runtime
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini
COPY scripts ./scripts

# Overlay compiled front-end assets from Stage 1
COPY --from=assets /build/app/static/css/app.css ./app/static/css/app.css
COPY --from=assets /build/app/static/fonts ./app/static/fonts
COPY --from=assets /build/app/static/js ./app/static/js
COPY --from=assets /build/app/templates/icons ./app/templates/icons

RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/data/uploads \
    && chown -R appuser:appuser /app

USER appuser
EXPOSE 8000

CMD ["sh", "-c", "python scripts/migrate_and_seed.py && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips=*"]
