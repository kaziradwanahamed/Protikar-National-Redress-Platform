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

echo "[render] Seeding demo data only if the database is empty..."
USER_COUNT="$(python manage.py shell -c 'from django.contrib.auth import get_user_model as g; print(g().objects.count())' 2>/dev/null | tail -n 1)"
if [ "${USER_COUNT}" = "0" ]; then
    echo "[render] No users found — running seed_demo_data (idempotent)."
    python manage.py seed_demo_data || echo "[render] seed_demo_data failed (non-fatal); continuing boot."
else
    echo "[render] Users already present (count=${USER_COUNT:-unknown}) — skipping demo seed."
fi

echo "[render] Starting Gunicorn on 0.0.0.0:${PORT:-10000} ..."
exec gunicorn config.wsgi:application \
    --bind "0.0.0.0:${PORT:-10000}" \
    --workers "${WEB_CONCURRENCY:-2}" \
    --threads "${GUNICORN_THREADS:-2}" \
    --timeout "${GUNICORN_TIMEOUT:-120}" \
    --access-logfile - \
    --error-logfile -
