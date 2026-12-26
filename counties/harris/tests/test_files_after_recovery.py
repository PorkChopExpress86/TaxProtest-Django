"""Which files a Harris import loads once a recovery is applied (#357).

Cases run the real commands against a fake HCAD site with the clock at January 2027, then recover
and apply through the Candidate lifecycle. The newest files on disk are then those of the dataset
that was replaced. Each release has values of its own and shares no file with another release, and
an import's own record names the zip that it loaded, because the published rows look right after an
import that failed.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import zipfile
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.utils import timezone

from counties.common.import_recovery import ReplayRejected, copy_exact_source
from counties.common.import_review import captured_binding, review_candidate
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.etl_pipeline.candidate import source_roots
from counties.harris.etl_pipeline.tests.test_harris_import import extracted
from counties.harris.etl_pipeline.tests.test_import_publication import publish_baseline
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG
from counties.harris.tests.jur_exempt_sources import TAX_YEAR, write_archive
from counties.harris.tests.test_default_import_year import (
    ACCOUNT,
    AREAS,
    BUILDINGS,
    OWNERS,
    PARCELS,
    UNDATED_PARCELS,
    building_files,
    owners_text,
    parcels_zip,
    zipped,
)
from counties.harris.tests.test_load_gis_data import parcel_layer
from counties.harris.tests.test_mixed_year_recovery import MixedYearTestCase
from counties.harris.tests.test_unrecorded_source_year import (
    BUILDING_RUN,
    GIS_RUN,
    KEPT,
    buildings_warning,
    parcels_warning,
)

FULL_RUN = ("etl_pipeline", "run")
BUILDING_COMMAND = ("import_building_data", KEPT)


@dataclass(frozen=True)
class Release:
    """One version of HCAD's files. ``number`` tells its values and bytes from any other's."""

    number: int
    year: int = 2026
    #: Whether the building zip has one more file of features than other releases have.
    detailed: bool = False

    @property
    def rows(self) -> tuple[int, int, str, float]:
        """The value, living area, feature and longitude of the one home."""
        number = self.number
        return 200000 + number, 1500 + number, f"F{number}", round(-95.4 - number / 100, 3)

    @cached_property
    def members(self) -> dict[str, dict[str, bytes]]:
        value, area, feature, longitude = self.rows
        features = f"acct\tbld_num\tcd\n{ACCOUNT}\t1\t"
        buildings = {
            "building_res.txt": f"acct\tbld_num\theat_ar\n{ACCOUNT}\t1\t{area}\n",
            "fixtures.txt": "acct\tbld_num\ttype\tunits\n"
            f"{ACCOUNT}\t1\tRMB\t{self.number}\n{ACCOUNT}\t1\tRMF\t2\n",
            "extra_features.txt": f"{features}{feature}\n",
        }
        if self.detailed:
            buildings["extra_features_detail1.txt"] = f"{features}D{self.number}\n"
        owners = f"acct\tyr\tstate_class\ttot_appr_val\n{ACCOUNT}\t{self.year}\tA1\t{value}\n"
        # With more line ends in each release, as some files of two layers are the same.
        parcels = {
            name: content + b"\n" * self.number
            for name, content in parcel_layer(longitude, "ParcelsCity.shp").items()
        }
        return {
            OWNERS: {"real_acct.txt": owners.encode()},
            BUILDINGS: {name: text.encode() for name, text in buildings.items()},
            PARCELS: parcels,
        }

    @cached_property
    def zips(self) -> dict[str, bytes]:
        return {source: zipped(members) for source, members in self.members.items()}


FIRST, SECOND, THIRD = Release(1), Release(2), Release(3)
OLDER = Release(4)


def filename(source_id: str) -> str:
    return DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).filename


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class RecoveredFilesTestCase(MixedYearTestCase):
    def setUp(self):
        super().setUp()
        publish_baseline()
        self.enter_january()

    def post(self, release: Release) -> None:
        """Serve the release's files as HCAD's files for its year."""
        for source_id, content in release.zips.items():
            self.site[self.url(release.year, source_id)] = content
        self.site[UNDATED_PARCELS] = release.zips[PARCELS]

    def place_zips(self, release: Release) -> None:
        """Put the release's zips in the download folder by hand."""
        for source_id, content in release.zips.items():
            self.place(filename(source_id), content)

    def publish_release(self, release: Release, *flags: str) -> ImportOperation:
        self.post(release)
        operation = self.publish_files(*FULL_RUN, "--year", str(release.year), *flags)
        self.assertEqual(self.rows(), release.rows)
        return operation

    def restore_and_apply(self, operation: ImportOperation) -> ImportOperation:
        recovery = self.restore(operation)
        self.apply(recovery)
        return recovery

    def rows(self) -> tuple[int, int, str, float]:
        home = PropertyRecord.objects.get()
        return (
            home.value,
            BuildingDetail.objects.get().heat_area,
            ExtraFeature.objects.get().feature_code,
            round(float(home.longitude), 3),
        )

    def assert_loads(
        self,
        release: Release,
        *command: str,
        sources: tuple[str, ...] = (BUILDINGS,),
        warnings: tuple[str, ...] = (),
        dated: bool = True,
    ) -> ImportOperation:
        """Run an import. It publishes the release's own ``sources``, with exactly ``warnings``."""
        operation = self.run_command(*command)
        self.assertEqual((operation.status, operation.errors), ("published", []))
        self.assertEqual(
            {
                item["source_id"]: item["sha256"]
                for item in operation.candidate.sources
                if item["path"].endswith(".zip") and "source_operation_id" not in item
            },
            {source_id: sha256(release.zips[source_id]) for source_id in sources},
        )
        self.assertEqual(self.file_warnings(operation), list(warnings))
        recorded = operation.evidence.get("acquired_sources", {})
        self.assertEqual(
            {name: entry["source_year"] for name, entry in recorded.items()},
            {filename(source_id): release.year for source_id in sources} if dated else {},
        )
        self.assertEqual(self.rows(), release.rows)
        return operation

    def file_warnings(self, operation: ImportOperation) -> list[str]:
        """Every warning but the two that these imports give whatever file they load."""
        others = ("No 2026 assessment history", "No 2025 assessment history", " source not found ")
        return [text for text in operation.warnings if not any(other in text for other in others)]

    def assert_stores_coordinates(self, release: Release) -> None:
        """``load_gis_data --skip-download`` stores the release's coordinates, from its layer."""
        PropertyRecord.objects.update(longitude=-90)
        operation = self.run_command("load_gis_data", KEPT)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        (loaded,) = [
            item["sha256"]
            for item in operation.evidence["sources"]
            if item["path"].endswith(".shp")
        ]
        self.assertEqual(loaded, sha256(release.members[PARCELS]["ParcelsCity.shp"]))
        self.assertEqual(self.rows()[3], release.rows[3])

    def copies(self, operation: ImportOperation) -> list[Path]:
        """The operation's own copies of the download folder and of the extracted files."""
        return [root / ".imports" / str(operation.pk) for root in source_roots()]


