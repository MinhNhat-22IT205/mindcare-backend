FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DJANGO_DEBUG=false \
    PORT=8000

WORKDIR /app

COPY requirements.txt ./
RUN pip install -r requirements.txt

RUN groupadd --system mindcare && useradd --system --gid mindcare mindcare
COPY --chown=mindcare:mindcare . .

# Static collection needs settings, but no production secrets or database access.
RUN DJANGO_DEBUG=true DATABASE_URL=sqlite python manage.py collectstatic --noinput

USER mindcare
EXPOSE 8000

CMD ["gunicorn", "--config", "gunicorn.conf.py", "config.wsgi:application"]

# Select one worker target per Coolify application. Workers do not serve HTTP.
FROM runtime AS analysis-worker
CMD ["python", "manage.py", "process_analysis_jobs"]

FROM runtime AS alert-worker
CMD ["python", "manage.py", "process_alert_outbox"]

FROM runtime AS consultation-worker
CMD ["python", "manage.py", "process_consultation_rooms"]

# Keep the web server as the default when no build target is selected.
FROM runtime AS web
