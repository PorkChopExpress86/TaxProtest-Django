"""Site-wide views.

Property search, comparables, and protest analysis are not here — every county
renders those from :mod:`counties.common.views` via its own adapter. What is
left is the handful of pages that belong to the site rather than to a county.
"""

import logging

import redis
from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.shortcuts import render

logger = logging.getLogger(__name__)


def about(request):
    return render(request, "about.html")


def healthz(request):
    """Return 200 if the app can reach the database."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:  # pragma: no cover - defensive
        logger.exception("Health check failed")
        return JsonResponse({"status": "error", "detail": "unavailable"}, status=503)

    return JsonResponse({"status": "ok"})


def readiness(request):
    """Return readiness status including Redis availability."""
    payload = {"database": "ok", "redis": "ok"}
    status_code = 200

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:
        logger.exception("Database readiness check failed")
        payload["database"] = "error"
        payload["detail_database"] = "unavailable"
        status_code = 503

    client = None
    try:
        client = redis.from_url(settings.CELERY_BROKER_URL, socket_timeout=1)
        client.ping()
    except Exception:  # pragma: no cover - depends on runtime redis
        logger.exception("Redis readiness check failed")
        payload["redis"] = "error"
        payload["detail_redis"] = "unavailable"
        status_code = 503
    finally:
        if client is not None:
            client.close()

    return JsonResponse(payload, status=status_code)
