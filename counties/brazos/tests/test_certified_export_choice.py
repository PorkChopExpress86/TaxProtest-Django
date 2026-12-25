"""Which link of BCAD's certified-data page an import downloads (#325).

Each test serves a page of links and reads the choice from the addresses the command asked for.
"""

from __future__ import annotations

import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from io import BytesIO
from typing import Any
from unittest.mock import MagicMock, patch

from django.core.management import CommandError

from counties.brazos.models import BrazosHistoricalCoverage
from counties.brazos.parsers.pacs import ENTITY_INFO_DESCRIPTION
from counties.brazos.portal import BCAD_PORTAL_URL, certified_archive_name
from counties.brazos.tests.real_certified_links import CERTIFIED_LINKS, LAYOUT_2026, PAGE_LINKS
from counties.brazos.tests.test_bcad_archives import (
    JULY,
    NEWER_VALUE,
    OLDER_VALUE,
    PROP_ID,
    BcadArchiveTestCase,
)
from counties.brazos.tests.test_import_brazos_assessment_history import _entity_info_line
from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory

#: One link of a page: its text and its address.
Link = tuple[str, str]

#: The certified export's address for each year.
CERTIFIED = {year: address for year, (_, address) in CERTIFIED_LINKS.items()}

#: BCAD's page as it is, and with its two 2026 links the other way round.
PAGE_ORDERS = {
    "as listed": PAGE_LINKS,
    "2026 links swapped": [PAGE_LINKS[1], PAGE_LINKS[0], *PAGE_LINKS[2:]],
}


def zipped(member: str, content: str) -> bytes:
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(member, content)
    return archive.getvalue()


def entity_export(year: int, *, assessed: int = OLDER_VALUE) -> bytes:
    """An export with one property's entity row, the only file a history import reads."""
    values = f"{assessed:015d}"
    row = _entity_info_line(
        PROP_ID,
        f"0{year}",
        "G1",
        assessed_raw=values,
        market_raw=values,
        appraised_raw=values,
    )
    return zipped(ENTITY_INFO_DESCRIPTION.filename, row + "\n")


#: What each address of the real page serves.
REAL_FILES = {
    LAYOUT_2026[1]: zipped("2026 Export Layout.xlsx", "a spreadsheet"),
    **{address: entity_export(year) for year, address in CERTIFIED.items()},
}


class CertifiedPageTestCase(BcadArchiveTestCase):
    @contextmanager
    def bcad(
        self, links: Sequence[Link], files: Mapping[str, bytes] = REAL_FILES
    ) -> Iterator[list[str]]:
        """Stand in for BCAD's certified page, and give the addresses asked for, in order."""
        page = "\n".join(f'<a href="{address}">{text}</a>' for text, address in links)
        requested: list[str] = []

        def get(url: str, **kwargs) -> MagicMock:
            requested.append(url)
            if url == BCAD_PORTAL_URL:
                return MagicMock(text=page)
            if url not in files:
                raise AssertionError(f"The import asked for {url}")
            download = MagicMock()
            download.__enter__.return_value.iter_content.return_value = [files[url]]
            return download

        with patch("requests.get", side_effect=get):
            yield requested

    def complete_export(self) -> bytes:
        """The certified archive of 2026 with every file a property import needs."""
        archive = self.downloads / certified_archive_name(2026)
        self.stage_cad(JULY, assessed=NEWER_VALUE)
        content = archive.read_bytes()
        archive.unlink()
        return content

    def load_history(self, *flags: str) -> ImportOperation:
        self.run_command(
            "import_brazos_assessment_history", "--all-accounts", "--force", *flags, download=True
        )
        return self.latest_operation()

    @staticmethod
    def latest_operation() -> ImportOperation:
        return ImportOperation.objects.latest("started_at")

    @staticmethod
    def loaded_history() -> dict[int, int]:
        """The assessed value loaded for each year."""
        rows = AssessmentHistory.objects.filter(county="brazos", account_number=PROP_ID)
        return {row.tax_year: int(row.assessed_value) for row in rows}

    @staticmethod
    def coverage(tax_year: int) -> dict[str, Any]:
        return BrazosHistoricalCoverage.objects.filter(tax_year=tax_year).values().get()


