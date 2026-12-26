"""A Harris import keeps a newer download over the older zip in the base root (#318)."""

from __future__ import annotations

import hashlib
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import DatabaseError, connections
from django.test import override_settings
from django.urls import reverse

from counties.common import candidate_lifecycle, publication_lock
from counties.common.candidate_lifecycle import apply
from counties.common.import_review import (
    ImportReviewRejected,
    captured_binding,
    review_candidate,
)
from counties.common.import_source_digests import is_source_file
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.common.tests.candidate_contract import interrupted_publication
from counties.common.tests.test_scheduled_source_cleanup import AdminDecisions
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisImportRequest,
    HarrisImportResult,
    HarrisPreview,
    run_harris_import,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.models import BuildingDetail
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tests.test_assessment_history_sources import (
    HEARING,
    HEARING_MEMBER,
    REAL_ACCOUNT,
    REAL_MEMBER,
)
from counties.harris.tests.test_assessment_history_years import (
    HcadSiteTestCase,
    certified,
    heard,
    hearings,
    real_accounts,
)
from counties.harris.tests.test_default_import_year import (
    ACCOUNT,
    AREAS,
    BUILDINGS,
    DefaultImportYearTestCase,
    buildings_zip,
    zipped,
)


class KeptHistoryDownloadTests(HcadSiteTestCase):
    def setUp(self):
        super().setUp()
        # The zip the operator placed holds no hearing for the year; HCAD's has them.
        self.write_archive(2026, REAL_ACCOUNT, REAL_MEMBER, real_accounts(2026))
        self.write_archive(2026, HEARING, HEARING_MEMBER, hearings(2025))
        self.post_real_accounts(2026)
        self.post_hearings(2026)

    def test_an_unrelated_zip_in_the_base_root_does_not_bring_back_the_older_one(self):
        self.download_and_import()
        self.assertEqual(self.values(), heard(2026))
        self.write_archive(2024, REAL_ACCOUNT, REAL_MEMBER, real_accounts(2024))

        operation = self.run_import()

        self.assertEqual(self.values(), heard(2026))
        self.assertEqual(operation.warnings, [])

    def test_the_download_of_a_failed_import_is_named_but_not_used(self):
        self.post(2026, REAL_ACCOUNT, real_accounts(2025))  # refused: another year's rows
        with self.assertRaises(RuntimeError):
            self.download_and_import()
        failed = self.operation

        operation = self.run_import()

        self.assertEqual(self.values(), certified(2026))
        self.assertEqual(operation.status, "completed_with_warnings")
        for name in ("Real_acct_owner.zip", "Hearing_files.zip"):
            not_used = self.download_root / ".imports" / str(failed.pk) / "2026" / name
            (warning,) = [text for text in operation.warnings if str(not_used) in text]
            self.assertIn(f"{operation.pk}/2026/{name}", warning)

    def test_a_fetched_archive_is_not_compared_with_a_failed_import_s(self):
        self.post(2026, REAL_ACCOUNT, real_accounts(2025))
        with self.assertRaises(RuntimeError):
            self.download_and_import()
        self.post_real_accounts(2026)

        operation = self.download_and_import()

        self.assertEqual((operation.status, operation.warnings), ("completed", []))


