"""The property's own address from BCAD's certified export, from the import to the pages."""

from __future__ import annotations

import csv
import io
import tempfile
import zipfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from bs4 import BeautifulSoup, Tag
from django.urls import reverse

from counties.brazos.models import PropertyAccount
from counties.brazos.parsers.pacs import INFO_DESCRIPTION
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.test_bcad_archives import (
    OLDER_LONGITUDE,
    PROP_ID,
    YEAR,
    BcadArchiveTestCase,
)
from counties.brazos.tests.test_property_coverage import write_gis, write_pacs

OTHER_PROP_ID = "000000010055"
#: In no parcel file that ``stage_gis`` writes.
NO_PARCEL_PROP_ID = "000000099999"
OWNER = "Candidate owner"
#: How the results table shows an empty cell.
BLANK = "\N{EN DASH}"


class CertifiedAddress(NamedTuple):
    """A property's own address, as the certified export splits it."""

    number: str = ""
    prefix: str = ""
    street: str = ""
    suffix: str = ""
    unit: str = ""
    city: str = ""
    zip_code: str = ""


class CertifiedPropertyAddressTests(BcadArchiveTestCase):
    def stage_cities_and_zips(self, addresses: Mapping[str, tuple[str, str]]) -> None:
        """Put a certified archive on disk that gives no property a street address."""
        self.stage_addresses(
            {
                prop_id: CertifiedAddress(city=city, zip_code=zip_code)
                for prop_id, (city, zip_code) in addresses.items()
            }
        )

    def stage_addresses(self, addresses: Mapping[str, CertifiedAddress]) -> None:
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
                chars = list(record)
                chars[873:923] = "HOUSTON".ljust(50)
                chars[978:983] = "77002"
                chars[1039:1049] = address.prefix.ljust(10)
                chars[1049:1099] = address.street.ljust(50)
                chars[1099:1109] = address.suffix.ljust(10)
                chars[1109:1139] = address.city.ljust(30)
                chars[1139:1149] = address.zip_code.ljust(10)
                chars[4459:4474] = address.number.ljust(15)
                chars[4474:4479] = address.unit.ljust(5)
                records.append("".join(chars))
            info.write_text("\n".join(records) + "\n")
            for source in export.iterdir():
                archive.write(source, source.name)

    def stage_parcels_without_addresses(self, prop_ids: Iterable[str]) -> None:
        """Put a GIS archive on disk that makes these properties comparable."""
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.gis_archive, "w") as archive,
        ):
            write_gis(Path(tmp), list(prop_ids))
            for source in Path(tmp).rglob("parcels.*"):
                archive.write(source, source.name)

    def results(self, **search: str) -> list[list[Tag]]:
        """The cells of each result on the search page."""
        page = self.client.get(reverse("brazos_index"), search)
        rows = BeautifulSoup(page.content, "html.parser").select("tbody tr")
        return [row.find_all("td") for row in rows]

    def table(self, **search: str) -> list[list[str]]:
        """The ID, owner, address, city and ZIP of each result on the search page."""
        return [
            [cell.get_text(strip=True) for cell in cells[:5]] for cells in self.results(**search)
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

    def test_an_address_search_after_a_certified_import_alone_finds_the_property(self):
        self.stage_addresses(
            {
                PROP_ID: CertifiedAddress("100 1/2", "W", "21ST", "ST", "A-101"),
                OTHER_PROP_ID: CertifiedAddress("5002", "", "SILVER HILL", "RD"),
            }
        )

        self.publish("load_brazos_cad")

        with self.subTest("page"):
            self.assertEqual(
                self.table(address="21st"),
                [[PROP_ID, OWNER, "100 1/2 W 21ST ST A-101", BLANK, BLANK]],
            )
        with self.subTest("CSV"):
            export = self.client.get(reverse("brazos_export_csv"), {"address": "21st"})
            rows = list(csv.DictReader(io.StringIO(export.content.decode())))
            self.assertEqual(
                [(row["Prop ID"], row["Address"]) for row in rows],
                [(PROP_ID, "100 1/2 W 21ST ST A-101")],
            )

    def assert_gis_adds_only_the_missing_street_address(self, *commands: str) -> None:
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
        self.assert_gis_adds_only_the_missing_street_address("refresh_brazos_annual")

    def test_the_gis_stage_after_a_partial_import_keeps_the_city_and_zip(self):
        self.assert_gis_adds_only_the_missing_street_address("load_brazos_cad", "load_brazos_gis")

    def published_addresses(self) -> dict[str, str]:
        accounts = PropertyAccount.objects.filter(tax_year=YEAR)
        return dict(accounts.values_list("prop_id", "situs_address"))

    def assert_the_export_s_street_address_wins(self, *commands: str) -> None:
        # GIS has 5000 SILVER HILL RD for the first, a blank for the second and no third.
        self.stage_addresses(
            {
                PROP_ID: CertifiedAddress("5002", "", "SILVER HILL", "RD"),
                OTHER_PROP_ID: CertifiedAddress("100-A", "", "ROSIER", "RD"),
                NO_PARCEL_PROP_ID: CertifiedAddress("206", "W", "21ST", "ST"),
            }
        )
        self.stage_gis("Parcels.shp")

        for command in commands:
            self.publish(command)

        self.assertEqual(
            self.published_addresses(),
            {
                PROP_ID: "5002 SILVER HILL RD",
                OTHER_PROP_ID: "100-A ROSIER RD",
                NO_PARCEL_PROP_ID: "206 W 21ST ST",
            },
        )
        self.assertEqual(
            list(
                PropertyAccount.objects.filter(tax_year=YEAR)
                .order_by("prop_id")
                .values_list("situs_state", "state_class", "class_code", "living_area")
            ),
            [("TX", "E1", "RV3", None), ("TX", "A1", "RF4", 1800), ("", "", "", None)],
        )
        self.assertEqual(self.longitude(YEAR), OLDER_LONGITUDE)

    def test_an_annual_refresh_keeps_the_export_s_street_address(self):
        self.assert_the_export_s_street_address_wins("refresh_brazos_annual")

    def test_the_gis_stage_after_a_partial_import_keeps_the_export_s_street_address(self):
        self.assert_the_export_s_street_address_wins("load_brazos_cad", "load_brazos_gis")

    def test_a_refresh_from_an_export_without_street_addresses_takes_the_gis_ones(self):
        self.stage_gis("Parcels.shp")
        self.stage_addresses(
            {
                PROP_ID: CertifiedAddress("5002", "", "SILVER HILL", "RD"),
                OTHER_PROP_ID: CertifiedAddress("100-A", "", "ROSIER", "RD"),
            }
        )
        self.publish("refresh_brazos_annual")
        self.stage_addresses({PROP_ID: CertifiedAddress(), OTHER_PROP_ID: CertifiedAddress()})

        self.publish("refresh_brazos_annual")

        self.assertEqual(
            self.published_addresses(), {PROP_ID: "5000 SILVER HILL RD", OTHER_PROP_ID: ""}
        )

    def test_the_protest_report_s_address_line_ends_with_the_city_and_zip(self):
        subject, *others = [str(10013 + i).zfill(12) for i in range(7)]
        self.stage_cities_and_zips(
            {subject: ("COLLEGE STATATION", "77845")}
            | {prop_id: ("BRYAN", "77807") for prop_id in others}
        )
        self.stage_parcels_without_addresses([subject, *others])

        self.publish("refresh_brazos_annual")

        report = self.client.get(reverse("brazos_protest_analysis", args=[subject]))
        self.assertEqual(report.context["comparable_count"], len(others))
        self.assertContains(report, "Address not on file, COLLEGE STATATION, TX 77845")

    def test_the_protest_report_shows_the_export_s_street_addresses(self):
        prop_ids = [str(10013 + i).zfill(12) for i in range(7)]
        streets = {prop_id: f"{101 + i} ROSIER RD" for i, prop_id in enumerate(prop_ids)}
        self.stage_addresses(
            {
                prop_id: CertifiedAddress(street.split()[0], "", "ROSIER", "RD")
                for prop_id, street in streets.items()
            }
        )
        self.stage_parcels_without_addresses(prop_ids)

        self.publish("refresh_brazos_annual")

        subject, *others = prop_ids
        report = self.client.get(reverse("brazos_protest_analysis", args=[subject]))
        self.assertEqual(report.context["comparable_count"], len(others))
        self.assertContains(report, f"{streets[subject]}, TX")
        for prop_id in others:
            self.assertContains(report, streets[prop_id])

    def test_a_property_with_no_parcel_is_found_by_its_address_without_a_report_link(self):
        self.stage_addresses(
            {
                OTHER_PROP_ID: CertifiedAddress("100", "W", "21ST", "ST"),
                NO_PARCEL_PROP_ID: CertifiedAddress("206", "W", "21ST", "ST"),
            }
        )
        self.stage_gis("Parcels.shp")

        self.publish("refresh_brazos_annual")

        found = {
            cells[2].get_text(strip=True): [link["href"] for link in cells[-1].find_all("a")]
            for cells in self.results(address="21st")
        }
        self.assertEqual(
            found,
            {
                "100 W 21ST ST": [reverse("brazos_similar_properties", args=[OTHER_PROP_ID])],
                "206 W 21ST ST": [],
            },
        )

    def test_the_search_page_says_where_the_city_and_zip_come_from(self):
        self.assertContains(
            self.client.get(reverse("brazos_index")),
            "City and ZIP come from the certified export too",
        )

    def test_the_search_page_does_not_say_that_the_street_address_comes_from_gis(self):
        page = self.client.get(reverse("brazos_index"))
        self.assertContains(page, "so does the street address where the export has one. Living")
        self.assertNotContains(page, "Situs address")

    def test_the_search_page_says_where_the_living_area_comes_from(self):
        self.assertContains(
            self.client.get(reverse("brazos_index")),
            "For a home that it leaves out but that has a location, living area comes from the "
            "certified export",
        )

    def test_the_search_page_says_where_the_location_comes_from(self):
        page = self.client.get(reverse("brazos_index"))
        self.assertContains(
            page,
            "Location comes from BCAD&#x27;s parcel data where it has the property. For a home "
            "that it leaves out, location comes from the county&#x27;s 911 address points or else "
            "from the US Census geocoder, if either can place its address.",
        )
        self.assertContains(
            page, "Living area and class code come from BCAD&#x27;s GIS parcel data, which"
        )
        self.assertNotContains(page, "and location come")