class RestoredFilesTests(RecoveredFilesTestCase):
    """The first release is published, then the second, and then the first is restored."""

    def test_every_import_without_a_download_loads_the_restored_files(self):
        first = self.publish_release(FIRST)
        self.publish_release(SECOND)
        self.restore_and_apply(first)

        every = (OWNERS, BUILDINGS, PARCELS)
        for command, sources in (
            ((*BUILDING_RUN, KEPT), (BUILDINGS,)),
            ((*GIS_RUN, KEPT), (PARCELS,)),
            ((*FULL_RUN, KEPT, "--year", "2026"), every),
            (BUILDING_COMMAND, (BUILDINGS,)),
        ):
            with self.subTest(command):
                self.assert_loads(FIRST, *command, sources=sources)

    def test_older_zips_in_the_download_folder_are_not_loaded(self):
        self.place_zips(OLDER)
        first = self.publish_release(FIRST)
        self.publish_release(SECOND)
        self.restore_and_apply(first)

        self.assert_loads(FIRST, *BUILDING_RUN, KEPT)
        self.assert_stores_coordinates(FIRST)

    def test_zips_of_the_replaced_release_in_the_download_folder_are_not_loaded(self):
        first = self.publish_release(FIRST)
        self.place_zips(SECOND)
        self.publish_release(SECOND, KEPT)
        self.restore_and_apply(first)

        for _ in range(2):
            self.assert_loads(FIRST, *BUILDING_RUN, KEPT)
        self.assert_stores_coordinates(FIRST)

    def test_a_year_that_was_never_recorded_is_still_warned_about(self):
        self.place_zips(FIRST)
        first = self.publish_release(FIRST, KEPT)
        self.publish_release(SECOND)
        self.restore_and_apply(first)

        for command, source_id, warning in (
            ((*BUILDING_RUN, KEPT), BUILDINGS, buildings_warning(2026)),
            ((*BUILDING_RUN, KEPT), BUILDINGS, buildings_warning(2026)),
            ((*GIS_RUN, KEPT), PARCELS, parcels_warning(2026)),
        ):
            self.assert_loads(
                FIRST, *command, sources=(source_id,), warnings=(warning,), dated=False
            )

    def test_restored_parcels_without_a_year_keep_their_mark(self):
        self.post(FIRST)
        del self.site[self.url(2026, PARCELS)]
        first = self.publish_files(*FULL_RUN, "--year", "2026")
        self.publish_release(SECOND)
        self.restore_and_apply(first)

        for _ in range(2):
            operation = self.run_command(*GIS_RUN, KEPT)

            self.assertEqual((operation.status, self.file_warnings(operation)), ("published", []))
            self.assertTrue(self.parcels_unconfirmed(operation))
            self.assertEqual(self.rows(), FIRST.rows)

    def test_a_building_import_without_a_year_loads_the_restored_year(self):
        earlier = Release(1, year=2025)
        first = self.publish_release(earlier)
        self.publish_release(SECOND)
        self.restore_and_apply(first)

        operation = self.assert_loads(earlier, *BUILDING_RUN, KEPT)

        self.assertEqual(operation.requested_year, 2025)

    def test_after_two_recoveries_the_files_of_the_last_one_applied_are_loaded(self):
        first = self.publish_release(FIRST)
        second = self.publish_release(SECOND)
        self.restore_and_apply(first)
        self.restore_and_apply(second)

        self.assert_loads(SECOND, *BUILDING_RUN, KEPT)
        self.assert_stores_coordinates(SECOND)

    def test_the_restored_files_are_found_after_a_source_cleanup(self):
        first = self.publish_release(FIRST)
        second = self.publish_release(SECOND)
        recovery = self.restore_and_apply(first)

        with patch(
            "counties.common.import_retention.timezone.now",
            return_value=timezone.now() + timedelta(days=91),
        ):
            call_command(
                "cleanup_import_sources", county="harris", reason="Expired", stdout=io.StringIO()
            )
        # Else the cleanup stays the newest operation, ahead of the import below.
        ImportOperation.objects.filter(intent="source_cleanup").update(started_at=timezone.now())

        self.assertEqual(
            [folder.exists() for each in (first, second) for folder in self.copies(each)],
            [False] * 4,
        )
        self.assertEqual([folder.exists() for folder in self.copies(recovery)], [True] * 2)
        self.assert_loads(FIRST, *BUILDING_RUN, KEPT)

    def test_a_zip_placed_after_the_recovery_was_prepared_is_loaded(self):
        first = self.publish_release(FIRST)
        self.publish_release(SECOND)
        recovery = self.restore(first)
        self.place(filename(BUILDINGS), THIRD.zips[BUILDINGS])
        self.apply(recovery)

        for release in (THIRD, OLDER):
            self.place(filename(BUILDINGS), release.zips[BUILDINGS])
            for _ in range(2):
                operation = self.run_command(*BUILDING_RUN, KEPT)

                self.assertEqual(operation.status, "published")
                self.assertEqual(self.file_warnings(operation), [buildings_warning(2026)])
                self.assertEqual(self.rows()[1:3], release.rows[1:3])
        self.assert_stores_coordinates(FIRST)

    def test_extracted_files_without_a_zip_are_restored_without_any_other_zip(self):
        self.place_zips(FIRST)
        self.call("etl_pipeline", "extract")
        shutil.rmtree(self.root / "downloads")
        first = self.publish_release(FIRST, KEPT, "--skip-extract")
        self.publish_release(SECOND)
        self.post(THIRD)
        self.run_command(*FULL_RUN, "--year", "2026", "--dry-run")
        recovery = self.restore_and_apply(first)

        downloads, _ = self.copies(recovery)
        self.assertEqual(list(downloads.iterdir()), [])
        with self.assertRaises(CommandError):
            self.call(*BUILDING_RUN, KEPT)
        self.assertIn("Failed extractions: Real Building Land", self.last_operation().errors)
        operation = self.run_command(*BUILDING_COMMAND)
        self.assertEqual(operation.status, "published")
        self.assertEqual(self.file_warnings(operation), [buildings_warning(2026)])
        self.assertEqual(self.rows(), FIRST.rows)


