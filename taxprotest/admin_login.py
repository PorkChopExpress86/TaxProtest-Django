"""The admin's login form, which refuses a username from one address after failed attempts."""

from __future__ import annotations

import logging
from hashlib import sha256

from django.conf import settings
from django.contrib.admin.forms import AdminAuthenticationForm
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_variables

from taxprotest.request_limits import ask_cache, client_address

logger = logging.getLogger(__name__)


class LoginAttempt:
    """One attempt to log in, for a username that may not exist, from one address.

    The attempts that count are numbered places in the cache, and each place is free again
    ``ADMIN_LOGIN_FAILURE_MINUTES`` after it was taken. An attempt takes one before its password is
    checked. So attempts at the same time, in any worker, check no more passwords than there are
    places.
    """

    def __init__(self, address: str, username: str) -> None:
        # Hashed, because a username can be long and hold any character. That also keeps a password
        # out of Redis that somebody typed in the wrong field.
        name = sha256(f"{address} {username}".encode(errors="backslashreplace")).hexdigest()
        self._address = address
        self._lock = f"admin-login:{name}:locked"
        self._places = [
            f"admin-login:{name}:{number}" for number in range(settings.ADMIN_LOGIN_FAILURES)
        ]
        self._taken: str | None = None

    def is_refused(self) -> bool:
        """Take a place, and say whether the password must not be checked."""
        minutes = settings.ADMIN_LOGIN_FAILURE_MINUTES
        self._taken = next(
            (place for place in self._places if cache.add(place, 1, timeout=minutes * 60)), None
        )
        if self._taken is None:
            return True
        # Read after a place was taken: failed() sets it before it frees the places.
        if cache.get(self._lock):
            self.withdraw()
            return True
        return False

    def failed(self) -> None:
        """Keep the place, and begin the lockout when it was the last one."""
        if len(cache.get_many(self._places)) < len(self._places):
            return
        minutes = settings.ADMIN_LOGIN_LOCKOUT_MINUTES
        cache.set(self._lock, 1, timeout=minutes * 60)
        cache.delete_many(self._places)
        logger.warning(
            "The admin login refuses a username from %s for %s minutes, after %s failed attempts",
            self._address,
            minutes,
            len(self._places),
        )

    def succeeded(self) -> None:
        cache.delete_many([self._lock, *self._places])

    def withdraw(self) -> None:
        """Free the place of an attempt that checked no password."""
        if self._taken is not None:
            cache.delete(self._taken)


class AdminLoginForm(AdminAuthenticationForm):
    error_messages = {
        **AdminAuthenticationForm.error_messages,
        "locked": _("Too many failed login attempts. Try again later."),
    }

    @sensitive_variables()
    def clean(self):
        username = self.cleaned_data.get("username")
        # Without one of the two, Django checks no password.
        if (
            username is None
            or not self.cleaned_data.get("password")
            or settings.ADMIN_LOGIN_FAILURES <= 0
        ):
            return super().clean()

        attempt = LoginAttempt(client_address(self.request), username)
        if ask_cache(attempt.is_refused, otherwise=False):
            raise ValidationError(self.error_messages["locked"], code="locked")
        try:
            cleaned_data = super().clean()
        except ValidationError:
            ask_cache(attempt.failed, otherwise=None)
            raise
        except Exception:
            # The database did not answer, for example.
            ask_cache(attempt.withdraw, otherwise=None)
            raise
        ask_cache(attempt.succeeded, otherwise=None)
        return cleaned_data
