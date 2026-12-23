"""The verify instance's Celery worker, restarted when a source file changes, as runserver is.

It runs beside runserver in the app container, so both see the same synthetic sources. Its one
thread takes one task at a time and leaves the worker free to answer ``verify.sh doctor``.
"""

import os
import sys

sys.path.insert(0, "/app")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "taxprotest.settings")

import django  # noqa: E402
from django.utils import autoreload  # noqa: E402


def work() -> None:
    # As in runserver: after a save that does not import, keep watching until the file is fixed.
    autoreload.check_errors(django.setup)()
    from taxprotest.celery import app

    app.worker_main(["worker", "--pool=threads", "--concurrency=1", "--loglevel=info"])


autoreload.run_with_reloader(work)
