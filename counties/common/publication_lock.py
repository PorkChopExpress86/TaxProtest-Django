"""Shared responses and table exchanges exclude each other (ADR-0025).

A snapshot does not isolate an exchanged table, so each shared response holds the
publication lock shared for its whole response, and an exchange takes it exclusively
together with the table locks it needs.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import cast

from django.db import DatabaseError, OperationalError, connection, transaction

# How long one try of an exchange waits for shared responses and other readers.
EXCHANGE_LOCK_TIMEOUT = "5s"
# Seconds between two tries, and the seconds after which a failed try is the last one.
EXCHANGE_LOCK_PAUSE = 5
EXCHANGE_LOCK_LIMIT = 120
# A two-key advisory lock, apart from the one-key county writer locks; its family key
# spells "TPRD", for TaxProtest published read.
_PUBLISHED_READ_LOCK = (0x54505244, 0)
_LOCK_NOT_AVAILABLE = "55P03"
_SNAPSHOT_YEAR_CACHE: ContextVar[dict[str, int | None] | None] = ContextVar(
    "published_snapshot_year_cache", default=None
)
_MISSING = object()


@contextmanager
def snapshot_read_cache() -> Iterator[None]:
    """Memoize snapshot-scoped reads for one consistent_published_read block."""
    token = _SNAPSHOT_YEAR_CACHE.set({})
    try:
        yield
    finally:
        _SNAPSHOT_YEAR_CACHE.reset(token)


def cached_published_year(county: str, loader: Callable[[], int | None]) -> int | None:
    """Return a county's published year, cached within the active snapshot if any."""
    cache = _SNAPSHOT_YEAR_CACHE.get()
    if cache is None:
        return loader()
    cached = cache.get(county, _MISSING)
    if cached is not _MISSING:
        return cast("int | None", cached)
    value = loader()
    cache[county] = value
    return value


@contextmanager
def published_read() -> Iterator[None]:
    """Keep publication from exchanging tables while one shared response reads them.

    Taken before the response's transaction begins, so its snapshot is never older
    than an exchange that committed while it waited.
    """
    if connection.vendor != "postgresql":
        yield
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock_shared(%s, %s)", _PUBLISHED_READ_LOCK)
    try:
        yield
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock_shared(%s, %s)", _PUBLISHED_READ_LOCK)
        except DatabaseError:
            pass  # a lost connection released the lock with its session


def lock_for_exchange(cursor, tables: Sequence[str]) -> None:
    """Hold the publication lock and ``tables`` exclusively until the transaction ends.

    Waits a bounded time for shared responses and other readers to finish, and raises
    without changing anything when they outlast every try.

    New responses wait behind a try, and all start when it fails. The pause gives them a
    head start, so that they can end during the next try. A try that began together with
    them would fail as well.
    """
    cursor.execute("SHOW lock_timeout")
    previous = cursor.fetchone()[0]
    cursor.execute("SELECT set_config('lock_timeout', %s, true)", [EXCHANGE_LOCK_TIMEOUT])
    deadline = time.monotonic() + EXCHANGE_LOCK_LIMIT
    while True:
        try:
            with transaction.atomic():
                cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", _PUBLISHED_READ_LOCK)
                cursor.execute(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE")
            break
        except OperationalError as exc:
            if getattr(exc.__cause__, "pgcode", None) != _LOCK_NOT_AVAILABLE:
                raise
            if time.monotonic() >= deadline:
                raise OperationalError(
                    "Publication could not lock the published tables within "
                    f"{EXCHANGE_LOCK_LIMIT} seconds; retry once shared reads finish"
                ) from exc
        # The failed try's savepoint is rolled back, which released every lock it took.
        time.sleep(EXCHANGE_LOCK_PAUSE)
    # The rest of the publication transaction keeps its usual lock waits.
    cursor.execute("SELECT set_config('lock_timeout', %s, true)", [previous])
