import ipaddress
import socket
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import time_machine
from django.test import override_settings

from taxprotest.celery import app


def pytest_addoption(parser):
    parser.addoption(
        "--clock-ahead",
        type=int,
        default=0,
        metavar="DAYS",
        help="run with a clock this many days ahead, to find tests that will fail by then",
    )


def pytest_configure(config):
    # Before any test module is imported, so that a date one computes at import moves too.
    # Postgres and file times keep the real clock.
    if days := config.getoption("--clock-ahead"):
        time_machine.travel(datetime.now(UTC) + timedelta(days=days)).start()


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


def _is_local(host) -> bool:
    """Whether ``host`` is this machine or, like a Compose service, a name without a dot."""
    name = host.decode() if isinstance(host, bytes) else host or "localhost"
    try:
        return not ipaddress.ip_address(name).is_global
    except ValueError:
        return "." not in name


@pytest.fixture(autouse=True, scope="session")
def internet_lookups():
    """Refuse to look up an internet host, and list those asked for since the last test ended."""
    asked: list[str] = []
    look_up = socket.getaddrinfo

    def look_up_local(host, *args, **kwargs):
        if _is_local(host):
            return look_up(host, *args, **kwargs)
        asked.append(str(host))
        raise RuntimeError(f"A test tried to reach {host}. Fake the request instead.")

    with patch("socket.getaddrinfo", look_up_local):
        yield asked


@pytest.fixture(autouse=True)
def stay_off_the_internet(internet_lookups):
    """Fail a test that asked for an internet host, even where the code under test hid the error."""
    yield
    asked = internet_lookups.copy()
    internet_lookups.clear()
    assert not asked, f"This test tried to reach {', '.join(asked)}. Fake the request instead."
