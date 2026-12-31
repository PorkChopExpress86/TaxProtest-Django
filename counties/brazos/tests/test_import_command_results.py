"""Characterize what Brazos property-import commands report for real runs.

These pins hold the exit behaviour and printed text (with its style) of commands that
classify through the Import disposition (ADR-0023); held imports print as warnings.
"""

import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TransactionTestCase

from counties.brazos.cad_refresh import CadRefreshStage
from counties.brazos.gis_refresh import GisRefreshStage
from counties.brazos.models import BrazosPropertySnapshot, PropertyAccount, SnapshotOutcome
from counties.brazos.portal import GIS_PORTAL_URL
from counties.brazos.property_import import (
    BrazosPropertyImport,
    PropertyImportMode,
    PropertyImportRequest,
    RefreshOptions,
)
from counties.brazos.tests.fake_bcad import FakeBcad
from counties.brazos.tests.test_property_coverage import (
    publish_annual_snapshot,
    write_gis,
    write_pacs,
)
from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import replay_binding
from counties.common.import_review import captured_binding, review_candidate
from counties.common.models import ImportCandidate, ImportOperation

OFFLINE_2026 = ("--skip-download", "--skip-extract", "--year", "2026")
ACCOUNTS = [str(number + 10013).zfill(12) for number in range(4)]
PARTIAL_2026 = (
    "Brazos CAD recovery published a Partial property snapshot for tax_year=2026 without "
    "year-matched GIS. It has no coordinates, state codes, living areas, years built or class "
    "codes, so no comparables, protest reports or tax estimates. To get them back once BCAD offers "
    "a GIS layer of 2026, run load_brazos_gis --year 2026, then approve and apply in Django admin "
    "the candidate that it prepares. Without --skip-download that command takes only BCAD's newest "
    "layer and fails when it is of another year: for an older year, add --skip-download and have "
    "that year's GIS archive on disk. If BCAD has only a GIS layer of an earlier year, "
    "enrich_brazos_coordinates with --apply can take the coordinates, and nothing else, from that "
    "one. Once the candidate or these coordinates are applied, run enrich_brazos_address_points "
    "with --apply again: the positions and living areas that it had added are lost too."
)


CAD_ONLY_HOMES = (
    "Homes ready in this import: 4 for search, comparables not supported, reports not supported."
)
COMPLETE_HOMES = "Homes ready in this import: 4 for search, 4 for comparables, 4 for reports."


def success(text):
    return f"\x1b[32;1m{text}\x1b[0m"


def warning(text):
    return f"\x1b[33;1m{text}\x1b[0m"


class BrazosImportResultTestCase(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            self.settings(
                BCAD_DOWNLOAD_DIR=str(self.root / "downloads"),
                BCAD_EXTRACT_DIR=str(self.root / "extracted"),
            )
        )

    def tearDown(self):
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.all():
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')
        super().tearDown()

    def publish_home_that_imports_lose(self):
        """A published home that the 2026 roll lacks, so an import of it waits for review."""
        publish_annual_snapshot(["000000099999"], 2025)

    def publish_completed_2025_snapshot(self):
        """A published baseline that a same-population 2026 import qualifies against."""
        publish_annual_snapshot(ACCOUNTS, 2025)

    def call(self, *args):
        output = StringIO()
        call_command(*args, stdout=output, force_color=True)
        return output.getvalue().splitlines()

    def call_failing(self, *args):
        output = StringIO()
        with self.assertRaises(CommandError) as raised:
            call_command(*args, stdout=output, force_color=True)
        self.assertEqual(raised.exception.returncode, 1)
        return str(raised.exception), output.getvalue()

    def assert_ready_homes_printed_once(self, lines, expected):
        self.assertEqual([line for line in lines if "Homes ready" in line], [expected])

    def assert_no_ready_homes(self, lines):
        self.assertEqual([line for line in lines if "Homes ready" in line], [])

    def finished(self, status, state):
        """The one recorded operation and its candidate, with their persisted states."""
        operation = ImportOperation.objects.get()
        candidate = ImportCandidate.objects.get(pk=operation.evidence["candidate_id"])
        self.assertEqual(operation.status, status)
        self.assertEqual(candidate.state, state)
        return operation, candidate

    @staticmethod
    def held(subject, state, operation, candidate):
        # The shared held-import sentence, printed as a warning.
        return warning(
            f"Brazos {subject} import {state}; published data unchanged. "
            f"Candidate {candidate.pk}; operation {operation.pk}. "
            "Review in Django admin /admin/data/importcandidate/."
        )


