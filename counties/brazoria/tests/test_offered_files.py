"""Whether a Brazoria import uses the file on disk or the one BCAD offers now (#610)."""

from __future__ import annotations

import json
import os
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazoria.models import BrazoriaPropertySnapshot, PropertyAccount
from counties.brazoria.portal import DOWNLOAD_PAGE_URL
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import PROP, YEAR, write_cad_archive, write_parcel_zip
from counties.common.models import ImportCandidate, ImportOperation

ROLL = f"{YEAR}-07-23_{YEAR}_BRAZORIA_COUNTY_CERTIFIED.zip"
LAYER = "PARCELS_W_OWNER.zip"
JULY, AUGUST = "Thu, 30 Jul 2026 21:21:10 +0000", "Thu, 27 Aug 2026 21:21:10 +0000"
SEPTEMBER, OCTOBER, NOVEMBER = (
    "Wed, 09 Sep 2026 21:21:10 +0000",
    "Fri, 09 Oct 2026 21:21:10 +0000",
    "Mon, 09 Nov 2026 21:21:10 +0000",
)
MALFORMED = "http://[u.pcloud.link/publink/show?code=BAD"
ANNUAL, CAD, GIS = "refresh_brazoria_annual", "load_brazoria_cad", "load_brazoria_gis"


def malformed_link(label: str) -> str:
    """What is said of a link of ``FakeBcad.malformed``."""
    return (
        f'The address of the link "{label}" at {DOWNLOAD_PAGE_URL} cannot be read: {MALFORMED} '
        "(Invalid IPv6 URL)"
    )


@dataclass
class FakeBcad:
    """BCAD's page and pCloud folders. ``requested`` has what was asked, a download by its name."""

    folder: Path
    files: dict[str, tuple[str, int, str, bytes]] = field(default_factory=dict)
    requested: list[str] = field(default_factory=list)
    #: What a request of this kind meets instead of an answer: a status code, or an exception.
    failures: dict[str, int | Exception] = field(default_factory=dict)
    #: What a download of this name holds instead of the file.
    bodies: dict[str, bytes] = field(default_factory=dict)
    #: Labels of links on the page whose address cannot be read (#667). They come first.
    malformed: tuple[str, ...] = ()

    def offer(self, code: str, name: str, content: bytes, modified: str) -> None:
        number = 1 + max((number for _, number, _, _ in self.files.values()), default=0)
        self.files[code] = (name, number, modified, content)

    def offer_roll(self, *, modified: str = JULY, padding: int = 0, **values: object) -> None:
        source = write_cad_archive(self.folder / "roll.zip", **values)
        self.offer("CERT", ROLL, padded(source, padding), modified)

    def offer_layer(self, latitude: float = 29.17, *, modified: str = AUGUST, padding: int = 0):
        self.offer("PARCELS", LAYER, layer(self.folder / "layer.zip", latitude, padding), modified)

    @property
    def downloads(self) -> list[str]:
        return [name for name in self.requested if name in {ROLL, LAYER}]

    def get(self, url: str, **options: object) -> requests.Response:
        address = urlparse(url)
        query = {key: values[0] for key, values in parse_qs(address.query).items()}
        if url == DOWNLOAD_PAGE_URL:
            kind, body = "page", self._page()
        elif address.path == "/showpublink":
            kind, body = f"folder {query['code']}", self._listing(query["code"])
        elif address.path == "/getpublinkdownload":
            kind, body = f"address {query['code']}", self._address(query["code"])
        else:
            kind, _, _, body = self.files[address.path.strip("/")]
            body = self.bodies.get(kind, body)
        self.requested.append(kind)
        failure = self.failures.get(kind, 200)
        if isinstance(failure, Exception):
            raise failure
        response = requests.Response()
        response.status_code, response.url = failure, url
        response.raw = BytesIO(body)
        return response

    def _page(self) -> bytes:
        links = {"CERT": "Certified Roll Data", "PARCELS": "PARCELS"}
        malformed = "".join(f'<a href="{MALFORMED}">{label}</a>' for label in self.malformed)
        return (
            malformed.encode()
            + "".join(
                f'<a href="https://u.pcloud.link/publink/show?code={code}">{links[code]}</a>'
                for code in self.files
            ).encode()
        )

    def _listing(self, code: str) -> bytes:
        name, number, modified, content = self.files[code]
        file = {"name": name, "isfile": True, "fileid": number, "size": len(content)}
        folder = {"name": code, "isfolder": True, "contents": [file | {"modified": modified}]}
        return json.dumps({"result": 0, "metadata": folder}).encode()

    def _address(self, code: str) -> bytes:
        answer = {"result": 0, "path": f"/{code}", "hosts": ["pcloud.test"], "dwltag": "SECRET"}
        return json.dumps(answer).encode()


