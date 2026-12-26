"""``migrate_in_turn`` runs the migrations while no other container runs them (#445)."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import closing
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import psycopg2
from django.core import checks
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.db import DatabaseError, OperationalError, connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from counties.common.import_writers import _OPERATION_LOCK_FAMILY
from counties.common.management.commands.migrate_in_turn import MIGRATION_LOCK
from counties.common.publication_lock import _PUBLISHED_READ_LOCK

ROOT = Path(__file__).resolve().parents[3]
SLEEP = "counties.common.management.commands.migrate_in_turn.sleep"
WAITING = "Another container is running the migrations. Waiting for it to finish"


@override_settings(
    MIGRATION_MODULES={"counties_common": "counties.common.tests.pending_migrations"}
)
class MigrateInTurnTests(TransactionTestCase):
    """One migration is pending. It adds 1 to ``total``, so a second run of it would show."""

    def setUp(self):
        self.enterContext(closing(connection))  # the next test has a session without the limit
        self.addCleanup(self.remove_migration)
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE migrate_in_turn_test AS SELECT 0 AS total")
            # The two limits turn sessions that wait for each other into a failure.
            cursor.execute("SET lock_timeout = '10s'")
        # Another container's session.
        other = psycopg2.connect(
            **connection.get_connection_params(), options="-c statement_timeout=10s"
        )
        other.autocommit = True
        self.other = self.enterContext(closing(other)).cursor()

    def remove_migration(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS migrate_in_turn_test")
            cursor.execute("DELETE FROM django_migrations WHERE app = 'counties_common'")

    def ask(self, sql: str, params: tuple[int, ...] = ()) -> int:
        """The one value that ``sql`` gives in the other session."""
        self.other.execute(sql, params)
        return self.other.fetchone()[0]

    def applied(self) -> tuple[int, int]:
        """How often the migration was applied, and how often it is recorded."""
        return (
            self.ask("SELECT total FROM migrate_in_turn_test"),
            self.ask("SELECT count(*) FROM django_migrations WHERE app = 'counties_common'"),
        )

    def take_lock(self) -> bool:
        return bool(self.ask("SELECT pg_try_advisory_lock(%s, %s)", MIGRATION_LOCK))

    def migrate(self, while_waiting: Callable[[int], None] | None = None) -> list[int]:
        """Run the command, and call ``while_waiting`` in place of each wait. Returns the waits."""
        waits: list[int] = []

        def wait(seconds: int) -> None:
            waits.append(seconds)
            self.assertFalse(connection.in_atomic_block)
            if while_waiting is None:
                self.fail("The command waits for a lock that is free")
            while_waiting(len(waits))

        self.output = StringIO()
        with patch(SLEEP, wait):
            call_command("migrate_in_turn", stdout=self.output)
        return waits

    def test_a_free_lock_is_held_while_the_migrations_run_and_no_longer(self):
        held: list[bool] = []

        def look(execute, sql, params, many, context):
            if "migrate_in_turn_test" in sql:
                held.append(not self.take_lock())
            return execute(sql, params, many, context)

        with connection.execute_wrapper(look):
            self.migrate()

        self.assertEqual(held, [True])
        self.assertEqual(self.applied(), (1, 1))
        self.assertNotIn(WAITING, self.output.getvalue())
        self.assertIn("Applying counties_common.0001_add_one... OK\n", self.output.getvalue())
        self.assertTrue(self.take_lock())

    def test_nothing_is_applied_until_another_session_frees_the_lock(self):
        self.assertTrue(self.take_lock())

        def while_waiting(nth: int) -> None:
            self.assertEqual(self.applied(), (0, 0))
            self.assertEqual(self.output.getvalue().count(WAITING), 1)
            if nth == 3:
                self.ask("SELECT pg_advisory_unlock(%s, %s)", MIGRATION_LOCK)

        self.assertEqual(self.migrate(while_waiting), [1, 1, 1])

        self.assertEqual(self.applied(), (1, 1))

    def test_migrations_that_the_other_session_applied_are_not_applied_again(self):
        self.assertTrue(self.take_lock())

        def while_waiting(nth: int) -> None:
            self.other.execute("UPDATE migrate_in_turn_test SET total = total + 1")
            self.other.execute(
                "INSERT INTO django_migrations (app, name, applied) "
                "VALUES ('counties_common', '0001_add_one', now())"
            )
            self.ask("SELECT pg_advisory_unlock(%s, %s)", MIGRATION_LOCK)

        self.assertEqual(self.migrate(while_waiting), [1])

        self.assertEqual(self.applied(), (1, 1))

    def test_a_waiting_command_does_not_hold_up_an_index_that_is_built_concurrently(self):
        """Such a build waits for the queries that are open, and would wait for the command's."""
        self.assertTrue(self.take_lock())

        def while_waiting(nth: int) -> None:
            self.other.execute(
                "CREATE INDEX CONCURRENTLY migrate_in_turn_index ON migrate_in_turn_test (total)"
            )
            self.ask("SELECT pg_advisory_unlock(%s, %s)", MIGRATION_LOCK)

        self.assertEqual(self.migrate(while_waiting), [1])

    def test_a_migration_that_fails_fails_the_command_and_frees_the_lock(self):
        self.other.execute("DROP TABLE migrate_in_turn_test")

        with self.assertRaisesMessage(DatabaseError, "migrate_in_turn_test"):
            self.migrate()

        self.assertTrue(self.take_lock())

    def test_a_session_that_is_lost_does_not_hide_the_error_of_the_migration(self):
        """Outside a transaction, Django keeps the dead connection, so freeing the lock fails."""

        def lose_session(execute, sql, params, many, context):
            if "django_migrations" in sql and not connection.in_atomic_block:
                pid = connection.connection.info.backend_pid
                self.ask("SELECT pg_terminate_backend(%s, 10000)::int", (pid,))
            return execute(sql, params, many, context)

        with (
            closing(connection),
            self.assertRaises(OperationalError),
            connection.execute_wrapper(lose_session),
        ):
            self.migrate()

        self.assertTrue(self.take_lock())

    def test_the_system_checks_run_first_as_they_do_for_migrate(self):
        def broken(app_configs, **kwargs):
            return [checks.Error("A broken setting")]

        checks.register(broken)
        self.addCleanup(checks.registry.registry.registered_checks.discard, broken)

        with self.assertRaisesMessage(SystemCheckError, "A broken setting"):
            self.migrate()

        self.assertEqual(self.applied(), (0, 0))
        self.assertTrue(self.take_lock())


class MigrationLockTests(SimpleTestCase):
    def test_the_lock_is_not_that_of_an_import_or_a_page(self):
        self.assertNotIn(MIGRATION_LOCK[0], (_OPERATION_LOCK_FAMILY, _PUBLISHED_READ_LOCK[0]))


class EntrypointTests(SimpleTestCase):
    def test_a_container_runs_the_migrations_only_in_turn(self):
        """``migrate`` of its own could run beside another container's."""
        with tempfile.TemporaryDirectory() as folder:
            python = Path(folder, "python")
            python.write_text('#!/bin/sh\necho "python $*"\n')
            python.chmod(0o755)
            ran = subprocess.run(
                [ROOT / "scripts" / "entrypoint.sh", "echo", "the service"],
                env={**os.environ, "PATH": f"{folder}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                check=True,
            )

        self.assertEqual(
            ran.stdout.splitlines()[-2:], ["python manage.py migrate_in_turn", "the service"]
        )
        self.assertNotIn("manage.py migrate ", ran.stdout)
