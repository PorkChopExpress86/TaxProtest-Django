"""Which files a Brazos import loads after a recovery is applied (#357) or rejected (#410).

Cases run the real commands against a fake BCAD site, then recover, and apply or reject, through
the Candidate lifecycle. BCAD's zips carry their year in the name, and an import without ``--year``
takes the newest year on disk, so a zip of the replaced dataset can be loaded under a name that the
restored one does not have. Each export has values of its own and shares no file with another
export, and an import's own record names the zips that it loaded, because the published rows look
right after an import that failed.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import CommandError
from django.utils.functional import cached_property as django_cached_property

from counties.brazos.benchmark import write_complete_pacs_export
from counties.brazos.models import BrazosPropertySnapshot, PropertyAccount
from counties.brazos.parsers.pacs import ENTITY_INFO_DESCRIPTION, INFO_DESCRIPTION
from counties.brazos.portal import (
    BCAD_PORTAL_URL,
    BCAD_RATES_URL,
    GIS_PORTAL_URL,
    certified_archive_name,
)
from counties.brazos.tests.fake_bcad import FakeBcad
from counties.brazos.tests.test_bcad_archives import PROP_ID, BcadArchiveTestCase
from counties.brazos.tests.test_import_brazos_assessment_history import _entity_info_line
from counties.brazos.tests.test_import_brazos_tax_rates import FIXTURE_HTML
from counties.brazos.tests.test_load_brazos_gis import write_fixture_shapefile
from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import AssessmentHistory

CAD, REFRESH, PARCELS = "load_brazos_cad", "refresh_brazos_annual", "load_brazos_gis"
KEPT = "--skip-download"


@dataclass(frozen=True)
class Export:
    """One version of BCAD's files. ``number`` tells its values and bytes from any other's."""

    number: int
    year: int = 2026
    #: The name of the parcel layer in its zip.
    layer: str = "Parcels"

    @property
    def value(self) -> int:
        return 200000 + self.number

    @cached_property
    def certified(self) -> bytes:
        """The certified zip. Its files start with a time of export, as BCAD's do."""
        with tempfile.TemporaryDirectory() as folder:
            write_complete_pacs_export(Path(folder), self.year)
            export = Path(folder) / "extracted" / str(self.year)
            owners = export / INFO_DESCRIPTION.filename
            line = owners.read_text()
            owner = f"Owner {self.number}".ljust(15)
            owners.write_text(line[:608] + owner + line[608 + len(owner) :])
            value = f"{self.value:015d}"
            entity = _entity_info_line(
                PROP_ID,
                f"0{self.year}",
                "G1",
                assessed_raw=value,
                market_raw=value,
                appraised_raw=value,
            )
            (export / ENTITY_INFO_DESCRIPTION.filename).write_text(entity + "\n")
            return self._zipped(export, f"{self.year}-08-0{self.number}_101500_")

    @cached_property
    def parcels(self) -> bytes:
        """The zip of the parcel layer. Each export has the home 5000 feet further east."""
        with tempfile.TemporaryDirectory() as folder:
            write_fixture_shapefile(
                Path(folder) / f"{self.layer}.shp", east_feet=5000 * self.number
            )
            return self._zipped(Path(folder))

    def _zipped(self, folder: Path, prefix: str = "") -> bytes:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for source in sorted(folder.iterdir()):
                # With more line ends in each export, as some files of two exports are the same.
                archive.writestr(prefix + source.name, source.read_bytes() + b"\n" * self.number)
        return stream.getvalue()

    @property
    def names(self) -> tuple[str, str]:
        return certified_archive_name(self.year), f"bcad_gis_{self.year}.zip"


