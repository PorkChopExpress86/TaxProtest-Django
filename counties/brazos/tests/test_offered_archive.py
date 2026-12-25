"""The zip on disk against the file BCAD offers now, through the commands an operator runs (#369).

Most of these tests let an import download from a stand-in for BCAD, change what BCAD offers, and
read what the next import used, recorded and warned of.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import requests

from counties.brazos.gis_refresh import GIS_PORTAL_URL
from counties.brazos.models import BrazosHistoricalCoverage, PropertyAccount
from counties.brazos.portal import BCAD_PORTAL_URL
from counties.brazos.tests.fake_bcad import FakeBcad
from counties.brazos.tests.test_bcad_archives import (
    CAD_LINK,
    GIS_LINK,
    JULY,
    NESTED_SEPTEMBER,
    NEWER_LONGITUDE,
    NEWER_PARCELS,
    NEWER_VALUE,
    OLDER_LONGITUDE,
    OLDER_PARCELS,
    OLDER_VALUE,
    PROP_ID,
    YEAR,
    BcadArchiveTestCase,
)
from counties.brazos.tests.test_certified_export_choice import entity_export
from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory

HISTORY = "import_brazos_assessment_history"
ANNUAL = "refresh_brazos_annual"
CERTIFIED = "bcad_certified_2026.zip"
PARCELS = "bcad_gis_2026.zip"

#: The page that lists each file, and the text of its link.
PAGES = {CERTIFIED: (BCAD_PORTAL_URL, CAD_LINK), PARCELS: (GIS_PORTAL_URL, GIS_LINK)}
#: The zips each command reads, in order.
ZIPS_READ = {
    "load_brazos_cad": (CERTIFIED,),
    HISTORY: (CERTIFIED,),
    ANNUAL: (CERTIFIED, PARCELS),
}
ADVICE = "To load BCAD's, run this again with --force and without --skip-extract."


def on_site(name: str) -> str:
    return f"https://brazoscad.org/files/{name}"


class OfferedArchiveTestCase(BcadArchiveTestCase):
    """BCAD offers the older certified export and the older parcels, and no zip is on disk."""

    def setUp(self):
        super().setUp()
        certified = self.downloads / CERTIFIED
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        older_certified = certified.read_bytes()
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)
        newer_certified = certified.read_bytes()
        self.stage_gis(OLDER_PARCELS)
        older_parcels = self.gis_archive.read_bytes()
        self.stage_gis(NEWER_PARCELS, newer=True)
        newer_parcels = self.gis_archive.read_bytes()
        certified.unlink()
        self.gis_archive.unlink()
        self.older = {CERTIFIED: older_certified, PARCELS: older_parcels}
        self.newer = {CERTIFIED: newer_certified, PARCELS: newer_parcels}
        for name in PAGES:
            # A replaced file is recognized by its size alone.
            self.assertNotEqual(len(self.older[name]), len(self.newer[name]))
        self.bcad = FakeBcad()
        self.offer(CERTIFIED, "2026-Certified.zip", self.older[CERTIFIED])
        self.offer(PARCELS, "2026-Parcels.zip", self.older[PARCELS])

    def offer(self, name: str, site_name: str, content: bytes) -> None:
        """Let BCAD's page list one file for the zip ``name``, in place of the one it listed."""
        page, text = PAGES[name]
        for _, earlier in self.bcad.links[page]:
            del self.bcad.files[earlier]
        self.bcad.links[page] = [(text, on_site(site_name))]
        self.bcad.files[on_site(site_name)] = content

    def address(self, name: str) -> str:
        ((_, address),) = self.bcad.links[PAGES[name][0]]
        return address

    def import_from_bcad(self, command: str, *flags: str) -> ImportOperation:
        """Run an import that may download, publishing the candidate of a property import."""
        with self.bcad.online():
            if command == HISTORY:
                return self.import_history("--all-accounts", *flags, download=True)
            return self.publish(command, *flags, download=True).operation

    def loaded(self, command: str) -> tuple[float | None, ...]:
        """The assessed value the import published, and the longitude if it read the parcels."""
        if command == HISTORY:
            return tuple(int(value) for value in self.history())
        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        assert account.assessed_value is not None
        value = int(account.assessed_value)
        return (value, self.longitude(YEAR)) if command == ANNUAL else (value,)

    def assert_zips(
        self, operation: ImportOperation, expected: dict[str, tuple[bytes, str | None]]
    ) -> None:
        """Check the content and the address that an import recorded for each zip it used."""
        self.assertEqual(
            {
                Path(source["path"]).name: (source["sha256"], source["source_url"])
                for source in operation.evidence["sources"]
                if source["path"].endswith(".zip")
            },
            {
                name: (hashlib.sha256(content).hexdigest(), address)
                for name, (content, address) in expected.items()
            },
        )

    def assert_requests(self, method: str, *names: str) -> None:
        """Check that the last import asked for each zip's page, then its file with ``method``."""
        self.assertEqual(
            self.bcad.requests,
            [
                request
                for name in names
                for request in (("GET", PAGES[name][0]), (method, self.address(name)))
            ],
        )

    def another_size(self, name: str, *, used: bytes, offered: bytes) -> str:
        return (
            f"Using {name} from disk ({len(used):,} bytes), not the file BCAD offers now: "
            f"{self.address(name)} ({len(offered):,} bytes). {ADVICE}"
        )

    def no_size(self, name: str, *, used: bytes) -> str:
        return (
            f"Using {name} from disk ({len(used):,} bytes). BCAD did not give the size of "
            f"{self.address(name)}, so it can be another file. {ADVICE}"
        )