class ImportBetweenTests(RecoveredFilesTestCase):
    """An import without a candidate of its own ran after the replaced release was published.

    All but the tax import kept a copy of source files that are newer than the restored ones.
    """

    def setUp(self):
        super().setUp()
        self.first = self.publish_release(FIRST)
        self.publish_release(SECOND)

    def dry_run(self) -> None:
        operation = self.run_command(*FULL_RUN, KEPT, "--year", "2026", "--dry-run")
        self.assertEqual(operation.status, "completed")

    def dry_run_that_downloads_a_newer_release(self) -> None:
        self.post(THIRD)
        operation = self.run_command(*FULL_RUN, "--year", "2026", "--dry-run")
        self.assertEqual(operation.status, "completed")

    def store_coordinates(self) -> None:
        self.assert_stores_coordinates(SECOND)

    def download_newer_coordinates(self) -> None:
        self.post(THIRD)
        # The command asks for the parcels of the real clock's year first.
        operation = self.run_command("load_gis_data")
        self.assertEqual(operation.status, "completed")
        self.assertEqual(self.rows()[3], THIRD.rows[3])

    def import_tax_rows(self) -> None:
        write_archive(self.root / "downloads" / "Real_jur_exempt.zip", "newer")
        operation = self.run_command(
            "import_hcad_jur_exempt", "--all-accounts", "--tax-year", str(TAX_YEAR)
        )
        self.assertEqual(operation.status, "completed")

    def test_the_restored_files_are_loaded_after_an_import_without_a_candidate(self):
        (self.root / "downloads").mkdir(exist_ok=True)
        for between in (
            self.dry_run,
            self.dry_run_that_downloads_a_newer_release,
            self.store_coordinates,
            self.download_newer_coordinates,
            self.import_tax_rows,
        ):
            with self.subTest(between.__name__):
                between()
                self.restore_and_apply(self.first)

                self.assert_stores_coordinates(FIRST)
                self.assert_stores_coordinates(FIRST)
                self.assert_loads(FIRST, *BUILDING_COMMAND)
                self.assert_loads(FIRST, *BUILDING_RUN, KEPT)
                self.publish_release(SECOND)

    def test_a_recovery_counts_from_when_it_was_applied(self):
        for between in (self.dry_run, self.dry_run_that_downloads_a_newer_release):
            with self.subTest(between.__name__):
                recovery = self.restore(self.first)
                between()
                self.apply(recovery)

                self.assert_loads(FIRST, *BUILDING_RUN, KEPT)
                self.assert_stores_coordinates(FIRST)
                self.publish_release(SECOND)


