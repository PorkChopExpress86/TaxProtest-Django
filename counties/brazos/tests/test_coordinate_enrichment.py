"""Contract tests for guarded, coordinate-only Brazos enrichment."""

from __future__ import annotations

import tempfile
import zipfile
from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import SimpleTestCase, TestCase

from counties.brazos.coordinate_enrichment import (
    BrazosCoordinateEnrichment,
    CoordinateEnrichmentCleanupError,
    CoordinateEnrichmentOutcome,
    CoordinateEnrichmentRejected,
    CoordinateEnrichmentReport,
    CoordinateEnrichmentRequest,
    CoordinateEnrichmentSourceError,
    InvalidCoordinateEnrichmentRequest,
)
from counties.brazos.gis_refresh import GisRefreshStage
from counties.brazos.models import (
    BrazosPropertySnapshot,
    CoordinateCleanupState,
    CoordinateEnrichmentAudit,
    PropertyAccount,
    SnapshotOutcome,
)
from counties.brazos.tests.test_load_brazos_gis import write_fixture_shapefile
from counties.common.models import ImportOperation


class CoordinateEnrichmentTests(TestCase):
    def _observed_shapefile(self):
        operation = ImportOperation.objects.filter(intent="coordinate_enrichment").latest(
            "started_at"
        )
        return next(
            Path(source["path"])
            for source in operation.evidence["sources"]
            if source["path"].endswith(".shp")
        )

    def _request(
        self,
        *,
        source_year: int = 2025,
        target_year: int = 2026,
        source_writer=write_fixture_shapefile,
        skip_extract: bool = True,
        keep_extracted: bool = False,
    ) -> tuple[CoordinateEnrichmentRequest, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        download_dir = root / "downloads"
        extract_root = root / "extracted"
        shapefile_path = extract_root / "gis" / str(source_year) / "parcels.shp"
        if skip_extract:
            shapefile_path.parent.mkdir(parents=True)
            source_writer(shapefile_path)
        else:
            staged_source = root / "staged" / "parcels.shp"
            staged_source.parent.mkdir(parents=True)
            source_writer(staged_source)
            download_dir.mkdir(parents=True)
            with zipfile.ZipFile(
                download_dir / f"bcad_gis_{source_year}.zip",
                "w",
            ) as archive:
                for source_file in staged_source.parent.iterdir():
                    archive.write(source_file, arcname=source_file.name)
        override = self.settings(
            BCAD_DOWNLOAD_DIR=str(download_dir),
            BCAD_EXTRACT_DIR=str(extract_root),
        )
        override.enable()
        self.addCleanup(override.disable)
        return (
            CoordinateEnrichmentRequest(
                target_year=target_year,
                expected_source_year=source_year,
                skip_download=True,
                skip_extract=skip_extract,
                keep_extracted=keep_extracted,
            ),
            shapefile_path,
        )

    @staticmethod
    def _active_partial_snapshot(tax_year: int = 2026) -> BrazosPropertySnapshot:
        return BrazosPropertySnapshot.objects.create(
            tax_year=tax_year,
            outcome=SnapshotOutcome.PARTIAL,
            cad_source_year=tax_year,
        )

    def test_analysis_returns_only_report_without_database_writes_and_retains_source(self):
        self._active_partial_snapshot()
        account = PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        request, shapefile_path = self._request()

        report = BrazosCoordinateEnrichment().analyze(request)

        self.assertIsInstance(report, CoordinateEnrichmentReport)
        self.assertEqual(report.matched_accounts, 1)
        self.assertTrue(shapefile_path.exists())
        self.assertFalse(CoordinateEnrichmentAudit.objects.exists())
        account.refresh_from_db()
        self.assertIsNone(account.latitude)

    def test_invalid_request_has_a_distinct_failure_before_source_access(self):
        request = CoordinateEnrichmentRequest(
            target_year=2026,
            expected_source_year=2026,
            skip_download=True,
            skip_extract=True,
        )

        with self.assertRaisesRegex(
            InvalidCoordinateEnrichmentRequest,
            "refresh_brazos_annual",
        ):
            BrazosCoordinateEnrichment().analyze(request)

    def test_non_boolean_flags_are_rejected_before_source_access(self):
        enrichment = BrazosCoordinateEnrichment()
        with patch.object(enrichment._source_stage, "prepare") as prepare_source:
            for flag_name in ("force", "skip_download", "skip_extract", "keep_extracted"):
                with self.subTest(flag_name=flag_name):
                    request = CoordinateEnrichmentRequest(
                        target_year=2026,
                        expected_source_year=2025,
                        **{flag_name: "yes"},
                    )
                    with self.assertRaisesRegex(
                        InvalidCoordinateEnrichmentRequest,
                        f"{flag_name} must be a boolean",
                    ):
                        enrichment.analyze(request)
            prepare_source.assert_not_called()

    def test_unavailable_source_has_a_distinct_failure(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        request = CoordinateEnrichmentRequest(
            target_year=2026,
            expected_source_year=2025,
            skip_download=True,
            skip_extract=True,
        )

        with (
            self.settings(
                BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                BCAD_EXTRACT_DIR=str(root / "extracted"),
            ),
            self.assertRaises(CoordinateEnrichmentSourceError),
        ):
            BrazosCoordinateEnrichment().analyze(request)

    def test_application_remeasures_after_an_earlier_analysis(self):
        self._active_partial_snapshot()
        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        request, _ = self._request()
        enrichment = BrazosCoordinateEnrichment()
        earlier_report = enrichment.analyze(request)
        PropertyAccount.objects.create(prop_id="000000999999", tax_year=2026)

        with self.assertRaises(CoordinateEnrichmentRejected) as ctx:
            enrichment.apply(request, minimum_match_rate=1.0)

        self.assertEqual(earlier_report.target_accounts, 1)
        self.assertEqual(ctx.exception.report.target_accounts, 2)
        self.assertEqual(ctx.exception.report.matched_accounts, 1)
        self.assertIn("below", " ".join(ctx.exception.violations).lower())
        self.assertFalse(CoordinateEnrichmentAudit.objects.exists())

    def test_apply_updates_exactly_the_measured_matched_population(self):
        self._active_partial_snapshot()
        account = PropertyAccount.objects.create(
            prop_id="000000010013",
            tax_year=2026,
            owner_name="Original owner",
            situs_address="Original address",
            latitude=Decimal("30.5000000"),
            longitude=Decimal("-96.5000000"),
            coordinate_source="older-source",
            coordinate_source_year=2024,
        )
        request, _ = self._request()

        result = BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.5)

        self.assertEqual(result.outcome, CoordinateEnrichmentOutcome.APPLIED)
        self.assertEqual(result.updated_count, result.report.matched_accounts)
        self.assertEqual(result.updated_count, 1)
        self.assertEqual(result.cleanup_state, CoordinateCleanupState.RETAINED)
        account.refresh_from_db()
        self.assertEqual(account.coordinate_source, "bcad-certified-gis")
        self.assertEqual(account.coordinate_source_year, 2025)
        self.assertNotEqual(account.latitude, Decimal("30.5000000"))
        self.assertEqual(account.owner_name, "Original owner")
        self.assertEqual(account.situs_address, "Original address")

    def test_zero_matches_reject_even_with_zero_threshold(self):
        self._active_partial_snapshot()
        PropertyAccount.objects.create(prop_id="000000999999", tax_year=2026)
        request, _ = self._request()

        with self.assertRaises(CoordinateEnrichmentRejected) as ctx:
            BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.0)

        self.assertEqual(ctx.exception.report.matched_accounts, 0)
        self.assertIn("zero", " ".join(ctx.exception.violations).lower())

    def test_empty_target_population_rejects_with_measured_report(self):
        self._active_partial_snapshot()
        request, _ = self._request()

        with self.assertRaises(CoordinateEnrichmentRejected) as ctx:
            BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.0)

        self.assertEqual(ctx.exception.report.target_accounts, 0)
        self.assertIn("no propertyaccount", " ".join(ctx.exception.violations).lower())

    def test_source_without_usable_coordinates_rejects(self):
        import geopandas as gpd
        from shapely.geometry import Point

        def write_empty_geometry(path: Path) -> None:
            gpd.GeoDataFrame(
                {"PROP_ID": [10013]},
                geometry=[Point()],
                crs="EPSG:2277",
            ).to_file(path)

        self._active_partial_snapshot()
        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        request, _ = self._request(source_writer=write_empty_geometry)

        with self.assertRaises(CoordinateEnrichmentRejected) as ctx:
            BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.0)

        self.assertEqual(ctx.exception.report.usable_coordinate_records, 0)
        self.assertIn("no usable coordinates", " ".join(ctx.exception.violations).lower())

    def test_duplicate_normalized_source_ids_reject(self):
        import geopandas as gpd
        from shapely.geometry import Point

        def write_duplicate_ids(path: Path) -> None:
            gpd.GeoDataFrame(
                {"PROP_ID": [10013, 10013]},
                geometry=[Point(3556000, 10120000), Point(3556100, 10120100)],
                crs="EPSG:2277",
            ).to_file(path)

        self._active_partial_snapshot()
        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        request, _ = self._request(source_writer=write_duplicate_ids)

        with self.assertRaises(CoordinateEnrichmentRejected) as ctx:
            BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.0)

        self.assertEqual(ctx.exception.report.duplicate_source_ids, 1)
        self.assertIn("duplicated", " ".join(ctx.exception.violations).lower())

    def test_invalid_non_finite_threshold_rejects_before_source_access(self):
        request = CoordinateEnrichmentRequest(target_year=2026)

        with self.assertRaises(InvalidCoordinateEnrichmentRequest):
            BrazosCoordinateEnrichment().apply(request, minimum_match_rate=float("nan"))

    def test_persistence_failure_rolls_back_and_retains_source(self):
        self._active_partial_snapshot()
        account = PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        request, shapefile_path = self._request(skip_extract=False)

        with (
            patch.object(
                PropertyAccount.objects,
                "bulk_update",
                side_effect=DatabaseError("write failed"),
            ),
            self.assertRaises(DatabaseError),
        ):
            BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.5)

        account.refresh_from_db()
        self.assertIsNone(account.latitude)
        self.assertTrue(self._observed_shapefile().exists())
        self.assertFalse(CoordinateEnrichmentAudit.objects.exists())

    def test_committed_application_cleans_extracted_source(self):
        self._active_partial_snapshot()
        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        request, shapefile_path = self._request(skip_extract=False)

        result = BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.5)

        self.assertEqual(result.cleanup_state, CoordinateCleanupState.CLEANED)
        self.assertFalse(self._observed_shapefile().parent.exists())

    def test_requested_retention_suppresses_cleanup(self):
        self._active_partial_snapshot()
        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        request, shapefile_path = self._request(
            skip_extract=False,
            keep_extracted=True,
        )

        result = BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.5)

        self.assertEqual(result.cleanup_state, CoordinateCleanupState.RETAINED)
        self.assertTrue(self._observed_shapefile().exists())

    def test_cleanup_failure_carries_committed_outcome_and_retained_paths(self):
        self._active_partial_snapshot()
        account = PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        request, shapefile_path = self._request(skip_extract=False)

        with (
            patch.object(GisRefreshStage, "cleanup", side_effect=OSError("locked")),
            self.assertRaises(CoordinateEnrichmentCleanupError) as ctx,
        ):
            BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.5)

        account.refresh_from_db()
        self.assertEqual(account.coordinate_source_year, 2025)
        self.assertEqual(ctx.exception.outcome.updated_count, 1)
        self.assertEqual(ctx.exception.outcome.cleanup_state, CoordinateCleanupState.FAILED)
        self.assertIn(self._observed_shapefile().parent, ctx.exception.retained_paths)
        self.assertTrue(self._observed_shapefile().exists())

    def test_cleanup_that_suppresses_deletion_error_is_still_reported_as_failed(self):
        self._active_partial_snapshot()
        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        request, shapefile_path = self._request(skip_extract=False)

        with (
            patch.object(GisRefreshStage, "cleanup", return_value=None),
            self.assertRaises(CoordinateEnrichmentCleanupError) as ctx,
        ):
            BrazosCoordinateEnrichment().apply(request, minimum_match_rate=0.5)

        self.assertEqual(ctx.exception.outcome.cleanup_state, CoordinateCleanupState.FAILED)
        self.assertEqual(ctx.exception.retained_paths, (self._observed_shapefile().parent,))

    def test_command_reports_committed_success_before_cleanup_warning_and_exits_zero(self):
        self._active_partial_snapshot()
        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        _request, shapefile_path = self._request(skip_extract=False)
        stdout = StringIO()

        with patch.object(GisRefreshStage, "cleanup", side_effect=OSError("locked")):
            call_command(
                "enrich_brazos_coordinates",
                "--year",
                "2026",
                "--source-year",
                "2025",
                "--skip-download",
                "--apply",
                "--minimum-match-rate",
                "0.5",
                stdout=stdout,
            )

        output = stdout.getvalue()
        self.assertLess(output.index("Coordinate enrichment applied"), output.index("WARNING"))
        self.assertIn(str(self._observed_shapefile().parent), output)

    def test_command_skips_an_unusable_id_and_keeps_the_audit_as_it_was(self):
        import geopandas as gpd
        from shapely.geometry import Point

        def write_unusable_id(path: Path) -> None:
            gpd.GeoDataFrame(
                {"PROP_ID": [10055, -5]},
                geometry=[Point(3556000, 10120000), Point(3561000, 10120000)],
                crs="EPSG:2277",
            ).to_file(path)

        self._active_partial_snapshot()
        account = PropertyAccount.objects.create(prop_id="000000010055", tax_year=2026)
        self._request(source_writer=write_unusable_id)

        call_command(
            "enrich_brazos_coordinates",
            *("--year", "2026", "--source-year", "2025", "--skip-download", "--skip-extract"),
            *("--apply", "--minimum-match-rate", "0.5"),
            stdout=StringIO(),
        )

        account.refresh_from_db()
        self.assertEqual(account.coordinate_source_year, 2025)
        self.assertIsNotNone(account.latitude)
        self.assertEqual(
            CoordinateEnrichmentAudit.objects.get().evidence,
            {
                "source_records": 2,
                "usable_coordinate_records": 1,
                "distinct_source_ids": 1,
                "duplicate_source_ids": 0,
                "invalid_coordinate_records": 0,
                "target_accounts": 1,
                "matched_accounts": 1,
                "unmatched_target_accounts": 0,
                "unmatched_source_ids": 0,
                "match_rate": 1.0,
            },
        )

    def test_command_preserves_analysis_and_rejection_output(self):
        self._active_partial_snapshot()
        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2026)
        PropertyAccount.objects.create(prop_id="000000999999", tax_year=2026)
        self._request()
        analysis_output = StringIO()

        call_command(
            "enrich_brazos_coordinates",
            "--year",
            "2026",
            "--source-year",
            "2025",
            "--skip-download",
            "--skip-extract",
            stdout=analysis_output,
        )

        self.assertIn("Coordinate coverage:", analysis_output.getvalue())
        self.assertIn("no database rows were changed", analysis_output.getvalue())

        rejection_output = StringIO()
        with self.assertRaises(CommandError):
            call_command(
                "enrich_brazos_coordinates",
                "--year",
                "2026",
                "--source-year",
                "2025",
                "--skip-download",
                "--skip-extract",
                "--apply",
                "--minimum-match-rate",
                "1.0",
                stdout=rejection_output,
            )
        self.assertIn("Coordinate coverage:", rejection_output.getvalue())


