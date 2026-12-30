"""What the imports of BCAD's certified and GIS files print, store and request (#537).

Each test runs a command against a stand-in for BCAD and compares whole texts, because an operator
knows them and they are stored with the operation.
"""

from __future__ import annotations

import requests
from django.core.management import CommandError

from counties.brazos.models import BrazosPropertySnapshot, SnapshotOutcome
from counties.brazos.tests.test_offered_archive import (
    CERTIFIED,
    HISTORY,
    PARCELS,
    OfferedArchiveTestCase,
    on_site,
)
from counties.common.models import ImportOperation

CAD = "load_brazos_cad"
GIS = "load_brazos_gis"
CERTIFIED_PAGE = "https://brazoscad.org/certified-data-downloads/"
GIS_PAGE = "https://brazoscad.org/tax-information/gis/"


class MessageTestCase(OfferedArchiveTestCase):
    """BCAD offers a certified export and a parcel layer, and a dataset waits for its parcels."""

    def setUp(self):
        super().setUp()
        BrazosPropertySnapshot.objects.create(
            tax_year=2026, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2026
        )

    def run_online(self, command: str, *flags: str) -> ImportOperation:
        with self.bcad.online():
            self.run_command(command, *flags, download=True)
        return ImportOperation.objects.latest("started_at")

    def assert_fails(self, message: str, command: str, *flags: str) -> None:
        """Run a command that must fail with exactly ``message``, and keep the error it raised."""
        with self.bcad.online(), self.assertRaises(CommandError) as raised:
            self.run_command(command, *flags, download=True)

        self.error = raised.exception
        self.assertEqual(str(self.error), message)
        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual((operation.status, operation.errors), ("failed", [message]))

    def assert_printed(self, *lines: str) -> None:
        self.assertEqual(self.output.getvalue().splitlines(), list(lines))

    def working_copy(self, name: str) -> str:
        """The path at which the last import kept its own copy of the zip ``name``."""
        operation = ImportOperation.objects.latest("started_at")
        return str(self.downloads / ".imports" / str(operation.pk) / name)


class PageNotFetchedTests(MessageTestCase):
    """An import that cannot fetch BCAD's page stops there, and says which page and why."""

    def assert_stops(self, command: str, portal: str, page: str) -> None:
        refused = requests.ConnectionError("connection refused")
        for answer, reason, cause in (
            (refused, "connection refused", requests.ConnectionError),
            (503, f"503 Server Error: None for url: {page}", requests.HTTPError),
        ):
            with self.subTest(reason):
                self.bcad.pages = {page: answer}

                self.assert_fails(f"Failed to fetch {portal}: {reason}", command)

                self.assertIsInstance(self.error.__cause__, cause)
                self.assert_printed(f"Scraping {portal}: {page}")
                self.assertEqual(self.bcad.requests, [("GET", page)])

    def test_a_certified_import(self):
        self.assert_stops(CAD, "BCAD portal", CERTIFIED_PAGE)

    def test_a_gis_import(self):
        self.assert_stops(GIS, "BCAD GIS portal", GIS_PAGE)

    def test_a_history_import_goes_on_and_records_the_year(self):
        self.bcad.pages = {CERTIFIED_PAGE: 503}

        operation = self.import_from_bcad(HISTORY)

        self.assertEqual(operation.warnings, ["History 2026: source_listing_failed"])
        self.assertEqual(self.bcad.requests, [("GET", CERTIFIED_PAGE)])
        self.assertEqual(
            self.output.getvalue().splitlines()[:2],
            [
                f"Scraping BCAD portal: {CERTIFIED_PAGE}",
                "BCAD source listing failed; recorded the failure for 2026-2026: Failed to fetch "
                f"BCAD portal: 503 Server Error: None for url: {CERTIFIED_PAGE}",
            ],
        )


class FailedDownloadTests(MessageTestCase):
    """BCAD lists the file and does not deliver it."""

    ANSWERS = (
        (requests.ConnectionError("connection reset"), "connection reset"),
        (404, "404 Client Error: None for url: {address}"),
    )

    def assert_stops(self, command: str, name: str, *printed: str) -> None:
        address = self.address(name)
        for answer, reason in self.ANSWERS:
            with self.subTest(reason):
                self.bcad.failed_downloads = {address: answer}

                self.assert_fails(
                    f"Failed to download {address}: {reason.format(address=address)}", command
                )

                self.assertIsInstance(self.error.__cause__, requests.RequestException)
                self.assert_printed(*printed, f"Downloading {address} -> {self.working_copy(name)}")
                self.assert_requests("GET", name)

    def test_a_certified_import(self):
        self.assert_stops(
            CAD,
            CERTIFIED,
            f"Scraping BCAD portal: {CERTIFIED_PAGE}",
            "Latest archive: https://brazoscad.org/files/2026-Certified.zip (year=2026)",
        )

    def test_a_gis_import(self):
        self.assert_stops(
            GIS,
            PARCELS,
            f"Scraping BCAD GIS portal: {GIS_PAGE}",
            "Latest GIS archive: https://brazoscad.org/files/2026-Parcels.zip (year=2026)",
        )

    def test_a_history_import_records_the_year(self):
        address = self.address(CERTIFIED)
        for answer, reason in self.ANSWERS:
            with self.subTest(reason):
                self.bcad.failed_downloads = {address: answer}

                operation = self.import_from_bcad(HISTORY)

                self.assertEqual(operation.warnings, ["History 2026: source_download_failed"])
                self.assertEqual(
                    operation.evidence["unavailable_years"], {"2026": "source_download_failed"}
                )
                self.assert_requests("GET", CERTIFIED)
                self.assertIn(
                    f"  source download failed for 2026: Failed to download {address}: "
                    f"{reason.format(address=address)}; continuing\n",
                    self.output.getvalue(),
                )