FIRST, SECOND, THIRD = Export(1), Export(2), Export(3)
EARLIER = Export(4, year=2025)


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class RecoveredFilesTestCase(BcadArchiveTestCase):
    """Runs a few imports in each test, because each holds hundreds of locks until the test ends."""

    def setUp(self):
        super().setUp()
        #: The exports that BCAD's two pages list.
        self.offered: tuple[Export, ...] = ()
        #: Those whose parcel layer BCAD's GIS page does not list.
        self.without_layer: tuple[Export, ...] = ()
        #: The zips that the commands downloaded, in order.
        self.downloaded: list[str] = []
        #: The home's longitude in each export's layer, read when that export was published.
        self.longitudes: dict[Export, float | None] = {}

    @contextmanager
    def bcad(self) -> Iterator[None]:
        """Stand in for BCAD's certified and GIS pages and the zips that they list."""
        site = FakeBcad()
        for each in self.offered:
            certified, layer = each.names
            site.links[BCAD_PORTAL_URL].append(
                (f"Download {each.year} Certified Data", f"/{certified}")
            )
            if each not in self.without_layer:
                site.links[GIS_PORTAL_URL].append(
                    (f"{each.year} Certified Shapefiles Download", f"/{layer}")
                )
            site.files[f"https://brazoscad.org/{certified}"] = each.certified
            site.files[f"https://brazoscad.org/{layer}"] = each.parcels
        site.files[BCAD_RATES_URL] = FIXTURE_HTML.encode()
        with site.online():
            yield
        self.downloaded += [
            url.rsplit("/", 1)[1] for url in site.downloaded if url.endswith(".zip")
        ]

    def run_import(self, command: str, *flags: str) -> ImportOperation:
        """Run a command with exactly these flags, approving its candidate where it waits."""
        with self.bcad():
            self.run_command(command, *flags, download=True)
        operation = ImportOperation.objects.latest("started_at")
        candidate = ImportCandidate.objects.filter(operation=operation).first()
        if candidate is not None and candidate.state == "awaiting_review":
            self._approve_and_apply(candidate)
        return operation

    def publish_export(self, export: Export, command: str = REFRESH, *flags: str):
        """Publish ``export`` as BCAD's only one, and return the import."""
        self.offered = (export,)
        operation = self.run_import(command, *flags)
        self.assert_published(operation, export, parcels=command == REFRESH)
        return operation

    def assert_published(
        self,
        operation: ImportOperation,
        export: Export,
        *,
        cad: bool = True,
        parcels: bool = True,
        replaced: bool = False,
    ) -> None:
        """``operation`` published ``export``'s own files, with no warning about any file.

        With ``replaced``, BCAD offers other files now, and the import warns of that for each zip.
        """
        candidate = ImportCandidate.objects.get(operation=operation)
        self.assertEqual((candidate.state, operation.errors), ("published", []))
        certified, layer = export.names
        expected = {certified: sha256(export.certified)} if cad else {}
        if parcels:
            expected[layer] = sha256(export.parcels)
        self.assertEqual(
            {
                Path(item["path"]).name: item["sha256"]
                for item in candidate.sources
                if item["path"].endswith(".zip") and "source_operation_id" not in item
            },
            expected,
        )
        self.assertEqual(
            [warning.partition(" from disk ")[0] for warning in operation.warnings],
            [f"Using {name}" for name in expected] if replaced else [],
        )
        self.assert_home(export, parcels=parcels)

    def assert_home(self, export: Export, *, parcels: bool) -> None:
        self.assertEqual(BrazosPropertySnapshot.objects.get(is_active=True).tax_year, export.year)
        home = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=export.year)
        self.assertEqual(home.assessed_value, export.value)
        longitude = self.longitude(export.year)
        if parcels:
            self.assertEqual(longitude, self.longitudes.setdefault(export, longitude))
            others = {east for other, east in self.longitudes.items() if other != export}
            self.assertNotIn(longitude, others)
        else:
            self.assertIsNone(longitude)

    @django_cached_property
    def operator(self):
        return get_user_model().objects.create_superuser("operator", password="test")

    def restore(self, operation: ImportOperation) -> ImportOperation:
        candidate = ImportCandidate.objects.get(operation=operation)
        return recover(
            candidate, user=self.operator, reason="Restore", binding=replay_binding(candidate)
        )

    def restore_and_apply(self, operation: ImportOperation, *warnings: str) -> ImportOperation:
        """Restore the import's dataset, storing exactly ``warnings`` on the way."""
        recovery = self.restore(operation)
        self.assertEqual((recovery.errors, recovery.warnings), ([], list(warnings)))
        candidate = ImportCandidate.objects.get(operation=recovery)
        if candidate.state == "awaiting_review":
            self._approve_and_apply(candidate)
        else:
            apply(candidate, user=self.operator, reason="Restore")
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        return recovery

    def load_history(self, *flags: str, year: int = 2026) -> ImportOperation:
        operation = self.run_import(
            "import_brazos_assessment_history",
            "--start-year",
            str(year),
            "--end-year",
            str(year),
            "--all-accounts",
            *flags,
        )
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        return operation

    def load_rates(self) -> None:
        self.assertEqual(self.run_import("import_brazos_tax_rates").status, "completed")

    def place_certified_zip(self, export: Export) -> None:
        """Put the export's certified zip in the download folder by hand."""
        (self.downloads / export.names[0]).write_bytes(export.certified)

    def assert_fails(self, command: str, *flags: str, error: str) -> None:
        """The import fails with ``error`` and leaves the published rows as they were."""
        before = list(PropertyAccount.objects.order_by("pk").values())
        with self.assertRaisesMessage(CommandError, error):
            self.run_import(command, *flags)
        self.assertEqual(ImportOperation.objects.latest("started_at").status, "failed")
        self.assertEqual(list(PropertyAccount.objects.order_by("pk").values()), before)

    def kept_zips(self, operation: ImportOperation) -> set[str]:
        """The names of the zips in the operation's copy of the download folder."""
        copy = self.downloads / ".imports" / str(operation.pk)
        return {path.name for path in copy.glob("*.zip")}