class ReplacedFileTests(OfferedArchiveTestCase):
    """The zip on disk is used, with a warning, until ``--force`` loads the file that replaced it.

    Each test holds one sequence of imports, because an import that is not a dry run holds hundreds
    of database locks until the test ends.
    """

    def assert_used_until_forced(self, command: str, *, new_address: bool) -> None:
        names = ZIPS_READ[command]
        self.import_from_bcad(command)
        older = self.loaded(command)
        self.assertIn(older, [(OLDER_VALUE,), (OLDER_VALUE, OLDER_LONGITUDE)])
        for name in names:
            site_name = f"corrected-{name}" if new_address else self.address(name).split("/")[-1]
            self.offer(name, site_name, self.newer[name])

        operation = self.import_from_bcad(command)

        self.assert_requests("HEAD", *names)
        self.assertEqual(self.loaded(command), older)
        self.assertEqual(
            operation.warnings,
            [
                self.another_size(name, used=self.older[name], offered=self.newer[name])
                for name in names
            ],
        )
        self.assert_zips(operation, {name: (self.older[name], None) for name in names})
        if command == HISTORY:
            self.assertEqual(operation.status, "completed")

        operation = self.import_from_bcad(command, "--force")

        self.assert_requests("GET", *names)
        self.assertIn(self.loaded(command), [(NEWER_VALUE,), (NEWER_VALUE, NEWER_LONGITUDE)])
        self.assertEqual(operation.warnings, [])
        self.assert_zips(
            operation, {name: (self.newer[name], self.address(name)) for name in names}
        )

    def test_the_certified_import_when_bcad_lists_another_address(self):
        self.assert_used_until_forced("load_brazos_cad", new_address=True)

    def test_the_certified_import_when_the_address_stays_the_same(self):
        self.assert_used_until_forced("load_brazos_cad", new_address=False)

    def test_the_history_import_when_bcad_lists_another_address(self):
        self.assert_used_until_forced(HISTORY, new_address=True)

    def test_the_history_import_when_the_address_stays_the_same(self):
        self.assert_used_until_forced(HISTORY, new_address=False)

    def test_the_annual_refresh_when_bcad_lists_other_addresses(self):
        self.assert_used_until_forced(ANNUAL, new_address=True)

    def test_the_annual_refresh_when_the_addresses_stay_the_same(self):
        self.assert_used_until_forced(ANNUAL, new_address=False)

    def test_the_annual_refresh_when_only_the_parcels_were_replaced(self):
        self.import_from_bcad(ANNUAL)
        self.offer(PARCELS, "2026-Parcels-August.zip", self.newer[PARCELS])

        operation = self.import_from_bcad(ANNUAL)

        self.assert_requests("HEAD", CERTIFIED, PARCELS)
        self.assertEqual(self.loaded(ANNUAL), (OLDER_VALUE, OLDER_LONGITUDE))
        self.assertEqual(
            operation.warnings,
            [self.another_size(PARCELS, used=self.older[PARCELS], offered=self.newer[PARCELS])],
        )
        self.assert_zips(
            operation,
            {
                CERTIFIED: (self.older[CERTIFIED], self.address(CERTIFIED)),
                PARCELS: (self.older[PARCELS], None),
            },
        )


class SameFileTests(OfferedArchiveTestCase):
    """The zip on disk is BCAD's file, as far as its size shows."""

    def test_an_unchanged_file_is_neither_downloaded_nor_warned_of(self):
        for command in (HISTORY, ANNUAL):
            with self.subTest(command):
                names = ZIPS_READ[command]
                self.import_from_bcad(command, "--force")

                operation = self.import_from_bcad(command)

                self.assert_requests("HEAD", *names)
                self.assertEqual(operation.warnings, [])
                self.assert_zips(
                    operation, {name: (self.older[name], self.address(name)) for name in names}
                )


