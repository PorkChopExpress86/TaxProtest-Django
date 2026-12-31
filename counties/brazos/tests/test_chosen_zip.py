"""Which zip a certified or GIS import uses, and in which order it warns of it (#538).

The certified and the GIS import follow one rule, so each test runs both.
"""

from __future__ import annotations

import hashlib
import io
import tempfile
import zipfile
from pathlib import Path

import requests
from django.core.management import CommandError

from counties.brazos.parsers.pacs import ENTITY_INFO_DESCRIPTION
from counties.brazos.tests.fake_bcad import FakeBcad
from counties.brazos.tests.test_files_after_recovery import FIRST, SECOND, RecoveredFilesTestCase
from counties.brazos.tests.test_import_messages import CAD, GIS, MessageTestCase
from counties.brazos.tests.test_offered_archive import (
    ANNUAL,
    CERTIFIED,
    PARCELS,
    OfferedArchiveTestCase,
)
from counties.common.models import ImportCandidate, ImportOperation

#: Each command, and the zip that it reads.
COMMANDS = ((CAD, CERTIFIED), (GIS, PARCELS))


def with_an_earlier_copy(certified: bytes) -> bytes:
    """Add an older copy of one file to a certified zip: an import warns that it uses the newer."""
    stream = io.BytesIO(certified)
    with zipfile.ZipFile(stream, "a") as archive:
        archive.writestr(f"2026-01-01_000000_{ENTITY_INFO_DESCRIPTION.filename}", "")
    return stream.getvalue()


def with_a_parcel_of_no_property() -> bytes:
    """A GIS zip with a parcel row whose PROP_ID is 0: an import warns that it skips it."""
    import geopandas as gpd
    from shapely.geometry import Point

    stream = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(stream, "w") as archive:
        gpd.GeoDataFrame(
            {"PROP_ID": [10013, 0]},
            geometry=[Point(3556000, 10120000), Point(3560000, 10125000)],
            crs="EPSG:2277",
        ).to_file(Path(tmp) / "Parcels.shp")
        for source in sorted(Path(tmp).iterdir()):
            archive.write(source, source.name)
    return stream.getvalue()


class RejectedZipTests(OfferedArchiveTestCase):
    """The zips in the download folder are those that a rejected candidate held.

    An operation stores the warnings of its own first, then those that were only logged: that BCAD
    offers another file, and that a zip holds several copies of a file.
    """

    def setUp(self):
        super().setUp()
        self.held = {
            CERTIFIED: with_an_earlier_copy(self.older[CERTIFIED]),
            PARCELS: with_a_parcel_of_no_property(),
        }
        self.offer(CERTIFIED, "2026-Certified.zip", self.held[CERTIFIED])
        self.offer(PARCELS, "2026-Parcels.zip", self.held[PARCELS])
        for name, content in self.held.items():
            (self.downloads / name).write_bytes(content)
        self.publish_home_that_imports_lose()
        self.candidate = self.refresh().candidate
        self._review(self.candidate, "rejected")

    def refresh(self, *flags: str) -> ImportOperation:
        with self.bcad.online():
            self.run_command(ANNUAL, *flags, download=True)
        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual((operation.status, operation.errors), ("awaiting_review", []))
        return operation

    def rejected(self, operation: ImportOperation, name: str) -> str:
        return (
            f"Using {self.downloads / '.imports' / str(operation.pk) / name} (SHA-256 "
            f"{hashlib.sha256(self.held[name]).hexdigest()}). Rejected candidate "
            f"{self.candidate.pk} held this file, and no published candidate has since"
        )

    def several_copies(self, operation: ImportOperation) -> str:
        extracted = self.extracted / ".imports" / str(operation.pk) / "2026"
        return (
            f"Multiple candidates for {ENTITY_INFO_DESCRIPTION.filename} under {extracted}; using "
            f"the newest: 2026-07-23_002022_{ENTITY_INFO_DESCRIPTION.filename}"
        )

    NO_PROPERTY = "Skipped 1 parcel of BCAD's parcel layer whose PROP_ID is 0."

    def test_warnings_of_a_zip_come_before_those_of_its_content(self):
        for name in self.held:
            self.offer(name, f"corrected-{name}", self.newer[name])

        operation = self.refresh()

        self.assert_requests("HEAD", CERTIFIED, PARCELS)
        self.assertEqual(
            operation.warnings,
            [
                self.rejected(operation, CERTIFIED),
                self.rejected(operation, PARCELS),
                self.NO_PROPERTY,
                self.another_size(
                    CERTIFIED, used=self.held[CERTIFIED], offered=self.newer[CERTIFIED]
                ),
                self.several_copies(operation),
                self.another_size(PARCELS, used=self.held[PARCELS], offered=self.newer[PARCELS]),
            ],
        )

    def test_a_zip_without_a_known_size_warns_in_the_same_order(self):
        for name in self.held:
            self.bcad.heads[self.address(name)] = requests.ConnectionError("no answer")

        operation = self.refresh()

        self.assertEqual(
            operation.warnings,
            [
                self.rejected(operation, CERTIFIED),
                self.rejected(operation, PARCELS),
                self.NO_PROPERTY,
                self.no_size(CERTIFIED, used=self.held[CERTIFIED]),
                self.several_copies(operation),
                self.no_size(PARCELS, used=self.held[PARCELS]),
            ],
        )

    def test_a_forced_download_of_the_same_bytes_names_the_candidate(self):
        operation = self.refresh("--force")

        self.assert_requests("GET", CERTIFIED, PARCELS)
        self.assertEqual(
            operation.warnings,
            [
                self.rejected(operation, CERTIFIED),
                self.rejected(operation, PARCELS),
                self.NO_PROPERTY,
                self.several_copies(operation),
            ],
        )
        printed = self.output.getvalue()
        for name in self.held:
            self.assertEqual(printed.count(self.rejected(operation, name)), 1)