class RecoveryNotAppliedTests(RecoveredFilesTestCase):
    """A recovery supplies nothing until it is applied, and no warning names it."""

    def setUp(self):
        super().setUp()
        self.first = self.publish_release(FIRST)
        self.publish_release(SECOND)

    def assert_the_newest_files_are_loaded(self) -> None:
        self.assert_loads(SECOND, *BUILDING_RUN, KEPT)
        self.assert_stores_coordinates(SECOND)

    def test_a_prepared_recovery(self):
        self.restore(self.first)

        self.assert_the_newest_files_are_loaded()

    def test_a_rejected_recovery(self):
        recovery = self.restore(self.first)
        review_candidate(
            recovery.candidate,
            user=self.operator,
            reason="Not needed",
            decision="rejected",
            expected_binding=captured_binding(recovery.candidate),
        )

        self.assert_the_newest_files_are_loaded()

    def test_a_recovery_that_waits_for_review(self):
        lost = PropertyRecord.objects.create(
            account_number="P200", is_residential=True, is_data_ready=True
        )

        recovery = self.recover(self.first)

        self.assertEqual(recovery.status, "awaiting_review")
        lost.delete()
        self.assert_the_newest_files_are_loaded()

    def test_a_recovery_that_stopped_while_it_copied(self):
        copies = iter((copy_exact_source, copy_exact_source))

        def copy_until_the_disk_fills(*arguments) -> None:
            copy = next(copies, None)
            if copy is None:
                raise OSError("No space left on device")
            copy(*arguments)

        with (
            patch(
                "counties.harris.etl_pipeline.candidate.copy_exact_source",
                copy_until_the_disk_fills,
            ),
            self.assertRaisesMessage(ReplayRejected, "No space left on device"),
        ):
            self.recover(self.first)

        self.assert_the_newest_files_are_loaded()
        self.restore_and_apply(self.first)
        self.assert_loads(FIRST, *BUILDING_RUN, KEPT)

    def test_a_refused_recovery_copies_nothing(self):
        def drop_the_parcels(candidate: ImportCandidate) -> None:
            candidate.sources = [item for item in candidate.sources if item["source_id"] != PARCELS]

        def limit_the_property_file(candidate: ImportCandidate) -> None:
            candidate.request["property_file"] = {"append": False, "limit": 5}

        for change, error in (
            (drop_the_parcels, "Retained full Harris inputs are unavailable for GIS Parcels"),
            (limit_the_property_file, "unavailable for append or limited publications"),
        ):
            with self.subTest(change.__name__):
                candidate = ImportCandidate.objects.get(operation=self.first)
                change(candidate)
                candidate.save()

                with self.assertRaisesMessage(ReplayRejected, error):
                    self.recover(self.first)

                recovery = self.last_operation()
                self.assertEqual((recovery.intent, recovery.status), ("recovery", "failed"))
                self.assertEqual([copy.exists() for copy in self.copies(recovery)], [False] * 2)