class RestoredFilesTests(RecoveredFilesTestCase):
    """The first export is published, then the second, and then the first is restored."""

    def publish_both(self) -> ImportOperation:
        first = self.publish_export(FIRST)
        self.publish_export(SECOND, REFRESH, "--force")
        self.downloaded.clear()
        return first

    def assert_every_import_loads(self, export: Export, *flags: str) -> None:
        """Each property import publishes ``export``'s files and downloads nothing."""
        for command in (CAD, PARCELS, REFRESH):
            with self.subTest(command, flags=flags):
                operation = self.run_import(command, *flags)

                self.assert_published(
                    operation,
                    export,
                    cad=command != PARCELS,
                    parcels=command != CAD,
                    replaced=export not in self.offered and KEPT not in flags,
                )
        self.assertEqual(self.downloaded, [])

    def test_imports_without_a_download_load_the_restored_files(self):
        self.restore_and_apply(self.publish_both())

        self.assert_every_import_loads(FIRST, KEPT)
        self.assert_published(self.run_import(CAD, KEPT, "--skip-extract"), FIRST, parcels=False)

    def test_a_zip_that_was_replaced_is_not_advised_again(self):
        """The parcel zip in the download folder is that of the replaced dataset (#605)."""
        first = self.publish_export(FIRST, CAD)
        (self.downloads / SECOND.names[1]).write_bytes(SECOND.parcels)
        self.publish_export(SECOND, REFRESH, "--force")
        self.restore_and_apply(first)

        with self.assertRaises(CommandError) as raised:
            self.run_import(PARCELS, KEPT)

        message = str(raised.exception)
        self.assertIn("no BCAD GIS archive or extracted parcel directory", message)
        self.assertEqual(
            message.partition(". ")[2],
            "Drop --skip-download to fetch BCAD's newest GIS archive, which is refused unless it "
            "is of 2026.",
        )

    def test_the_year_of_a_zip_that_was_replaced_is_not_advised(self):
        """Only the download folder has the zip of 2026. The import leaves it out."""
        first = self.publish_export(FIRST, CAD)
        (self.downloads / SECOND.names[1]).write_bytes(SECOND.parcels)
        self.publish_export(SECOND, REFRESH, "--force")
        self.restore_and_apply(first)
        folder = self.extracted / "gis" / "2025"
        folder.mkdir(parents=True)
        write_fixture_shapefile(folder / "Parcels.shp")

        with self.assertRaises(CommandError) as raised:
            self.run_import("enrich_brazos_coordinates", "--year", "2026", KEPT)

        message = str(raised.exception)
        self.assertIn("archive not found", message)
        self.assertIn("bcad_gis_2025.zip", message)
        self.assertNotIn("name the year of an archive already on disk", message)

    def test_imports_after_a_history_import_load_the_restored_files(self):
        first = self.publish_both()
        self.load_history()
        self.restore_and_apply(first)

        self.assert_every_import_loads(FIRST, KEPT)

    def test_downloading_imports_after_a_history_import_load_the_restored_files(self):
        first = self.publish_both()
        self.load_history()
        self.restore_and_apply(first)

        self.assert_every_import_loads(FIRST)

    def test_imports_after_a_tax_rate_import_load_the_restored_files(self):
        first = self.publish_both()
        self.load_rates()
        self.restore_and_apply(first)

        self.assert_every_import_loads(FIRST, KEPT)

    def test_a_history_import_after_the_recovery_loads_the_restored_values(self):
        first = self.publish_both()
        self.load_history()
        self.assertEqual(self.history(), [SECOND.value])
        self.restore_and_apply(first)

        self.load_history(KEPT)

        self.assertEqual(self.history(), [FIRST.value])

    def test_the_parcels_of_the_replaced_dataset_are_not_loaded(self):
        self.assert_no_parcels_after()

    def test_the_parcels_that_a_history_import_kept_are_not_loaded(self):
        self.assert_no_parcels_after(self.load_history)

    def assert_no_parcels_after(self, *between: Callable[[], object]) -> None:
        first = self.publish_export(FIRST, CAD)
        self.publish_export(SECOND, REFRESH, "--force")
        for each in between:
            each()

        recovery = self.restore_and_apply(first)

        self.assertEqual(self.kept_zips(recovery), {FIRST.names[0]})
        self.assert_fails(PARCELS, KEPT, error="no BCAD GIS archive or extracted")

    def test_an_older_parcel_zip_in_the_download_folder_is_loaded_with_a_warning(self):
        (self.downloads / THIRD.names[1]).write_bytes(THIRD.parcels)
        first = self.publish_export(FIRST, CAD)
        second = self.publish_export(SECOND, REFRESH, "--force")
        self.restore_and_apply(first)

        operation = self.run_import(PARCELS, KEPT)

        self.assertNotIn(self.longitude(2026), (None, self.longitudes[SECOND]))
        (warning,) = operation.warnings
        for text in (sha256(THIRD.parcels), sha256(SECOND.parcels), str(second.pk), "superseded"):
            self.assertIn(text, warning)

    def test_the_zip_of_a_year_that_only_a_history_import_loaded_is_still_there(self):
        older = Export(5, year=2024)
        self.offered = (older,)
        self.load_history(year=2024)
        self.restore_and_apply(self.publish_both())

        operation = self.run_import(CAD, KEPT)

        self.assert_published(operation, FIRST, parcels=False)
        self.assertEqual(self.kept_zips(operation), {*FIRST.names, older.names[0]})

    def test_a_recovery_that_is_not_applied_changes_nothing(self):
        self.assertEqual(self.restore(self.publish_both()).status, "prepared")

        self.assert_every_import_loads(SECOND, KEPT)