class LoadBrazosCadResultTests(BrazosImportResultTestCase):
    def test_first_import_is_published_without_a_review(self):
        write_pacs(self.root, ACCOUNTS, equity=True)

        lines = self.call("load_brazos_cad", *OFFLINE_2026)

        self.finished("published", "published")
        self.assert_ready_homes_printed_once(lines, CAD_ONLY_HOMES)
        self.assertEqual(lines[-1], warning(PARTIAL_2026))

    def test_an_import_that_loses_homes_is_held_for_review_and_exits_zero(self):
        self.publish_home_that_imports_lose()
        write_pacs(self.root, ACCOUNTS, equity=True)

        lines = self.call("load_brazos_cad", *OFFLINE_2026)

        operation, candidate = self.finished("awaiting_review", "awaiting_review")
        self.assert_ready_homes_printed_once(lines, CAD_ONLY_HOMES)
        self.assertEqual(lines[-1], self.held("CAD", "awaiting_review", operation, candidate))

    def test_blocked_candidate_is_held_and_exits_zero(self):
        write_pacs(self.root, ACCOUNTS, owners=False)

        lines = self.call("load_brazos_cad", *OFFLINE_2026)

        operation, candidate = self.finished("blocked", "blocked")
        self.assert_ready_homes_printed_once(lines, CAD_ONLY_HOMES.replace("4", "0"))
        self.assertEqual(lines[-1], self.held("CAD", "blocked", operation, candidate))

    def test_dry_run_is_previewed_as_success(self):
        write_pacs(self.root, ACCOUNTS, equity=True)

        lines = self.call("load_brazos_cad", *OFFLINE_2026, "--dry-run")
        self.assert_no_ready_homes(lines)

        self.assertEqual(
            lines[-1], success("[dry-run] Brazos CAD recovery validated for tax_year=2026.")
        )

    def test_incomplete_source_fails_with_exit_code_one(self):
        source = self.root / "extracted" / "2026"
        source.mkdir(parents=True)
        (source / "APPRAISAL_INFO.TXT").write_text("incomplete", encoding="utf-8")

        message, output = self.call_failing("load_brazos_cad", *OFFLINE_2026)

        self.assertEqual(
            message,
            "CAD preflight missing required PACS files: APPRAISAL_ENTITY_INFO.TXT, "
            "APPRAISAL_IMPROVEMENT_DETAIL.TXT, APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT, "
            "APPRAISAL_IMPROVEMENT_INFO.TXT, APPRAISAL_LAND_DETAIL.TXT",
        )
        self.assertEqual(output, "")
        self.finished("failed", "blocked")

    def test_qualified_import_publishes_a_partial_snapshot_as_a_warning(self):
        self.publish_completed_2025_snapshot()
        write_pacs(self.root, ACCOUNTS, equity=True)

        lines = self.call("load_brazos_cad", *OFFLINE_2026)

        self.finished("published", "published")
        self.assertEqual(lines[-1], warning(PARTIAL_2026))

    def test_the_advice_after_a_partial_snapshot_gives_a_completed_one_again(self):
        operator = get_user_model().objects.create_superuser("operator")
        publish_annual_snapshot(ACCOUNTS, 2026)
        PropertyAccount.objects.update(state_class="A1")
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)

        lines = self.call("load_brazos_cad", *OFFLINE_2026)

        self.assertEqual(lines[-1], warning(PARTIAL_2026))
        self.finished("published", "published")
        lost = PropertyAccount.objects.filter(
            latitude=None, living_area=None, year_built=None, class_code="", state_class=""
        )
        self.assertEqual(lost.count(), len(ACCOUNTS))

        self.call("load_brazos_gis", *OFFLINE_2026)
        candidate = ImportCandidate.objects.latest("operation__started_at")
        review_candidate(
            candidate,
            user=operator,
            reason="No earlier comparables",
            decision="approved",
            expected_binding=captured_binding(candidate),
        )
        candidate.refresh_from_db()
        apply(candidate, user=operator, reason="Complete the snapshot")

        self.assertEqual(
            BrazosPropertySnapshot.objects.get(is_active=True).outcome, SnapshotOutcome.COMPLETED
        )
        restored = PropertyAccount.objects.filter(
            latitude__isnull=False,
            living_area=1800,
            year_built=1980,
            class_code="RV3",
            state_class="A1",
        )
        self.assertEqual(restored.count(), len(ACCOUNTS))

    def assert_comparables_left_out(self, candidate):
        """The candidate gives up all comparables that are published now, without a review."""
        coverage = candidate.evidence["coverage"]
        comparable = coverage["outcomes"]["comparable"]
        self.assertEqual((comparable["prior_ready"], comparable["total_ready"]), (4, 0))
        self.assertEqual(coverage["review_reasons"], [])

    def test_a_partial_snapshot_replaces_an_annual_one_of_the_same_year(self):
        publish_annual_snapshot(ACCOUNTS, 2026)
        write_pacs(self.root, ACCOUNTS, equity=True)

        self.call("load_brazos_cad", *OFFLINE_2026)

        _, candidate = self.finished("published", "published")
        self.assert_comparables_left_out(candidate)

    def test_a_partial_snapshot_can_be_recovered_over_an_annual_one(self):
        operator = get_user_model().objects.create_superuser("operator")
        self.publish_completed_2025_snapshot()
        write_pacs(self.root, ACCOUNTS, equity=True)
        self.call("load_brazos_cad", *OFFLINE_2026)
        _, partial = self.finished("published", "published")
        write_gis(self.root, ACCOUNTS)
        self.call("refresh_brazos_annual", *OFFLINE_2026)
        annual = ImportCandidate.objects.exclude(pk=partial.pk).get()
        review_candidate(
            annual,
            user=operator,
            reason="No earlier comparables",
            decision="approved",
            expected_binding=captured_binding(annual),
        )
        annual.refresh_from_db()
        apply(annual, user=operator, reason="Publish the annual snapshot")
        partial.refresh_from_db()

        recovery = recover(
            partial, user=operator, reason="Restore", binding=replay_binding(partial)
        )

        self.assertEqual((recovery.status, recovery.errors), ("prepared", []))
        self.assert_comparables_left_out(recovery.candidate)