class ArchiveNotOnDiskTests(MessageTestCase):
    """``--skip-download`` finds the year by its extracted folder, and no zip to extract."""

    def assert_stops(self, command: str, name: str, folder: str, advice: str) -> None:
        (self.extracted / folder).mkdir(parents=True)
        with self.bcad.online(), self.assertRaises(CommandError) as raised:
            self.run_command(command)

        message = f"--skip-download set but archive not found: {self.working_copy(name)}. {advice}"
        self.assertEqual(str(raised.exception), message)
        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual((operation.status, operation.errors), ("failed", [message]))
        self.assertEqual(self.bcad.requests, [])
        self.assert_printed()

    def test_a_certified_import(self):
        self.assert_stops(
            CAD,
            CERTIFIED,
            "2026",
            "Remove --skip-download or pass --year for an archive already on disk.",
        )

    def test_a_gis_import(self):
        self.assert_stops(
            GIS,
            PARCELS,
            "gis/2026",
            "Add --skip-extract if the files to load are already extracted; or put a zip that "
            f"holds one shapefile at {self.downloads / PARCELS}; or drop --skip-download to fetch "
            "BCAD's newest GIS archive, which is refused unless it is of 2026.",
        )


class CertifiedYearTests(MessageTestCase):
    """What a certified import says about the year it takes."""

    def test_the_year_on_disk_differs_from_the_requested_one(self):
        (self.downloads / "bcad_certified_2025.zip").write_bytes(self.older[CERTIFIED])

        self.run_command(CAD, "--year", "2026", "--skip-ingest", "--dry-run")

        archive = self.working_copy("bcad_certified_2025.zip")
        operation = ImportOperation.objects.latest("started_at")
        extracted = self.extracted / ".imports" / str(operation.pk) / "2025"
        self.assert_printed(
            "Requested year 2026 differs from certified source year 2025.",
            f"[dry-run] would extract {archive} -> {extracted}",
            "Skipped ingest (--skip-ingest).",
        )

    def test_a_year_that_bcad_does_not_offer(self):
        self.bcad.links[CERTIFIED_PAGE].append(("2024 Certified Data", on_site("2024.zip")))

        self.assert_fails(
            "BCAD portal has no certified archive for 2025 (offered: 2024, 2026).",
            CAD,
            "--year",
            "2025",
        )

        self.assert_printed(f"Scraping BCAD portal: {CERTIFIED_PAGE}")
        self.assertEqual(self.bcad.requests, [("GET", CERTIFIED_PAGE)])

    def test_the_last_of_several_exports_without_a_year_is_named(self):
        self.bcad.links[CERTIFIED_PAGE] = [
            ("Certified Data", on_site("certified.zip")),
            ("Certified Data", on_site("certified-latest.zip")),
        ]

        self.assert_fails(
            "Could not determine a tax year for any certified export at "
            f"{CERTIFIED_PAGE}. The portal layout may have changed.",
            CAD,
        )

        self.assert_printed(
            f"Scraping BCAD portal: {CERTIFIED_PAGE}",
            f"Latest archive: {on_site('certified-latest.zip')} (year=unknown)",
        )


