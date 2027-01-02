"""Limits on how often one visitor can ask for a page, counted in Redis for all web workers.

``limit_requests`` refuses a visitor's requests above the limit of their kind, and
``taxprotest.admin_login`` refuses an admin login after failed ones. Both take the visitor from
``client_address`` and ask Redis through ``ask_cache``, which lets the request through when Redis
does not answer.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from functools import wraps
from ipaddress import IPv6Address, ip_address, ip_network
from typing import TypeVar

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

_Answer = TypeVar("_Answer")

#: How long a worker leaves Redis alone after a fault. The timeouts in ``CACHES`` do not cover the
#: lookup of the name ``redis``, which can take about 4 seconds while that container is stopped.
SECONDS_WITHOUT_REDIS = 30
_ask_again_at = 0.0


def client_address(request) -> str:
    """The address that tells visitors apart, for a limit. It is always short and plain text.

    ``X-Real-IP`` counts only when ``TRUST_X_REAL_IP`` says that a proxy in front replaces it.
    ``X-Forwarded-For`` never does: a proxy adds to it, so its first address can be forged.
    An IPv6 address stands for its /64 network, because one home can use every address in it.
    """
    sent = [request.META.get("REMOTE_ADDR", "")]
    if settings.TRUST_X_REAL_IP:
        sent.insert(0, request.META.get("HTTP_X_REAL_IP", ""))
    for text in sent:
        try:
            address = ip_address(text.strip())
        except ValueError:
            continue
        if not isinstance(address, IPv6Address):
            return str(address)
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ip_network((int(address), 64), strict=False))
    return "unknown"


def ask_cache(question: Callable[[], _Answer], *, otherwise: _Answer) -> _Answer:
    """What ``question`` learns from the cache, or ``otherwise`` when Redis does not answer.

    A fault of Redis must not take the site or the admin login down, so it only logs a warning, and
    this worker then asks nothing for a while: not every request may wait for a dead Redis.
    A ``ValueError`` is a fault too: an address in ``CACHE_URL`` that cannot be read, or a counter
    that somebody deleted while it was counted.
    """
    global _ask_again_at
    if time.monotonic() < _ask_again_at:
        return otherwise
    try:
        return question()
    except (RedisError, ValueError) as error:
        _ask_again_at = time.monotonic() + SECONDS_WITHOUT_REDIS
        logger.warning(
            "Redis does not answer, so this worker limits no request or login for %s seconds: %s",
            SECONDS_WITHOUT_REDIS,
            error,
        )
        return otherwise


def limit_requests(kind: str):
    """Answer 429 to a visitor's requests above ``REQUESTS_PER_MINUTE[kind]``; 0 is no limit.

    A minute is one of the clock, so it starts for all visitors at once.
    """

    def decorate(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            limit = settings.REQUESTS_PER_MINUTE[kind]
            if limit <= 0:
                return view(request, *args, **kwargs)
            minute, second = divmod(int(time.time()), 60)
            # With the minute in its name, a counter cannot expire while it is still counted, which
            # would leave one that never expires.
            counter = f"requests:{kind}:{client_address(request)}:{minute}"
            if ask_cache(lambda: _count(counter), otherwise=0) <= limit:
                return view(request, *args, **kwargs)
            return HttpResponse(
                "Too many requests. Try again in a minute.",
                status=429,
                content_type="text/plain; charset=utf-8",
                headers={"Retry-After": str(60 - second)},
            )

        return wrapped

    return decorate


def _count(counter: str) -> int:
    """Count one more, and give the sum. Redis does each step at once for all workers."""
    if cache.add(counter, 1, timeout=120):
        return 1
    return cache.incr(counter)
