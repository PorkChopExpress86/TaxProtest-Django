"""When the links of BCAD's pages stop an import, through the commands an operator runs.

An import never chooses between two GIS archives of the year it takes (#536). It never leaves out a
certified export or GIS archive whose address cannot be parsed, whichever year it is for, because
that can be the newest (#587). The last test checks the User-Agent of each request.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import requests
from django.core.management import CommandError

from counties.brazos.models import (
    BrazosHistoricalCoverage,
    BrazosPropertySnapshot,
    PropertyAccount,
    SnapshotOutcome,
)
from counties.brazos.portal import BCAD_PORTAL_URL, GIS_PORTAL_URL, USER_AGENT
from counties.brazos.tests.test_bcad_archives import (
    APPLY,
    GIS_LINK,
    NEWER_LONGITUDE,
    NEWER_VALUE,
    OLDER_LONGITUDE,
    PROP_ID,
    YEAR,
)
from counties.brazos.tests.test_offered_archive import (
    ANNUAL,
    CERTIFIED,
    HISTORY,
    PARCELS,
    OfferedArchiveTestCase,
    on_site,
)
from counties.common.models import ImportOperation

CAD = "load_brazos_cad"
GIS = "load_brazos_gis"
ENRICH = "enrich_brazos_coordinates"
#: The year whose properties ``enrich_brazos_coordinates`` gives the coordinates of ``YEAR``.
LATER_YEAR = YEAR + 1

GIS_IMPORTS = {
    ANNUAL: ("--year", str(YEAR), "--force"),
    GIS: ("--year", str(YEAR), "--force"),
    ENRICH: ("--year", str(LATER_YEAR), "--force", *APPLY),
}
NO_GIS_ARCHIVE = (
    f"No 'Certified Shapefiles Download' .zip link found at {GIS_PORTAL_URL}. "
    "The portal layout may have changed."
)


class PageLinksTestCase(OfferedArchiveTestCase):
    """A certified dataset of ``YEAR`` waits for its parcels, and BCAD offers both files."""

    def setUp(self):
        super().setUp()
        with self.bcad.online():
            self.publish(CAD, download=True)

    def activate_later_year(self) -> None:
        """Publish ``LATER_YEAR`` without coordinates, for ``enrich_brazos_coordinates``."""
        BrazosPropertySnapshot.objects.filter(is_active=True).update(is_active=False)
        BrazosPropertySnapshot.objects.create(
            tax_year=LATER_YEAR, outcome=SnapshotOutcome.PARTIAL, cad_source_year=LATER_YEAR
        )
        PropertyAccount.objects.create(prop_id=PROP_ID, tax_year=LATER_YEAR)

    @staticmethod
    def rows() -> list[dict[str, Any]]:
        return list(PropertyAccount.objects.order_by("pk").values())

    def refusal(self, command: str, *flags: str, page: str) -> str:
        """Run a command that must fail before it downloads a file of ``page`` or changes a row."""
        before = self.rows()
        with self.bcad.online(), self.assertRaises(CommandError) as raised:
            self.run_command(command, *flags, download=True)

        listed = {address for _, address in self.bcad.links[page]}
        self.assertIn(("GET", page), self.bcad.requests)
        self.assertEqual([url for url in self.bcad.downloaded if url in listed], [])
        self.assertEqual(self.rows(), before)
        error = str(raised.exception)
        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual((operation.status, operation.errors), ("failed", [error]))
        return error

    def assert_loaded(self, address: str, longitude: float) -> None:
        """Check that each GIS import downloads ``address`` and stores its ``longitude``."""
        for command, flags in GIS_IMPORTS.items():
            with self.subTest(command):
                PropertyAccount.objects.update(longitude=None)
                year = LATER_YEAR if command == ENRICH else YEAR
                with self.bcad.online():
                    if command == ENRICH:
                        self.activate_later_year()
                        self.run_command(command, *flags, download=True)
                    else:
                        BrazosPropertySnapshot.objects.update(outcome=SnapshotOutcome.PARTIAL)
                        self.publish(command, "--force", download=True)

                certified = on_site("2026-Certified.zip")
                gis_files = [url for url in self.bcad.downloaded if url != certified]
                self.assertEqual(gis_files, [address])
                self.assertEqual(self.longitude(year), longitude)


class SeveralGisArchivesTests(PageLinksTestCase):
    FIRST, SECOND = on_site("2026-Parcels.zip"), on_site("2026-Parcels-corrected.zip")

    def setUp(self):
        super().setUp()
        self.bcad.files[self.SECOND] = self.newer[PARCELS]

    def test_two_addresses_for_the_newest_year_stop_each_import(self):
        for addresses in ((self.FIRST, self.SECOND), (self.SECOND, self.FIRST)):
            # An older year must not be taken in place of the newest.
            older = ("2025 Certified Shapefiles Download", on_site("2025-Parcels.zip"))
            self.bcad.links[GIS_PORTAL_URL] = [
                *((GIS_LINK, address) for address in addresses),
                older,
            ]
            for command, flags in GIS_IMPORTS.items():
                with self.subTest(command, addresses=addresses):
                    self.assertEqual(
                        self.refusal(command, *flags, page=GIS_PORTAL_URL),
                        f"BCAD lists more than one GIS archive for 2026: {addresses[0]} and "
                        f"{addresses[1]}",
                    )

    def test_one_address_listed_twice_is_one_archive(self):
        relative = self.FIRST.removeprefix("https://brazoscad.org")
        self.bcad.links[GIS_PORTAL_URL] = [(GIS_LINK, self.FIRST), (GIS_LINK, relative)]

        self.assert_loaded(self.FIRST, OLDER_LONGITUDE)

    def test_two_addresses_for_an_older_year_stop_nothing(self):
        self.bcad.links[GIS_PORTAL_URL] = [
            ("2025 Certified Shapefiles Download", on_site("2025-a.zip")),
            (GIS_LINK, self.SECOND),
            ("2025 Certified Shapefiles Download", on_site("2025-b.zip")),
        ]

        self.assert_loaded(self.SECOND, NEWER_LONGITUDE)


class NamedYearTests(PageLinksTestCase):
    """The property imports take the GIS archive of the year that ``--year`` names (#693)."""

    OLDER, WANTED, NEWEST = (on_site(f"{year}-Parcels.zip") for year in (2025, 2026, 2027))
    NAMED = (ANNUAL, GIS)

    def list_archives(self, *addresses: str) -> None:
        self.bcad.links[GIS_PORTAL_URL] = [
            (f"{address.rsplit('/', 1)[1][:4]} Certified Shapefiles Download", address)
            for address in addresses
        ]

    def test_the_archive_of_the_year_is_loaded_beside_a_newer_one(self):
        second = on_site("2027-Parcels-corrected.zip")
        for newer in ((self.NEWEST,), (self.NEWEST, second)):
            self.list_archives(*newer, self.WANTED, self.OLDER)
            for command in self.NAMED:
                with self.subTest(command, newer=newer):
                    BrazosPropertySnapshot.objects.update(outcome=SnapshotOutcome.PARTIAL)
                    PropertyAccount.objects.update(longitude=None)
                    with self.bcad.online():
                        self.publish(command, *GIS_IMPORTS[command], download=True)

                    self.assertEqual(
                        [url for url in self.bcad.downloaded if "Parcels" in url], [self.WANTED]
                    )
                    self.assertEqual(self.longitude(YEAR), OLDER_LONGITUDE)
                    snapshot = BrazosPropertySnapshot.objects.get(is_active=True)
                    self.assertEqual((snapshot.tax_year, snapshot.gis_source_year), (YEAR, YEAR))

    def test_a_year_without_an_archive_is_refused(self):
        self.list_archives(self.NEWEST, self.OLDER)
        for command in self.NAMED:
            with self.subTest(command):
                self.assertEqual(
                    self.refusal(command, *GIS_IMPORTS[command], page=GIS_PORTAL_URL),
                    "BCAD lists no GIS archive for 2026 (offered: 2025, 2027).",
                )

    def test_a_year_with_two_archives_is_refused_beside_a_newer_one(self):
        second = on_site("2026-Parcels-corrected.zip")
        self.list_archives(self.NEWEST, self.WANTED, second)
        for command in self.NAMED:
            with self.subTest(command):
                self.assertEqual(
                    self.refusal(command, *GIS_IMPORTS[command], page=GIS_PORTAL_URL),
                    f"BCAD lists more than one GIS archive for 2026: {self.WANTED} and {second}",
                )

    def test_without_a_year_only_the_newest_archive_is_taken(self):
        self.list_archives(self.NEWEST, self.WANTED)
        for command in self.NAMED:
            with self.subTest(command):
                self.assertEqual(
                    self.refusal(command, "--force", page=GIS_PORTAL_URL),
                    "BCAD GIS portal selected source year 2027, not requested source year 2026.",
                )

    def test_the_coordinate_import_takes_only_the_newest_archive(self):
        self.activate_later_year()
        self.list_archives(self.WANTED, self.OLDER)

        self.assertEqual(
            self.refusal(
                ENRICH, *GIS_IMPORTS[ENRICH], "--source-year", "2025", page=GIS_PORTAL_URL
            ),
            "BCAD GIS portal selected source year 2026, not requested source year 2025.",
        )


class GisArchiveYearTests(PageLinksTestCase):
    """A GIS archive's year is in its text, else in its file name, and never in its folder."""

    TEXT = "Certified Shapefiles Download"

    def test_a_year_in_the_folder_alone_is_no_archive(self):
        for name in ("Parcels.zip", "Parcels%202.zip"):
            self.bcad.links[GIS_PORTAL_URL] = [(self.TEXT, on_site(f"2026/08/{name}"))]
            for command, flags in GIS_IMPORTS.items():
                with self.subTest(command, name=name):
                    self.assertEqual(
                        self.refusal(command, *flags, page=GIS_PORTAL_URL), NO_GIS_ARCHIVE
                    )

    def test_a_folder_does_not_make_an_undated_link_the_newest(self):
        self.bcad.links[GIS_PORTAL_URL].append((self.TEXT, on_site("2027/08/Parcels.zip")))

        self.assert_loaded(on_site("2026-Parcels.zip"), OLDER_LONGITUDE)

    def test_the_year_in_the_file_name_counts_when_the_text_has_none(self):
        # Undecoded, "%202026" would read as the year 2020.
        address = on_site("2025/08/Parcels%202026.zip")
        self.bcad.files[address] = self.newer[PARCELS]
        self.bcad.links[GIS_PORTAL_URL] = [
            ("2025 Certified Shapefiles Download", on_site("2025-Parcels.zip")),
            (self.TEXT, address),
        ]

        self.assert_loaded(address, NEWER_LONGITUDE)


#: An address that ``urljoin`` refuses, and why.
BAD = "http://[bad/x.zip"
BAD_REASON = "Invalid IPv6 URL"


def unreadable(page: str, text: str, address: str = BAD) -> str:
    return f'The address of the link "{text}" at {page} cannot be read: {address} ({BAD_REASON})'


class UnreadableAddressTests(PageLinksTestCase):
    """A bad address stops the import, whichever year its link is for."""

    def assert_named(self, command: str, page: str, text: str, *flags: str) -> None:
        # Each command has a test of its own, because its imports hold hundreds of database
        # locks until the test ends.
        good = self.bcad.links[page]
        # An older year than the one to import, the same one, and a newer one.
        for year in (2019, YEAR, YEAR + 1):
            bad = text.format(year)
            for links in ([(bad, BAD), *good], [*good, (bad, BAD)]):
                self.bcad.links[page] = links
                with self.subTest(year=year, first=links[0]):
                    self.assertEqual(
                        self.refusal(command, *flags, page=page), unreadable(page, bad)
                    )

    def assert_certified_link_named(self, command: str) -> None:
        text = "Download {} Certified Data"
        self.assert_named(command, BCAD_PORTAL_URL, text, "--year", str(YEAR), "--force")

    def assert_gis_link_named(self, command: str) -> None:
        text = "{} Certified Shapefiles Download"
        self.assert_named(command, GIS_PORTAL_URL, text, *GIS_IMPORTS[command])

    def test_the_property_import_names_a_certified_link(self):
        self.assert_certified_link_named(CAD)

    def test_the_annual_refresh_names_a_certified_link(self):
        self.assert_certified_link_named(ANNUAL)

    def test_the_annual_refresh_names_a_gis_link(self):
        self.assert_gis_link_named(ANNUAL)

    def test_the_gis_import_names_a_gis_link(self):
        self.assert_gis_link_named(GIS)

    def test_the_coordinate_import_names_a_gis_link(self):
        self.assert_gis_link_named(ENRICH)

    def test_a_certified_export_without_a_year_counts_too(self):
        self.bcad.links[BCAD_PORTAL_URL].append(("Certified Data", BAD))

        self.assertEqual(
            self.refusal(CAD, page=BCAD_PORTAL_URL), unreadable(BCAD_PORTAL_URL, "Certified Data")
        )

    def test_a_gis_archive_with_its_year_in_the_file_name_counts_too(self):
        address = "http://[bad/Parcels%202019.zip"
        self.bcad.links[GIS_PORTAL_URL].append(("Certified Shapefiles Download", address))

        self.assertEqual(
            self.refusal(GIS, page=GIS_PORTAL_URL),
            unreadable(GIS_PORTAL_URL, "Certified Shapefiles Download", address),
        )

    def test_a_link_that_is_no_certified_file_stops_nothing(self):
        self.bcad.links[BCAD_PORTAL_URL] += [
            ("2027 Certified Export Layout", BAD),
            ("2027 maps", BAD),
            ("2027 Certified Data", "http://[bad/x.pdf"),
        ]
        self.bcad.links[GIS_PORTAL_URL] += [
            ("Brazos County Monthly Shapefiles Download 2027", BAD),
            ("Certified Shapefiles Download", "http://[bad/2027/x.zip"),
            ("2027 Certified Shapefiles Guide", "http://[bad/x.pdf"),
        ]

        self.assert_loaded(on_site("2026-Parcels.zip"), OLDER_LONGITUDE)

        with self.bcad.online():
            self.run_command(CAD, "--skip-ingest", "--force", download=True)
        self.assertEqual(self.bcad.downloaded, [on_site("2026-Certified.zip")])


class HistoryImportTests(PageLinksTestCase):
    """The history import handles the page like any that it cannot read."""

    TEXT = "Download 2019 Certified Data"

    def test_an_available_year_is_kept_and_the_reason_is_printed(self):
        self.import_from_bcad(HISTORY)
        loaded = self.history()
        self.assertEqual(len(loaded), 1)
        coverage = list(BrazosHistoricalCoverage.objects.values())
        self.offer(CERTIFIED, "2026-Certified.zip", self.newer[CERTIFIED])
        self.bcad.links[BCAD_PORTAL_URL].append((self.TEXT, BAD))

        operation = self.import_from_bcad(HISTORY, "--force")

        self.assertNotEqual(loaded, [NEWER_VALUE])
        self.assertEqual(self.history(), loaded)
        self.assertEqual(list(BrazosHistoricalCoverage.objects.values()), coverage)
        self.assertEqual(self.bcad.requests, [("GET", BCAD_PORTAL_URL)])
        self.assertEqual(
            operation.warnings, ["History 2026: source_listing_failed (kept the earlier load)"]
        )
        self.assertIn(
            "BCAD source listing failed; recorded the failure for 2026-2026: "
            + unreadable(BCAD_PORTAL_URL, self.TEXT),
            self.output.getvalue(),
        )

    def test_a_year_that_was_never_loaded_is_recorded_as_failed(self):
        self.bcad.links[BCAD_PORTAL_URL].append((self.TEXT, BAD))

        operation = self.import_from_bcad(HISTORY)

        self.assertEqual(operation.warnings, ["History 2026: source_listing_failed"])
        self.assertEqual(self.history(), [])


class PageRequestTests(PageLinksTestCase):
    def test_every_request_says_who_asks(self):
        agents: list[tuple[str, str | None]] = []
        answer = self.bcad._send

        def send(adapter: object, request: requests.PreparedRequest, **options):
            agents.append((str(request.url), request.headers.get("User-Agent")))
            return answer(request, **options)

        with patch("requests.adapters.HTTPAdapter.send", new=send):
            self.publish(ANNUAL, "--force", download=True)

        self.assertEqual(
            agents,
            [
                (address, USER_AGENT)
                for address in (
                    BCAD_PORTAL_URL,
                    self.address(CERTIFIED),
                    GIS_PORTAL_URL,
                    self.address(PARCELS),
                )
            ],
        )