def padded(source: Path, padding: int) -> bytes:
    """The zip's bytes and ``padding`` more in its comment, so that a zip can have a chosen size."""
    if padding:
        with zipfile.ZipFile(source, "a") as archive:
            archive.comment = b"x" * padding
    return source.read_bytes()


def layer(path: Path, latitude: float, padding: int = 0) -> bytes:
    write_parcel_zip(path, [{"prop_id": int(PROP), "longitude": -95.43, "latitude": latitude}])
    return padded(path, padding)


class OfferedFileTests(TestCase):
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    def setUp(self):
        cad.BrazoriaCadImportTests.setUp(self)
        self.bcad = FakeBcad(self.root)
        self.bcad.offer_roll()
        self.bcad.offer_layer()
        patcher = patch("counties.brazoria.portal.requests.get", side_effect=self.bcad.get)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ------------------------------------------------------------------ helpers

    def run_import(self, *flags: str, command: str = ANNUAL) -> ImportOperation:
        """Run the command and give its operation. No text of it may hold a download address."""
        self.bcad.requested.clear()
        output = StringIO()
        try:
            call_command(command, *flags, stdout=output, stderr=output)
        finally:
            operation = ImportOperation.objects.filter(county="brazoria").latest("started_at")
            self.output = output.getvalue()
            for text in (self.output, *operation.warnings, *operation.errors):
                self.assertNotIn("dwltag", text)
                self.assertNotIn("SECRET", text)
            self.assertEqual(list(self.root.rglob("*.part")), [])
        return operation

    def publish(self, *flags: str, command: str = ANNUAL) -> ImportCandidate:
        operation = self.run_import("--year", str(YEAR), *flags, command=command)
        candidate = ImportCandidate.objects.get(operation=operation)
        if candidate.state == "awaiting_review":
            self._review_and_apply(candidate.pk)
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        return candidate

    def file_warnings(self, operation: ImportOperation) -> list[str]:
        return [warning for warning in operation.warnings if "from disk" in warning]

    def zip_addresses(self, candidate: ImportCandidate) -> dict[str, bool]:
        """Whether each zip among the candidate's sources has a ``source_url``."""
        return {
            source["stage"]: bool(source["source_url"])
            for source in candidate.sources
            if source["path"].endswith(".zip")
        }

    def snapshot(self) -> BrazoriaPropertySnapshot:
        return BrazoriaPropertySnapshot.objects.get(is_active=True)

    def latitude(self) -> str:
        return str(PropertyAccount.objects.get(prop_id=PROP, tax_year=YEAR).latitude)

    def value(self) -> int:
        account = PropertyAccount.objects.get(prop_id=PROP, tax_year=YEAR)
        return int(account.assessed_value or 0)

    def roll_warning(self, kept: int, offered: int, modified: str) -> str:
        return (
            f"Using brazoria_certified_{YEAR}.zip from disk ({kept:,} bytes), not the file BCAD "
            f"offers now: CERT/{ROLL} ({offered:,} bytes, modified {modified}). To load BCAD's "
            "file, run this again without --dry-run or --skip-extract, adding --force."
        )

    def size(self, code: str) -> int:
        return len(self.bcad.files[code][3])

    # ------------------------------------------------------------------ nothing changed

    def test_a_second_import_asks_bcad_and_downloads_nothing(self):
        self.publish()
        self.assertEqual(self.bcad.downloads, [ROLL, LAYER])

        candidate = self.publish()

        self.assertEqual(self.bcad.downloads, [])
        for asked in ("page", "folder CERT", "folder PARCELS"):
            self.assertIn(asked, self.bcad.requested)
        self.assertEqual(self.zip_addresses(candidate), {"cad": True, "gis": True})
        self.assertEqual(self.file_warnings(candidate.operation), [])

    # ------------------------------------------------------------------ malformed links (#667)

    def assert_refused(self, message: str, command: str) -> None:
        """The import fails with this message and leaves the published homes as they are."""
        before = (self.snapshot().pk, self.value(), self.latitude())
        with self.assertRaises(CommandError) as raised:
            self.run_import("--year", str(YEAR), command=command)
        self.assertEqual(str(raised.exception), message)
        self.assertEqual((self.snapshot().pk, self.value(), self.latitude()), before)

    def test_a_malformed_roll_link_stops_the_imports_that_read_the_roll(self):
        self.publish()
        # The good link of the page has the second label.
        for label in (f"{YEAR} Certified Roll", "Certified Roll Data", "Historic  Years 1998-2021"):
            self.bcad.malformed = (label,)
            for command in (CAD, ANNUAL):
                with self.subTest(label, command=command):
                    self.assert_refused(malformed_link(label), command)

    def test_a_malformed_parcel_link_stops_only_the_imports_that_read_the_layer(self):
        self.bcad.malformed = ("PARCELS",)
        self.publish(command=CAD)
        self.assertEqual(self.snapshot().outcome, "partial")

        for command in (GIS, ANNUAL):
            with self.subTest(command):
                self.assert_refused(malformed_link("PARCELS"), command)

    def test_a_malformed_link_that_no_import_reads_does_no_harm(self):
        self.bcad.malformed = ("Maps", "")
        self.publish(command=CAD)
        self.publish(command=GIS)

    # ------------------------------------------------------------------ the parcel layer

    def test_a_newer_layer_is_downloaded_also_when_it_has_the_same_size(self):
        self.publish()
        size = self.size("PARCELS")
        for latitude, modified, padding, day in (
            (29.18, SEPTEMBER, 500, date(2026, 9, 9)),
            (29.19, OCTOBER, None, date(2026, 10, 9)),
        ):
            with self.subTest(modified):
                if padding is None:
                    plain = len(layer(self.root / "plain.zip", latitude))
                    padding = size - plain
                self.bcad.offer_layer(latitude, modified=modified, padding=padding)
                size = self.size("PARCELS")

                self.publish()

                self.assertEqual(self.bcad.downloads, [LAYER])
                self.assertEqual(self.latitude()[:5], str(latitude))
                self.assertEqual(self.snapshot().parcel_source_as_of, day)

                self.publish()

                self.assertEqual(self.bcad.downloads, [])
                self.assertEqual(self.snapshot().parcel_source_as_of, day)

    def test_a_layer_that_differs_only_in_its_date_or_number_is_another_file(self):
        self.publish()
        name, number, _, content = self.bcad.files["PARCELS"]
        for listing in (
            (name, number, SEPTEMBER, content),
            (name, number + 7, SEPTEMBER, content),
        ):
            with self.subTest(listing[:3]):
                self.bcad.files["PARCELS"] = listing
                self.publish()
                self.assertEqual(self.bcad.downloads, [LAYER])

    def test_dry_runs_and_the_parcel_layer_import_download_a_newer_layer(self):
        self.publish(command=CAD)
        self.publish(command=GIS)
        self.publish(command=CAD)

        # A dry run hands its download to the next import, so each one gets a newer layer.
        for command, modified in ((ANNUAL, SEPTEMBER), (GIS, OCTOBER)):
            with self.subTest(command):
                self.bcad.offer_layer(29.18, modified=modified)
                self.run_import("--year", str(YEAR), "--dry-run", command=command)
                self.assertEqual(self.bcad.downloads, [LAYER])
        self.bcad.offer_layer(29.19, modified=NOVEMBER)
        self.publish(command=GIS)

        self.assertEqual(self.bcad.downloads, [LAYER])
        self.assertEqual(self.latitude()[:5], "29.19")

    def test_a_layer_put_in_the_folder_is_loaded_as_itself_or_replaced(self):
        self.publish()
        zip_path = self.downloads / "brazoria_parcels_w_owner.zip"
        zip_path.write_bytes(layer(self.root / "own.zip", 29.20))
        noon = datetime(2026, 5, 4, 12, tzinfo=UTC).timestamp()
        os.utime(zip_path, (noon, noon))

        self.publish("--skip-download")

        self.assertEqual(self.bcad.requested, [])
        self.assertEqual(self.latitude()[:5], "29.20")
        self.assertEqual(self.snapshot().parcel_source_identity, zip_path.name)
        self.assertEqual(self.snapshot().parcel_source_as_of, date(2026, 5, 4))

        self.publish()

        self.assertEqual(self.bcad.downloads, [LAYER])
        self.assertEqual(self.latitude()[:5], "29.17")
        self.assertEqual(self.snapshot().parcel_source_identity, f"PARCELS/{LAYER}")

    def test_a_layer_without_a_date_gets_the_day_of_its_download(self):
        for modified in ("", "not a date"):
            with self.subTest(modified):
                self.bcad.offer_layer(modified=modified)
                candidate = self.publish()
                [kept] = [
                    Path(source["path"])
                    for source in candidate.sources
                    if source["stage"] == "gis" and source["path"].endswith(".zip")
                ]
                # Compared with the file's own time, which --clock-ahead does not move.
                downloaded = date.fromtimestamp(kept.stat().st_mtime)
                self.assertEqual(self.snapshot().parcel_source_as_of, downloaded)

                noon = datetime(2026, 5, 4, 12, tzinfo=UTC).timestamp()
                os.utime(kept, (noon, noon))
                self.publish()

                self.assertNotIn(LAYER, self.bcad.downloads)
                self.assertEqual(self.snapshot().parcel_source_as_of, date(2026, 5, 4))
                self.assertEqual(self.snapshot().parcel_source_identity, f"PARCELS/{LAYER}")

    # ------------------------------------------------------------------ the certified roll

    def test_a_kept_roll_is_used_with_a_warning_until_force(self):
        self.publish()
        kept = self.size("CERT")
        self.bcad.offer_roll(assessed=350000)
        same_size = kept - self.size("CERT")
        for padding, modified in ((900, SEPTEMBER), (same_size, SEPTEMBER)):
            for command in (ANNUAL, CAD):
                with self.subTest(command, padding=padding):
                    self.bcad.offer_roll(assessed=350000, modified=modified, padding=padding)
                    warning = self.roll_warning(kept, self.size("CERT"), modified)
                    for _ in range(2):
                        candidate = self.publish(command=command)

                        self.assertNotIn(ROLL, self.bcad.downloads)
                        self.assertEqual(self.file_warnings(candidate.operation), [warning])
                        self.assertFalse(self.zip_addresses(candidate)["cad"])
                        self.assertEqual(self.value(), 300000)

        candidate = self.publish("--force")

        self.assertIn(ROLL, self.bcad.downloads)
        self.assertEqual(self.file_warnings(candidate.operation), [])
        self.assertEqual(self.value(), 350000)

    def test_the_warning_says_when_bcad_gives_no_date(self):
        self.publish()
        kept = self.size("CERT")
        self.bcad.offer_roll(modified="", padding=900)

        operation = self.publish().operation

        self.assertEqual(
            self.file_warnings(operation),
            [self.roll_warning(kept, self.size("CERT"), "unknown")],
        )

    def test_a_roll_put_in_the_folder_is_compared_by_its_size(self):
        own = self.downloads / f"brazoria_certified_{YEAR}.zip"
        own.write_bytes(self.bcad.files["CERT"][3])

        candidate = self.publish()

        self.assertEqual(self.bcad.downloads, [LAYER])
        self.assertEqual(self.file_warnings(candidate.operation), [])

    def test_a_roll_of_another_size_put_in_the_folder_gives_the_warning(self):
        own = self.downloads / f"brazoria_certified_{YEAR}.zip"
        own.write_bytes(self.bcad.files["CERT"][3])
        self.bcad.offer_roll(padding=50)

        candidate = self.publish()

        self.assertEqual(self.bcad.downloads, [LAYER])
        self.assertEqual(
            self.file_warnings(candidate.operation),
            [self.roll_warning(own.stat().st_size, self.size("CERT"), JULY)],
        )
        self.assertFalse(self.zip_addresses(candidate)["cad"])

    # ------------------------------------------------------------------ failures

    def test_an_unreadable_page_fails_the_import_unless_nothing_is_asked(self):
        self.publish()
        before = self.snapshot().pk
        self.bcad.failures["page"] = requests.Timeout("timed out")

        with self.assertRaisesRegex(CommandError, "Failed to fetch BCAD page"):
            self.run_import("--year", str(YEAR))
        self.assertEqual(self.snapshot().pk, before)

        self.publish("--skip-download")
        self.assertEqual(self.bcad.requested, [])

    def test_a_failed_download_names_the_file_and_not_its_address(self):
        address = "https://pcloud.test/PARCELS?dwltag=SECRET"
        for failure, reason in (
            (404, "HTTP 404"),
            (requests.ConnectionError(f"no route to {address}"), "ConnectionError"),
        ):
            with self.subTest(reason):
                self.bcad.failures[LAYER] = failure
                with self.assertRaises(CommandError) as failed:
                    self.run_import("--year", str(YEAR))
                self.assertEqual(
                    str(failed.exception), f"Failed to download PARCELS/{LAYER}: {reason}"
                )
                # Neither may be shown with it: their text holds the address.
                self.assertTrue(failed.exception.__suppress_context__)
                self.assertIsNone(failed.exception.__cause__)

    # ------------------------------------------------------------------ the history import

    def test_the_history_import_names_no_address_for_a_roll_bcad_no_longer_offers(self):
        self.publish()
        kept = self.size("CERT")
        self.bcad.offer_roll(assessed=350000, modified=SEPTEMBER, padding=900)
        years = ("--start-year", str(YEAR), "--end-year", str(YEAR))
        history = "import_brazoria_assessment_history"

        operation = self.run_import(*years, command=history)

        self.assertEqual(self.bcad.downloads, [])
        self.assertEqual(
            self.file_warnings(operation),
            [self.roll_warning(kept, self.size("CERT"), SEPTEMBER)],
        )
        self.assertEqual({source["source_url"] for source in operation.evidence["sources"]}, {None})

        operation = self.run_import(*years, "--force", command=history)

        self.assertEqual(self.bcad.downloads, [ROLL])
        self.assertEqual(self.file_warnings(operation), [])

    def test_a_dry_run_of_the_history_import_never_downloads(self):
        years = ("--start-year", str(YEAR), "--end-year", str(YEAR), "--all-accounts", "--dry-run")
        history = "import_brazoria_assessment_history"

        operation = self.run_import(*years, command=history)

        self.assertEqual(self.bcad.downloads, [])
        self.assertIn(f"cannot verify {YEAR}: archive not downloaded", operation.warnings)

        self.publish()
        kept = self.size("CERT")
        self.bcad.offer_roll(assessed=350000, modified=SEPTEMBER, padding=900)

        operation = self.run_import(*years, "--force", command=history)

        self.assertEqual(self.bcad.downloads, [])
        self.assertEqual(
            self.file_warnings(operation),
            [self.roll_warning(kept, self.size("CERT"), SEPTEMBER)],
        )
        self.publish()  # The dry run left the files of the published import as they were.

    def test_a_download_with_other_contents_is_not_taken_for_the_offered_file(self):
        years = ("--start-year", str(YEAR), "--end-year", str(YEAR), "--all-accounts")
        history = "import_brazoria_assessment_history"
        wrong = b"<html>Try later</html>"
        self.bcad.bodies[ROLL] = wrong
        self.run_import(*years, command=history)
        self.assertEqual(self.bcad.downloads, [ROLL])
        self.bcad.bodies.clear()

        operation = self.run_import(*years, command=history)

        self.assertEqual(
            self.file_warnings(operation), [self.roll_warning(len(wrong), self.size("CERT"), JULY)]
        )

        operation = self.run_import(*years, "--force", command=history)

        self.assertEqual(self.bcad.downloads, [ROLL])
        self.assertEqual(operation.warnings, [])