class RestoredDatasetAloneTests(RecoveredFilesTestCase):
    """A recovery reads the restored release's files and none of another one."""

    def test_one_more_file_of_features_in_a_newer_zip_is_not_restored(self):
        first = self.publish_release(FIRST)
        detailed = Release(5, detailed=True)
        self.post(detailed)
        self.publish_files(*FULL_RUN, "--year", "2026")
        self.assertEqual(ExtraFeature.objects.get().feature_code, "D5")

        for case in ("published", "only in a later dry run"):
            with self.subTest(case):
                recovery = self.restore(first)

                _, files = self.copies(recovery)
                folder = files / extracted(self.root, BUILDINGS).name
                self.assertEqual(
                    {path.name: path.read_bytes() for path in folder.iterdir()},
                    FIRST.members[BUILDINGS],
                )
                self.apply(recovery)
                self.assertEqual(self.rows(), FIRST.rows)
                self.publish_release(SECOND)
                self.post(Release(6, detailed=True))
                operation = self.run_command(*FULL_RUN, "--year", "2026", "--dry-run")
                self.assertEqual(operation.status, "completed")

    def test_a_damaged_or_deleted_copy_does_not_stop_a_recovery(self):
        def damage(folder: Path) -> None:
            for path in folder.rglob("*"):
                if path.is_file():
                    path.write_bytes(b"damaged")

        def make_unreadable(folder: Path) -> None:
            for path in folder.rglob("*"):
                if path.is_file():
                    self.addCleanup(path.chmod, path.stat().st_mode)
                    path.chmod(0)

        for placed in (False, True):
            for change in (damage, make_unreadable, shutil.rmtree):
                with self.subTest(change=change.__name__, first_was_placed_by_hand=placed):
                    if placed:
                        self.place_zips(FIRST)
                    first = self.publish_release(FIRST, *([KEPT] if placed else []))
                    second = self.publish_release(SECOND)
                    for folder in self.copies(second):
                        change(folder)

                    recovery = self.restore(first)

                    unavailable = f"Retained sources of {second.pk} are unavailable; "
                    self.assertEqual(
                        self.file_warnings(recovery), [f"{unavailable}copied the base root"]
                    )
                    self.apply(recovery)
                    # The second import starts from a copy that is not the recovery's own.
                    for _ in range(2):
                        self.assert_loads(
                            FIRST,
                            *BUILDING_RUN,
                            KEPT,
                            warnings=(buildings_warning(2026),) if placed else (),
                            dated=not placed,
                        )
                    self.assert_stores_coordinates(FIRST)