class RefreshBrazosAnnualResultTests(BrazosImportResultTestCase):
    def test_first_import_is_published_without_a_review(self):
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)

        self.call("refresh_brazos_annual", *OFFLINE_2026)

        self.finished("published", "published")
        self.assertEqual(PropertyAccount.objects.count(), len(ACCOUNTS))

    def test_an_import_that_loses_homes_is_held_for_review_and_exits_zero(self):
        self.publish_home_that_imports_lose()
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)

        lines = self.call("refresh_brazos_annual", *OFFLINE_2026)

        operation, candidate = self.finished("awaiting_review", "awaiting_review")
        self.assert_ready_homes_printed_once(lines, COMPLETE_HOMES)
        self.assertEqual(lines[-1], self.held("annual", "awaiting_review", operation, candidate))

    def test_dry_run_is_previewed_as_success(self):
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)

        lines = self.call("refresh_brazos_annual", *OFFLINE_2026, "--dry-run")
        self.assert_no_ready_homes(lines)

        self.assertEqual(
            lines[-1], success("[dry-run] Brazos annual refresh validated for tax_year=2026.")
        )

    def test_missing_gis_source_fails_with_exit_code_one(self):
        write_pacs(self.root, ACCOUNTS, equity=True)

        message, output = self.call_failing("refresh_brazos_annual", *OFFLINE_2026)

        self.assertTrue(
            message.startswith(
                "--skip-download set but no BCAD GIS archive or extracted parcel directory "
                "was found under "
            ),
            message,
        )
        self.assertNotIn("published data unchanged", output)
        self.finished("failed", "blocked")

    def test_qualified_refresh_publishes_and_reports_success(self):
        self.publish_completed_2025_snapshot()
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)

        lines = self.call("refresh_brazos_annual", *OFFLINE_2026)

        self.finished("published", "published")
        self.assert_ready_homes_printed_once(lines, COMPLETE_HOMES)
        self.assertEqual(
            lines[-1],
            success(
                "Brazos annual refresh complete for tax_year=2026: "
                "CAD 24 rows, GIS 4 rows enriched."
            ),
        )


