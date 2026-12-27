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

# If fresh build-baked downloads exist at /hcad_downloads_baked (placed there
# by `docker build`), compare the build stamp against what was last synced.
# Only copy and re-import when the build stamp has changed — avoids copying
# several GB of HCAD data on every container restart.

BAKED_DIR="${HCAD_BAKED_DIR:-/hcad_downloads_baked}"  # the tests set it
BAKED_STAMP=$(cat "$BAKED_DIR/.build_stamp" 2>/dev/null || echo "")
# Each county owns its runtime data under counties/<slug>/var/ (see
# taxprotest/runtime_paths.py). Only Harris has build-baked archives.
HARRIS_RUNTIME_ROOT="${HARRIS_RUNTIME_ROOT:-/app/counties/harris/var}"
HCAD_DOWNLOAD_DIR="${HCAD_DOWNLOAD_DIR:-$HARRIS_RUNTIME_ROOT/downloads}"
SYNCED_STAMP=$(cat "$HCAD_DOWNLOAD_DIR/.synced_stamp" 2>/dev/null || echo "")
SKIP_DATA_DOWNLOAD="${SKIP_DATA_DOWNLOAD:-0}"

if [ "$SKIP_DATA_DOWNLOAD" = "1" ]; then
    echo "SKIP_DATA_DOWNLOAD=1 — skipping baked data sync/import startup path."
    echo "Checking data..."
    python manage.py check_and_import_data || warn_import_failed $?
elif [ -n "$BAKED_STAMP" ] && [ "$BAKED_STAMP" != "$SYNCED_STAMP" ]; then
    echo "Fresh build detected (stamp: $BAKED_STAMP) — syncing to $HCAD_DOWNLOAD_DIR..."
    if mkdir -p "$HCAD_DOWNLOAD_DIR" && cp -a "$BAKED_DIR/." "$HCAD_DOWNLOAD_DIR/"; then
        echo "Extracting + importing data (full overwrite of existing database records)..."
        # --skip-download only: the baked archives are already synced above, but
        # they still need extracting at runtime (the build-time extract is shadowed
        # by the var volume mount, so it is not reused here).
        if python manage.py import_all_data --skip-download --skip-contract-validation; then
            if ! echo "$BAKED_STAMP" > "$HCAD_DOWNLOAD_DIR/.synced_stamp"; then
                echo "WARNING: The import worked, but its stamp could not be written to $HCAD_DOWNLOAD_DIR/.synced_stamp."
                echo "WARNING: The next start of web will import again, and so will each later one until an import can write that file."
            fi
        else
            warn_import_failed $?  # without the stamp, the next start tries again
        fi
    else
        echo "WARNING: Could not sync baked downloads to $HCAD_DOWNLOAD_DIR (likely permission issue)."
        echo "WARNING: Continuing startup and falling back to runtime data check/import path."
        python manage.py check_and_import_data || warn_import_failed $?
    fi
else
    # Same build as last start, or none — only import if DB is empty.
    echo "Checking data..."
    python manage.py check_and_import_data || warn_import_failed $?
fi

echo "Starting web server..."
exec gunicorn taxprotest.wsgi:application \
    --bind 0.0.0.0:8000 \
    --workers ${WEB_CONCURRENCY:-3} \
    --worker-tmp-dir /dev/shm \
    --no-control-socket \
    --timeout 60 \
    --max-requests 1000 \
    --max-requests-jitter 100
