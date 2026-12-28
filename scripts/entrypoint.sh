#!/bin/bash
set -e

echo "Starting TaxProtest-Django..."

# Run migrations (safe for all services: containers that start together take turns)
echo "Running migrations..."
python manage.py migrate_in_turn

# Worker, beat, or any other custom command — skip data loading and run it directly.
if [ $# -gt 0 ]; then
    exec "$@"
fi

# Web server startup path below.

# Admin pages need the static files manifest. The image has one, but production mounts
# the checkout over /app, which hides it. A failure here must not take the public pages
# down: check_deployment_readiness reports it and fails the deploy.
echo "Collecting static files..."
python manage.py collectstatic --noinput || echo "WARNING: collectstatic failed; admin pages may return 500."

# A failed import must not take the site down either: Compose would restart the container, and each
# start would import again. This is not for the Compose service `refresh`, which must report a failure.
warn_import_failed() {
    echo "WARNING: the automatic Harris import failed (exit code $1). The messages above say why;"
    echo "WARNING: exit code 137 means that it was killed. The site now starts with the data that is"
    echo "WARNING: already published, or with none. Nothing tries this import again until web next starts"
    echo "WARNING: or someone runs import_all_data, which can fail again while the cause is there."
    echo "WARNING: If HCAD has not posted the year's files yet, name the year before: see \"Which year an"
    echo "WARNING: import loads (Harris)\" in docs/guides/DATABASE.md."
}

# Imports only when data is missing.
echo "Checking data..."
python manage.py check_and_import_data || warn_import_failed $?

echo "Starting web server..."
exec gunicorn taxprotest.wsgi:application \
    --bind 0.0.0.0:8000 \
    --workers ${WEB_CONCURRENCY:-3} \
    --worker-tmp-dir /dev/shm \
    --no-control-socket \
    --timeout 60 \
    --max-requests 1000 \
    --max-requests-jitter 100
