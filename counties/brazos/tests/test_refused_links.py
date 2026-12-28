"""When the links of BCAD's pages stop an import, through the commands an operator runs.

An import never chooses between two GIS archives of the newest year (#536).
"""

from __future__ import annotations

from typing import Any

from django.core.management import CommandError

from counties.brazos.models import BrazosPropertySnapshot, PropertyAccount, SnapshotOutcome
from counties.brazos.portal import GIS_PORTAL_URL
from counties.brazos.tests.test_bcad_archives import (
    APPLY,
    GIS_LINK,
    NEWER_LONGITUDE,
    OLDER_LONGITUDE,
    PROP_ID,
    YEAR,
)
from counties.brazos.tests.test_offered_archive import (
    ANNUAL,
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
