"""End an import's own database session for real, as a database that stops does."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
from typing import Any

import psycopg2
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse

from counties.common.import_audit import audited_operation
from counties.common.import_writers import WriterConflict, writer_status
from counties.common.models import ImportOperation

WARNING = (
    "The import lost its database session, so the county writer stays reserved until an operator "
    "recovers it"
)
LOGGER = "counties.common.import_writers"

#: The first query after an import's last commit: whether its session still holds the writer.
LOCK_CHECK = "FROM pg_locks"


def _on_the_server(sql: str, params: list[Any] | None = None) -> list[tuple[Any, ...]]:
    """Run ``sql`` from another database of the test server, which no test here disturbs."""
    elsewhere = {**connection.get_connection_params(), "dbname": "postgres"}
    with closing(psycopg2.connect(**elsewhere)) as server:
        server.autocommit = True
        with server.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall() if cursor.description else []


def end_session() -> None:
    """End the session that this thread's connection uses, and no other."""
    ended = _on_the_server(
        # Waits until the session has ended, so no lock of it remains.
        "SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity "
        "WHERE pid = %s AND datname = %s",
        [connection.connection.info.backend_pid, connection.settings_dict["NAME"]],
    )
    assert ended == [(True,)], f"The session did not end: {ended}"


def allow_connections(allowed: bool) -> None:
    """Let the test database accept new sessions, or refuse them as one that restarts does."""
    name = connection.ops.quote_name(connection.settings_dict["NAME"])
    _on_the_server(f"ALTER DATABASE {name} ALLOW_CONNECTIONS {str(allowed).lower()}")


@contextmanager
def session_ends_before(query: str, *, nth: int = 1, refusing: bool = False) -> Iterator[None]:
    """End the session just before the ``nth`` query outside a transaction that has ``query``.

    With ``refusing``, the database also refuses new sessions until ``allow_connections(True)``.
    What follows the block has a session of its own, as another command has.
    """
    seen = 0

    def end_before(execute, sql, params, many, context):
        nonlocal seen
        if query in sql and not connection.in_atomic_block:
            seen += 1
            if seen == nth:
                if refusing:
                    allow_connections(False)
                end_session()
        return execute(sql, params, many, context)

    try:
        with closing(connection), connection.execute_wrapper(end_before):
            yield
    finally:
        if refusing:
            allow_connections(True)
    assert seen >= nth, f"No session ended: {query!r} ran {seen} times"


class LostSessionAssertions(TransactionTestCase):
    def assert_recovery_required(self, operation: ImportOperation) -> None:
        """The next import is refused, until the recovery in Django admin releases the writer.

        The recovery leaves the stored ending as it is.
        """
        county = operation.county
        self.assertEqual(writer_status(county), f"Recovery required: {operation.pk}")
        with (
            self.assertRaisesMessage(WriterConflict, "Recovery required"),
            audited_operation(county, "refused"),
        ):
            self.fail("The county writer is still reserved")
        refused = ImportOperation.objects.get(intent="refused")
        self.assertEqual((refused.status, refused.warnings), ("failed", []))
        refused.delete()

        self.recover_in_admin(operation)

    def recover_in_admin(self, operation: ImportOperation) -> None:
        ending = ("status", "finished_at", "warnings", "errors", "evidence")
        stored = ImportOperation.objects.values(*ending).get(pk=operation.pk)
        users = get_user_model().objects
        self.client.force_login(
            users.filter(username="recoverer").first() or users.create_superuser("recoverer")
        )

        response = self.client.post(
            reverse("admin:data_importoperation_recover_writer", args=[operation.pk]),
            {"reason": "The database session was lost"},
            follow=True,
        )

        self.assertContains(response, "Writer reservation safely released")
        self.assertEqual(writer_status(operation.county), "Available")
        self.assertEqual(ImportOperation.objects.values(*ending).get(pk=operation.pk), stored)

    def assert_ended(
        self,
        operation: ImportOperation,
        status: str,
        *,
        warnings: tuple[str, ...] = (WARNING,),
        errors: tuple[str, ...] = (),
    ) -> None:
        operation.refresh_from_db()
        self.assertEqual(
            (operation.status, operation.warnings, operation.errors),
            (status, list(warnings), list(errors)),
        )
        self.assertIsNotNone(operation.finished_at)
        self.assertNotIn("post_publication_failure", operation.evidence)
