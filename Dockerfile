FROM python:3.12-slim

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
