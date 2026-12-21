#!/bin/sh
set -e

echo "Waiting for PostgreSQL at ${DB_HOST:-db}:${DB_PORT:-5432}..."
python - <<'PY'
import os
import time
import psycopg2

host = os.environ.get("DB_HOST", "db")
port = int(os.environ.get("DB_PORT") or 5432)
dbname = os.environ.get("DB_NAME", "canna_lp_portal_v2")
user = os.environ.get("DB_USER", "postgres")
password = os.environ.get("DB_PASSWORD", "")

for attempt in range(1, 31):
    try:
        conn = psycopg2.connect(
            host=host,
            port=port,
            dbname=dbname,
            user=user,
            password=password,
            connect_timeout=3,
        )
        conn.close()
        break
    except psycopg2.OperationalError as exc:
        if attempt == 30:
            raise SystemExit(f"Database unreachable after 30 attempts: {exc}")
        time.sleep(2)
PY

if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
    echo "Applying database migrations..."
    python manage.py migrate --noinput
fi

if [ "${RUN_COLLECTSTATIC:-true}" = "true" ]; then
    echo "Collecting static files..."
    python manage.py collectstatic --noinput
fi

if [ "${RUN_SEED_PORTAL:-false}" = "true" ]; then
    echo "Running idempotent portal seed..."
    python manage.py seed_portal
fi

if [ "${RUN_SEED_SCHEDULES:-true}" = "true" ]; then
    echo "Running idempotent Django Q2 schedule seed..."
    python manage.py seed_schedules
fi

exec "$@"