class KeptPropertyDownloadTests(HcadSiteTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            override_settings(
                HCAD_DOWNLOAD_DIR=str(self.download_root), HCAD_EXTRACT_DIR=str(self.extract_root)
            )
        )
        self.archive = self.download_root / "Real_acct_owner.zip"
        self.place(real_accounts(2026))

    def place(self, text: str) -> None:
        """Put a real-account zip straight into the base download folder."""
        placed = self.write_archive(2026, REAL_ACCOUNT, REAL_MEMBER, text)
        placed.replace(self.archive)

    def preview(self, *, fetch: bool = False) -> tuple[HarrisImportResult, ImportOperation]:
        request = HarrisImportRequest(
            plan=HarrisImportPlan.from_legacy_scope("property-only"),
            data_year=2026,
            acquisition=(
                HarrisAcquisitionMode.FETCH if fetch else HarrisAcquisitionMode.REUSE_DOWNLOADED
            ),
            load=HarrisPreview(),
        )
        with self.serving():
            result = run_harris_import(request)
        return result, ImportOperation.objects.get(pk=result.operation_id)

    def fetch_only_2025(self) -> ImportOperation:
        """Fetch 2026 while HCAD has only 2025's file, which the import refuses."""
        self.post_real_accounts(2025)
        result, operation = self.preview(fetch=True)
        self.assertFalse(result.success)
        return operation

    def test_a_replaced_zip_does_not_take_the_acquired_year_of_the_one_it_replaced(self):
        (self.download_root / "Hearing_files.zip").write_bytes(b"unrelated")
        fetched = self.fetch_only_2025()
        # As if it had been accepted, so that the next import starts from its files.
        ImportOperation.objects.filter(pk=fetched.pk).update(status="completed")

        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                if replaced:
                    self.place(real_accounts(2026) + "ACCT3\t2026\t1\n")
                    ImportOperation.objects.exclude(pk=fetched.pk).delete()
                result, operation = self.preview()

                self.assertEqual(
                    operation.evidence["reused_from"][str(self.download_root)], str(fetched.pk)
                )
                self.assertEqual("acquired source year 2025" in str(result.errors), not replaced)
                self.assertEqual("acquired_sources" in operation.evidence, not replaced)

    def test_a_reused_zip_older_than_a_failed_import_s_download_is_a_warning(self):
        refused = self.fetch_only_2025()

        _, operation = self.preview()

        (warning,) = operation.warnings
        self.assertIn(str(self.download_root / ".imports" / str(refused.pk)), warning)

    def test_a_scheduled_fetch_after_a_failed_one_has_no_warning(self):
        self.fetch_only_2025()
        self.post_real_accounts(2026)

        _, operation = self.preview(fetch=True)

        self.assertFalse([text for text in operation.warnings if "downloaded later" in text])