class EmptyZipTests(MessageTestCase):
    """A zip of no bytes is no zip when BCAD's can be downloaded, and the zip in use otherwise."""

    def setUp(self):
        super().setUp()
        for _, name in COMMANDS:
            (self.downloads / name).touch()

    def test_it_is_downloaded_again(self):
        for command, name in COMMANDS:
            with self.subTest(command):
                operation = self.run_online(command, "--dry-run")

                self.assert_requests("GET", name)
                self.assertEqual(operation.warnings, [])
                self.assert_zips(operation, {name: (self.older[name], self.address(name))})

    def test_it_is_used_without_a_download(self):
        for command, name in COMMANDS:
            with self.subTest(command), self.bcad.online():
                with self.assertRaises(CommandError) as raised:
                    self.run_command(command)

                self.assertEqual(
                    str(raised.exception),
                    f"Archive is not a valid zip: {self.working_copy(name)} "
                    "(File is not a zip file)",
                )
                self.assertEqual(self.bcad.requests, [])


class NoZipTests(MessageTestCase):
    """``--skip-download --skip-extract`` loads extracted files that have no zip beside them."""

    def test_the_extracted_files_are_loaded(self):
        for (command, name), folder in zip(COMMANDS, ("2026", "gis/2026"), strict=True):
            with (
                self.subTest(command),
                zipfile.ZipFile(io.BytesIO(self.older[name])) as archive,
                self.bcad.online(),
            ):
                archive.extractall(self.extracted / folder)

                self.run_command(command, "--skip-extract", "--dry-run")

                operation = ImportOperation.objects.latest("started_at")
                self.assertEqual(self.bcad.requests, [])
                self.assertEqual((operation.status, operation.warnings), ("completed", []))
                sources = operation.evidence["sources"]
                self.assertTrue(sources)
                self.assertEqual({source["source_url"] for source in sources}, {None})
                self.assert_zips(operation, {})


class RecoveryTests(RecoveredFilesTestCase):
    def test_a_recovery_asks_bcad_nothing_and_copies_both_zips(self):
        first = self.publish_export(FIRST)
        self.publish_export(SECOND, ANNUAL, "--force")
        site = FakeBcad()

        with site.online():
            recovery = self.restore(first)

        self.assertEqual((recovery.errors, recovery.warnings), ([], []))
        self.assertEqual(site.requests, [])
        restored = ImportCandidate.objects.get(operation=recovery).sources
        self.assertEqual(
            {
                Path(source["path"]).name: source["source_url"]
                for source in restored
                if source["path"].endswith(".zip") and f"/.imports/{recovery.pk}/" in source["path"]
            },
            {name: f"https://brazoscad.org/{name}" for name in FIRST.names},
        )
