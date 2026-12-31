"""Characterize what Harris import commands and the Celery task report for real runs.

These pins hold today's exit behaviour, printed text (with its style) and serialized
Celery result keys before adapters classify through the Import disposition (ADR-0023).
"""

import logging
import re
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import ManagementUtility, call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase
from django.urls import reverse

from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.etl_pipeline.completeness import CompletenessReport
from counties.harris.etl_pipeline.tests.test_harris_import import (
    _runtime_settings,
    _write_property_source,
)
from counties.harris.etl_pipeline.tests.test_import_publication import (
    add_building_facts,
    harris_request,
)
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.tasks_new import run_etl_pipeline
from counties.harris.tests.hcad_imports import UNRECORDED_2026, buildings_warning

REUSE = ("--skip-download", "--skip-extract")
VALIDATION_GAP = "Completeness validation failed: Quality Code: only 0.0% populated (1 missing)"
RESULT_KEYS = {
    "status",
    "started_at",
    "completed_at",
    "duration_seconds",
    "stages",
    "errors",
    "warnings",
    "operation_id",
    "candidate_id",
    "wrote_data",
    "already_applied",
}
STAGE_KEYS = {"success", "duration", "error", "metrics"}


def ready_homes(search, comparables="comparables not supported", reports="reports not supported"):
    """The line with the homes that are ready in the import (#691)."""
    return f"Homes ready in this import: {search} for search, {comparables}, {reports}."


def success(text):
    return f"\x1b[32;1m{text}\x1b[0m"


def warning(text):
    return f"\x1b[33;1m{text}\x1b[0m"


def error(text):
    return f"\x1b[31;1m{text}\x1b[0m"


