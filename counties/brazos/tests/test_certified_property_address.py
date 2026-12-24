"""The property's own address from BCAD's certified export, from the import to the pages."""

from __future__ import annotations

import csv
import io
import tempfile
import zipfile
from collections.abc import Mapping
from pathlib import Path

from bs4 import BeautifulSoup
from django.urls import reverse

from counties.brazos.parsers.pacs import INFO_DESCRIPTION
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.test_bcad_archives import PROP_ID, YEAR, BcadArchiveTestCase
from counties.brazos.tests.test_property_coverage import write_gis, write_pacs

OTHER_PROP_ID = "000000010055"
OWNER = "Candidate owner"
#: How the results table shows an empty cell.
BLANK = "\N{EN DASH}"


class CertifiedPropertyAddressTests(BcadArchiveTestCase):
    def stage_cities_and_zips(self, addresses: Mapping[str, tuple[str, str]]) -> None:
        """Put a certified archive on disk with these properties, all owned from Houston."""
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.downloads / certified_archive_name(YEAR), "w") as archive,
        ):
            write_pacs(Path(tmp), addresses, equity=True)
            export = Path(tmp) / "extracted" / str(YEAR)
            info = export / INFO_DESCRIPTION.filename
            records = []
            for record, address in zip(
                info.read_text().splitlines(), addresses.values(), strict=True
            ):
                city, zip_code = address
                chars = list(record)
                chars[873:923] = "HOUSTON".ljust(50)
                chars[978:983] = "77002"
                chars[1109:1139] = city.ljust(30)
                chars[1139:1149] = zip_code.ljust(10)
                records.append("".join(chars))
            info.write_text("\n".join(records) + "\n")
            for source in export.iterdir():
                archive.write(source, source.name)

    def table(self, **search: str) -> list[list[str]]:
        """The ID, owner, address, city and ZIP of each result on the search page."""
        page = self.client.get(reverse("brazos_index"), search)
        return [
            [cell.get_text(strip=True) for cell in row.find_all("td")[:5]]
            for row in BeautifulSoup(page.content, "html.parser").select("tbody tr")
        ]

    def test_a_zip_search_shows_and_exports_the_property_s_city_and_zip(self):
        self.stage_cities_and_zips(
            {PROP_ID: ("COLLEGE STATATION", "77845"), OTHER_PROP_ID: ("BRYAN", "77807")}
        )

        self.publish("load_brazos_cad")

        with self.subTest("page"):
            self.assertEqual(
                self.table(zip_code="77845"),
                [[PROP_ID, OWNER, BLANK, "COLLEGE STATATION", "77845"]],
            )
            self.assertEqual(self.table(zip_code="77002"), [])
        with self.subTest("CSV"):
            export = self.client.get(reverse("brazos_export_csv"), {"zip_code": "77845"})
            rows = list(csv.DictReader(io.StringIO(export.content.decode())))
            self.assertEqual(
                [(row["Prop ID"], row["City"], row["Zip"]) for row in rows],
                [(PROP_ID, "COLLEGE STATATION", "77845")],
            )

    def test_a_zip_that_is_not_known_is_blank_and_does_not_stop_the_import(self):
        written = ["77845", "77806-0663", "00000", "0", "TX", "777840", ""]
        self.stage_cities_and_zips(
            {str(10013 + i).zfill(12): ("BRYAN", zip_code) for i, zip_code in enumerate(written)}
        )

        self.publish("load_brazos_cad")

        self.assertEqual(
            [zip_code for *_, zip_code in self.table(owner_name=OWNER, sort="prop_id")],
            ["77845", "77806-0663", BLANK, BLANK, BLANK, BLANK, BLANK],
        )

    def test_a_property_with_neither_value_is_found_by_its_owner(self):
        self.stage_cities_and_zips({PROP_ID: ("", "")})

        self.publish("load_brazos_cad")

        self.assertEqual(self.table(owner_name=OWNER), [[PROP_ID, OWNER, BLANK, BLANK, BLANK]])

    def assert_gis_adds_only_the_street_address(self, *commands: str) -> None:
        # The shapefile has another city and ZIP for each property: its owner's mailing ones.
        self.stage_cities_and_zips(
            {PROP_ID: ("BRYAN", "77807"), OTHER_PROP_ID: ("KURTEN", "77862")}
        )
        self.stage_gis("Parcels.shp")

        for command in commands:
            self.publish(command)

        self.assertEqual(
            self.table(owner_name=OWNER),
            [
                [PROP_ID, OWNER, "5000 SILVER HILL RD", "BRYAN", "77807"],
                [OTHER_PROP_ID, OWNER, BLANK, "KURTEN", "77862"],
            ],
        )

    def test_an_annual_refresh_keeps_the_city_and_zip(self):
        self.assert_gis_adds_only_the_street_address("refresh_brazos_annual")

    def test_the_gis_stage_after_a_partial_import_keeps_the_city_and_zip(self):
        self.assert_gis_adds_only_the_street_address("load_brazos_cad", "load_brazos_gis")

    def test_the_protest_report_s_address_line_ends_with_the_city_and_zip(self):
        subject, *others = [str(10013 + i).zfill(12) for i in range(7)]
        self.stage_cities_and_zips(
            {subject: ("COLLEGE STATATION", "77845")}
            | {prop_id: ("BRYAN", "77807") for prop_id in others}
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.gis_archive, "w") as archive,
        ):
            write_gis(Path(tmp), [subject, *others])
            for source in Path(tmp).rglob("parcels.*"):
                archive.write(source, source.name)

        self.publish("refresh_brazos_annual")

        report = self.client.get(reverse("brazos_protest_analysis", args=[subject]))
        self.assertEqual(report.context["comparable_count"], len(others))
        self.assertContains(report, "Address not on file, COLLEGE STATATION, TX 77845")

    def test_the_search_page_says_where_the_city_and_zip_come_from(self):
        self.assertContains(
            self.client.get(reverse("brazos_index")),
            "City and ZIP come from the certified export too",
        )
