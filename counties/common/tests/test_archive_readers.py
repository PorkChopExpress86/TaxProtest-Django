"""What ``open_archive`` of Brazos and of Brazoria does with a damaged or unusual zip (#738).

The Harris readers are tested in ``counties/harris/etl_pipeline/tests``.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from django.core.management import CommandError
from django.test import SimpleTestCase

from counties.brazoria import portal as brazoria
from counties.brazos import portal as brazos
from counties.common.tests.member_places import (
    MEMBERS,
    MISPLACED,
    good_archives,
    misplaced_archives,
    write_zip,
)

READERS = {"brazos": brazos.open_archive, "brazoria": brazoria.open_archive}


class OpenArchiveTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_a_member_that_starts_where_none_can_is_refused_on_opening(self):
        for archive in misplaced_archives(self.folder):
            for county, open_archive in READERS.items():
                with self.subTest(archive.name, county=county):
                    with self.assertRaises(CommandError) as raised, open_archive(archive):
                        self.fail("The zip was opened.")
                    self.assertEqual(
                        str(raised.exception),
                        f"Archive is not a valid zip: {archive} ({MISPLACED})",
                    )

    def test_a_good_zip_with_unusual_places_is_read(self):
        for archive in good_archives(self.folder):
            for county, open_archive in READERS.items():
                with self.subTest(archive.name, county=county), open_archive(archive) as contents:
                    self.assertEqual(
                        {name: contents.read(name) for name in contents.namelist()}, MEMBERS
                    )

    def test_a_programming_error_of_the_caller_passes_through(self):
        """ADR-0002: these are also what ``zipfile`` raises for a place that is out of range."""
        archive = write_zip(self.folder / "good.zip")
        for county, open_archive in READERS.items():
            for error in (ValueError("a defect"), OverflowError("a defect")):
                with self.subTest(county, error=error):
                    with self.assertRaises(type(error)) as raised, open_archive(archive):
                        raise error
                    self.assertIs(raised.exception, error)