class KeptParcelDownloadTests(HcadSiteTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            override_settings(
                HCAD_DOWNLOAD_DIR=str(self.download_root), HCAD_EXTRACT_DIR=str(self.extract_root)
            )
        )
        self.source = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(HcadSourceId.GIS_PARCELS)
        self.layer = Path(DEFAULT_HCAD_SOURCE_CATALOG.extract_dirname(self.source.source_id))
        self.older = self.extract_root / self.layer / "Parcels.shp"
        self.older.parent.mkdir()
        self.older.write_text("older layer")
        served = self.write_archive(2026, self.source.source_id, "Parcels.shp", "newer layer")
        self.site[self.source.fallback_url] = served.read_bytes()
        served.unlink()

    def load(self, *flags: str, fails: bool = False) -> str:
        """Run the command and return the text of the layer it loaded."""
        loaded: list[str] = []

        def read_layer(path: str, **_options) -> int:
            loaded.append(Path(path).read_text())
            if fails:
                raise CommandError("bad layer")
            return 1

        loader = "counties.harris.management.commands.load_gis_data.load_gis_parcels"
        with self.serving(), patch(loader, side_effect=read_layer):
            call_command("load_gis_data", *flags, stdout=StringIO())
        return loaded[0]

    def parcels_zip(self) -> Path:
        """Make a zip that holds the newer layer and its attributes, outside the base roots."""
        made = self.write_archive(2026, self.source.source_id, "Parcels.shp", "newer layer")
        with zipfile.ZipFile(made, "a") as archive:
            archive.writestr("Parcels.dbf", "newer attributes")
        return made.rename(self.download_root.with_name("made.zip"))

    def working_layer(self) -> dict[str, str]:
        """Return the source files in the last import's own copy of the layer's folder."""
        working = self.extract_root / ".imports" / str(ImportOperation.objects.first().pk)
        files = (working / self.layer).iterdir()
        return {path.name: path.read_text() for path in files if is_source_file(path)}

    def test_skip_download_keeps_the_newer_layer_when_the_base_root_gets_another_folder(self):
        self.assertEqual(self.load(), "newer layer")
        other = self.extract_root / "Hearing_files" / HEARING_MEMBER
        other.parent.mkdir()
        other.write_text(hearings(2026))

        self.assertEqual(self.load("--skip-download"), "newer layer")

    def test_the_downloaded_zip_replaces_every_file_of_a_layer_changed_in_the_base_root(self):
        self.site[self.source.fallback_url] = self.parcels_zip().read_bytes()
        self.older.with_suffix(".dbf").write_text("older attributes")
        self.older.with_suffix(".prj").write_text("older projection")
        self.assertEqual(self.load(), "newer layer")
        self.older.write_text("chosen layer")

        self.assertEqual(self.load("--skip-download"), "newer layer")

        self.assertEqual(
            self.working_layer(), {"Parcels.shp": "newer layer", "Parcels.dbf": "newer attributes"}
        )

    def test_a_layer_changed_in_the_base_root_never_takes_the_attributes_of_a_removed_zip(self):
        zip_on_disk = self.parcels_zip().rename(self.download_root / self.source.filename)
        self.older.with_suffix(".dbf").write_text("older attributes")
        self.assertEqual(self.load("--skip-download"), "newer layer")
        zip_on_disk.unlink()
        self.older.write_text("chosen layer")

        self.assertEqual(self.load("--skip-download"), "chosen layer")

        self.assertEqual(
            self.working_layer(), {"Parcels.shp": "chosen layer", "Parcels.dbf": "older attributes"}
        )

    def test_skip_download_warns_of_the_layer_a_failed_run_downloaded(self):
        older_zip = self.write_archive(2026, HcadSourceId.GIS_PARCELS, "Parcels.shp", "older layer")
        older_zip.replace(self.download_root / older_zip.name)
        with self.assertRaises(CommandError):
            self.load(fails=True)
        failed = ImportOperation.objects.first()

        self.assertEqual(self.load("--skip-download"), "older layer")

        (warning,) = [
            text for text in ImportOperation.objects.first().warnings if "Parcels.zip" in text
        ]
        self.assertIn(str(self.download_root / ".imports" / str(failed.pk)), warning)


