"""The admin login refuses a username from one address after failed attempts (#747)."""

from __future__ import annotations

import warnings
from datetime import UTC, datetime
from unittest.mock import patch

import time_machine
from bs4 import BeautifulSoup
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse

from taxprotest.admin_login import LoginAttempt
from taxprotest.tests.test_request_limits import DEAD_REDIS

START = datetime(2026, 6, 15, 12, tzinfo=UTC)
PASSWORD = "right-horse-7"
WRONG = (
    "Please enter the correct username and password for a staff account. "
    "Note that both fields may be case-sensitive."
)
LOCKED = "Too many failed login attempts. Try again later."


class AdminLoginTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User.objects.create_superuser("keeper", password=PASSWORD)
        User.objects.create_user("visitor", password=PASSWORD)

    def setUp(self):
        self.clock = self.enterContext(time_machine.travel(START, tick=False))

    def answer(self, username="keeper", password="wrong", **request) -> str:
        """What the page says to an attempt: its error, or ``in`` for a login that worked."""
        response = self.client.post(
            reverse("admin:login"), {"username": username, "password": password}, **request
        )
        if response.status_code == 302:
            self.client.logout()
            return "in"
        self.assertEqual(response.status_code, 200)
        page = BeautifulSoup(response.content, "html.parser")
        return " ".join(" ".join(note.text for note in page.select(".errornote")).split())

    def lock(self, username="keeper", **request):
        self.assertEqual(
            [self.answer(username, **request) for _ in range(6)], [WRONG] * 5 + [LOCKED]
        )

    def test_the_sixth_attempt_is_refused_even_with_the_right_password(self):
        for _ in range(5):
            self.assertEqual(self.answer(), WRONG)

        with patch("django.contrib.auth.forms.authenticate") as authenticate:
            self.assertEqual(self.answer(), LOCKED)
            self.assertEqual(self.answer(password=PASSWORD), LOCKED)
        authenticate.assert_not_called()

    def test_the_fifth_attempt_can_still_log_in(self):
        for _ in range(4):
            self.assertEqual(self.answer(), WRONG)

        self.assertEqual(self.answer(password=PASSWORD), "in")

    def test_a_login_clears_the_failures_before_it(self):
        for _ in range(4):
            self.answer()
        self.answer(password=PASSWORD)

        self.lock()

    def test_a_lockout_ends_fifteen_minutes_after_the_fifth_failure(self):
        for _ in range(4):
            self.answer()
        self.clock.shift(600)
        with self.assertLogs("taxprotest.admin_login", "WARNING") as logs:
            self.answer()
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("keeper", logs.output[0])

        self.clock.shift(899)
        self.assertEqual(self.answer(password=PASSWORD), LOCKED)
        self.clock.shift(1)
        # And it starts from zero, with five attempts more.
        self.lock()

    def test_attempts_during_a_lockout_do_not_make_it_longer(self):
        self.lock()
        for _ in range(14):
            self.clock.shift(60)
            self.assertEqual(self.answer(), LOCKED)

        self.clock.shift(60)
        self.assertEqual(self.answer(password=PASSWORD), "in")

    def test_five_failures_within_any_fifteen_minutes_lock(self):
        """Not only within minutes counted from the first failure."""
        self.answer()
        self.clock.shift(840)
        for _ in range(3):
            self.assertEqual(self.answer(), WRONG)
        self.clock.shift(60)  # The first failure is now fifteen minutes old.
        self.assertEqual([self.answer(), self.answer()], [WRONG, WRONG])
        self.assertEqual(self.answer(), LOCKED)

    def test_failures_further_apart_never_lock(self):
        for _ in range(12):
            self.assertEqual(self.answer(), WRONG)
            self.clock.shift(226)

    def test_the_page_does_not_tell_whether_the_username_exists(self):
        answers = {
            username: [self.answer(username) for _ in range(7)] for username in ("keeper", "nobody")
        }
        # The right password of a user who may not enter the admin gives the same answers too.
        answers["visitor"] = [self.answer("visitor", PASSWORD) for _ in range(7)]

        for username, given in answers.items():
            with self.subTest(username=username):
                self.assertEqual(given, [WRONG] * 5 + [LOCKED] * 2)

    def test_another_username_and_another_address_are_not_locked(self):
        self.lock()

        self.assertEqual(self.answer("nobody"), WRONG)
        self.assertEqual(self.answer(password=PASSWORD, REMOTE_ADDR="203.0.113.9"), "in")
        # That login cleared its own failures only.
        self.assertEqual(self.answer(password=PASSWORD), LOCKED)

    @override_settings(TRUST_X_REAL_IP=True)
    def test_behind_the_proxy_each_visitor_has_a_lockout_of_its_own(self):
        self.lock(HTTP_X_REAL_IP="203.0.113.7")

        self.assertEqual(self.answer(password=PASSWORD, HTTP_X_REAL_IP="203.0.113.8"), "in")
        self.assertEqual(self.answer(password=PASSWORD, HTTP_X_REAL_IP="203.0.113.7"), LOCKED)

    def test_forged_headers_do_not_get_round_a_lockout(self):
        for trusted in (False, True):
            with self.subTest(trusted=trusted), override_settings(TRUST_X_REAL_IP=trusted):
                cache.clear()
                # Production's proxy replaces X-Real-IP, so only the other one can be forged there.
                forged = {} if trusted else {"HTTP_X_REAL_IP": "198.51.100.1"}
                self.lock()
                self.assertEqual(self.answer(HTTP_X_FORWARDED_FOR="198.51.100.1", **forged), LOCKED)

    def test_odd_and_long_usernames_are_counted_too(self):
        # Django's form limits the length in the browser only.
        for username in (
            "o'brien \t x\x7f\n:*",
            "Ünïcødé 名前 \U0001f511",
            "٣" * 150,
            "x" * 100_000,
        ):
            # A key that is too long or holds a control character gives a CacheKeyWarning.
            with self.subTest(username=username[:20]), warnings.catch_warnings():
                warnings.simplefilter("error")
                self.lock(username)

    def test_a_username_that_the_form_refuses_checks_no_password_and_is_not_counted(self):
        with patch("django.contrib.auth.forms.authenticate") as authenticate:
            for username in ("a\0b", "", "   "):
                with self.subTest(username=username):
                    self.assertNotIn(LOCKED, [self.answer(username) for _ in range(7)])
        authenticate.assert_not_called()

    def test_an_attempt_without_a_password_is_no_failure_and_clears_none(self):
        for _ in range(7):
            self.assertNotEqual(self.answer(password=""), LOCKED)

        for _ in range(4):
            self.assertEqual(self.answer(), WRONG)
        self.answer(password="")
        self.assertEqual([self.answer(), self.answer()], [WRONG, LOCKED])

    def test_an_attempt_that_the_database_did_not_answer_is_no_failure(self):
        with patch("django.contrib.auth.forms.authenticate", side_effect=OperationalError):
            for _ in range(7):
                with self.assertRaises(OperationalError):
                    self.answer()

        self.assertEqual(self.answer(password=PASSWORD), "in")

    def test_attempts_at_the_same_time_count_before_their_passwords_are_checked(self):
        """Otherwise every worker could check one more password after the fifth."""
        together = [LoginAttempt("203.0.113.7", "keeper") for _ in range(6)]

        self.assertEqual([attempt.is_refused() for attempt in together], [False] * 5 + [True])
        # Each of them still fails after the lockout that the first one began.
        for attempt in together[:5]:
            attempt.failed()
        self.assertTrue(LoginAttempt("203.0.113.7", "keeper").is_refused())

    def test_a_login_that_was_on_its_way_when_the_lockout_began_ends_it(self):
        *wrong, right = [LoginAttempt("203.0.113.7", "keeper") for _ in range(5)]
        self.assertEqual([attempt.is_refused() for attempt in (*wrong, right)], [False] * 5)
        for attempt in wrong:
            attempt.failed()

        right.succeeded()

        self.assertFalse(LoginAttempt("203.0.113.7", "keeper").is_refused())

    @override_settings(ADMIN_LOGIN_LOCKOUT_MINUTES=1)
    def test_a_lockout_shorter_than_the_time_of_the_failures_ends_on_time(self):
        self.lock()
        self.clock.shift(60)

        self.assertEqual(self.answer(password=PASSWORD), "in")

    def test_everything_stored_expires(self):
        with (
            patch.object(cache, "add", wraps=cache.add) as add,
            patch.object(cache, "set", wraps=cache.set) as set_,
        ):
            self.lock()

        self.assertEqual({call.kwargs["timeout"] for call in add.call_args_list}, {900})
        self.assertEqual([call.kwargs["timeout"] for call in set_.call_args_list], [900])

    @override_settings(
        ADMIN_LOGIN_FAILURES=2, ADMIN_LOGIN_FAILURE_MINUTES=1, ADMIN_LOGIN_LOCKOUT_MINUTES=3
    )
    def test_the_policy_can_be_changed(self):
        self.answer()
        self.clock.shift(60)
        self.assertEqual([self.answer(), self.answer(), self.answer()], [WRONG, WRONG, LOCKED])
        self.clock.shift(179)
        self.assertEqual(self.answer(), LOCKED)
        self.clock.shift(1)
        self.assertEqual(self.answer(password=PASSWORD), "in")

    def test_zero_failures_switch_the_lockout_off(self):
        with override_settings(ADMIN_LOGIN_FAILURES=0):
            self.assertEqual([self.answer() for _ in range(8)], [WRONG] * 8)
            self.assertEqual(self.answer(password=PASSWORD), "in")

    def test_without_redis_the_right_password_logs_in_and_the_log_has_a_warning(self):
        self.enterContext(override_settings(CACHES=DEAD_REDIS))
        with self.assertLogs("taxprotest.request_limits", "WARNING") as logs:
            self.assertEqual([self.answer() for _ in range(7)], [WRONG] * 7)
            self.assertEqual(self.answer(password=PASSWORD), "in")

        self.assertEqual(len(logs.output), 1)
