FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Static files for the admin and DRF pages, served by WhiteNoise.
# collectstatic needs a SECRET_KEY to load settings; this one is never used at runtime.
RUN SECRET_KEY=collectstatic-only python manage.py collectstatic --noinput \
    && useradd --create-home --uid 1000 app \
    && mkdir -p /app/db \
    && chown -R app:app /app/db

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=6s --start-period=60s --retries=3 \
    CMD ["python", "scripts/healthcheck.py"]

# Migrate, load the stations, then run gunicorn (see scripts/start.sh).
CMD ["sh", "scripts/start.sh"]