class NestedFolderTests(RecoveredFilesTestCase):
    """A dataset was loaded from two files of one name, in two folders of a source (#417)."""

    #: A folder with the source folder's own name, and one with another name.
    FOLDERS = ("Real_building_land", "sub")
    FEATURES = "extra_features.txt"
    MORE_FEATURES = f"acct\tbld_num\tcd\n{ACCOUNT}\t1\tPOOL\n{ACCOUNT}\t1\tSPA\n".encode()

    def features(self) -> set[str]:
        return set(ExtraFeature.objects.values_list("feature_code", flat=True))

    def place_extracted(self, source_id: str, members: dict[str, bytes]) -> None:
        for name, content in members.items():
            path = extracted(self.root, source_id) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def publish_extracted(self, *others: tuple[str, dict[str, bytes]]) -> ImportOperation:
        """Publish the first release from extracted files alone, with ``others`` among them."""
        for source_id, members in (*FIRST.members.items(), *others):
            self.place_extracted(source_id, members)
        return self.publish_files(*FULL_RUN, KEPT, "--skip-extract", "--year", "2026")

    def assert_every_feature_comes_back(self, first: ImportOperation) -> None:
        self.assertEqual(self.features(), {"F1", "POOL", "SPA"})
        self.publish_files(*BUILDING_RUN, KEPT)
        self.assertEqual(self.features(), {"F2"})

        self.apply(self.restore(first))

        self.assertEqual(self.features(), {"F1", "POOL", "SPA"})

    def test_extracted_features_without_a_zip(self):
        for folder in self.FOLDERS:
            with self.subTest(folder):
                shutil.rmtree(self.root / "downloads", ignore_errors=True)
                shutil.rmtree(extracted(self.root, BUILDINGS), ignore_errors=True)
                first = self.publish_extracted(
                    (BUILDINGS, {f"{folder}/{self.FEATURES}": self.MORE_FEATURES})
                )
                self.place(filename(BUILDINGS), SECOND.zips[BUILDINGS])

                self.assert_every_feature_comes_back(first)

    def test_features_in_one_zip(self):
        for folder in self.FOLDERS:
            with self.subTest(folder):
                self.place_zips(FIRST)
                members = FIRST.members[BUILDINGS]
                nested = {f"{folder}/{self.FEATURES}": self.MORE_FEATURES}
                self.place(filename(BUILDINGS), zipped({**members, **nested}))
                first = self.publish_files(*FULL_RUN, KEPT, "--year", "2026")
                self.place(filename(BUILDINGS), SECOND.zips[BUILDINGS])

                self.assert_every_feature_comes_back(first)

    def homes(self) -> list[tuple[str, int]]:
        """Each home with its living area."""
        rows = BuildingDetail.objects.order_by("property__account_number")
        return list(rows.values_list("property__account_number", "heat_area"))

    def test_a_second_home_in_files_of_its_own(self):
        other = "P200"
        folders = {source_id: extracted(self.root, source_id).name for source_id in FIRST.zips}
        area = building_files(2026, other)["building_res.txt"].encode()
        # An import takes only one fixtures file, so it lists both homes.
        fixtures = building_files(2026, ACCOUNT, other)["fixtures.txt"].encode()
        with zipfile.ZipFile(io.BytesIO(parcels_zip(ACCOUNT, other))) as layer:
            parcels = {name: layer.read(name) for name in layer.namelist()}
        first = self.publish_extracted(
            (OWNERS, {f"{folders[OWNERS]}/real_acct.txt": owners_text(2026, other).encode()}),
            (
                BUILDINGS,
                {f"{folders[BUILDINGS]}/building_res.txt": area, "fixtures.txt": fixtures},
            ),
            (PARCELS, parcels),
        )
        homes = [(ACCOUNT, FIRST.rows[1]), (other, AREAS[2026])]
        self.assertEqual(self.homes(), homes)

        recovery = self.recover(first)

        self.assertEqual((recovery.status, recovery.errors), ("prepared", []))
        self.apply(recovery)
        self.assertEqual(self.homes(), homes)

    def test_a_zip_among_the_files_of_a_parcel_layer(self):
        for layer, inner, flags in (
            ("ParcelsCity.shp", "ParcelsCity.zip", ("--skip-extract",)),
            ("Parcels.gdb", "Parcels.gdb/old.zip", ()),
        ):
            with self.subTest(layer):
                shutil.rmtree(self.root / "extracted", ignore_errors=True)
                self.place_zips(FIRST)
                parcels = {**parcel_layer(FIRST.rows[3], layer), inner: b"a zip of its own"}
                self.place(filename(PARCELS), zipped(parcels))
                if flags:
                    members = {**FIRST.members, PARCELS: parcels}
                    for source_id, files in members.items():
                        self.place_extracted(source_id, files)
                first = self.publish_files(*FULL_RUN, KEPT, *flags, "--year", "2026")
                self.assertTrue(
                    any(item["path"].endswith(f"/{inner}") for item in first.candidate.sources)
                )
                self.publish_release(SECOND)

                recovery = self.restore_and_apply(first)

                self.assertEqual(self.rows(), FIRST.rows)
                _, files = self.copies(recovery)
                restored = files / extracted(self.root, PARCELS).name / inner
                self.assertEqual(restored.read_bytes(), b"a zip of its own")

    def test_two_records_with_one_place_stop_the_recovery(self):
        first = self.publish_extracted((BUILDINGS, {f"sub/{self.FEATURES}": self.MORE_FEATURES}))
        _, files = self.copies(first)
        folder = files / extracted(self.root, BUILDINGS).name
        kept, second = folder / self.FEATURES, folder / "sub" / self.FEATURES
        # Outside the source's folder, so it goes back by its name alone.
        moved = files / "elsewhere" / self.FEATURES
        moved.parent.mkdir()
        shutil.copy(second, moved)

        def edit(record):
            if record["path"] == str(second):
                record["path"] = str(moved)

        self.edit_records(first, edit)
        features = self.features()

        self.assert_refused(
            first,
            "Retained Harris records give two files of Real Building Land the same place: "
            f"{kept} and {moved}",
        )

        self.assertEqual(self.features(), features)

    def test_a_file_that_is_recorded_twice_is_copied_once(self):
        first = self.publish_release(FIRST)
        candidate = ImportCandidate.objects.get(operation=first)
        candidate.sources += [dict(record) for record in candidate.sources]
        candidate.save(update_fields=["sources"])

        self.apply(self.restore(first))

        self.assertEqual(self.rows(), FIRST.rows)