class CertifiedFileChosenTests(CertifiedPageTestCase):
    """The certified export is chosen by what its link says, not by its place on the page."""

    def test_the_cad_import_downloads_each_year_s_certified_file_in_either_order(self):
        for order, links in PAGE_ORDERS.items():
            for year, certified in CERTIFIED.items():
                with self.subTest(order, year=year), self.bcad(links) as requested:
                    self.run_command(
                        "load_brazos_cad",
                        "--year",
                        str(year),
                        "--skip-ingest",
                        "--force",
                        download=True,
                    )

                    self.assertEqual(requested, [BCAD_PORTAL_URL, certified])

    def test_the_history_import_downloads_each_year_s_certified_file_in_either_order(self):
        for order, links in PAGE_ORDERS.items():
            with self.subTest(order), self.bcad(links) as requested:
                self.run_command(
                    "import_brazos_assessment_history",
                    "--start-year",
                    "2016",
                    "--end-year",
                    "2026",
                    "--all-accounts",
                    "--force",
                    download=True,
                )

                self.assertEqual(
                    requested, [BCAD_PORTAL_URL, *(CERTIFIED[year] for year in range(2016, 2027))]
                )

    def test_the_cad_import_takes_the_2026_export_without_a_year_in_either_order(self):
        files = {**REAL_FILES, CERTIFIED[2026]: self.complete_export()}
        for order, links in PAGE_ORDERS.items():
            with self.subTest(order), self.bcad(links, files) as requested:
                self.run_command("load_brazos_cad", "--force", download=True)

                self.assertEqual(requested, [BCAD_PORTAL_URL, CERTIFIED[2026]])
                operation = self.latest_operation()
                self.assertEqual((operation.status, operation.errors), ("awaiting_review", []))

    def test_a_forced_history_import_replaces_the_loaded_year_when_the_links_are_swapped(self):
        only_2026 = ("--start-year", "2026", "--end-year", "2026")
        with self.bcad(PAGE_LINKS):
            self.load_history(*only_2026)
        self.assertEqual(self.loaded_history(), {2026: OLDER_VALUE})
        files = {**REAL_FILES, CERTIFIED[2026]: entity_export(2026, assessed=NEWER_VALUE)}

        with self.bcad(PAGE_ORDERS["2026 links swapped"], files) as requested:
            operation = self.load_history(*only_2026)

        self.assertEqual(requested, [BCAD_PORTAL_URL, CERTIFIED[2026]])
        self.assertEqual(self.loaded_history(), {2026: NEWER_VALUE})
        self.assertEqual((operation.status, operation.warnings), ("completed", []))


class YearWithOnlyALayoutTests(CertifiedPageTestCase):
    """A year whose only link is a file layout is not offered, whatever its text says."""

    LINKS = [("2026 Certified Export Layout", LAYOUT_2026[1]), *PAGE_LINKS[2:]]

    def test_the_cad_import_refuses_the_year_before_a_download(self):
        with self.bcad(self.LINKS) as requested:
            with self.assertRaisesMessage(CommandError, "no certified archive for 2026"):
                self.run_command("load_brazos_cad", "--year", "2026", download=True)

        self.assertEqual(requested, [BCAD_PORTAL_URL])

    def test_the_history_import_records_the_year_as_unavailable(self):
        with self.bcad(self.LINKS) as requested:
            operation = self.load_history("--start-year", "2025", "--end-year", "2026")

        self.assertEqual(requested, [BCAD_PORTAL_URL, CERTIFIED[2025]])
        self.assertEqual(operation.warnings, ["History 2026: source_unavailable"])
        self.assertEqual(self.loaded_history(), {2025: OLDER_VALUE})

    def test_the_history_import_ends_at_the_newest_year_with_an_export(self):
        with self.bcad(self.LINKS) as requested:
            operation = self.load_history("--years", "1")

        self.assertEqual(requested, [BCAD_PORTAL_URL, CERTIFIED[2025]])
        self.assertEqual(operation.evidence["target_years"], [2025])


#: A second certified export of 2026 and of 2025.
SECOND_2026 = ("2026 Certified Data, corrected", "https://brazoscad.org/files/2026-Corrected.zip")
SECOND_2025 = ("2025 Certified Data, corrected", "https://brazoscad.org/files/2025-Corrected.zip")


