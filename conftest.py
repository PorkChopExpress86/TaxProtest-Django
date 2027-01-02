import argparse
import ipaddress
import socket
import sys
import tempfile
from collections import defaultdict
from contextvars import ContextVar, copy_context
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import time_machine
from django.core.cache import cache
from django.test import override_settings

from taxprotest import request_limits
from taxprotest.celery import app
from taxprotest.runtime_paths import COUNTY_RUNTIME_SPECS, resolve_runtime_paths


def _shard(text: str) -> tuple[int, int]:
    index, _, count = text.partition("/")
    if not (index.isdecimal() and count.isdecimal() and int(index) < int(count)):
        raise argparse.ArgumentTypeError("give INDEX/COUNT, such as 0/3 for the first of three")
    return int(index), int(count)


def pytest_addoption(parser):
    parser.addoption(
        "--shard",
        type=_shard,
        metavar="INDEX/COUNT",
        help="run only one of COUNT parts of the test files, numbered from 0",
    )
    parser.addoption(
        "--clock-ahead",
        type=int,
        default=0,
        metavar="DAYS",
        help="run with a clock this many days ahead, to find tests that will fail by then",
    )


def pytest_collection_modifyitems(config, items):
    """Keep only the files of this --shard.

    Each run deals out every file that pytest found, so a new file needs no list, and the shards
    together run every test once. A file stays whole, because its tests can share their setup.
    """
    if not (shard := config.getoption("--shard")):
        return
    index, count = shard
    sizes: defaultdict[str, int] = defaultdict(int)
    for item in items:
        sizes[_file_of(item)] += 1
    # The largest file first, each to the shard that has the fewest tests so far.
    loads = [0] * count
    shard_of = {}
    for file in sorted(sizes, key=lambda file: (-sizes[file], file)):
        shard_of[file] = loads.index(min(loads))
        loads[shard_of[file]] += sizes[file]
    others = [item for item in items if shard_of[_file_of(item)] != index]
    items[:] = [item for item in items if shard_of[_file_of(item)] == index]
    config.hook.pytest_deselected(items=others)


def _file_of(test) -> str:
    """The file of a collected test or of a report."""
    return test.nodeid.partition("::")[0]


def pytest_terminal_summary(terminalreporter, config):
    """With --durations, list the slowest files too: a file runs on one worker and in one shard."""
    if config.option.durations is None:
        return
    seconds: defaultdict[str, float] = defaultdict(float)
    for reports in terminalreporter.stats.values():
        for report in reports:
            if isinstance(report, pytest.TestReport):
                seconds[_file_of(report)] += report.duration
    terminalreporter.write_sep("=", "slowest files")
    slowest = sorted(seconds, key=lambda file: (-seconds[file], file))
    for file in slowest[: config.option.durations or None]:
        terminalreporter.write_line(f"{seconds[file]:7.2f}s {file}")
    terminalreporter.write_line(f"{sum(seconds.values()):7.2f}s in all {len(seconds)} files")


def _is_local(host) -> bool:
    """Whether ``host`` is this machine or, like a Compose service, a name without a dot."""
    name = host.decode() if isinstance(host, bytes) else host or "localhost"
    try:
        return not ipaddress.ip_address(name).is_global
    except ValueError:
        return "." not in name


_look_up = socket.getaddrinfo
#: The internet hosts asked for since the last test ended.
_internet_hosts: list[str] = []


def _look_up_local(host, *args, **kwargs):
    if _is_local(host):
        return _look_up(host, *args, **kwargs)
    _internet_hosts.append(str(host))
    raise RuntimeError(f"A test tried to reach {host}. Fake the request instead.")


def _app_variable_name(variable: ContextVar) -> str | None:
    """Name the context variable by its module, or give ``None`` when no app module holds it."""
    for module_name, module in list(sys.modules.items()):
        if module_name.startswith(("counties.", "taxprotest.")) and ".tests" not in module_name:
            for name, value in vars(module).items():
                if value is variable:
                    return f"{module_name}.{name}"
    return None


#: What ``_app_variable_name`` gave, because the search reads every app module.
_variable_names: dict[ContextVar, str | None] = {}