class LoadBrazosGisResultTests(BrazosImportResultTestCase):
    def test_recovery_of_an_unreviewed_partial_snapshot_is_held_and_exits_zero(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2026, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2026
        )
        for key in ACCOUNTS:
            PropertyAccount.objects.create(prop_id=key, tax_year=2026, owner_name="Partial owner")
        write_gis(self.root, ACCOUNTS)

        lines = self.call("load_brazos_gis", *OFFLINE_2026)

        operation, candidate = self.finished("awaiting_review", "awaiting_review")
        # These accounts have none of the values that a report needs.
        self.assert_ready_homes_printed_once(
            lines, COMPLETE_HOMES.replace("4 for reports", "reports not supported")
        )
        self.assertEqual(lines[-1], self.held("GIS", "awaiting_review", operation, candidate))

    def test_dry_run_is_previewed_as_success(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2026, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2026
        )
        write_gis(self.root, ACCOUNTS)

        lines = self.call("load_brazos_gis", *OFFLINE_2026, "--dry-run")
        self.assert_no_ready_homes(lines)

        self.assertEqual(
            lines[-1], success("[dry-run] Brazos GIS recovery validated for tax_year=2026.")
        )

    def test_recovery_without_an_active_partial_snapshot_fails_with_exit_code_one(self):
        write_gis(self.root, ACCOUNTS)

        message, output = self.call_failing("load_brazos_gis", *OFFLINE_2026)

        self.assertEqual(
            message,
            "GIS recovery requires an active Partial Brazos property snapshot of the requested "
            "year.",
        )
        self.assertEqual(output, "")
        self.finished("failed", "blocked")