class RejectedCandidateFileTests(DefaultImportYearTestCase):
    """A zip that a rejected candidate held can still be used, with a warning that says so (#361).

    2026 is published first, with the living area ``AREAS[2026]``. The building zips that HCAD
    posts for it afterwards have the living area of another year, so the published area names the
    zip it came from.
    """

    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()

    def post_buildings(self, area_of: int) -> bytes:
        """Post 2026's building zip again, now with the living area of ``area_of``."""
        self.site[self.url(2026, BUILDINGS)] = posted = buildings_zip(area_of)
        return posted

    def run_pipeline(self, *flags: str, scope: str = "building-only") -> ImportOperation:
        self.call("etl_pipeline", "run", "--scope", scope, *flags)
        return self.last_operation()

    def reject(self, prepared: ImportOperation) -> ImportCandidate:
        candidate = ImportCandidate.objects.get(operation=prepared)
        review_candidate(
            candidate,
            user=self.operator,
            reason="Not wanted",
            decision="rejected",
            expected_binding=captured_binding(candidate),
        )
        return candidate

    def reject_with_a_copy_kept(self) -> ImportCandidate:
        """Prepare what HCAD has posted, keep a dry run's copy of it, then reject it."""
        prepared = self.run_pipeline("--prepare-only")
        self.assertEqual(prepared.status, "prepared")
        self.run_pipeline("--dry-run", "--skip-download")
        return self.reject(prepared)

    @staticmethod
    def building_zip(operation: ImportOperation, content: bytes) -> str:
        """Name the import's copy of the building zip as a warning does."""
        (root,) = [
            Path(path) for path in operation.evidence["working_sources"] if "downloads" in path
        ]
        return f"{root / 'Real_building_land.zip'} (SHA-256 {hashlib.sha256(content).hexdigest()})"

    @staticmethod
    def held_by(candidate: ImportCandidate) -> str:
        return (
            f". Rejected candidate {candidate.pk} held this file, and no published candidate "
            "has since"
        )

    def assert_published_area(self, operation: ImportOperation, area_of: int) -> None:
        self.assertEqual(operation.status, "published")
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[area_of])

    def assert_no_candidate_named(self, operation: ImportOperation) -> None:
        self.assertEqual([text for text in operation.warnings if "candidate" in text], [])

    def test_imports_from_a_kept_copy_warn_until_one_has_published_the_file(self):
        posted = self.post_buildings(area_of=2025)
        candidate = self.reject_with_a_copy_kept()

        for flags in (("--dry-run",), ()):
            with self.subTest(flags):
                operation = self.run_pipeline("--skip-download", *flags)

                warning = f"Using {self.building_zip(operation, posted)}{self.held_by(candidate)}"
                self.assertEqual(operation.warnings, [warning])
                self.assertEqual(self.lines.count(f"  - {warning}"), 1)
        self.assert_published_area(operation, area_of=2025)

        operation = self.run_pipeline("--skip-download")

        self.assert_published_area(operation, area_of=2025)
        self.assertEqual(operation.warnings, [])

    def test_without_another_copy_the_published_file_is_used(self):
        published = self.site[self.url(2026, BUILDINGS)]
        posted = self.post_buildings(area_of=2025)
        prepared = self.run_pipeline("--prepare-only")
        self.reject(prepared)

        operation = self.run_pipeline("--skip-download")

        self.assert_published_area(operation, area_of=2026)
        self.assertEqual(
            operation.warnings,
            [
                f"Using {self.building_zip(operation, published)}, not "
                f"{self.building_zip(prepared, posted)}, which import {prepared.pk} downloaded "
                "later: the files of an import that ended rejected are not reused"
            ],
        )

    def test_a_later_failed_download_is_named_in_the_same_warning(self):
        posted = self.post_buildings(area_of=2025)
        candidate = self.reject_with_a_copy_kept()
        self.site[self.url(2026, BUILDINGS)] = damaged = b"not a zip"
        with self.assertRaises(CommandError):
            self.run_pipeline()
        failed = self.last_operation()

        operation = self.run_pipeline("--skip-download")

        self.assert_published_area(operation, area_of=2025)
        self.assertEqual(
            operation.warnings,
            [
                f"Using {self.building_zip(operation, posted)}, not "
                f"{self.building_zip(failed, damaged)}, which import {failed.pk} downloaded "
                "later: the files of an import that ended blocked are not reused"
                + self.held_by(candidate)
            ],
        )

    def test_an_import_that_downloads_the_same_file_has_no_warning(self):
        self.post_buildings(area_of=2025)
        self.reject_with_a_copy_kept()

        operation = self.run_pipeline()

        self.assert_published_area(operation, area_of=2025)
        self.assertEqual(operation.warnings, [])

    def test_a_file_that_the_published_dataset_replaced_is_named_when_rejected_again(self):
        first = self.site[self.url(2026, BUILDINGS)]
        self.post_buildings(area_of=2027)
        self.assert_published_area(self.run_pipeline(), area_of=2027)
        self.site[self.url(2026, BUILDINGS)] = first
        candidate = self.reject_with_a_copy_kept()

        operation = self.run_pipeline("--skip-download")

        self.assert_published_area(operation, area_of=2026)
        self.assertEqual(
            operation.warnings,
            [f"Using {self.building_zip(operation, first)}{self.held_by(candidate)}"],
        )

    def test_a_rejected_parcel_import_is_not_named_for_the_building_file_it_kept(self):
        first = self.site[self.url(2026, BUILDINGS)]
        rejected = self.reject(self.run_pipeline("--prepare-only", scope="gis-only"))
        digests = {source["sha256"] for source in rejected.sources}
        self.assertIn(hashlib.sha256(first).hexdigest(), digests)
        self.post_buildings(area_of=2027)
        self.assert_published_area(self.run_pipeline(), area_of=2027)
        self.place("Real_building_land.zip", first)

        operation = self.run_pipeline("--skip-download")

        self.assert_published_area(operation, area_of=2026)
        self.assert_no_candidate_named(operation)

    def test_a_file_published_after_the_rejection_has_no_warning(self):
        posted = self.post_buildings(area_of=2025)
        first = self.run_pipeline("--prepare-only")
        self.reject(self.run_pipeline("--prepare-only"))
        apply(first.candidate, user=self.operator, reason="Publish")
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2025])
        self.post_buildings(area_of=2027)
        self.assert_published_area(self.run_pipeline(), area_of=2027)
        self.place("Real_building_land.zip", posted)

        operation = self.run_pipeline("--skip-download")

        self.assert_published_area(operation, area_of=2025)
        self.assert_no_candidate_named(operation)

    def test_a_property_file_that_the_published_dataset_kept_has_no_warning(self):
        self.post_buildings(area_of=2027)
        self.assert_published_area(self.run_pipeline(), area_of=2027)
        full = ("--year", "2026")
        rejected = self.reject(self.run_pipeline("--prepare-only", *full, scope="full"))
        self.assertIn("Real_acct_owner.zip", str(rejected.sources))

        operation = self.run_pipeline("--skip-download", *full, scope="full")

        self.assertEqual(operation.status, "published")
        self.assert_no_candidate_named(operation)

    def test_another_version_put_in_the_download_folder_is_loaded_without_this_warning(self):
        self.post_buildings(area_of=2025)
        self.reject_with_a_copy_kept()
        self.place("Real_building_land.zip", buildings_zip(2027))

        operation = self.run_pipeline("--skip-download")

        self.assert_published_area(operation, area_of=2027)
        self.assert_no_candidate_named(operation)

    def test_the_history_import_loads_another_version_from_a_folder_of_its_own(self):
        header = "acct\tyr\tstate_class\ttot_appr_val\tassessed_val\n"
        posted, other = (
            zipped({REAL_MEMBER: f"{header}{ACCOUNT}\t2026\tA1\t{value}\t{value}\n"})
            for value in (270000, 280000)
        )
        self.site[self.url(2026, REAL_ACCOUNT)] = posted
        candidate = self.reject(self.run_pipeline("--prepare-only", "--year", "2026", scope="full"))
        history = ("import_assessment_history", "--start-year", "2026", "--end-year", "2026")
        self.call(*history)
        self.call(*history, "--skip-download")
        self.assertIn(self.held_by(candidate), str(self.last_operation().warnings))
        self.assertEqual(AssessmentHistory.objects.get().assessed_value, 270000)
        (self.root / "downloads" / "assessment_history" / "2026").mkdir()
        self.place("assessment_history/2026/Real_acct_owner.zip", other)

        self.call(*history, "--skip-download")

        self.assertEqual(AssessmentHistory.objects.get().assessed_value, 280000)

    def test_a_download_of_another_version_is_loaded_without_a_warning(self):
        self.post_buildings(area_of=2025)
        self.reject_with_a_copy_kept()
        self.post_buildings(area_of=2027)

        operation = self.run_pipeline()

        self.assert_published_area(operation, area_of=2027)
        self.assertEqual(operation.warnings, [])

    def test_placing_the_zip_that_is_already_there_changes_nothing(self):
        already_there = buildings_zip(2027)
        self.place("Real_building_land.zip", already_there)
        self.assert_published_area(self.run_pipeline("--skip-download"), area_of=2027)
        posted = self.post_buildings(area_of=2025)
        candidate = self.reject_with_a_copy_kept()

        self.place("Real_building_land.zip", already_there)
        operation = self.run_pipeline("--skip-download")

        self.assert_published_area(operation, area_of=2025)
        self.assertEqual(
            operation.warnings,
            [f"Using {self.building_zip(operation, posted)}{self.held_by(candidate)}"],
        )


