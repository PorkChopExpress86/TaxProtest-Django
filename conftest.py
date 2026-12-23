import pytest
from django.test import override_settings

from taxprotest.celery import app


@pytest.fixture(autouse=True, scope="session")
def run_queued_tasks_inline():
    """Admin views queue lifecycle work; tests run it inside the request to observe its outcome.

    Like the worker, a failing task does not raise into the view, which has already redirected.
    """
    app.conf.task_always_eager = True


@pytest.fixture(autouse=True, scope="session")
def hash_passwords_fast():
    """Django's own hasher is slow on purpose, which cost about half a second per test user."""
    with override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"]):
        yield
