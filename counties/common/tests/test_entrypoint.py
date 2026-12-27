"""``web`` starts its server also when the automatic Harris import before it fails (#456),
or when the baked files cannot be synced or their stamp cannot be written (#460).
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

ENTRYPOINT = Path(__file__).resolve().parents[3] / "scripts" / "entrypoint.sh"
WARNING = "WARNING: the automatic Harris import failed"
NOT_SYNCED = "WARNING: Could not sync baked downloads"
CHECK = "python manage.py check_and_import_data"
BAKED_IMPORT = "python manage.py import_all_data --skip-download --skip-contract-validation"
#: An import that failed, and one that was killed, as by a machine that ran out of memory.
FAILURES = (1, 137)


class WebStartTests(SimpleTestCase):
    """The real script, with stand-ins for ``python`` and ``gunicorn`` that name themselves."""

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.programs, self.baked, self.downloads = (
            folder / name for name in ("programs", "baked", "downloads")
        )
        for directory in (self.programs, self.baked, self.downloads):
            directory.mkdir()
        self.program(
            "python", 'echo "python $*"\nif [ "$2" = "$FAILING" ]; then exit "$EXIT_CODE"; fi'
        )
        self.program("gunicorn", 'echo "gunicorn $1"')

    def program(self, name: str, script: str) -> None:
        path = self.programs / name
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    def start(
        self, failing: str = "", exit_code: int = 1, skip_data_download: str = "0"
    ) -> subprocess.CompletedProcess[str]:
        """Start ``web`` while the management command ``failing`` ends with ``exit_code``."""
        return subprocess.run(
            [ENTRYPOINT],
            env={
                **os.environ,
                "PATH": f"{self.programs}:{os.environ['PATH']}",
                "HCAD_BAKED_DIR": str(self.baked),
                "HCAD_DOWNLOAD_DIR": str(self.downloads),
                "SKIP_DATA_DOWNLOAD": skip_data_download,
                "FAILING": failing,
                "EXIT_CODE": str(exit_code),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    def bake(self, stamp: str = "build-2") -> None:
        (self.baked / ".build_stamp").write_text(f"{stamp}\n")
        (self.baked / "Real_acct_owner.zip").write_text("homes")

    def synced_stamp(self) -> str | None:
        stamp = self.downloads / ".synced_stamp"
        return stamp.read_text().strip() if stamp.exists() else None

    def assert_served(self, ran: subprocess.CompletedProcess[str], *, after: str) -> None:
        """The server is the last program to start, after the import ``after`` ran once."""
        programs = [
            line for line in ran.stdout.splitlines() if line.startswith(("python ", "gunicorn "))
        ]
        self.assertEqual(programs[-2:], [after, "gunicorn taxprotest.wsgi:application"], ran)
        self.assertEqual(programs.count(after), 1)
        self.assertEqual(ran.returncode, 0)

    def assert_fails_and_serves(self, command: str, *, after: str, **start: str) -> None:
        for exit_code in FAILURES:
            with self.subTest(exit_code=exit_code):
                ran = self.start(command, exit_code, **start)

                self.assert_served(ran, after=after)
                self.assertEqual(ran.stdout.count(WARNING), 1)
                self.assertIn(f"(exit code {exit_code})", ran.stdout)

    def test_a_failed_import_starts_the_server_and_warns(self):
        self.assert_fails_and_serves("check_and_import_data", after=CHECK)

    def test_a_failed_import_starts_the_server_when_downloads_are_skipped(self):
        self.bake()

        self.assert_fails_and_serves("check_and_import_data", after=CHECK, skip_data_download="1")

    def test_a_failed_import_starts_the_server_when_the_baked_files_cannot_be_copied(self):
        self.bake()
        (self.downloads / "Real_acct_owner.zip").mkdir()

        self.assert_fails_and_serves("check_and_import_data", after=CHECK)

        self.assertIsNone(self.synced_stamp())

    def test_a_failed_import_of_baked_files_starts_the_server_and_is_tried_at_the_next_start(self):
        self.bake()

        self.assert_fails_and_serves("import_all_data", after=BAKED_IMPORT)

        self.assertIsNone(self.synced_stamp())

    def test_a_download_folder_that_cannot_be_made_starts_the_server(self):
        self.bake()
        file = self.downloads / "file"
        file.write_text("not a folder")
        self.downloads = file / "downloads"

        ran = self.start()

        self.assert_served(ran, after=CHECK)
        self.assertEqual(ran.stdout.count(NOT_SYNCED), 1)
        self.assertNotIn(WARNING, ran.stdout)
        self.assertNotIn(BAKED_IMPORT, ran.stdout)
        self.assert_fails_and_serves("check_and_import_data", after=CHECK)

    def test_a_stamp_that_cannot_be_written_starts_the_server_and_says_it_imports_again(self):
        self.bake()
        stamp = self.downloads / ".synced_stamp"
        stamp.mkdir()

        for start in ("first", "next"):
            with self.subTest(start):
                ran = self.start()

                self.assert_served(ran, after=BAKED_IMPORT)
                self.assertIn(
                    f"WARNING: The import worked, but its stamp could not be written to {stamp}.",
                    ran.stdout,
                )
                self.assertIn("WARNING: The next start of web will import again", ran.stdout)
                self.assertNotIn(WARNING, ran.stdout)

    def test_an_import_of_baked_files_that_works_is_not_repeated(self):
        self.bake()

        first = self.start()

        self.assert_served(first, after=BAKED_IMPORT)
        self.assertNotIn(WARNING, first.stdout)
        self.assertEqual(self.synced_stamp(), "build-2")
        self.assert_served(self.start(), after=CHECK)

    def test_an_import_that_works_prints_no_warning(self):
        ran = self.start()

        self.assert_served(ran, after=CHECK)
        self.assertNotIn(WARNING, ran.stdout)

    def test_a_failed_migration_ends_the_start(self):
        ran = self.start("migrate_in_turn")

        self.assertEqual(ran.returncode, 1)
        self.assertEqual(ran.stdout.splitlines()[-1], "python manage.py migrate_in_turn")
