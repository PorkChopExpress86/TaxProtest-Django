"""Whose request it is, how requests are counted, and what happens without Redis."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import time_machine
import yaml
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from taxprotest import request_limits
from taxprotest.request_limits import client_address, limit_requests
from taxprotest.tests.test_postgres_shared_memory import (
    COMPOSE,
    PRODUCTION_COMPOSE,
    _ComposeLoader,
)

ROOT = Path(__file__).resolve().parents[2]
PROXY = "172.18.0.5"
NOON = datetime(2026, 6, 15, 12, tzinfo=UTC)

#: Nothing listens there, so the real Redis client gets its real error at once.
DEAD_REDIS = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": "redis://127.0.0.1:1/1",
    }
}
LIVE_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
VARIABLES = (
    "CACHE_URL",
    "TRUST_X_REAL_IP",
    "SEARCH_REQUESTS_PER_MINUTE",
    "REPORT_REQUESTS_PER_MINUTE",
    "EXPORT_REQUESTS_PER_MINUTE",
    "ADMIN_LOGIN_FAILURES",
    "ADMIN_LOGIN_FAILURE_MINUTES",
    "ADMIN_LOGIN_LOCKOUT_MINUTES",
)


def ask(real_ip: str | None = None, remote: str = PROXY, **headers: str):
    """A request from ``remote``, with the headers that a proxy or a visitor sent."""
    if real_ip is not None:
        headers["X-Real-IP"] = real_ip
    return RequestFactory().get("/", headers=headers, REMOTE_ADDR=remote)


class ClientAddressTests(SimpleTestCase):
    def test_the_header_counts_for_nothing_by_default(self):
        self.assertEqual(client_address(ask("203.0.113.7")), PROXY)

    @override_settings(TRUST_X_REAL_IP=True)
    def test_a_trusted_proxy_names_the_visitor(self):
        self.assertEqual(client_address(ask("203.0.113.7")), "203.0.113.7")
        self.assertEqual(client_address(ask(" 203.0.113.7 ")), "203.0.113.7")

    @override_settings(TRUST_X_REAL_IP=True)
    def test_a_header_that_is_no_address_gives_the_address_of_the_connection(self):
        for header in (
            None,
            "",
            "unknown",
            "203.0.113.7, 203.0.113.8",
            "203.0.113.7:443",
            "x" * 5000,
        ):
            with self.subTest(header=header):
                self.assertEqual(client_address(ask(header)), PROXY)

    def test_x_forwarded_for_is_never_read(self):
        for trusted in (False, True):
            with self.subTest(trusted=trusted), override_settings(TRUST_X_REAL_IP=trusted):
                request = ask("203.0.113.7", **{"X-Forwarded-For": "198.51.100.1"})
                self.assertNotEqual(client_address(request), "198.51.100.1")

    @override_settings(TRUST_X_REAL_IP=True)
    def test_one_ipv6_network_is_one_visitor(self):
        """A home gets a whole /64, and could send each request from another address of it."""
        first = client_address(ask("2001:db8:1:2::1"))

        self.assertEqual(client_address(ask("2001:db8:1:2:f::9")), first)
        self.assertNotEqual(first, client_address(ask("2001:db8:1:3::1")))
        # The name of a network interface can follow the address, and can hold anything.
        self.assertEqual(client_address(ask("2001:db8:1:2::1%a b\x7f")), first)

    @override_settings(TRUST_X_REAL_IP=True)
    def test_an_ipv4_address_in_ipv6_form_is_the_ipv4_address(self):
        self.assertEqual(client_address(ask("::ffff:203.0.113.7")), "203.0.113.7")

    def test_a_connection_without_an_address_still_gets_a_name(self):
        self.assertEqual(client_address(ask(remote="")), "unknown")


@override_settings(REQUESTS_PER_MINUTE={"search": 2, "report": 1}, TRUST_X_REAL_IP=True)
class LimitRequestsTests(SimpleTestCase):
    def setUp(self):
        self.calls = 0

        def view(request):
            self.calls += 1
            return HttpResponse("page")

        self.search = limit_requests("search")(view)
        self.report = limit_requests("report")(view)

    def statuses(self, *requests):
        return [self.search(request).status_code for request in requests]

    @time_machine.travel(NOON + timedelta(seconds=20), tick=False)
    def test_a_request_above_the_limit_is_refused_and_told_when_to_come_back(self):
        self.assertEqual(self.statuses(ask("203.0.113.7"), ask("203.0.113.7")), [200, 200])

        refused = self.search(ask("203.0.113.7"))

        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused["Retry-After"], "40")
        self.assertEqual(refused.content.decode(), "Too many requests. Try again in a minute.")
        self.assertEqual(refused["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(self.calls, 2)

    def test_the_next_minute_starts_at_zero(self):
        with time_machine.travel(NOON, tick=False) as clock:
            self.assertEqual(self.statuses(*[ask("203.0.113.7")] * 3), [200, 200, 429])
            clock.shift(59)
            self.assertEqual(self.statuses(ask("203.0.113.7")), [429])
            clock.shift(1)
            self.assertEqual(self.statuses(ask("203.0.113.7")), [200])

    @time_machine.travel(NOON, tick=False)
    def test_each_visitor_and_each_kind_of_page_has_a_limit_of_its_own(self):
        self.assertEqual(self.statuses(*[ask("203.0.113.7")] * 3), [200, 200, 429])

        self.assertEqual(self.search(ask("203.0.113.8")).status_code, 200)
        self.assertEqual(self.report(ask("203.0.113.7")).status_code, 200)
        self.assertEqual(self.report(ask("203.0.113.7")).status_code, 429)

    @time_machine.travel(NOON, tick=False)
    @override_settings(TRUST_X_REAL_IP=False)
    def test_without_a_trusted_proxy_the_header_buys_no_new_limit(self):
        requests = [ask(f"203.0.113.{last}") for last in range(3)]

        self.assertEqual(self.statuses(*requests), [200, 200, 429])

    @time_machine.travel(NOON, tick=False)
    def test_a_forged_x_forwarded_for_buys_no_new_limit(self):
        for trusted in (True, False):
            with self.subTest(trusted=trusted), override_settings(TRUST_X_REAL_IP=trusted):
                cache.clear()
                requests = [
                    ask("203.0.113.7", **{"X-Forwarded-For": f"198.51.100.{last}"})
                    for last in range(3)
                ]
                self.assertEqual(self.statuses(*requests), [200, 200, 429])

    def test_zero_switches_a_limit_off(self):
        with override_settings(REQUESTS_PER_MINUTE={"search": 0}), self.assertNoLogs():
            self.assertEqual(self.statuses(*[ask()] * 5), [200] * 5)

    @time_machine.travel(NOON, tick=False)
    def test_every_counter_expires(self):
        with patch.object(cache, "add", wraps=cache.add) as add:
            self.search(ask())

        (call,) = add.call_args_list
        self.assertGreaterEqual(call.kwargs["timeout"], 60)
        self.assertLessEqual(call.kwargs["timeout"], 600)


@override_settings(REQUESTS_PER_MINUTE={"search": 1})
class DeadRedisTests(SimpleTestCase):
    def setUp(self):
        # Not for the class, because the cache is emptied before each test.
        self.enterContext(override_settings(CACHES=DEAD_REDIS))
        self.view = limit_requests("search")(lambda request: HttpResponse("page"))

    def test_requests_go_through_and_the_log_has_a_warning(self):
        with self.assertLogs("taxprotest.request_limits", "WARNING") as logs:
            statuses = [self.view(ask()).status_code for _ in range(3)]

        self.assertEqual(statuses, [200, 200, 200])
        # One warning for three requests, because only the first one asked Redis.
        (line,) = logs.output
        self.assertIn("Redis does not answer", line)
        self.assertIn("127.0.0.1:1", line)

    def test_redis_is_asked_again_after_half_a_minute(self):
        """Looking up the name of a stopped Redis can take seconds, which no time limit covers."""
        with patch.object(request_limits.time, "monotonic", return_value=1000.0) as clock:
            with self.assertLogs("taxprotest.request_limits", "WARNING"):
                self.view(ask())
            clock.return_value = 1029.0
            with self.assertNoLogs("taxprotest.request_limits"):
                self.view(ask())
            clock.return_value = 1030.0
            with self.assertLogs("taxprotest.request_limits", "WARNING"):
                self.view(ask())

    def test_a_counter_that_vanishes_while_it_is_counted_stops_no_request(self):
        """As when somebody empties the cache between the two questions."""
        with (
            override_settings(CACHES=LIVE_CACHE),
            patch.object(cache, "add", return_value=False),
            self.assertLogs("taxprotest.request_limits", "WARNING"),
        ):
            self.assertEqual(self.view(ask()).status_code, 200)


PRINT_SETTINGS = """
import json
import django
django.setup()
from django.conf import settings
print(json.dumps({name: getattr(settings, name) for name in (
    "CACHES", "TRUST_X_REAL_IP", "REQUESTS_PER_MINUTE", "ADMIN_LOGIN_FAILURES",
    "ADMIN_LOGIN_FAILURE_MINUTES", "ADMIN_LOGIN_LOCKOUT_MINUTES",
)}))
"""


class SettingsTests(SimpleTestCase):
    """The tests run with other settings, so each case loads the real ones in its own process."""

    def read(self, **environment: str) -> dict:
        process = subprocess.run(
            [sys.executable, "-c", PRINT_SETTINGS],
            cwd=ROOT,
            env={
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "taxprotest.settings",
                # Blank is the default, and the checkout's .env does not replace it.
                **dict.fromkeys(VARIABLES, ""),
                **environment,
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def login_policy(self, settings: dict) -> tuple[int, int, int]:
        return (
            settings["ADMIN_LOGIN_FAILURES"],
            settings["ADMIN_LOGIN_FAILURE_MINUTES"],
            settings["ADMIN_LOGIN_LOCKOUT_MINUTES"],
        )

    def test_the_defaults_need_no_variable(self):
        settings = self.read()

        self.assertIs(settings["TRUST_X_REAL_IP"], False)
        self.assertEqual(settings["REQUESTS_PER_MINUTE"], {"search": 60, "report": 30, "export": 5})
        self.assertEqual(self.login_policy(settings), (5, 15, 15))
        default = settings["CACHES"]["default"]
        self.assertEqual(default["BACKEND"], "django.core.cache.backends.redis.RedisCache")
        self.assertEqual(default["LOCATION"], "redis://redis:6379/1")
        for limit in ("socket_connect_timeout", "socket_timeout"):
            self.assertLessEqual(default["OPTIONS"][limit], 1)

    def test_variables_change_them_and_a_blank_one_does_not(self):
        settings = self.read(
            TRUST_X_REAL_IP="1",
            CACHE_URL="redis://elsewhere:6379/3",
            SEARCH_REQUESTS_PER_MINUTE="7",
            REPORT_REQUESTS_PER_MINUTE="",
            EXPORT_REQUESTS_PER_MINUTE="0",
            ADMIN_LOGIN_FAILURES="3",
            ADMIN_LOGIN_FAILURE_MINUTES="4",
            ADMIN_LOGIN_LOCKOUT_MINUTES="60",
        )

        self.assertIs(settings["TRUST_X_REAL_IP"], True)
        self.assertEqual(settings["CACHES"]["default"]["LOCATION"], "redis://elsewhere:6379/3")
        self.assertEqual(settings["REQUESTS_PER_MINUTE"], {"search": 7, "report": 30, "export": 0})
        self.assertEqual(self.login_policy(settings), (3, 4, 60))


class ComposeTests(SimpleTestCase):
    def web(self, path: Path) -> dict[str, str]:
        compose = yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader)
        return dict(line.split("=", 1) for line in compose["services"]["web"]["environment"])

    def test_web_counts_outside_the_database_of_celery(self):
        """Emptying the cache empties its whole database, and Celery's queue is in the other one."""
        for path in (COMPOSE, PRODUCTION_COMPOSE):
            with self.subTest(path=path.name):
                web = self.web(path)
                self.assertEqual(web["CACHE_URL"], "redis://redis:6379/1")
                self.assertNotIn(
                    web["CACHE_URL"], (web["CELERY_BROKER_URL"], web["CELERY_RESULT_BACKEND"])
                )

    def test_only_production_believes_the_proxy_without_being_told(self):
        """Its port is open on 127.0.0.1 only. In the base file anybody can send the header."""
        self.assertEqual(self.web(PRODUCTION_COMPOSE)["TRUST_X_REAL_IP"], "${TRUST_X_REAL_IP:-1}")
        self.assertNotIn("TRUST_X_REAL_IP", self.web(COMPOSE))
        # Read as text, because the loader drops the tag. Without it, Compose adds the open port of
        # the base file.
        self.assertIn(
            '    ports: !override\n      - "127.0.0.1:8020:8000"\n    env_file:\n',
            PRODUCTION_COMPOSE.read_text(encoding="utf-8"),
        )
