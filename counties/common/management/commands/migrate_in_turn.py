"""Run the migrations while no other container does.

``scripts/entrypoint.sh`` runs this as each container starts. Django's own ``migrate`` takes no
lock, so containers that start together can each apply the same migration (#445).
"""

from collections.abc import Iterator
from contextlib import contextmanager
from time import sleep

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import Error, connection

# A two-key advisory lock, apart from the one-key county writer locks; its family key spells
# "TPMG", for TaxProtest migrations.
MIGRATION_LOCK = (0x54504D47, 0)


class Command(BaseCommand):
    help = "Run migrate --noinput once no other container is running it."
    # ``migrate`` runs them itself.
    requires_system_checks = []

    def handle(self, *args, **options):
        with self._turn():
            call_command(
                "migrate",
                interactive=False,
                skip_checks=False,  # ``call_command`` skips them otherwise
                verbosity=options["verbosity"],
                # Not this command's own wrappers, which would end the line after "Applying ...".
                stdout=options.get("stdout"),
                stderr=options.get("stderr"),
            )

    @contextmanager
    def _turn(self) -> Iterator[None]:
        """Hold the migration lock. It ends with the session, so a killed container frees it."""
        if connection.vendor != "postgresql":
            yield
            return
        self._wait_for_lock()
        try:
            yield
        finally:
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s, %s)", MIGRATION_LOCK)
            except Error:
                pass  # a lost session freed the lock, and must not hide the migration's error

    def _wait_for_lock(self) -> None:
        """Ask once a second, however long it takes.

        A wait inside ``pg_advisory_lock`` would be an open query. ``CREATE INDEX CONCURRENTLY`` in
        the running migration waits for those, so the two would deadlock.
        """
        waiting = False
        while True:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", MIGRATION_LOCK)
                if cursor.fetchone()[0]:
                    return
            if not waiting:
                self.stdout.write(
                    "Another container is running the migrations. Waiting for it to finish..."
                )
                waiting = True
            sleep(1)