class PlacedByHandTests(OfferedArchiveTestCase):
    """A zip that an operator put in the download folder is loaded, and not called BCAD's."""

    def test_the_placed_zips_are_loaded_with_a_warning(self):
        for command, loaded in (
            (HISTORY, (NEWER_VALUE,)),
            (ANNUAL, (NEWER_VALUE, NEWER_LONGITUDE)),
        ):
            with self.subTest(command):
                names = ZIPS_READ[command]
                for name in names:
                    (self.downloads / name).write_bytes(self.newer[name])

                operation = self.import_from_bcad(command)

                self.assert_requests("HEAD", *names)
                self.assertEqual(self.loaded(command), loaded)
                self.assertEqual(
                    operation.warnings,
                    [
                        self.another_size(name, used=self.newer[name], offered=self.older[name])
                        for name in names
                    ],
                )
                self.assert_zips(operation, {name: (self.newer[name], None) for name in names})


class SizeNotGivenTests(OfferedArchiveTestCase):
    """A HEAD request that fails never stops an import."""

    ANSWERS = (requests.ConnectionError("no answer"), (405, {"Content-Length": "0"}))

    def test_a_certified_import_goes_on_with_a_warning(self):
        (self.downloads / CERTIFIED).write_bytes(self.older[CERTIFIED])
        for answer in self.ANSWERS:
            with self.subTest(answer=answer), self.bcad.online():
                self.bcad.heads[self.address(CERTIFIED)] = answer

                self.run_command("load_brazos_cad", "--dry-run", download=True)

                operation = ImportOperation.objects.latest("started_at")
                self.assert_requests("HEAD", CERTIFIED)
                self.assertEqual(operation.status, "completed")
                self.assertEqual(
                    operation.warnings, [self.no_size(CERTIFIED, used=self.older[CERTIFIED])]
                )
                self.assert_zips(operation, {CERTIFIED: (self.older[CERTIFIED], None)})

    def test_a_history_import_still_loads_each_year(self):
        files = {
            f"bcad_certified_{year}.zip": (on_site(f"{year}-Certified.zip"), entity_export(year))
            for year in (2025, 2026)
        }
        self.bcad.links[BCAD_PORTAL_URL] = [(name, address) for name, (address, _) in files.items()]
        self.bcad.files = dict(files.values())
        years = ("--start-year", "2025", "--end-year", "2026", "--all-accounts")
        with self.bcad.online():
            self.run_command(HISTORY, *years, download=True)
        for answer in self.ANSWERS:
            with self.subTest(answer=answer), self.bcad.online():
                AssessmentHistory.objects.all().delete()
                self.bcad.heads[on_site("2025-Certified.zip")] = answer

                self.run_command(HISTORY, *years, download=True)

                self.assertEqual(self.bcad.downloaded, [])
                operation = ImportOperation.objects.latest("started_at")
                self.assertEqual(operation.status, "completed")
                size = f"{len(entity_export(2025)):,}"
                self.assertEqual(
                    operation.warnings,
                    [
                        f"Using bcad_certified_2025.zip from disk ({size} bytes). BCAD did not "
                        "give the size of https://brazoscad.org/files/2025-Certified.zip, so it "
                        f"can be another file. {ADVICE}"
                    ],
                )
                self.assert_zips(
                    operation,
                    {
                        name: (content, None if "2025" in name else address)
                        for name, (address, content) in files.items()
                    },
                )
                self.assertEqual(
                    list(
                        AssessmentHistory.objects.order_by("tax_year").values_list(
                            "tax_year", flat=True
                        )
                    ),
                    [2025, 2026],
                )
                self.assertEqual(
                    set(BrazosHistoricalCoverage.objects.values_list("status", flat=True)),
                    {"available"},
                )


class HistoryDryRunTests(OfferedArchiveTestCase):
    """A dry run of the history import downloads nothing, with ``--force`` too."""

    def test_a_forced_dry_run_checks_the_zip_on_disk_and_says_so(self):
        self.import_from_bcad(HISTORY)
        self.offer(CERTIFIED, "2026-Corrected.zip", self.newer[CERTIFIED])
        before = {path for path in self.root.rglob("*") if path.is_file()}

        operation = self.import_from_bcad(HISTORY, "--dry-run", "--force")

        self.assert_requests("HEAD", CERTIFIED)
        self.assertEqual({path for path in self.root.rglob("*") if path.is_file()}, before)
        self.assertEqual(operation.status, "completed")
        self.assertEqual(
            operation.warnings,
            [
                self.another_size(
                    CERTIFIED, used=self.older[CERTIFIED], offered=self.newer[CERTIFIED]
                )
            ],
        )
        self.assertIn("sanity check: 1/1 properties satisfy", self.output.getvalue())

    def test_a_forced_dry_run_without_a_zip_cannot_verify_the_year(self):
        operation = self.import_from_bcad(HISTORY, "--dry-run", "--force")

        self.assertEqual(self.bcad.requests, [("GET", BCAD_PORTAL_URL)])
        self.assertEqual(operation.warnings, ["cannot verify 2026: archive not downloaded"])