def _take_left_state_message() -> str:
    """Name the app's context variables that are still set, and clear them for the next test.

    Each one holds state for the length of one import, command or response. Two such blocks that
    end in another order than they began leave theirs set for the rest of the process. One held for
    a whole class or module fails too: the first test is blamed, and the others run without it.
    """
    left = []
    for variable, value in copy_context().items():
        if value is None:
            continue
        if variable not in _variable_names:
            _variable_names[variable] = _app_variable_name(variable)
        if name := _variable_names[variable]:
            left.append(name)
            variable.set(None)
    if not left:
        return ""
    return (
        f"This test left {', '.join(sorted(left))} set for the tests after it. End every block "
        "that sets it before the test ends, the last one started first, and open none for a whole "
        "class or module. A block that must overlap another can run in contextvars.copy_context()."
    )


def _use_own_import_folders(config) -> None:
    """Point every county's runtime folders at a temporary one, which goes when the run ends.

    An import copies its whole download and extract folder. In the main checkout of the deployment
    host those are the live ones, and the copy stays there without an operation, which only the
    test database had.
    """
    root = tempfile.TemporaryDirectory(prefix="taxprotest-tests-")
    config.add_cleanup(root.cleanup)
    paths = resolve_runtime_paths(root.name, env={})
    folders = {"COUNTY_PATHS": paths, "PROJECT_REPORT_DIR": paths.harris.report_dir}
    for spec in COUNTY_RUNTIME_SPECS:
        county = paths[spec.slug]
        folders |= {
            f"{spec.slug.upper()}_PATHS": county,
            f"{spec.env_prefix}_DOWNLOAD_DIR": county.download_dir,
            f"{spec.env_prefix}_EXTRACT_DIR": county.extract_dir,
            f"{spec.env_prefix}_LOG_DIR": county.log_dir,
            f"{spec.env_prefix}_REPORT_DIR": county.report_dir,
        }
    override_settings(**folders).enable()


def _count_requests_without_redis() -> None:
    """Keep the counters in this process, because the tests have no Redis, and limit no page.

    A test of the limits sets one. The lockout of the admin login stays on: no other test fails to
    log in so many times. Its policy is the default one, whatever the checkout's ``.env`` says.
    """
    override_settings(
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
        REQUESTS_PER_MINUTE=dict.fromkeys(("search", "report", "export"), 0),
        TRUST_X_REAL_IP=False,
        ADMIN_LOGIN_FAILURES=5,
        ADMIN_LOGIN_FAILURE_MINUTES=15,
        ADMIN_LOGIN_LOCKOUT_MINUTES=15,
    ).enable()


def pytest_configure(config):
    # All before any test module is imported, so that they hold for what one does at import too.
    patch("socket.getaddrinfo", _look_up_local).start()
    _use_own_import_folders(config)
    _count_requests_without_redis()
    # Postgres and file times keep the real clock.
    if days := config.getoption("--clock-ahead"):
        time_machine.travel(datetime.now(UTC) + timedelta(days=days)).start()


def _take_internet_message() -> str:
    asked = ", ".join(_internet_hosts)
    _internet_hosts.clear()
    return asked and (
        "This test, the setup or teardown of its class or module, or an import before the first "
        f"test tried to reach {asked}. Fake the request instead."
    )


def _take_messages() -> str:
    return "\n".join(filter(None, (_take_internet_message(), _take_left_state_message())))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown():
    """Fail a test that asked for an internet host, even where the code under test hid the error.

    Also fail one that leaves the app's state set for later tests. The last test of a class or
    module also answers for its teardown, which is part of this hook.
    """
    try:
        result = yield
    except BaseException as error:
        # The teardown's own error keeps its traceback, which can show where the lookup was made.
        if message := _take_messages():
            error.add_note(message)
        raise
    if message := _take_messages():
        pytest.fail(message, pytrace=False)
    return result


def _escape(value):
    """Escape what is not valid UTF-8 in every text of ``value``."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode()
    if isinstance(value, dict):
        return {_escape(key): _escape(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(map(_escape, value))
    return value


@pytest.hookimpl(wrapper=True)
def pytest_report_to_serializable():
    """Let a parallel run send a report with a file name that is not valid UTF-8.

    Without this, a test that logs one or fails with one ends the whole run with an INTERNALERROR.
    """
    return _escape((yield))


@pytest.hookimpl(tryfirst=True)
def pytest_warning_recorded(warning_message):
    """The same for a warning. Without this, the run could even end with exit code 0."""
    text = str(warning_message.message)
    if text != _escape(text):
        warning_message.message = Warning(_escape(text))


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


@pytest.fixture(autouse=True)
def start_with_no_counted_request():
    """Empty the cache, and forget that a test had a Redis that does not answer."""
    cache.clear()
    with patch.object(request_limits, "_ask_again_at", 0.0):
        yield
