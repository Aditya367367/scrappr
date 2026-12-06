# syntax=docker/dockerfile:1.7

# ---------- 1. Build Tailwind CSS and vendor HTMX/Alpine ----------
FROM node:22-slim AS assets
WORKDIR /app/theme
COPY theme/package.json theme/package-lock.json* ./
RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund
COPY theme/ ./
COPY templates/ ../templates/
COPY apps/ ../apps/
COPY static/ ../static/
RUN npm run vendor && npm run build

# ---------- 2. Python runtime ----------
FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DJANGO_SETTINGS_MODULE=config.settings.prod

# WeasyPrint needs Pango; DejaVu fonts render the rupee sign on invoices.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libatomic1 libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libffi8 shared-mime-info \
        fonts-dejavu-core curl \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# Chromium for the in-house Playwright/Crawlee scraper (only workers need it, but one image keeps
# deploys simple). Build with --build-arg INSTALL_BROWSERS=0 for a slimmer web-only image.
ARG INSTALL_BROWSERS=1
RUN if [ "$INSTALL_BROWSERS" = "1" ]; then playwright install --with-deps chromium; fi

RUN useradd --create-home --uid 1000 app
COPY --chown=app:app . .
COPY --from=assets --chown=app:app /app/static/css/app.css /app/static/css/app.css
COPY --from=assets --chown=app:app /app/static/vendor/ /app/static/vendor/

RUN SECRET_KEY=build-only ALLOWED_HOSTS=localhost DATABASE_URL=sqlite:////tmp/build.db \
    python manage.py collectstatic --noinput \
    && mkdir -p /app/media && chown -R app:app /app/media /app/staticfiles

USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD curl -fsS http://localhost:8000/healthz/ || exit 1
CMD ["gunicorn", "config.wsgi:application", "--config", "deploy/gunicorn.conf.py"]