class InterruptedPublicationTests(DefaultImportYearTestCase):
    """Later imports start from the files of an import that Ctrl-C stopped as it published (#392).

    2026 is published first. An older building zip then lies in the download folder, and HCAD
    posts a newer one. The living areas of the zips differ, so the published one names its zip.
    """

    def test_its_applied_candidate_is_not_followed_by_the_older_zip(self):
        self.publish(2026)
        self.enter_january()
        self.place("Real_building_land.zip", buildings_zip(2025))
        self.site[self.url(2026, BUILDINGS)] = buildings_zip(2027)
        command = ("etl_pipeline", "run", "--scope", "building-only")

        with interrupted_publication(committed=False), self.assertRaises(KeyboardInterrupt):
            self.call(*command)

        interrupted = self.last_operation()
        self.assertEqual(interrupted.status, "prepared")
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2026])

        self.client.force_login(self.operator)
        candidate = ImportCandidate.objects.get(operation=interrupted)
        url = reverse("admin:data_importcandidate_apply", args=[candidate.pk])
        self.client.post(url, {"reason": "Finish the interrupted import"})
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2027])

        self.call(*command, "--skip-download")

        following = self.last_operation()
        self.assertEqual((following.status, following.warnings), ("published", []))
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2027])


class FailedPublicationTests(AdminDecisions, DefaultImportYearTestCase):
    """Later imports start from the files of an import of which only the publication failed (#409).

    An older building zip lies in the download folder when 2026 is published. HCAD then posts a
    newer one, and the import that downloads it cannot publish. The living areas of the zips
    differ, so the published one names its zip.
    """

    county = "harris"
    OLDER, LIVE, NEWER = 2025, 2026, 2027
    BUILDINGS_ONLY = ("etl_pipeline", "run", "--scope", "building-only")

    def setUp(self):
        super().setUp()
        self.client.force_login(self.operator)

    def publish_beside_an_older_zip(self) -> None:
        self.place("Real_building_land.zip", buildings_zip(self.OLDER))
        self.publish(2026)
        self.enter_january()

    @contextmanager
    def tables_held(self) -> Iterator[None]:
        """Hold the published tables from another session, for longer than a publication waits."""
        reader = connections.create_connection("default")
        try:
            with reader.cursor() as cursor:
                cursor.execute("BEGIN")
                cursor.execute("SELECT count(*) FROM data_propertyrecord")
            with (
                patch.object(publication_lock, "EXCHANGE_LOCK_TIMEOUT", "100ms"),
                patch.object(publication_lock, "EXCHANGE_LOCK_ATTEMPTS", 1),
            ):
                yield
        finally:
            reader.close()

    def fail_to_publish_the_newer_zip(self) -> ImportOperation:
        self.site[self.url(2026, BUILDINGS)] = buildings_zip(self.NEWER)
        with (
            self.tables_held(),
            self.assertRaisesMessage(DatabaseError, "could not lock the published tables"),
        ):
            self.call(*self.BUILDINGS_ONLY)
        failed = self.last_operation()
        self.assert_failed_with(failed, "prepared")
        self.assert_area(self.LIVE)
        return failed

    def assert_failed_with(self, operation: ImportOperation, candidate_state: str) -> None:
        operation = ImportOperation.objects.get(pk=operation.pk)
        self.assertEqual((operation.status, operation.candidate.state), ("failed", candidate_state))
        self.assertIn("could not lock the published tables", " ".join(operation.errors))

    def assert_area(self, area_of: int) -> None:
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[area_of])

    def apply_in_admin(self, operation: ImportOperation) -> None:
        self.assertEqual(self.apply(operation.candidate), "published")
        self.assert_area(self.NEWER)
        self.assert_failed_with(operation, "published")

    def assert_the_next_import_publishes_the_newer_zip(self) -> None:
        BuildingDetail.objects.update(heat_area=1)

        self.call(*self.BUILDINGS_ONLY, "--skip-download")

        self.assert_area(self.NEWER)
        following = self.last_operation()
        self.assertEqual((following.status, following.warnings), ("published", []))

    def test_its_applied_candidate_is_not_followed_by_the_older_zip(self):
        self.publish_beside_an_older_zip()
        failed = self.fail_to_publish_the_newer_zip()
        self.apply_in_admin(failed)

        self.assert_the_next_import_publishes_the_newer_zip()

        self.assert_failed_with(failed, "superseded")

    def test_its_applied_candidate_is_not_followed_by_a_dry_run_s_older_zip(self):
        self.publish(2026)
        self.enter_january()
        self.site[self.url(2026, BUILDINGS)] = buildings_zip(self.OLDER)
        self.call(*self.BUILDINGS_ONLY, "--dry-run")
        self.apply_in_admin(self.fail_to_publish_the_newer_zip())

        self.assert_the_next_import_publishes_the_newer_zip()

    def test_a_dry_run_before_the_candidate_is_applied_keeps_the_newer_zip(self):
        self.publish_beside_an_older_zip()
        failed = self.fail_to_publish_the_newer_zip()
        self.call(*self.BUILDINGS_ONLY, "--skip-download", "--dry-run")
        self.apply_in_admin(failed)

        self.assert_the_next_import_publishes_the_newer_zip()

    def test_the_next_import_publishes_the_newer_zip_while_the_candidate_waits(self):
        self.publish_beside_an_older_zip()
        failed = self.fail_to_publish_the_newer_zip()

        self.assert_the_next_import_publishes_the_newer_zip()

        self.assert_failed_with(failed, "prepared")

    def test_after_a_rejection_the_next_import_publishes_the_live_zip_again(self):
        self.publish_beside_an_older_zip()
        failed = self.fail_to_publish_the_newer_zip()
        self.assertEqual(self.review(failed.candidate, "rejected"), "rejected")
        BuildingDetail.objects.update(heat_area=1)

        self.call(*self.BUILDINGS_ONLY, "--skip-download")

        self.assert_area(self.LIVE)
        following = self.last_operation()
        self.assertEqual(following.status, "published")
        newer = self.root / "downloads" / ".imports" / str(failed.pk) / "Real_building_land.zip"
        (warning,) = following.warnings
        self.assertIn(str(newer), warning)
        self.assertTrue(
            warning.endswith("the files of an import that ended rejected are not reused"), warning
        )
        self.assert_failed_with(failed, "rejected")

    def test_a_zip_damaged_before_the_publication_stops_an_import_that_does_not_download(self):
        self.publish_beside_an_older_zip()
        self.site[self.url(2026, BUILDINGS)] = buildings_zip(self.NEWER)
        publish = candidate_lifecycle.publish

        def damage_then_publish(operation, *arguments, **options):
            copy = self.root / "downloads" / ".imports" / str(operation.pk)
            (copy / "Real_building_land.zip").write_bytes(b"damaged")
            return publish(operation, *arguments, **options)

        with (
            patch.object(candidate_lifecycle, "publish", damage_then_publish),
            self.assertRaisesMessage(ImportReviewRejected, "Retained source changed"),
        ):
            self.call(*self.BUILDINGS_ONLY)
        self.assertEqual(self.last_operation().candidate.state, "prepared")

        with self.assertRaises(CommandError):
            self.call(*self.BUILDINGS_ONLY, "--skip-download")

        self.assertEqual(self.last_operation().status, "failed")
        self.assertEqual(self.last_operation().errors, ["Failed extractions: Real Building Land"])
        self.assert_area(self.LIVE)

        self.call(*self.BUILDINGS_ONLY)

        self.assertEqual(self.last_operation().status, "published")
        self.assert_area(self.NEWER)
