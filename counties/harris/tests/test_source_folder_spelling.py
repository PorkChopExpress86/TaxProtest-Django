"""A Harris import finds the files that earlier ones kept under any path to their folder (#414).

In most cases an older building zip lies in the download folder and 2026 was published from newer
downloads. Then the source folders are moved, the settings name another path, or a link that an
import used is pointed at another folder. Building-only imports without a download follow.
"""

from __future__ import annotations

from pathlib import Path

from django.test import override_settings

from counties.harris.tests.test_default_import_year import (
    AREAS,
    DefaultImportYearTestCase,
    buildings_zip,
    parcels_zip,
)

FOLDERS = ("downloads", "extracted")


class SourceFolderSpellingTests(DefaultImportYearTestCase):
    def setUp(self):
        super().setUp()
        self.link = self.root / "link"
        self.link.symlink_to(self.root)

    def configure(self, parent: Path) -> None:
        """Name the source folders by their paths under ``parent``, until the test ends."""
        downloads, extracted = (str(parent / name) for name in FOLDERS)
        self.enterContext(
            override_settings(HCAD_DOWNLOAD_DIR=downloads, HCAD_EXTRACT_DIR=extracted)
        )

    def publish_over_an_older_zip(self) -> None:
        # Placed before 2026 is published: a zip placed later is the operator's choice.
        self.place("Real_building_land.zip", buildings_zip(2025))
        self.publish(2026)

    def move_to_another_disk(self) -> Path:
        """Move the source folders, leave links behind and return their new parent."""
        disk = self.root / "disk"
        disk.mkdir()
        for name in FOLDERS:
            (self.root / name).rename(disk / name)
            (self.root / name).symlink_to(disk / name)
        return disk

    def assert_kept_buildings_are_published(self, *, area: int = AREAS[2026]) -> list[str]:
        """Publish the buildings on disk, and return the warnings."""
        self.call("etl_pipeline", "run", "--scope", "building-only", "--skip-download")
        operation = self.last_operation()
        self.assert_published(operation, year=2026, area=area)
        return operation.warnings

    def assert_the_next_two_imports_publish_2026(self) -> None:
        for turn in ("first", "second"):
            with self.subTest(turn):
                self.assertEqual(self.assert_kept_buildings_are_published(), [])

    def test_the_folders_are_now_named_through_a_link(self):
        self.publish_over_an_older_zip()
        self.configure(self.link)

        self.assert_the_next_two_imports_publish_2026()

    def test_the_folders_were_moved_and_are_named_by_their_new_place(self):
        self.publish_over_an_older_zip()
        self.configure(self.move_to_another_disk())

        self.assert_the_next_two_imports_publish_2026()

    def test_the_folders_were_moved_and_are_named_as_before(self):
        self.publish_over_an_older_zip()
        self.move_to_another_disk()

        self.assert_the_next_two_imports_publish_2026()

    def test_the_folders_were_named_through_a_link_only_for_the_published_import(self):
        self.configure(self.link)
        self.publish_over_an_older_zip()
        self.configure(self.root)

        self.assert_the_next_two_imports_publish_2026()

    def test_the_year_of_a_file_that_several_imports_kept_is_still_known(self):
        self.place("Real_building_land.zip", buildings_zip(2026))
        self.publish(2026)
        for _ in range(2):
            self.call("load_gis_data", "--skip-download")
        self.configure(self.link)

        self.assert_the_next_two_imports_publish_2026()

    def test_another_folder_with_other_files_is_started_from_as_it_is(self):
        self.publish_over_an_older_zip()
        other = self.root / "other"
        (other / "downloads").mkdir(parents=True)
        (other / "downloads" / "Real_building_land.zip").write_bytes(buildings_zip(2027))
        self.configure(other)

        (warning,) = self.assert_kept_buildings_are_published(area=AREAS[2027])

        self.assertIn("the year of this file is not recorded", warning)
        self.assertNotIn("reused_from", self.last_operation().evidence)

    def assert_an_import_through_a_link_to_another_folder_is_passed_over(self, *command: str):
        """Run ``command`` through a link to another folder, then at the parent of the source ones."""
        self.publish_over_an_older_zip()
        other = self.root / "other"
        (other / "downloads").mkdir(parents=True)
        for name, content in (
            ("Real_building_land.zip", buildings_zip(2025)),
            ("Parcels.zip", parcels_zip()),
        ):
            (other / "downloads" / name).write_bytes(content)
        self.link.unlink()
        self.link.symlink_to(other)
        self.configure(self.link)
        self.call(*command, "--skip-download")
        self.assertTrue((other / "downloads" / ".imports" / str(self.last_operation().pk)).is_dir())
        self.link.unlink()
        self.link.symlink_to(self.root)
        self.configure(self.root)

        self.assert_the_next_two_imports_publish_2026()

    def test_a_dry_run_through_a_link_that_led_to_another_folder(self):
        self.assert_an_import_through_a_link_to_another_folder_is_passed_over(
            "etl_pipeline", "run", "--scope", "building-only", "--dry-run"
        )

    def test_load_gis_data_through_a_link_that_led_to_another_folder(self):
        self.assert_an_import_through_a_link_to_another_folder_is_passed_over("load_gis_data")