class GisPageTests(MessageTestCase):
    """Which link of BCAD's GIS page an import downloads.

    The page also lists a monthly layer and map books. Their addresses here name a later year than
    any certified layer, as does the address of the certified layer itself: only the text counts.
    """

    #: The text of each other link on the real page, and an address.
    OTHERS = (
        ("Brazos County Monthly Shapefiles Download", "/uploads/2028/03/PUBLIC_PARCELS.zip"),
        ("Brazos County Map Book Download", "/uploads/2028/08/Map_Books.zip"),
    )
    NEWEST = "/uploads/2027/05/BrazosCADParcels_20270422.zip"

    def assert_chosen(self, *links: tuple[str, str], address: str) -> None:
        url = f"https://brazoscad.org{address}"
        self.bcad.links[GIS_PAGE] = list(links)
        self.bcad.files = {url: self.newer[PARCELS]}

        operation = self.run_online(GIS, "--dry-run", "--force")

        self.assertEqual(self.bcad.requests, [("GET", GIS_PAGE), ("GET", url)])
        self.assertEqual((operation.status, operation.errors), ("completed", []))
        self.assert_zips(operation, {PARCELS: (self.newer[PARCELS], url)})
        self.assertEqual(
            self.output.getvalue().splitlines()[:3],
            [
                f"Scraping BCAD GIS portal: {GIS_PAGE}",
                f"Latest GIS archive: {url} (year=2026)",
                f"Downloading {url} -> {self.working_copy(PARCELS)}",
            ],
        )

    def test_the_newest_certified_layer_is_chosen_beside_the_other_links(self):
        monthly, map_book = self.OTHERS
        newest = ("2026 Certified Shapefiles Download", self.NEWEST)
        older = ("2025 Certified Shapefiles Download", "/uploads/2024/08/Parcels_certified.zip")
        guide = ("2027 Certified Shapefiles Guide", "/uploads/2027/08/Guide.pdf")
        for links in (
            (guide, newest, older, monthly, map_book),
            (map_book, monthly, older, newest, guide),
        ):
            with self.subTest(first=links[0]):
                self.assert_chosen(*links, address=self.NEWEST)

    def test_several_links_for_the_newest_year_are_refused(self):
        first, second = "/uploads/a.zip", "/uploads/b.zip"
        for addresses in ((first, second), (second, first), (first, second, first)):
            with self.subTest(addresses):
                self.bcad.links[GIS_PAGE] = [
                    ("2026 Certified Shapefiles Download", each) for each in addresses
                ]

                self.assert_fails(
                    "BCAD lists more than one GIS archive for 2026: "
                    f"https://brazoscad.org{addresses[0]} and "
                    f"https://brazoscad.org{addresses[1]}",
                    GIS,
                )

                self.assert_printed(f"Scraping BCAD GIS portal: {GIS_PAGE}")
                self.assertEqual(self.bcad.requests, [("GET", GIS_PAGE)])

    def test_a_page_without_a_certified_layer_is_named(self):
        monthly, map_book = self.OTHERS
        undated = ("Certified Shapefiles Download", "/uploads/Parcels.zip")
        for links in ([map_book], [monthly, map_book], [undated], []):
            with self.subTest(links=links):
                self.bcad.links[GIS_PAGE] = links

                self.assert_fails(
                    f"No 'Certified Shapefiles Download' .zip link found at {GIS_PAGE}. "
                    "The portal layout may have changed.",
                    GIS,
                )

                self.assert_printed(f"Scraping BCAD GIS portal: {GIS_PAGE}")
                self.assertEqual(self.bcad.requests, [("GET", GIS_PAGE)])


class StagingDryRunTests(MessageTestCase):
    """``load_brazos_cad --skip-ingest --dry-run`` says what it would do, and downloads nothing."""

    def dry_run(self, *flags: str) -> tuple[ImportOperation, str]:
        operation = self.run_online(CAD, "--skip-ingest", "--dry-run", *flags)
        extracted = self.extracted / ".imports" / str(operation.pk) / "2026"
        self.assertEqual((operation.status, operation.errors), ("completed", []))
        self.assertFalse(extracted.exists())
        return operation, f"{self.working_copy(CERTIFIED)} -> {extracted}"

    def test_without_a_zip_on_disk(self):
        address = self.address(CERTIFIED)

        operation, extraction = self.dry_run()

        self.assert_printed(
            f"Scraping BCAD portal: {CERTIFIED_PAGE}",
            f"Latest archive: {address} (year=2026)",
            f"[dry-run] would download {address} -> {self.working_copy(CERTIFIED)}",
            f"[dry-run] would extract {extraction}",
            "Skipped ingest (--skip-ingest).",
        )
        self.assertEqual(self.bcad.requests, [("GET", CERTIFIED_PAGE)])
        self.assertEqual(operation.warnings, [])
        self.assertEqual([path for path in self.root.rglob("*") if path.is_file()], [])

    def test_with_a_zip_on_disk(self):
        address = self.address(CERTIFIED)
        (self.downloads / CERTIFIED).write_bytes(self.newer[CERTIFIED])
        for flags in ((), ("--force",)):
            with self.subTest(flags=flags):
                operation, extraction = self.dry_run("--year", "2026", *flags)

                self.assert_printed(
                    f"Scraping BCAD portal: {CERTIFIED_PAGE}",
                    f"Requested archive: {address} (year=2026)",
                    f"Archive already on disk: {self.working_copy(CERTIFIED)}",
                    f"[dry-run] would extract {extraction}",
                    "Skipped ingest (--skip-ingest).",
                )
                self.assert_requests("HEAD", CERTIFIED)
                self.assertEqual(
                    operation.warnings,
                    [
                        self.another_size(
                            CERTIFIED, used=self.newer[CERTIFIED], offered=self.older[CERTIFIED]
                        )
                    ],
                )
                self.assertEqual((self.downloads / CERTIFIED).read_bytes(), self.newer[CERTIFIED])
