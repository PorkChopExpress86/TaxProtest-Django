from __future__ import annotations

import tempfile
from pathlib import Path

from django.core.management.base import CommandError
from django.test import SimpleTestCase

from counties.brazoria.portal import (
    PCloudFile,
    download_links,
    offered_certified_rolls,
    offered_parcel_layer,
    preferred_certified_rolls,
    rate_workbook_links,
    read_archive_provenance,
    select_certified_roll,
    select_rate_workbook,
    write_archive_provenance,
)

PAGE_URL = "https://brazoriacad.org/public-gis-and-property-data-downloads/"


def page_html() -> str:
    return """
    <a href="https://u.pcloud.link/publink/show?code=CERT">2026 Certified Roll Data</a>
    <a href="https://u.pcloud.link/publink/show?code=HIST">Historic Years 1998-2021</a>
    <a href="https://u.pcloud.link/publink/show?code=PARCELS">PARCELS</a>
    """


def folder(name: str, files: list[dict], subfolders: list[dict] | None = None) -> dict:
    return {
        "name": name,
        "isfolder": True,
        "contents": [
            *(
                {
                    "name": f["name"],
                    "isfile": True,
                    "fileid": f["id"],
                    "size": f["size"],
                    "modified": f.get("modified", "Thu, 27 Aug 2026 21:21:10 +0000"),
                }
                for f in files
            ),
            *(subfolders or []),
        ],
    }


def metadata_for() -> dict[str, dict]:
    return {
        "CERT": folder(
            "current",
            [],
            [
                folder(
                    "2026_CERTIFIED_ROLL",
                    [
                        {
                            "name": "2026-07-23_2026_BRAZORIA_COUNTY_CERTIFIED.zip",
                            "id": 1,
                            "size": 200,
                        },
                        {"name": "2026_Certified_Mineral_Roll.zip", "id": 2, "size": 5},
                    ],
                ),
                folder(
                    "OLD FILES",
                    [
                        {
                            "name": "2025-07-25_2025_BRAZORIA_COUNTY_CERTIFIED.zip",
                            "id": 3,
                            "size": 162,
                        },
                        {
                            "name": "2024-07-25_2024_BRAZORIA_COUNTY_CERTIFIED_ALL.zip",
                            "id": 4,
                            "size": 123,
                        },
                    ],
                ),
            ],
        ),
        "HIST": folder(
            "historic",
            [],
            [
                folder(
                    "2023",
                    [
                        {
                            "name": "2023-08-03_2023_BRAZORIA_COUNTY_CERTIFIED_ALL.zip",
                            "id": 5,
                            "size": 120,
                        },
                        {
                            "name": "2023-08-03_2023_BRAZORIA_COUNTY_CERTIFIED_REAL.zip",
                            "id": 6,
                            "size": 100,
                        },
                        {
                            "name": "2023-08-03_2023_BRAZORIA_COUNTY_CERTIFIED_R_&_MH.zip",
                            "id": 7,
                            "size": 101,
                        },
                    ],
                ),
                folder(
                    "2022",
                    [
                        {
                            "name": "2022-07-23_2022_BRAZORIA_COUNTY_CERTIFIED_ALL.zip",
                            "id": 8,
                            "size": 116,
                        },
                        {"name": "2022_Certified_Mineral_Roll.zip", "id": 9, "size": 4},
                        {"name": "2022_Certified_Roll_CSV_Converted.zip", "id": 10, "size": 138},
                    ],
                ),
                folder(
                    "2026",
                    [
                        {"name": "2026_BRAZORIA_COUNTY_PRELIM_ALL.zip", "id": 11, "size": 171},
                    ],
                ),
            ],
        ),
        "PARCELS": folder(
            "(A) PARCEL LAYERS",
            [
                {"name": "PARCELS_W_OWNER.zip", "id": 20, "size": 125},
            ],
            [
                folder(
                    "old files",
                    [
                        {"name": "PARCELS_W_OWNER.zip", "id": 21, "size": 130},
                    ],
                )
            ],
        ),
    }


def offered_names(*names: str) -> dict[int, list[PCloudFile]]:
    """What the portal offers when BCAD's certified folder holds files of these names."""
    listing = folder(
        "certified",
        [{"name": name, "id": number, "size": 1} for number, name in enumerate(names, start=1)],
    )
    page = '<a href="https://u.pcloud.link/publink/show?code=CERT">Certified Roll Data</a>'
    return offered_certified_rolls(page, PAGE_URL, fetch_metadata=lambda code: listing)


