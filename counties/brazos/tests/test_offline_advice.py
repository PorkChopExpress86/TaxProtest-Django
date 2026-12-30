"""What the GIS imports advise when ``--skip-download`` finds no zip works when followed (#605)."""

from __future__ import annotations

from django.core.management import CommandError

from counties.brazos.tests.test_bcad_archives import (
    OLDER_LONGITUDE,
    OLDER_PARCELS,
    OLDER_VALUE,
    YEAR,
    BcadArchiveTestCase,
)
from counties.brazos.tests.test_load_brazos_gis import write_fixture_shapefile

GIS = "load_brazos_gis"


class OfflineAdviceTests(BcadArchiveTestCase):
    """The published dataset of 2026 waits for its parcels, so 2026 is the wanted year."""

    def setUp(self):
        super().setUp()
        self.stage_cad("", assessed=OLDER_VALUE)
        self.publish("load_brazos_cad")
        self.zip_way = f"ut a zip that holds one shapefile at {self.gis_archive}"
        self.download_way = (
            "or drop --skip-download to fetch BCAD's newest GIS archive, which is refused unless "
            "it is of 2026."
        )

    def assert_advice(self, start: str, advice: str, *flags: str) -> None:
        with self.assertRaises(CommandError) as raised:
            self.run_command(GIS, "--year", str(YEAR), *flags)

        message = str(raised.exception)
        self.assertTrue(message.startswith(f"--skip-download set but {start}"), message)
        self.assertEqual(message.partition(". ")[2], advice)
        self.assertNotIn("--year", advice)
        self.assertNotIn("--source-year", advice)
        self.assertNotIn(".imports", advice)

    def assert_loads(self, *flags: str) -> None:
        self.publish(GIS, *flags)
        self.assertEqual(self.longitude(YEAR), OLDER_LONGITUDE)

    def extract(self, year: int) -> None:
        folder = self.extracted / "gis" / str(year)
        folder.mkdir(parents=True)
        write_fixture_shapefile(folder / f"Parcels{year}.shp")

    def test_nothing_is_on_disk(self):
        self.assert_advice("no BCAD GIS archive", f"P{self.zip_way}; {self.download_way}")

        self.stage_gis(OLDER_PARCELS)
        self.assert_loads()

    def test_nothing_is_on_disk_to_leave_unextracted(self):
        self.assert_advice(
            "no BCAD GIS archive",
            f"P{self.zip_way}; {self.download_way} Leave out --skip-extract too.",
            "--skip-extract",
        )

        self.stage_gis(OLDER_PARCELS)
        self.assert_loads()

    def test_only_the_extracted_folder_of_the_wanted_year_is_there(self):
        self.extract(YEAR)

        self.assert_advice(
            "archive not found: ",
            "Add --skip-extract if the files to load are already extracted; or p"
            f"{self.zip_way}; {self.download_way}",
        )

        self.assert_loads("--skip-extract")

    def test_only_the_extracted_folder_of_another_year_is_there(self):
        self.extract(YEAR - 2)

        self.assert_advice("archive not found: ", f"P{self.zip_way}; {self.download_way}")

        self.stage_gis(OLDER_PARCELS)
        self.assert_loads()