class ImportSourceStepTests(BrazosImportResultTestCase):
    """A preview and a load get their sources in one step, so they stop at the same fault (#570)."""

    WRONG_YEAR = "CAD source year 2025 does not match requested year 2026."
    NOT_RECOVERABLE = (
        "GIS recovery requires an active Partial Brazos property snapshot of the requested year."
    )

    def write_export_in_the_folder_of_the_wrong_year(self):
        write_pacs(self.root, ACCOUNTS, equity=True)
        source = self.root / "extracted" / "2026"
        source.rename(source.with_name("2025"))

    def assert_both_runs_fail(self, message, *command):
        """The dry run and the load fail with ``message``. Returns the load's operation."""
        for flags in (("--dry-run",), ()):
            with self.subTest(flags=flags):
                raised, _ = self.call_failing(*command, *flags)
                operation = ImportOperation.objects.latest("started_at")
                self.assertEqual(raised, message)
                self.assertEqual((operation.status, operation.errors), ("failed", [message]))
                candidate = ImportCandidate.objects.filter(operation=operation).first()
                self.assertEqual(candidate and candidate.state, None if flags else "blocked")
        return operation

    def test_a_wrong_cad_year_is_named_before_a_missing_gis_file(self):
        self.write_export_in_the_folder_of_the_wrong_year()

        self.assert_both_runs_fail(self.WRONG_YEAR, "refresh_brazos_annual", *OFFLINE_2026)

    def test_a_wrong_cad_year_is_named_before_an_unusable_gis_file(self):
        self.write_export_in_the_folder_of_the_wrong_year()
        write_gis(self.root, ["0"])

        self.assert_both_runs_fail(self.WRONG_YEAR, "refresh_brazos_annual", *OFFLINE_2026)

    def test_a_wrong_cad_year_stops_the_load_before_it_reads_a_good_gis_file(self):
        self.write_export_in_the_folder_of_the_wrong_year()
        write_gis(self.root, ACCOUNTS)

        operation = self.assert_both_runs_fail(
            self.WRONG_YEAR, "refresh_brazos_annual", *OFFLINE_2026
        )

        self.assertEqual({source["stage"] for source in operation.evidence["sources"]}, {"cad"})
        self.assertEqual(set(operation.evidence["inspection"]), {"cad"})

    def test_gis_recovery_without_an_active_snapshot_is_refused(self):
        write_gis(self.root, ACCOUNTS)

        self.assert_both_runs_fail(self.NOT_RECOVERABLE, "load_brazos_gis", *OFFLINE_2026)

    def test_gis_recovery_of_a_completed_snapshot_is_refused(self):
        publish_annual_snapshot(ACCOUNTS, 2026)
        write_gis(self.root, ACCOUNTS)

        for flags in (OFFLINE_2026, OFFLINE_2026[:2]):
            with self.subTest(flags=flags):
                self.assert_both_runs_fail(self.NOT_RECOVERABLE, "load_brazos_gis", *flags)

    def test_gis_recovery_of_a_partial_snapshot_of_another_year_is_refused(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2025
        )
        write_gis(self.root, ACCOUNTS)

        self.assert_both_runs_fail(self.NOT_RECOVERABLE, "load_brazos_gis", *OFFLINE_2026)

    def test_only_a_load_stores_what_each_inspection_measured(self):
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)

        self.call("refresh_brazos_annual", *OFFLINE_2026, "--dry-run")
        preview = ImportOperation.objects.latest("started_at")
        self.call("refresh_brazos_annual", *OFFLINE_2026)
        load = ImportOperation.objects.latest("started_at")

        self.assertEqual(preview.status, "completed")
        self.assertNotIn("inspection", preview.evidence)
        self.assertTrue(preview.evidence["validation"]["valid"])
        self.assertEqual(preview.evidence["capabilities"], "Year-matched GIS inspected")
        self.assertTrue(load.evidence["validation"]["valid"])
        self.assertEqual(sum(load.evidence["inspection"]["cad"].values()), 24)
        self.assertEqual(
            load.evidence["inspection"]["gis"],
            {"source_records": 4, "usable_coordinate_records": 4, "invalid_coordinate_records": 0},
        )

    def test_a_load_without_its_gis_file_keeps_the_cad_inspection(self):
        write_pacs(self.root, ACCOUNTS, equity=True)

        self.call_failing("refresh_brazos_annual", *OFFLINE_2026)

        operation, _ = self.finished("failed", "blocked")
        self.assertEqual(set(operation.evidence["inspection"]), {"cad"})

    def test_a_load_is_not_valid_until_its_rows_are_written(self):
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)

        with (
            patch.object(GisRefreshStage, "persist", side_effect=CommandError("not written")),
            self.assertRaisesMessage(CommandError, "not written"),
        ):
            self.call("refresh_brazos_annual", *OFFLINE_2026)

        operation, _ = self.finished("failed", "blocked")
        self.assertEqual(set(operation.evidence["inspection"]), {"cad", "gis"})
        self.assertFalse(operation.evidence["validation"]["valid"])

    def test_an_annual_refresh_without_a_year_takes_the_cad_year_for_both_sources(self):
        self.publish_completed_2025_snapshot()
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)

        self.call("refresh_brazos_annual", *OFFLINE_2026[:2])

        self.finished("published", "published")
        snapshot = BrazosPropertySnapshot.objects.get(is_active=True)
        self.assertEqual(
            (snapshot.tax_year, snapshot.cad_source_year, snapshot.gis_source_year),
            (2026, 2026, 2026),
        )

    def test_bcads_newest_parcels_are_refused_when_they_are_of_another_year(self):
        bcad = FakeBcad()
        bcad.links[GIS_PORTAL_URL] = [("2025 Certified Shapefiles Download", "/gis.zip")]
        BrazosPropertySnapshot.objects.create(
            tax_year=2026, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2026
        )

        with bcad.online():
            self.assert_both_runs_fail(
                "BCAD GIS portal selected source year 2025, not requested source year 2026.",
                "load_brazos_gis",
            )
        self.assertEqual(bcad.downloaded, [])

    def test_gis_recovery_without_a_year_completes_the_active_partial_snapshot(self):
        self.publish_completed_2025_snapshot()
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)
        self.call("load_brazos_cad", *OFFLINE_2026)

        self.call("load_brazos_gis", *OFFLINE_2026[:2])

        candidate = ImportCandidate.objects.latest("created_at")
        operator = get_user_model().objects.create_superuser("operator")
        review_candidate(
            candidate,
            user=operator,
            reason="No earlier comparables",
            decision="approved",
            expected_binding=captured_binding(candidate),
        )
        apply(candidate, user=operator, reason="Publish the parcels")
        snapshot = BrazosPropertySnapshot.objects.get(is_active=True)
        self.assertEqual(
            (snapshot.outcome, snapshot.cad_source_year, snapshot.gis_source_year),
            (SnapshotOutcome.COMPLETED, 2026, 2026),
        )

    def test_an_annual_refresh_ends_well_when_only_reading_its_publication_back_fails(self):
        self.publish_completed_2025_snapshot()
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)

        def fail_after_the_commit(execute, sql, params, many, context):
            if (
                connection.get_autocommit()
                and sql.startswith("SELECT")
                and 'FROM "brazos_cad_brazospropertysnapshot"' in sql
                and ImportCandidate.objects.filter(state="published").exists()
            ):
                raise OSError("Reporting failed after commit")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(fail_after_the_commit):
            lines = self.call("refresh_brazos_annual", *OFFLINE_2026)

        self.assertEqual(
            lines[-1],
            success(
                "Brazos annual refresh complete for tax_year=2026: CAD 0 rows, GIS 0 rows enriched."
            ),
        )
        operation, _ = self.finished("published", "published")
        self.assertEqual(operation.warnings, ["Reporting failed after commit"])

    def run_import(self, cad, gis, mode, *, dry_run):
        options = RefreshOptions(
            tax_year=2026, skip_download=True, skip_extract=True, dry_run=dry_run
        )
        return BrazosPropertyImport(cad, gis).run(PropertyImportRequest(mode=mode, options=options))

    def test_an_import_without_the_gis_stage_it_needs_reads_no_file(self):
        write_pacs(self.root, ACCOUNTS, equity=True)

        for mode in (PropertyImportMode.ANNUAL, PropertyImportMode.GIS_RECOVERY):
            for dry_run in (True, False):
                with self.subTest(mode=mode, dry_run=dry_run):
                    with self.assertRaisesMessage(CommandError, "requires a GIS source stage"):
                        self.run_import(CadRefreshStage(), None, mode, dry_run=dry_run)
                    operation = ImportOperation.objects.latest("started_at")
                    self.assertFalse(operation.evidence.get("sources"))

    def test_each_source_is_acquired_and_inspected_while_the_county_writer_is_held(self):
        write_pacs(self.root, ACCOUNTS, equity=True)
        write_gis(self.root, ACCOUNTS)
        calls = []

        def fenced(stage_class):
            """A real stage that notes whether each step runs inside a write fence."""

            class Observed(stage_class):
                def prepare(self, options):
                    calls.append((self.name, "prepare", connection.in_atomic_block))
                    return super().prepare(options)

                def inspect(self, preparation, operation):
                    calls.append((self.name, "inspect", connection.in_atomic_block))
                    return super().inspect(preparation, operation)

            return Observed()

        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                calls.clear()
                self.run_import(
                    fenced(CadRefreshStage),
                    fenced(GisRefreshStage),
                    PropertyImportMode.ANNUAL,
                    dry_run=dry_run,
                )
                self.assertEqual(
                    calls,
                    [
                        ("cad", "prepare", True),
                        ("cad", "inspect", True),
                        ("gis", "prepare", True),
                        ("gis", "inspect", True),
                    ],
                )