class RejectedRecoveryTests(RecoveredFilesTestCase):
    """A dataset of 2025 is replaced by one of 2026, and a recovery of it is rejected (#410)."""

    def setUp(self):
        super().setUp()
        first = self.publish_export(EARLIER)
        self.publish_export(SECOND)
        candidate = ImportCandidate.objects.get(operation=self.restore(first))
        self._review(candidate, "rejected")
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "rejected")

    def test_a_property_import_loads_the_files_without_a_warning(self):
        operation = self.run_import(CAD, KEPT, "--year", "2025")

        operation.refresh_from_db()
        self.assertEqual(operation.status, "published")
        self.assert_published(operation, EARLIER, parcels=False)

    def test_a_history_import_loads_the_files_without_a_warning(self):
        self.load_history(KEPT, year=2025)

        rows = AssessmentHistory.objects.filter(county="brazos", tax_year=2025)
        self.assertEqual([row.assessed_value for row in rows], [EARLIER.value])


class EarlierYearTests(RecoveredFilesTestCase):
    """A dataset of an earlier year is restored, and imports are given no year."""

    def restore_after(self, *between: Callable[[], object]) -> ImportOperation:
        """Publish 2025 and then 2026, run what comes ``between``, and restore 2025."""
        first = self.publish_export(EARLIER)
        self.publish_export(SECOND)
        for each in between:
            each()
        recovery = self.restore_and_apply(first)
        self.assertEqual(self.kept_zips(recovery), set(EARLIER.names))
        self.downloaded.clear()
        return recovery

    def assert_the_restored_year_is_loaded(self, *flags: str) -> None:
        for command in (CAD, REFRESH):
            operation = self.run_import(command, KEPT, *flags)

            self.assert_published(operation, EARLIER, parcels=command == REFRESH)

    def test_the_restored_year_is_loaded(self):
        self.restore_after()

        self.assert_the_restored_year_is_loaded()

    def test_the_restored_year_is_loaded_after_a_history_import(self):
        self.restore_after(self.load_history)

        self.assert_the_restored_year_is_loaded()

    def test_a_dataset_under_two_later_ones_is_restored_alone(self):
        earliest = Export(5, year=2024)
        first = self.publish_export(earliest)
        self.publish_export(EARLIER)
        self.publish_export(SECOND)
        self.restore_and_apply(first)

        self.assert_published(self.run_import(CAD, KEPT), earliest, parcels=False)

    def assert_a_corrected_export_is_downloaded(self) -> None:
        self.offered = (EARLIER, THIRD)

        operation = self.run_import(REFRESH)

        self.assertEqual(self.downloaded, list(THIRD.names))
        self.assert_published(operation, THIRD)

    def test_a_corrected_export_of_the_replaced_year_is_downloaded(self):
        self.restore_after()

        self.assert_a_corrected_export_is_downloaded()

    def test_a_corrected_export_is_downloaded_after_a_history_import(self):
        self.restore_after(self.load_history)

        self.assert_a_corrected_export_is_downloaded()

    def test_naming_the_restored_year_loads_it_after_the_replaced_zip_was_downloaded_again(self):
        self.restore_after()
        self.load_history()
        self.assertEqual(self.downloaded, [SECOND.names[0]])

        self.assert_the_restored_year_is_loaded("--year", "2025")

    def test_a_recovery_that_is_restored_leaves_out_what_the_first_one_replaced(self):
        first = self.publish_export(EARLIER, CAD)
        self.publish_export(SECOND, CAD)
        recovery = self.restore_and_apply(first)
        self.publish_export(Export(6, year=2025), CAD, "--force")
        self.offered = (SECOND,)
        self.downloaded.clear()
        self.load_history()
        self.assertEqual(self.downloaded, [SECOND.names[0]])

        again = self.restore_and_apply(recovery)

        self.assertEqual(self.kept_zips(again), {EARLIER.names[0]})
        self.assert_published(self.run_import(CAD, KEPT), EARLIER, parcels=False)