class HarrisImportResultTestCase(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(self.settings(**_runtime_settings(self.root)))

    def tearDown(self):
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.all():
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')
        super().tearDown()

    def write_full_sources(self):
        harris_request(self.root)
        add_building_facts(self.root)

    def write_property_source(self):
        _write_property_source(self.root)

    def publish_baseline(self, *accounts):
        for account in accounts:
            prop = PropertyRecord.objects.create(
                account_number=account,
                address="Old address",
                is_residential=True,
                is_data_ready=True,
                latitude=29.7,
                longitude=-95.4,
            )
            BuildingDetail.objects.create(
                property=prop,
                account_number=account,
                building_number=1,
                bedrooms=3,
                bathrooms=2,
                heat_area=1800,
            )

    def call(self, *args):
        output = StringIO()
        call_command(*args, stdout=output, force_color=True)
        return output.getvalue().splitlines()

    def call_failing(self, exception, message, *args):
        output = StringIO()
        with self.assertRaises(exception) as raised:
            call_command(*args, stdout=output, force_color=True)
        self.assertEqual(str(raised.exception), message)
        return raised.exception, output.getvalue().splitlines()

    def finished(self, status, state):
        """The one recorded operation and its candidate, with their persisted states."""
        operation = ImportOperation.objects.get()
        candidate = ImportCandidate.objects.get(pk=operation.evidence["candidate_id"])
        self.assertEqual(operation.status, status)
        self.assertEqual(candidate.state, state)
        return operation, candidate

    @staticmethod
    def held(held_as, operation, candidate):
        return (
            f"Harris import {held_as}; published data unchanged. "
            f"Candidate {candidate.pk}; operation {operation.pk}. "
            "Review in Django admin /admin/data/importcandidate/."
        )

    def assert_ready_homes_printed_once(self, lines, expected):
        self.assertEqual([line for line in lines if "Homes ready" in line], [expected])

    def assert_no_ready_homes(self, lines):
        self.assertEqual([line for line in lines if "Homes ready" in line], [])

    def assert_no_held_notice(self, lines):
        self.assertFalse([line for line in lines if "published data unchanged" in line.lower()])


class ImportAllDataResultTests(HarrisImportResultTestCase):
    def test_first_import_is_published_without_a_review(self):
        self.write_full_sources()

        lines = self.call("import_all_data", *REUSE, "--skip-contract-validation")

        self.finished("published", "published")
        self.assert_ready_homes_printed_once(lines, ready_homes(1, "1 for comparables"))
        self.assertEqual(
            lines[-1], success("Authoritative modern ETL import completed successfully.")
        )

    def test_an_import_that_loses_homes_is_held_for_review_and_exits_zero(self):
        self.publish_baseline("LOST")
        self.write_full_sources()

        lines = self.call("import_all_data", *REUSE, "--skip-contract-validation")

        operation, candidate = self.finished("awaiting_review", "awaiting_review")
        self.assert_ready_homes_printed_once(lines, ready_homes(1, "1 for comparables"))
        self.assertIn("  Status: awaiting_review", lines)
        self.assertEqual(lines[-1], warning(self.held("awaiting_review", operation, candidate)))

    def test_blocked_candidate_is_held_and_exits_zero(self):
        self.write_property_source()

        lines = self.call("import_all_data", *REUSE, "--skip-building", "--skip-gis")

        operation, candidate = self.finished("blocked", "blocked")
        self.assert_ready_homes_printed_once(lines, ready_homes(0))
        self.assertIn("  Status: blocked", lines)
        self.assertEqual(lines[-1], warning(self.held("blocked", operation, candidate)))

    def test_strict_incomplete_import_fails_with_exit_code_one(self):
        self.write_full_sources()

        raised, lines = self.call_failing(
            CommandError, "Authoritative modern ETL import failed", "import_all_data", *REUSE
        )

        self.assertEqual(raised.returncode, 1)
        self.finished("failed", "blocked")
        self.assertIn("  Status: failed", lines)
        self.assertEqual(lines[-2:], [error("Errors:"), error(f"  - {VALIDATION_GAP}")])
        self.assert_no_held_notice(lines)
        self.assert_no_ready_homes(lines)

    def test_qualified_import_publishes_and_reports_success(self):
        self.publish_baseline("P100")
        self.write_full_sources()

        lines = self.call("import_all_data", *REUSE, "--skip-contract-validation")

        self.finished("published", "published")
        self.assertIn("  Status: completed", lines)
        self.assertEqual(
            lines[-1], success("Authoritative modern ETL import completed successfully.")
        )


class ETLPipelineRunResultTests(HarrisImportResultTestCase):
    def test_blocked_candidate_is_held_and_exits_zero(self):
        self.write_property_source()

        lines = self.call("etl_pipeline", "run", *REUSE, "--scope", "property-only")

        operation, candidate = self.finished("blocked", "blocked")
        self.assert_ready_homes_printed_once(lines, ready_homes(0))
        self.assertIn("  Status: blocked", lines)
        self.assertEqual(lines[-1], warning(self.held("blocked", operation, candidate)))

    def test_strict_incomplete_run_fails_with_exit_code_one(self):
        self.write_full_sources()

        raised, lines = self.call_failing(
            CommandError, "Pipeline execution failed", "etl_pipeline", "run", *REUSE
        )

        self.assertEqual(raised.returncode, 1)
        self.finished("failed", "blocked")
        self.assertIn("  Status: failed", lines)
        self.assertEqual(lines[-1], error(f"  - {VALIDATION_GAP}"))
        self.assert_no_held_notice(lines)
        self.assert_no_ready_homes(lines)

    def test_best_effort_partial_run_is_held_and_incomplete_and_exits_zero(self):
        self.write_full_sources()

        lines = self.call("etl_pipeline", "run", *REUSE, "--allow-partial")

        operation, candidate = self.finished("partial", "blocked")
        self.assertNotIn("coverage", candidate.evidence)
        self.assert_no_ready_homes(lines)
        self.assertIn("  Status: partial", lines)
        self.assertIn(error(f"  - {VALIDATION_GAP}"), lines)
        self.assertEqual(
            lines[-1], warning(self.held("blocked (incomplete)", operation, candidate))
        )
        self.assertNotIn(warning("Pipeline completed with partial results."), lines)

    def test_best_effort_partial_preview_reports_partial_results_and_exits_zero(self):
        # Extraction fails without archives, yet the preview still validates the sources it has.
        self.write_property_source()

        lines = self.call(
            "etl_pipeline",
            "run",
            "--skip-download",
            "--scope",
            "property-only",
            "--dry-run",
            "--allow-partial",
        )

        operation = ImportOperation.objects.get()
        self.assertEqual((operation.intent, operation.status), ("preview", "partial"))
        self.assertEqual(lines[-1], warning("Pipeline completed with partial results."))
        self.assert_no_held_notice(lines)
        self.assert_no_ready_homes(lines)

    def test_preview_reports_success(self):
        self.write_property_source()

        lines = self.call("etl_pipeline", "run", *REUSE, "--scope", "property-only", "--dry-run")

        operation = ImportOperation.objects.get()
        self.assertEqual((operation.intent, operation.status), ("preview", "completed"))
        self.assertEqual(lines[-1], success("Pipeline completed successfully!"))
        self.assert_no_ready_homes(lines)


class ETLPipelinePrepareOnlyTests(HarrisImportResultTestCase):
    def setUp(self):
        super().setUp()
        self.publish_baseline("P100")
        self.write_full_sources()

    def pass_completeness(self):
        # The small source files hold none of the optional facts that completeness counts.
        self.enterContext(
            patch(
                "counties.harris.etl_pipeline.orchestrator.check_harris_completeness",
                return_value=CompletenessReport(lines=(), failures=()),
            )
        )

    def last_finished(self, status, state):
        """Like ``finished``, for a test that runs more than one import."""
        operation = ImportOperation.objects.latest("started_at")
        candidate = ImportCandidate.objects.get(pk=operation.evidence["candidate_id"])
        self.assertEqual((operation.status, candidate.state), (status, state))
        return operation, candidate

    def published_facts(self):
        return (
            PropertyRecord.objects.values().get(),
            BuildingDetail.objects.values().get(),
        )

    def test_a_qualified_candidate_stays_prepared_and_published_data_is_unchanged(self):
        self.pass_completeness()
        for scope in ("full", "building-only", "gis-only"):
            with self.subTest(scope):
                before = self.published_facts()

                lines = self.call("etl_pipeline", "run", *REUSE, "--scope", scope, "--prepare-only")

                operation, candidate = self.last_finished("prepared", "prepared")
                self.assertIn("  Status: prepared", lines)
                self.assertEqual(lines[-1], warning(self.held("prepared", operation, candidate)))
                self.assertEqual(self.published_facts(), before)

    def test_the_prepared_candidate_can_be_applied_in_admin(self):
        self.pass_completeness()
        self.call("etl_pipeline", "run", *REUSE, "--prepare-only")
        _, candidate = self.finished("prepared", "prepared")
        self.client.force_login(get_user_model().objects.create_superuser("operator"))

        response = self.client.post(
            reverse("admin:data_importcandidate_apply", args=[candidate.pk]),
            {"reason": "Reviewed the prepared candidate"},
        )

        self.assertEqual(response.status_code, 302)
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        self.assertNotEqual(PropertyRecord.objects.get().address, "Old address")

    def test_the_same_run_without_the_option_publishes(self):
        self.pass_completeness()

        lines = self.call("etl_pipeline", "run", *REUSE)

        self.finished("published", "published")
        self.assert_ready_homes_printed_once(lines, ready_homes(1, "1 for comparables"))
        self.assertEqual(lines[-1], success("Pipeline completed successfully!"))

    def test_a_dry_run_option_is_refused_before_an_operation_is_recorded(self):
        for option in ("--dry-run", "--skip-load"):
            with self.subTest(option):
                _, lines = self.call_failing(
                    CommandError,
                    "--prepare-only cannot be combined with --dry-run or --skip-load, "
                    "which prepare no candidate.",
                    "etl_pipeline",
                    "run",
                    *REUSE,
                    "--prepare-only",
                    option,
                )

                self.assertEqual(lines, [])
                self.assertFalse(ImportOperation.objects.exists())

    def test_an_incomplete_best_effort_run_prints_the_same_with_and_without_the_option(self):
        def printed(*options):
            lines = self.call("etl_pipeline", "run", *REUSE, "--allow-partial", *options)
            operation, candidate = self.last_finished("partial", "blocked")
            self.assertEqual(
                lines[-1], warning(self.held("blocked (incomplete)", operation, candidate))
            )
            # Only the stage durations and the ids in the notice differ between two runs.
            return [re.sub(r"\d+\.\ds$", "0.0s", line) for line in lines[:-1]]

        self.assertEqual(printed("--prepare-only"), printed())

    def test_a_strict_incomplete_run_still_fails(self):
        raised, lines = self.call_failing(
            CommandError,
            "Pipeline execution failed",
            "etl_pipeline",
            "run",
            *REUSE,
            "--prepare-only",
        )

        self.assertEqual(raised.returncode, 1)
        self.finished("failed", "blocked")
        self.assertEqual(lines[-1], error(f"  - {VALIDATION_GAP}"))
        self.assert_no_held_notice(lines)


class ImportBuildingDataResultTests(HarrisImportResultTestCase):
    START = success("Starting authoritative building data import...")

    @staticmethod
    def printed_warning(operation):
        """What the command prints about the building files, which no import downloaded."""
        return [
            "",
            warning("Warnings:"),
            warning(f"  - {buildings_warning(operation.requested_year)}"),
        ]

    def test_blocked_candidate_is_held_and_exits_zero(self):
        PropertyRecord.objects.create(account_number="P100", is_residential=True)
        self.write_full_sources()

        lines = self.call(
            "import_building_data",
            "--skip-download",
            "--no-refresh-readiness",
            "--skip-contract-validation",
        )

        operation, candidate = self.finished("blocked", "blocked")
        self.assertEqual(
            lines,
            [
                self.START,
                *self.printed_warning(operation),
                ready_homes(0),
                warning(self.held("blocked", operation, candidate)),
            ],
        )

    def test_strict_incomplete_import_raises_runtime_error_not_command_error(self):
        PropertyRecord.objects.create(account_number="P100", is_residential=True, state_class="A1")
        self.write_full_sources()

        _, lines = self.call_failing(
            RuntimeError,
            f"Authoritative ETL pipeline failed: {VALIDATION_GAP}",
            "import_building_data",
            "--skip-download",
        )

        self.finished("failed", "blocked")
        self.assertEqual(lines, [self.START])

    def test_publication_reports_completed_success(self):
        self.publish_baseline("P100")
        self.write_full_sources()

        lines = self.call(
            "import_building_data",
            "--skip-download",
            "--no-refresh-readiness",
            "--skip-contract-validation",
        )

        operation, _ = self.finished("published", "published")
        self.assertEqual(
            lines,
            [
                self.START,
                *self.printed_warning(operation),
                ready_homes(1, "1 for comparables"),
                success("Authoritative building import completed (completed)."),
            ],
        )


class PublishingHelpTests(SimpleTestCase):
    def help_of(self, *command):
        """The command's ``--help``, printed wide so that wrapping splits no option name."""
        output = StringIO()
        with (
            patch.dict("os.environ", {"COLUMNS": "1000"}),
            redirect_stdout(output),
            self.assertRaises(SystemExit) as raised,
        ):
            ManagementUtility(["manage.py", *command, "--help"]).execute()
        self.assertEqual(raised.exception.code, 0)
        return " ".join(output.getvalue().split())

    def test_each_command_says_that_a_qualified_candidate_is_published(self):
        for command in (
            ("etl_pipeline", "run"),
            ("import_all_data",),
            ("import_building_data",),
        ):
            with self.subTest(command):
                text = self.help_of(*command)

                self.assertIn(
                    "A candidate that qualifies is published at once; any other is held for review",
                    text,
                )
                if command[0] == "etl_pipeline":
                    # From the usage line: the description names the option too.
                    self.assertIn("[--prepare-only]", text)
                else:
                    self.assertIn("etl_pipeline run --prepare-only", text)

    def test_skipping_the_completeness_check_does_not_promise_publication(self):
        for command in ("import_all_data", "import_building_data"):
            with self.subTest(command):
                self.assertIn(
                    "--skip-contract-validation Skip the Harris completeness check. The other "
                    "checks still decide whether the candidate is published or held for review. "
                    "Replays and recovery of the candidate also skip the completeness check. --",
                    self.help_of(command),
                )


class RunEtlPipelineTaskResultTests(HarrisImportResultTestCase):
    def run_task(self, **kwargs):
        with (
            patch.object(run_etl_pipeline, "update_state") as update_state,
            self.assertLogs("counties.harris.tasks_new", "INFO") as logs,
        ):
            try:
                return run_etl_pipeline.run(skip_download=True, skip_extract=True, **kwargs)
            finally:
                self.states = [call.kwargs for call in update_state.call_args_list]
                self.last_state = self.states[-1]
                self.logged = [record.getMessage() for record in logs.records]

    def assert_serialized(self, result, operation, candidate, *, status, wrote_data):
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertEqual(result["status"], status)
        self.assertEqual(result["operation_id"], str(operation.pk))
        self.assertEqual(result["candidate_id"], str(candidate.pk))
        self.assertIs(result["wrote_data"], wrote_data)
        self.assertIs(result["already_applied"], False)
        self.assertEqual(set(result["stages"]), {"source_validation", "load"})
        for stage in result["stages"].values():
            self.assertEqual(set(stage), STAGE_KEYS)

    def test_an_import_that_loses_homes_is_held_and_the_task_succeeds(self):
        self.publish_baseline("LOST")
        self.write_full_sources()

        result = self.run_task(validate_contract=False)

        operation, candidate = self.finished("awaiting_review", "awaiting_review")
        self.assert_ready_homes_printed_once(self.logged, ready_homes(1, "1 for comparables"))
        self.assert_serialized(
            result, operation, candidate, status="awaiting_review", wrote_data=False
        )
        self.assertEqual(result["errors"], [])
        self.assertEqual(
            self.last_state,
            {
                "state": "SUCCESS",
                "meta": {
                    "step": (
                        "Harris import awaiting_review; published data unchanged. "
                        f"Candidate {candidate.pk}; operation {operation.pk}. "
                        "Review in Django admin /admin/data/importcandidate/."
                    ),
                    **result,
                },
            },
        )

    def test_strict_incomplete_import_fails_the_task(self):
        self.write_full_sources()

        with self.assertRaises(RuntimeError) as raised:
            self.run_task()

        self.assertEqual(
            str(raised.exception), f"Authoritative ETL pipeline failed: {VALIDATION_GAP}"
        )
        self.finished("failed", "blocked")
        self.assert_no_ready_homes(self.logged)
        self.assertNotIn("FAILURE", [state["state"] for state in self.states])

    def test_best_effort_partial_import_is_held_incomplete_and_the_task_succeeds(self):
        self.write_full_sources()

        result = self.run_task(strict=False)

        operation, candidate = self.finished("partial", "blocked")
        self.assertNotIn("coverage", candidate.evidence)
        self.assert_no_ready_homes(self.logged)
        self.assert_serialized(result, operation, candidate, status="partial", wrote_data=False)
        self.assertEqual(result["errors"], [VALIDATION_GAP])
        self.assertEqual(
            self.last_state,
            {
                "state": "SUCCESS",
                "meta": {
                    "step": (
                        "Harris import blocked (incomplete); published data unchanged. "
                        f"Candidate {candidate.pk}; operation {operation.pk}. "
                        "Review in Django admin /admin/data/importcandidate/."
                    ),
                    **result,
                },
            },
        )

    def test_preview_succeeds_as_pipeline_completed(self):
        self.write_full_sources()

        result = self.run_task(skip_load=True)

        operation = ImportOperation.objects.get()
        self.assertEqual((operation.intent, operation.status), ("preview", "completed"))
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(result["candidate_id"])
        self.assertIs(result["wrote_data"], False)
        self.assert_no_ready_homes(self.logged)
        self.assertEqual(
            self.last_state,
            {"state": "SUCCESS", "meta": {"step": "Pipeline completed", **result}},
        )

    def test_publication_succeeds_as_pipeline_completed(self):
        self.publish_baseline("P100")
        self.write_full_sources()

        result = self.run_task(validate_contract=False)

        operation, candidate = self.finished("published", "published")
        self.assert_ready_homes_printed_once(self.logged, ready_homes(1, "1 for comparables"))
        self.assert_serialized(result, operation, candidate, status="completed", wrote_data=True)
        self.assertEqual(
            self.last_state,
            {"state": "SUCCESS", "meta": {"step": "Pipeline completed", **result}},
        )

    def assert_shows_stored_warnings(self, result, operation, *expected):
        """The task's result and last state have the operation's final warnings.

        The copy of the result in the evidence has only the execution's own warnings, here none.
        """
        self.assertEqual(operation.warnings, list(expected))
        self.assertEqual(result["warnings"], operation.warnings)
        self.assertEqual(self.last_state["meta"]["warnings"], operation.warnings)
        stored = operation.evidence["result"]
        self.assertEqual(stored, {key: result[key] for key in stored} | {"warnings": []})

    def test_a_publication_without_a_history_shows_its_warnings(self):
        self.publish_baseline("P100")
        self.write_full_sources()

        result = self.run_task(data_year=2026, validate_contract=False)

        operation, _ = self.finished("published", "published")
        self.assert_shows_stored_warnings(
            result,
            operation,
            *UNRECORDED_2026,
            "No 2026 assessment history is loaded, so 1 of 1 searchable homes (100.00%) "
            "do not match the published property values. Load it: python manage.py "
            "import_assessment_history --start-year 2026 --end-year 2026",
        )

    def test_an_import_held_for_review_shows_its_warnings_also_one_only_logged(self):
        def check(*args, **kwargs):
            logging.getLogger("etl_orchestrator").warning("Only logged")
            return CompletenessReport(lines=(), failures=())

        self.publish_baseline("LOST")
        self.write_full_sources()

        with patch("counties.harris.etl_pipeline.orchestrator.check_harris_completeness", check):
            result = self.run_task(data_year=2026)

        operation, _ = self.finished("awaiting_review", "awaiting_review")
        self.assert_shows_stored_warnings(result, operation, *UNRECORDED_2026, "Only logged")

    def test_prepare_only_holds_a_qualified_candidate_and_the_task_succeeds(self):
        self.publish_baseline("P100")
        self.write_full_sources()

        result = self.run_task(validate_contract=False, prepare_only=True)

        operation, candidate = self.finished("prepared", "prepared")
        self.assert_serialized(result, operation, candidate, status="prepared", wrote_data=False)
        self.assertEqual(PropertyRecord.objects.get().address, "Old address")
        self.assertEqual(
            self.last_state,
            {
                "state": "SUCCESS",
                "meta": {"step": self.held("prepared", operation, candidate), **result},
            },
        )

    def test_prepare_only_keeps_the_completeness_and_readiness_options(self):
        self.publish_baseline("P100")
        self.write_full_sources()

        # Without a value for validate_contract, the completeness check runs, as when applying.
        with self.assertRaisesMessage(RuntimeError, VALIDATION_GAP):
            self.run_task(prepare_only=True)
        for refresh_readiness, ready in ((True, 1), (False, 0)):
            with self.subTest(refresh_readiness=refresh_readiness):
                result = self.run_task(
                    prepare_only=True, validate_contract=False, refresh_readiness=refresh_readiness
                )

                candidate = ImportCandidate.objects.get(pk=result["candidate_id"])
                self.assertEqual(candidate.evidence["population"]["ready"], ready)

    def test_prepare_only_with_skip_load_is_refused_before_an_operation_is_recorded(self):
        self.write_full_sources()

        with (
            patch.object(run_etl_pipeline, "update_state") as update_state,
            self.assertRaisesMessage(
                ValueError, "prepare_only cannot be combined with skip_load, which prepares no"
            ),
        ):
            run_etl_pipeline.run(
                skip_download=True, skip_extract=True, skip_load=True, prepare_only=True
            )

        update_state.assert_not_called()
        self.assertFalse(ImportOperation.objects.exists())