class RollYearTests(SimpleTestCase):
    """BCAD's file names begin with the date of the export, which can lie in the next year."""

    def test_the_year_is_the_one_in_the_name_and_not_the_export_date(self):
        for name, year in (
            ("2026-07-23_2026_BRAZORIA_COUNTY_CERTIFIED.zip", 2026),
            ("2026-01-15_2025_BRAZORIA_COUNTY_CERTIFIED.zip", 2025),
            ("2026-1-5_2025_BRAZORIA_COUNTY_CERTIFIED.zip", 2025),
            ("2009-08-07_BRAZORIA_COUNTY_2009_CERTIFIED.zip", 2009),
            ("2007-07-23_Brazoria_APPRAISAL_CERTIFIED.zip", 2007),
            ("2026-07-23_002012_CERTIFIED.zip", 2026),
            ("2026-07-23_201530_CERTIFIED.zip", 2026),
        ):
            with self.subTest(name):
                offered = offered_names(name)

                self.assertEqual(
                    {key: [file.name for file in files] for key, files in offered.items()},
                    {year: [name]},
                )

    def test_a_name_without_a_year_is_not_offered(self):
        offered = offered_names("BRAZORIA_CERTIFIED.zip", "2024_BRAZORIA_CERTIFIED.zip")

        self.assertEqual(set(offered), {2024})
        self.assertEqual(len(offered[2024]), 1)

    def test_a_supplement_is_not_offered_as_a_full_roll(self):
        roll = "2026-07-23_2026_BRAZORIA_COUNTY_CERTIFIED.zip"

        offered = offered_names(
            roll,
            "2026_BRAZORIA_COUNTY_CERTIFIED_SUPP_1.zip",
            "2026_BRAZORIA_COUNTY_CERTIFIED_SUPPLEMENT.zip",
        )

        self.assertEqual([file.name for file in offered[2026]], [roll])

    def test_a_roll_exported_again_in_january_makes_its_own_year_ambiguous(self):
        july = "2025-07-25_2025_BRAZORIA_COUNTY_CERTIFIED.zip"
        january = "2026-01-15_2025_BRAZORIA_COUNTY_CERTIFIED.zip"

        offered = offered_names(july, january)

        self.assertEqual(set(offered), {2025})
        with self.assertRaises(CommandError) as refused:
            select_certified_roll(offered, 2025, log=lambda _: None)
        self.assertIn("more than one full certified roll for 2025", str(refused.exception))
        self.assertIn(july, str(refused.exception))
        self.assertIn(january, str(refused.exception))