class PlacedZipTests(RecoveredFilesTestCase):
    """The replaced dataset's zip was placed in the download folder by hand and is still there."""

    def publish_under_a_placed_zip(self) -> tuple[ImportOperation, ImportOperation]:
        first = self.publish_export(EARLIER, CAD)
        self.place_certified_zip(SECOND)
        return first, self.publish_export(SECOND, CAD, KEPT)

    def assert_the_placed_zip_is_not_loaded(self) -> None:
        # The second import starts from a copy that is not the recovery's own.
        for _ in range(2):
            self.assert_published(self.run_import(CAD, KEPT), EARLIER, parcels=False)

    def test_the_placed_zip_is_not_loaded(self):
        first, _ = self.publish_under_a_placed_zip()
        self.restore_and_apply(first)

        self.assert_the_placed_zip_is_not_loaded()

    def test_the_placed_zip_is_not_loaded_when_the_newest_copy_was_damaged(self):
        first, second = self.publish_under_a_placed_zip()
        copy = self.downloads / ".imports" / str(second.pk)
        (copy / SECOND.names[0]).write_bytes(b"damaged")
        self.restore_and_apply(
            first, f"Retained sources of {second.pk} are unavailable; copied the base root"
        )

        self.assert_the_placed_zip_is_not_loaded()

    def test_the_placed_zip_stays_out_when_the_restored_one_is_replaced(self):
        first, _ = self.publish_under_a_placed_zip()
        self.restore_and_apply(first)

        for number in (6, 7):
            newer = Export(number, year=2025)
            self.place_certified_zip(newer)

            operation = self.run_import(CAD, KEPT)

            self.assert_published(operation, newer, parcels=False)
            self.assertEqual(self.kept_zips(operation), {newer.names[0]})
        (self.downloads / newer.names[0]).unlink()
        self.assert_fails(CAD, KEPT, error="archive not found")

    def test_a_lost_copy_of_the_restored_zip_is_reported_when_that_zip_is_replaced(self):
        first, _ = self.publish_under_a_placed_zip()
        recovery = self.restore_and_apply(first)
        shutil.rmtree(self.downloads / ".imports" / str(recovery.pk))
        self.place_certified_zip(Export(6, year=2025))

        operation = self.run_import(CAD, KEPT)

        self.assertIn(
            f"Retained sources of {recovery.pk} are unavailable; copied the base root",
            operation.warnings,
        )


