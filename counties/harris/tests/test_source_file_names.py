"""What a Harris import makes of a source file whose name is not valid UTF-8 (#423).

PostgreSQL can store such a name neither in an import's evidence nor in its error. Cases run the
real commands against a fake HCAD site, with 2026 published first through a real full import.
"""

from __future__ import annotations

import os
from pathlib import Path

from counties.harris.etl_pipeline.tests.test_harris_import import extracted
from counties.harris.models import BuildingDetail
from counties.harris.tests.test_default_import_year import (
    AREAS,
    BUILDINGS,
    DefaultImportYearTestCase,
)

BUILDING_RUN = ("etl_pipeline", "run", "--scope", "building-only")
PARCELS_RUN = ("load_gis_data",)
#: A name in an old Windows encoding, and how an error writes it.
NAME, ESCAPED = os.fsdecode(b"caf\xe9.zip"), r"caf\xe9.zip"


class UndecodableNameTests(DefaultImportYearTestCase):
    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.published = self.last_operation()

    def put(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"by hand")
        return path

    def assert_refuses(self, message: str, *command: str) -> None:
        """The command raises ``message``, stores it as the import's end and publishes nothing."""
        BuildingDetail.objects.update(heat_area=1)
        with self.assertRaises(RuntimeError) as raised:
            self.call(*command)
        self.assertEqual(str(raised.exception), message)
        failed = self.last_operation()
        self.assertEqual((failed.status, failed.errors), ("failed", [message]))
        self.assertIsNotNone(failed.finished_at)
        self.assertEqual(BuildingDetail.objects.get().heat_area, 1)

        self.follow_the_advice()
        self.call(*BUILDING_RUN)

        self.assert_published(self.last_operation(), year=2026, area=AREAS[2026])
        failed.refresh_from_db()
        self.assertEqual((failed.status, failed.errors), ("failed", [message]))

    def follow_the_advice(self) -> None:
        self.placed.unlink()

    def test_a_file_in_the_download_folder(self):
        folder = self.root / "downloads"
        for command in (BUILDING_RUN, PARCELS_RUN):
            with self.subTest(command):
                self.placed = self.put(folder / NAME)
                self.assert_refuses(
                    f"The name of {folder}/{ESCAPED} is not valid UTF-8. "
                    "Rename or remove the file, then import again.",
                    *command,
                )

    def test_a_file_among_the_extracted_files(self):
        folder = extracted(self.root, BUILDINGS)
        for command in (BUILDING_RUN, PARCELS_RUN):
            with self.subTest(command):
                self.placed = self.put(folder / NAME)
                self.assert_refuses(
                    f"The name of {folder}/{ESCAPED} is not valid UTF-8. "
                    "Rename or remove the file, then import again.",
                    *command,
                )

    def test_a_folder_is_named_in_place_of_the_file_in_it(self):
        folder = self.root / "downloads"
        self.placed = self.put(folder / os.fsdecode(b"ann\xe9e") / "Parcels.zip")
        self.assert_refuses(
            rf"The name of {folder}/ann\xe9e is not valid UTF-8. "
            "Rename or remove the folder, then import again.",
            *BUILDING_RUN,
        )

    def test_a_renamed_file_no_longer_stops_an_import(self):
        self.placed = self.put(self.root / "downloads" / NAME)
        with self.assertRaisesMessage(RuntimeError, "is not valid UTF-8"):
            self.call(*BUILDING_RUN)

        self.placed.rename(self.root / "downloads" / "café.zip")
        self.call(*BUILDING_RUN)

        operation = self.last_operation()
        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assertIn("café.zip", operation.evidence["base_sources"][str(self.root / "downloads")])

    def test_an_unfinished_download_with_such_a_name_is_left_out(self):
        self.put(self.root / "downloads" / f"{NAME}.part")

        self.call(*BUILDING_RUN)

        self.assert_published(self.last_operation(), year=2026, area=AREAS[2026])

    def test_a_file_in_the_newest_kept_copy(self):
        copy = self.root / "downloads" / ".imports" / str(self.published.pk)
        self.put(copy / NAME)

        with self.assertRaisesMessage(
            RuntimeError, f"Retained source files changed or are unavailable: {self.published.pk}"
        ):
            self.call(*BUILDING_RUN)
        self.assertEqual(self.last_operation().status, "failed")

        recovery = self.recover(self.published)

        self.assertEqual((recovery.status, recovery.errors), ("prepared", []))
