#!/usr/bin/env bash
#
# Render Docker Web Service boot sequence for the Protikar Django app.
# Applies DB migrations, collects static files (served by WhiteNoise), then
# starts Gunicorn bound to the Render-assigned $PORT.
#
set -o errexit
set -o nounset
set -o pipefail

export DJANGO_SETTINGS_MODULE="${DJANGO_SETTINGS_MODULE:-config.settings.prod}"

echo "[render] Applying database migrations (Neon PostgreSQL)..."
python manage.py migrate --noinput

echo "[render] Collecting static files (WhiteNoise manifest)..."
python manage.py collectstatic --noinput

echo "[render] Starting Gunicorn on 0.0.0.0:${PORT:-8000} ..."
exec gunicorn config.wsgi:application \
    --bind "0.0.0.0:${PORT:-8000}" \
    --workers "${WEB_CONCURRENCY:-2}" \
    --timeout "${GUNICORN_TIMEOUT:-120}" \
    --access-logfile - \
    --error-logfile -