class SeveralExportsForAYearTests(CertifiedPageTestCase):
    """An import never chooses between two exports of one year."""

    def test_a_property_import_of_the_year_stops_before_a_download(self):
        for command in ("load_brazos_cad", "refresh_brazos_annual"):
            for flags in (("--year", "2026"), (), ("--year", "2026", "--dry-run")):
                with (
                    self.subTest(command, flags=flags),
                    self.bcad([*PAGE_LINKS, SECOND_2026]) as requested,
                ):
                    with self.assertRaises(CommandError) as raised:
                        self.run_command(command, *flags, download=True)

                    error = str(raised.exception)
                    self.assertIn("more than one certified export for 2026", error)
                    self.assertIn(CERTIFIED[2026], error)
                    self.assertIn(SECOND_2026[1], error)
                    self.assertNotIn(LAYOUT_2026[1], error)
                    self.assertEqual(requested, [BCAD_PORTAL_URL])
                    operation = self.latest_operation()
                    self.assertEqual((operation.status, operation.errors), ("failed", [error]))

    def test_two_exports_in_an_older_year_do_not_stop_a_property_import(self):
        files = {**REAL_FILES, CERTIFIED[2026]: self.complete_export()}
        for flags in (("--year", "2026"), ()):
            with (
                self.subTest(flags=flags),
                self.bcad([*PAGE_LINKS, SECOND_2025], files) as requested,
            ):
                self.run_command("load_brazos_cad", "--force", *flags, download=True)

                self.assertEqual(requested, [BCAD_PORTAL_URL, CERTIFIED[2026]])
                self.assertEqual(self.latest_operation().status, "awaiting_review")

    def test_a_history_import_skips_the_year_and_loads_the_others(self):
        two_years = ("--start-year", "2025", "--end-year", "2026")
        with self.bcad(PAGE_LINKS):
            self.load_history(*two_years)
        coverage = self.coverage(2026)
        files = {
            CERTIFIED[2025]: entity_export(2025, assessed=NEWER_VALUE),
            CERTIFIED[2026]: entity_export(2026, assessed=NEWER_VALUE),
            SECOND_2026[1]: entity_export(2026, assessed=NEWER_VALUE),
        }

        with self.bcad([*PAGE_LINKS, SECOND_2026], files) as requested:
            operation = self.load_history(*two_years)

        self.assertEqual(requested, [BCAD_PORTAL_URL, CERTIFIED[2025]])
        self.assertEqual(self.loaded_history(), {2025: NEWER_VALUE, 2026: OLDER_VALUE})
        self.assertEqual(self.coverage(2026), coverage)
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(
            operation.warnings, ["History 2026: source_unavailable (kept the earlier load)"]
        )
        self.assertIn(CERTIFIED[2026], self.output.getvalue())
        self.assertIn(SECOND_2026[1], self.output.getvalue())

    def test_a_history_import_records_a_year_that_was_never_loaded_as_unavailable(self):
        with self.bcad([*PAGE_LINKS, SECOND_2026]) as requested:
            operation = self.load_history("--start-year", "2025", "--end-year", "2026")

        self.assertEqual(requested, [BCAD_PORTAL_URL, CERTIFIED[2025]])
        self.assertEqual(operation.warnings, ["History 2026: source_unavailable"])
        self.assertEqual(operation.evidence["unavailable_years"], {"2026": "source_unavailable"})
        self.assertEqual(self.coverage(2026)["failure_category"], "source_unavailable")
        self.assertEqual(self.loaded_history(), {2025: OLDER_VALUE})

    def test_the_year_still_counts_as_the_newest_offered_to_a_history_import(self):
        only_2026 = [CERTIFIED_LINKS[2026], SECOND_2026]
        for case, links, years in (
            ("beside other years", [*PAGE_LINKS, SECOND_2026], [2025, 2026]),
            ("the only year", only_2026, [2025, 2026]),
        ):
            with self.subTest(case), self.bcad(links):
                operation = self.load_history("--years", "2")

                self.assertEqual(operation.evidence["target_years"], years)
                self.assertIn("History 2026: source_unavailable", operation.warnings)
                self.assertIn(SECOND_2026[1], self.output.getvalue())

    def test_a_history_dry_run_names_the_addresses_and_writes_nothing(self):
        with self.bcad([*PAGE_LINKS, SECOND_2026]) as requested:
            operation = self.load_history("--start-year", "2026", "--end-year", "2026", "--dry-run")

        self.assertEqual(requested, [BCAD_PORTAL_URL])
        self.assertEqual(operation.warnings, ["History 2026: source_unavailable (dry run)"])
        self.assertIn(CERTIFIED[2026], self.output.getvalue())
        self.assertIn(SECOND_2026[1], self.output.getvalue())
        self.assertFalse(BrazosHistoricalCoverage.objects.exists())

    def test_one_address_listed_twice_is_one_export(self):
        text, address = CERTIFIED_LINKS[2026]
        relative = address.removeprefix("https://brazoscad.org")
        for repeated in (address, relative):
            links = [*PAGE_LINKS, (f"{text} again", repeated)]
            with self.subTest(repeated, importer="cad"), self.bcad(links) as requested:
                self.run_command("load_brazos_cad", "--skip-ingest", "--force", download=True)

                self.assertEqual(requested, [BCAD_PORTAL_URL, address])
            with self.subTest(repeated, importer="history"), self.bcad(links) as requested:
                operation = self.load_history("--years", "1")

                self.assertEqual(requested, [BCAD_PORTAL_URL, address])
                self.assertEqual(operation.warnings, [])