class PortalTests(SimpleTestCase):
    def test_download_links_reads_only_pcloud_links(self):
        links = download_links(page_html(), PAGE_URL, "certified roll", "parcels")
        self.assertIn("parcels", links)
        self.assertIn("2026 certified roll data", links)

    def test_offered_certified_rolls_keeps_full_rolls_and_skips_variants(self):
        metadata = metadata_for()
        rolls = offered_certified_rolls(
            page_html(), PAGE_URL, fetch_metadata=lambda code: metadata[code]
        )
        self.assertEqual(set(rolls), {2022, 2023, 2024, 2025, 2026})
        names = {file.name for file in rolls[2023]}
        self.assertEqual(names, {"2023-08-03_2023_BRAZORIA_COUNTY_CERTIFIED_ALL.zip"})
        self.assertNotIn("2026_Certified_Mineral_Roll.zip", {f.name for f in rolls[2026]})
        self.assertNotIn("2026_BRAZORIA_COUNTY_PRELIM_ALL.zip", {f.name for f in rolls[2026]})

    def test_select_certified_roll_chooses_requested_or_latest(self):
        metadata = metadata_for()
        rolls = offered_certified_rolls(
            page_html(), PAGE_URL, fetch_metadata=lambda code: metadata[code]
        )
        chosen, year = select_certified_roll(rolls, None, log=lambda _: None)
        self.assertEqual(year, 2026)
        self.assertIn("2026_BRAZORIA_COUNTY_CERTIFIED.zip", chosen.name)
        chosen, year = select_certified_roll(rolls, 2024, log=lambda _: None)
        self.assertEqual(year, 2024)
        self.assertIn("CERTIFIED_ALL", chosen.name)
        with self.assertRaisesRegex(CommandError, "no full certified roll for 2030"):
            select_certified_roll(rolls, 2030, log=lambda _: None)

    def test_select_certified_roll_refuses_ambiguous_year(self):
        metadata = metadata_for()
        rolls = offered_certified_rolls(
            page_html(), PAGE_URL, fetch_metadata=lambda code: metadata[code]
        )
        rolls[2026].append(rolls[2026][0])
        with self.assertRaisesRegex(CommandError, "more than one full certified roll"):
            select_certified_roll(rolls, 2026, log=lambda _: None)

    def test_offered_parcel_layer_prefers_current_root_not_old_files(self):
        metadata = metadata_for()
        parcel = offered_parcel_layer(
            page_html(), PAGE_URL, fetch_metadata=lambda code: metadata[code]
        )
        self.assertEqual(parcel.fileid, 20)
        self.assertEqual(parcel.name, "PARCELS_W_OWNER.zip")

    def test_rate_workbook_links_finds_xlsx_not_pdf(self):
        page = """
        <a href="/uploads/2025-Tax-Rates-Spreadsheet.xlsx">2025_Tax Rates.xlsx</a>
        <a href="/uploads/2025-Tax-Rates.pdf">2025_Tax Rates.pdf</a>
        """
        links, _ = rate_workbook_links(page, "https://brazoriacad.org/historical-tax-rates/")
        self.assertEqual(len(links[2025]), 1)
        self.assertTrue(links[2025][0].endswith(".xlsx"))

    def test_rate_workbook_links_ignores_spaces_around_an_address(self):
        """As a browser does (#772)."""
        rates_url = "http://brazoriacad.org/historical-tax-rates/"
        for name in ("2027-rates.xlsx", "2027-rates.xls"):
            address = f"https://brazoriacad.org/files/{name}"
            for href in (f"{address} ", f" {address}", f"\n {address}\t "):
                with self.subTest(href):
                    page = f'<a href="{href}">Tax Rates</a>'
                    self.assertEqual(
                        rate_workbook_links(page, rates_url), ({2027: [address]}, [])
                    )

    def test_rate_workbook_links_names_a_malformed_address_with_spaces_around_it(self):
        address = "http://[site_url]/files/2027-rates.xlsx"
        links, malformed = rate_workbook_links(f'<a href=" {address} ">2027</a>', PAGE_URL)
        self.assertEqual(links, {})
        self.assertEqual(
            malformed,
            [
                f'The address of the link "2027" at {PAGE_URL} cannot be read: {address} '
                "('site_url' does not appear to be an IPv4 or IPv6 address)"
            ],
        )

    def test_preferred_certified_rolls_prefers_all_property_variant(self):
        all_roll = PCloudFile("2026_BRAZORIA_COUNTY_CERTIFIED_ALL.zip", 1, 1, "", "", "C")
        real = PCloudFile("2026_BRAZORIA_COUNTY_CERTIFIED.zip", 2, 1, "", "", "C")
        self.assertEqual(preferred_certified_rolls([real, all_roll]), [all_roll])

    def test_parcel_layer_falls_back_to_plain_parcels_zip(self):
        page = '<a href="https://u.pcloud.link/publink/show?code=PARCELS">PARCELS</a>'
        metadata = {"PARCELS": folder("root", [{"name": "PARCELS.zip", "id": 5, "size": 10}])}
        parcel = offered_parcel_layer(
            page,
            PAGE_URL,
            fetch_metadata=lambda code: metadata[code],
        )
        self.assertEqual(parcel.name, "PARCELS.zip")

    def test_archive_provenance_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "parcels.zip"
            archive.write_bytes(b"zip")
            file = PCloudFile(
                "PARCELS_W_OWNER.zip",
                42,
                3,
                "Thu, 27 Aug 2026 21:21:10 +0000",
                "(A) PARCEL LAYERS",
                "PARCELS",
            )
            write_archive_provenance(archive, file)
            identity, modified, size = read_archive_provenance(archive)
        self.assertEqual(identity, "(A) PARCEL LAYERS/PARCELS_W_OWNER.zip")
        self.assertEqual(modified, "Thu, 27 Aug 2026 21:21:10 +0000")
        self.assertEqual(size, 3)

    def test_select_rate_workbook_refuses_multiple_xlsx_and_missing_year(self):
        with self.assertRaisesRegex(CommandError, "no tax-rate workbook for 2030"):
            select_rate_workbook({2025: ["https://a/2025.xlsx"]}, 2030)
        with self.assertRaisesRegex(CommandError, "more than one tax-rate workbook"):
            select_rate_workbook({2025: ["https://a/2025-a.xlsx", "https://b/2025-b.xlsx"]}, 2025)