class ExtractedFilesTests(RecoveredFilesTestCase):
    """What a recovery does with the files that came out of a zip."""

    def unpack(self, export: Export) -> None:
        """Put the files of the export's zips in the folders for extracted files by hand."""
        year = str(export.year)
        for content, folder in ((export.certified, year), (export.parcels, f"gis/{year}")):
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                archive.extractall(self.extracted / folder)

    def dry_run(self, command: str, export: Export) -> None:
        self.offered = (export,)
        self.assertEqual(self.run_import(command, "--force", "--dry-run").status, "completed")

    def assert_restored_without_a_zip(
        self,
        *,
        before_the_second: Callable[[], object] = lambda: None,
        after_the_second: Callable[[], object] = lambda: None,
    ) -> None:
        """Publish the first export from its extracted files, then the second, and restore it."""
        self.unpack(FIRST)
        first = self.run_import(CAD, KEPT, "--skip-extract")
        self.assert_home(FIRST, parcels=False)
        before_the_second()
        self.publish_export(SECOND, CAD)
        self.load_history()
        after_the_second()

        recovery = self.restore_and_apply(first)

        self.assertEqual(self.kept_zips(recovery), set())
        self.assert_fails(CAD, KEPT, error="archive not found")
        # Another file added to the download folder does not bring the second export's zip back.
        (self.downloads / "bcad_certified_2016.zip").write_bytes(b"unrelated")
        self.assert_fails(CAD, KEPT, error="archive not found")
        self.run_import(CAD, KEPT, "--skip-extract")
        self.assert_home(FIRST, parcels=False)

    def test_a_dataset_without_a_zip_is_restored_without_the_replaced_zip(self):
        self.assert_restored_without_a_zip()

    def test_a_dataset_without_a_zip_is_restored_without_a_placed_zip(self):
        self.assert_restored_without_a_zip(
            before_the_second=lambda: self.place_certified_zip(SECOND)
        )

    def test_a_dataset_without_a_zip_is_restored_without_the_zip_of_a_dry_run(self):
        self.assert_restored_without_a_zip(after_the_second=lambda: self.dry_run(CAD, THIRD))

    def test_a_zip_of_the_files_that_the_replaced_dataset_was_loaded_from_is_not_loaded(self):
        first = self.publish_export(EARLIER)
        self.unpack(SECOND)
        second = self.run_import(REFRESH, KEPT, "--skip-extract")
        self.assert_home(SECOND, parcels=True)
        self.assertEqual(self.kept_zips(second), set(EARLIER.names))
        self.offered = (EARLIER, SECOND)
        self.load_history()
        self.dry_run(REFRESH, SECOND)

        recovery = self.restore_and_apply(first)

        self.assertEqual(self.kept_zips(recovery), set(EARLIER.names))
        for command in (CAD, REFRESH):
            self.assert_published(
                self.run_import(command, KEPT), EARLIER, parcels=command == REFRESH
            )

    def test_unpacked_files_that_an_earlier_recovery_replaced_are_not_loaded(self):
        first = self.publish_export(EARLIER, CAD)
        self.unpack(SECOND)
        self.run_import(CAD, KEPT, "--skip-extract")
        self.assert_home(SECOND, parcels=False)
        self.restore_and_apply(first)
        restored = Export(6, year=2025)
        third = self.publish_export(restored, CAD, "--force")
        self.publish_export(Export(7), CAD, "--force")
        self.restore_and_apply(third)

        operation = self.run_import(CAD, KEPT, "--skip-extract")

        self.assert_published(operation, restored, parcels=False)

    def test_the_files_of_a_dry_run_are_not_read_beside_the_restored_ones(self):
        first = self.publish_export(FIRST)
        self.publish_export(SECOND, REFRESH, "--force")
        self.dry_run(REFRESH, Export(7, layer="Lots"))

        recovery = self.restore_and_apply(first)

        self.assertEqual(self.kept_zips(recovery), set(FIRST.names))
        copy = self.extracted / ".imports" / str(recovery.pk)
        with zipfile.ZipFile(io.BytesIO(FIRST.certified)) as archive:
            self.assertEqual(
                {path.name for path in (copy / "2026").iterdir()}, set(archive.namelist())
            )
        self.assertEqual([path.name for path in copy.rglob("*.shp")], ["Parcels.shp"])
        for command in (CAD, REFRESH):
            operation = self.run_import(command, KEPT, "--skip-extract")

            self.assert_published(operation, FIRST, parcels=command == REFRESH)