class UndatedExportTests(CertifiedPageTestCase):
    """An export with no year in its text or file name does not stand in for a dated one."""

    def test_the_newest_dated_export_is_chosen_beside_an_undated_one(self):
        for folder in ("files", "wp-content/uploads/2026/08", "wp-content/uploads/2027/08"):
            undated = ("Certified Data", f"https://brazoscad.org/{folder}/Certified-Export.zip")
            for links in ([undated, *PAGE_LINKS], [*PAGE_LINKS, undated]):
                with self.subTest(folder, first=links[0] is undated):
                    with self.bcad(links) as requested:
                        self.run_command(
                            "load_brazos_cad", "--skip-ingest", "--force", download=True
                        )
                    self.assertEqual(requested, [BCAD_PORTAL_URL, CERTIFIED[2026]])

                    with self.bcad(links) as requested:
                        operation = self.load_history("--years", "1")
                    self.assertEqual(requested, [BCAD_PORTAL_URL, CERTIFIED[2026]])
                    self.assertEqual(operation.warnings, [])

    def test_a_page_with_only_undated_exports_offers_no_year(self):
        links = [("Certified Data", "https://brazoscad.org/files/Certified-Export.zip")]
        for flags, message in (
            (
                (),
                "Could not determine a tax year for any certified export at "
                "https://brazoscad.org/certified-data-downloads/. The portal layout may have "
                "changed.",
            ),
            (
                ("--year", "2026"),
                "BCAD portal has no certified archive for 2026 (offered: none with a year).",
            ),
        ):
            for command in ("load_brazos_cad", "refresh_brazos_annual"):
                with self.subTest(command, flags=flags), self.bcad(links) as requested:
                    with self.assertRaises(CommandError) as raised:
                        self.run_command(command, *flags, download=True)

                    self.assertEqual(str(raised.exception), message)
                    operation = self.latest_operation()
                    self.assertEqual((operation.status, operation.errors), ("failed", [message]))
                    self.assertEqual(requested, [BCAD_PORTAL_URL])
        with self.bcad(links) as requested:
            operation = self.load_history("--start-year", "2026", "--end-year", "2026")

        self.assertEqual(requested, [BCAD_PORTAL_URL])
        self.assertEqual(operation.warnings, ["History 2026: source_listing_failed"])
        self.assertIn(
            f"No dated certified export .zip links found at {BCAD_PORTAL_URL}",
            self.output.getvalue(),
        )


class NoCertifiedExportTests(CertifiedPageTestCase):
    """A page that lists zips but no certified export is named in the error."""

    def test_a_property_import_names_the_page(self):
        for command in ("load_brazos_cad", "refresh_brazos_annual"):
            for flags in ((), ("--year", "2025")):
                with self.subTest(command, flags=flags), self.bcad([LAYOUT_2026]) as requested:
                    with self.assertRaisesMessage(CommandError, BCAD_PORTAL_URL):
                        self.run_command(command, *flags, download=True)

                    self.assertEqual(requested, [BCAD_PORTAL_URL])

    def test_a_history_import_with_an_end_year_records_a_failed_listing(self):
        with self.bcad([LAYOUT_2026]) as requested:
            operation = self.load_history("--start-year", "2025", "--end-year", "2026")

        self.assertEqual(requested, [BCAD_PORTAL_URL])
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(
            operation.warnings,
            ["History 2025: source_listing_failed", "History 2026: source_listing_failed"],
        )
        self.assertIn(
            f"No certified export .zip links found at {BCAD_PORTAL_URL}", self.output.getvalue()
        )

    def test_a_history_import_without_an_end_year_fails(self):
        with self.bcad([LAYOUT_2026]) as requested:
            with self.assertRaisesMessage(CommandError, "pass --end-year"):
                self.load_history()

        self.assertEqual(requested, [BCAD_PORTAL_URL])
        self.assertEqual(self.latest_operation().status, "failed")