class OfflineSourceYearTests(TestCase):
    """With ``--skip-download``, a named source year is the year loaded, or nothing is (#534)."""

    APPLY = ("--apply", "--minimum-match-rate", "0.5")
    ARCHIVE_NOT_FOUND = "--skip-download set but archive not found: "
    NOT_ON_DISK = (
        "--skip-download set but no BCAD GIS archive or extracted parcel directory was found"
    )
    #: Without ``--source-year``, and with it.
    DOWNLOAD = "or drop --skip-download to fetch BCAD's newest GIS archive"
    DOWNLOAD_2025 = f"{DOWNLOAD}, which is refused unless it is of 2025."

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.downloads = Path(tmp.name) / "downloads"
        self.extracted = Path(tmp.name) / "extracted"
        self.downloads.mkdir()
        override = self.settings(
            BCAD_DOWNLOAD_DIR=str(self.downloads), BCAD_EXTRACT_DIR=str(self.extracted)
        )
        override.enable()
        self.addCleanup(override.disable)
        BrazosPropertySnapshot.objects.create(
            tax_year=2026, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2026
        )
        for prop_id in ("000000010013", "000000010055"):
            PropertyAccount.objects.create(prop_id=prop_id, tax_year=2026)

    def _stage_zip(self, year: int) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.downloads / f"bcad_gis_{year}.zip", "w") as archive,
        ):
            write_fixture_shapefile(Path(tmp) / f"Parcels{year}.shp")
            for source in Path(tmp).iterdir():
                archive.write(source, source.name)

    def _enrich(self, *flags: str) -> None:
        call_command(
            "enrich_brazos_coordinates",
            "--year",
            "2026",
            "--skip-download",
            *flags,
            stdout=StringIO(),
        )

    def _loaded_years(self) -> list[int | None]:
        return list(
            PropertyAccount.objects.order_by("prop_id").values_list(
                "coordinate_source_year", flat=True
            )
        )

    def _assert_2025_refused(self, selected: int, *flags: str) -> None:
        rows = list(PropertyAccount.objects.order_by("pk").values())

        with self.assertRaises(CommandError) as raised:
            self._enrich("--source-year", "2025", *flags)

        self.assertIn("2025", str(raised.exception))
        self.assertIn(str(selected), str(raised.exception))
        self.assertEqual(list(PropertyAccount.objects.order_by("pk").values()), rows)
        self.assertFalse(CoordinateEnrichmentAudit.objects.exists())
        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.evidence["source_year"], selected)
        self.assertEqual(
            Path(operation.evidence["archive"]["path"]).name, f"bcad_gis_{selected}.zip"
        )
        self.assertIn(
            f"Parcels{selected}.shp",
            [Path(source["path"]).name for source in operation.evidence["sources"]],
        )

    def test_apply_refuses_another_year_than_the_one_named(self):
        self._stage_zip(2024)

        self._assert_2025_refused(2024, *self.APPLY)

    def test_analysis_refuses_another_year_than_the_one_named(self):
        self._stage_zip(2024)

        self._assert_2025_refused(2024)

    def test_the_missing_year_is_named_when_the_one_on_disk_is_not_earlier(self):
        self._stage_zip(2026)

        self._assert_2025_refused(2026)

    def test_a_named_year_is_loaded_beside_a_newer_one(self):
        self._stage_zip(2024)
        self._stage_zip(2025)

        self._enrich("--source-year", "2024", *self.APPLY)

        self.assertEqual(self._loaded_years(), [2024, 2024])

    def test_the_extracted_folder_of_the_named_year_is_enough(self):
        self._stage_zip(2024)
        folder = self.extracted / "gis" / "2025"
        folder.mkdir(parents=True)
        write_fixture_shapefile(folder / "Parcels2025.shp")

        self._enrich("--source-year", "2025", "--skip-extract", *self.APPLY)

        self.assertEqual(self._loaded_years(), [2025, 2025])

    def test_the_newest_year_is_loaded_when_none_is_named(self):
        self._stage_zip(2024)
        self._stage_zip(2025)

        self._enrich(*self.APPLY)

        self.assertEqual(self._loaded_years(), [2025, 2025])

    def _assert_no_archive(self, start: str, advice: str, *flags: str) -> None:
        """The advice names no year option.

        Several commands show it, and only this one has ``--source-year``. ``--year`` is the target
        year here.
        """
        with self.assertRaises(CommandError) as raised:
            self._enrich(*flags)

        message = str(raised.exception)
        self.assertTrue(message.startswith(start), message)
        self.assertEqual(message.partition(". ")[2], advice)
        self.assertNotIn("--year", message)
        self.assertNotIn("--source-year", message)

    def _zip_at(self, year: str) -> str:
        return f"ut a zip that holds one shapefile at {self.downloads}/bcad_gis_{year}.zip"

    def test_nothing_on_disk_does_not_advise_the_target_year(self):
        self._assert_no_archive(self.NOT_ON_DISK, f"P{self._zip_at('<year>')}; {self.DOWNLOAD}.")

        self._stage_zip(2025)
        self._enrich(*self.APPLY)

        self.assertEqual(self._loaded_years(), [2025, 2025])

    def test_nothing_on_disk_for_a_named_year_advises_its_zip(self):
        self._assert_no_archive(
            self.NOT_ON_DISK,
            f"P{self._zip_at('2025')}; {self.DOWNLOAD_2025}",
            "--source-year",
            "2025",
        )

        self._stage_zip(2025)
        self._enrich("--source-year", "2025", *self.APPLY)

        self.assertEqual(self._loaded_years(), [2025, 2025])

    def test_the_extracted_folder_alone_advises_to_load_it(self):
        folder = self.extracted / "gis" / "2025"
        folder.mkdir(parents=True)
        write_fixture_shapefile(folder / "Parcels2025.shp")
        for flags, download in (((), f"{self.DOWNLOAD}."), (("2025",), self.DOWNLOAD_2025)):
            named = ("--source-year", *flags) if flags else ()
            with self.subTest(named):
                self._assert_no_archive(
                    self.ARCHIVE_NOT_FOUND,
                    "Add --skip-extract if the files to load are already extracted; or p"
                    f"{self._zip_at('2025')}; {download}",
                    *named,
                )

        self._enrich("--skip-extract", *self.APPLY)

        self.assertEqual(self._loaded_years(), [2025, 2025])

    def test_a_missing_archive_does_not_advise_the_target_year(self):
        (self.extracted / "gis" / "2024").mkdir(parents=True)

        self._assert_no_archive(
            self.ARCHIVE_NOT_FOUND,
            f"P{self._zip_at('2025')}; {self.DOWNLOAD_2025}",
            "--source-year",
            "2025",
        )

        self._stage_zip(2025)
        self._enrich("--source-year", "2025", *self.APPLY)

        self.assertEqual(self._loaded_years(), [2025, 2025])

    def test_naming_the_year_of_an_archive_on_disk_loads_it(self):
        (self.extracted / "gis" / "2025").mkdir(parents=True)
        self._stage_zip(2024)
        self._assert_no_archive(
            self.ARCHIVE_NOT_FOUND,
            "Add --skip-extract if the files to load are already extracted; or p"
            f"{self._zip_at('2025')}; or name the year of an archive already on disk; "
            f"{self.DOWNLOAD}.",
        )

        # With a year named already, that is no way out.
        self._assert_no_archive(
            self.ARCHIVE_NOT_FOUND,
            "Add --skip-extract if the files to load are already extracted; or p"
            f"{self._zip_at('2025')}; {self.DOWNLOAD_2025}",
            "--source-year",
            "2025",
        )

        self._enrich("--source-year", "2024", *self.APPLY)

        self.assertEqual(self._loaded_years(), [2024, 2024])


class SourceYearHelpTests(SimpleTestCase):
    def test_help_says_what_happens_with_and_without_a_source_year(self):
        output = StringIO()
        with (
            patch.dict("os.environ", {"COLUMNS": "1000"}),  # Wrapping would split option names.
            redirect_stdout(output),
            self.assertRaises(SystemExit),
        ):
            call_command("enrich_brazos_coordinates", "--help")

        self.assertIn(
            "Optional GIS source year. Without it, the newest GIS year is used: the newest that "
            "BCAD offers or, with --skip-download, the newest on disk. With it, any other year is "
            "refused.",
            " ".join(output.getvalue().split()),
        )
