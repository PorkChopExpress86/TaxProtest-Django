"""A file of building facts that is gone when an import reads it stops the import (#545).

Both files are in the zip that HCAD's site serves and disappear after the import listed them.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import hcad_fast

from counties.harris.models import BuildingDetail
from counties.harris.tests.hcad_imports import AREAS, DefaultImportYearTestCase


class DisappearingBuildingFactsTests(DefaultImportYearTestCase):
    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.post_year(2027)

    def assert_refused_without(self, name: str) -> str:
        """Import while ``name`` disappears just before it is read; return the one stored error."""
        read = hcad_fast.load_fixtures_file

        def read_after_the_file_is_gone(path: str, *conditions: str) -> hcad_fast.FixturesTable:
            (gone,) = [Path(file) for file in (path, *conditions) if Path(file).name == name]
            gone.unlink()
            return read(path, *conditions)

        with patch.object(hcad_fast, "load_fixtures_file", read_after_the_file_is_gone):
            result = self.run_import("full", 2027)

        self.assertFalse(result.wrote_data)
        operation = self.last_operation()
        self.assertEqual(operation.status, "failed")
        validation = operation.evidence["validation"]
        self.assertFalse(validation["valid"])
        self.assertNotIn("load", operation.evidence["result"]["stages"])
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2026])
        (error,) = validation["errors"]
        self.assertEqual(operation.errors, [error])
        return error

    def test_a_fixtures_file_that_disappears_is_named(self):
        self.assertRegex(
            self.assert_refused_without("fixtures.txt"),
            r"^Real Building Land: fixtures\.txt not loaded: No such file",
        )

    def test_a_file_of_conditions_that_disappears_is_named(self):
        self.assertRegex(
            self.assert_refused_without("structural_elem1.txt"),
            r"^Real Building Land: fixtures\.txt not loaded: /.*/structural_elem1\.txt: No such",
        )
