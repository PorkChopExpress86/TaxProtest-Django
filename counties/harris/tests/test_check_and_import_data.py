"""Container-start data check: import only when nothing is published or pending."""

import tempfile
from io import StringIO
from itertools import product
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from counties.common.candidate_ports import published_identity
from counties.common.county_registry import registration_for
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId

COMMAND = "counties.harris.management.commands.check_and_import_data.call_command"
LOCAL_SOURCES = (
    HcadSourceId.REAL_ACCOUNT_OWNER,
    HcadSourceId.REAL_BUILDING_LAND,
    HcadSourceId.GIS_PARCELS,
)


class CheckAndImportDataTests(TestCase):
    def run_check(self, extracted=()):
        out = StringIO()
        with (
            tempfile.TemporaryDirectory() as extract_dir,
            self.settings(HCAD_EXTRACT_DIR=extract_dir),
            patch(COMMAND) as mocked_import,
        ):
            for source_id in extracted:
                dirname = DEFAULT_HCAD_SOURCE_CATALOG.extract_dirname(source_id)
                (Path(extract_dir) / dirname).mkdir()
            call_command("check_and_import_data", stdout=out)
        return mocked_import, out.getvalue()

    def test_empty_database_starts_a_full_import(self):
        mocked_import, _ = self.run_check()

        mocked_import.assert_called_once_with("import_all_data")

    def test_extracted_catalog_sources_skip_download_and_extract(self):
        mocked_import, output = self.run_check(extracted=LOCAL_SOURCES)

        mocked_import.assert_called_once_with(
            "import_all_data", skip_download=True, skip_extract=True
        )
        self.assertIn("Local extracted files found", output)

    def test_any_missing_catalog_source_falls_back_to_download(self):
        for missing in LOCAL_SOURCES:
            with self.subTest(missing=missing):
                present = [source_id for source_id in LOCAL_SOURCES if source_id is not missing]

                mocked_import, output = self.run_check(extracted=present)

                mocked_import.assert_called_once_with("import_all_data")
                self.assertIn("Local data files NOT found", output)

    def test_a_failed_import_fails_the_command(self):
        """The Compose service ``refresh`` runs it and must report the failure."""
        out = StringIO()
        with (
            tempfile.TemporaryDirectory() as extract_dir,
            self.settings(HCAD_EXTRACT_DIR=extract_dir),
            patch(COMMAND, side_effect=CommandError("HCAD cannot be reached")),
            self.assertRaises(SystemExit) as ended,
        ):
            call_command("check_and_import_data", stdout=out)

        self.assertEqual(ended.exception.code, 1)
        self.assertIn("Automatic import failed: HCAD cannot be reached", out.getvalue())

    def test_pending_harris_candidate_holds_the_import_and_names_the_next_step(self):
        next_steps = {
            "awaiting_review": ("Review it", "review"),
            "approved": ("Apply it", "apply"),
            "prepared": ("Apply it", "apply"),
        }
        for state, (next_step, page) in next_steps.items():
            with self.subTest(state=state):
                candidate = ImportCandidate.objects.create(
                    county="harris",
                    operation=ImportOperation.objects.create(
                        county="harris", intent="full", status="running"
                    ),
                    state=state,
                    storage_schema=f"harris_candidate_{uuid4().hex}",
                )

                mocked_import, output = self.run_check()

                mocked_import.assert_not_called()
                self.assertIn(f"Harris Candidate {candidate.pk} is {state}", output)
                self.assertIn(next_step, output)
                self.assertIn(
                    reverse(f"admin:data_importcandidate_{page}", args=[candidate.pk]), output
                )
                candidate.delete()

    def candidate(self, state):
        """A candidate compared with the dataset that is published now."""
        return ImportCandidate.objects.create(
            county="harris",
            operation=ImportOperation.objects.create(
                county="harris", intent="full", status="succeeded"
            ),
            state=state,
            storage_schema=f"harris_candidate_{uuid4().hex}",
            baseline=published_identity("harris"),
        )

    def test_an_out_of_date_candidate_holds_the_import_and_names_the_command(self):
        for state in ("awaiting_review", "approved", "prepared"):
            with self.subTest(state=state):
                older = self.candidate(state)
                newest = self.candidate(state)
                published = self.candidate("published")

                mocked_import, output = self.run_check()

                mocked_import.assert_not_called()
                self.assertIn(f"Harris Candidate {newest.pk} is {state}", output)
                self.assertIn(
                    "This Candidate is out of date and cannot be published. "
                    "Run import_all_data to load the missing data.",
                    output,
                )
                for old_advice in ("Review it", "Apply it", "apply it", "Django admin"):
                    self.assertNotIn(old_advice, output)
                for candidate in (older, newest, published):
                    candidate.delete()

    def test_a_candidate_that_recorded_no_baseline_is_out_of_date_once_data_is_published(self):
        candidate = self.candidate("awaiting_review")
        ImportCandidate.objects.filter(pk=candidate.pk).update(baseline={})
        self.candidate("published")

        mocked_import, output = self.run_check()

        mocked_import.assert_not_called()
        self.assertIn(f"Harris Candidate {candidate.pk} is awaiting_review", output)
        self.assertIn("Run import_all_data", output)

    def test_the_newest_candidate_is_named_when_it_can_still_be_published(self):
        next_steps = {
            "awaiting_review": ("Review it, then apply it", "review"),
            "approved": ("Apply it", "apply"),
            "prepared": ("Apply it", "apply"),
        }
        for state, (next_step, page) in next_steps.items():
            with self.subTest(state=state):
                out_of_date = self.candidate(state)
                published = self.candidate("published")
                older = self.candidate(state)
                newest = self.candidate(state)

                mocked_import, output = self.run_check()

                mocked_import.assert_not_called()
                link = reverse(f"admin:data_importcandidate_{page}", args=[newest.pk])
                self.assertIn(
                    f"Harris Candidate {newest.pk} is {state}; published data unchanged. "
                    f"Not starting another import. {next_step} in Django admin {link}.",
                    output,
                )
                for candidate in (out_of_date, published, older, newest):
                    candidate.delete()

    def test_settled_or_other_county_candidates_do_not_hold_the_import(self):
        for county, state in (
            ("harris", "blocked"),
            ("harris", "rejected"),
            ("brazos", "prepared"),
        ):
            ImportCandidate.objects.create(
                county=county,
                operation=ImportOperation.objects.create(
                    county=county, intent="full", status="blocked"
                ),
                state=state,
                storage_schema=f"{county}_candidate_{uuid4().hex}",
            )

        mocked_import, _ = self.run_check()

        mocked_import.assert_called_once_with("import_all_data")

    def preparation(self):
        operation = ImportOperation.objects.create(county="harris", intent="full")
        candidate = ImportCandidate.objects.create(
            county="harris",
            operation=operation,
            state="preparing",
            storage_schema=f"harris_candidate_{uuid4().hex}",
        )
        return operation, candidate

    def hold_writer(self, operation):
        key = registration_for("harris").writer_lock_key
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid(), pg_advisory_lock(%s)", [key])
            pid = cursor.fetchone()[0]
        self.addCleanup(lambda: connection.cursor().execute("SELECT pg_advisory_unlock(%s)", [key]))
        CountyWriter.objects.create(county="harris", operation=operation, backend_pid=pid)

    def test_a_live_preparation_holds_the_import(self):
        operation, candidate = self.preparation()
        self.hold_writer(operation)

        mocked_import, output = self.run_check()

        mocked_import.assert_not_called()
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "preparing")
        self.assertIn(f"Harris Candidate {candidate.pk} is preparing", output)
        link = reverse("admin:data_importcandidate_change", args=[candidate.pk])
        self.assertIn(
            f"Wait for it to finish, then see how it ended in Django admin {link}.", output
        )

    def test_a_dead_preparation_is_blocked_and_the_import_starts(self):
        operation, candidate = self.preparation()

        mocked_import, _ = self.run_check()

        mocked_import.assert_called_once_with("import_all_data")
        operation.refresh_from_db()
        candidate.refresh_from_db()
        self.assertEqual((operation.status, candidate.state), ("failed", "blocked"))

    def test_a_dead_preparation_still_holding_the_writer_names_writer_recovery(self):
        operation, candidate = self.preparation()
        CountyWriter.objects.create(county="harris", operation=operation, backend_pid=None)

        mocked_import, output = self.run_check()

        mocked_import.assert_not_called()
        self.assertIn(f"Harris Candidate {candidate.pk} is preparing", output)
        self.assertIn(
            "Recover the county writer in Django admin "
            + reverse("admin:data_importoperation_recover_writer", args=[operation.pk]),
            output,
        )
        self.assertNotIn("Wait for it to finish", output)

    def test_a_dead_preparation_names_its_writer_recovery_once(self):
        operation, _ = self.preparation()
        CountyWriter.objects.create(county="harris", operation=operation, backend_pid=None)

        _, output = self.run_check()

        self.assertEqual(output.count("Recover the county writer"), 1)
        self.assertNotIn("After that:", output)

    def test_a_stopped_writer_is_recovered_before_the_step_of_a_waiting_candidate(self):
        """The writer's operation has ended, so nothing is left to reconcile (#464)."""
        out_of_date = (
            "This Candidate is out of date and cannot be published. Run import_all_data to load "
            "the missing data."
        )
        for state, step in (
            ("awaiting_review", "Review it, then apply it in Django admin {candidate}."),
            ("approved", "Apply it in Django admin {candidate}."),
            ("prepared", "Apply it in Django admin {candidate}."),
        ):
            for published_since, holds_writer in product((False, True), repeat=2):
                with self.subTest(state, published=published_since, own_operation=holds_writer):
                    candidate = self.candidate(state)
                    if published_since:
                        self.candidate("published")
                    holder = (
                        candidate.operation
                        if holds_writer
                        else ImportOperation.objects.create(
                            county="harris", intent="review", status="succeeded"
                        )
                    )
                    CountyWriter.objects.update_or_create(
                        county="harris", defaults={"operation": holder, "backend_pid": None}
                    )

                    mocked_import, output = self.run_check()

                    mocked_import.assert_not_called()
                    recovery = reverse(
                        "admin:data_importoperation_recover_writer", args=[holder.pk]
                    )
                    page = "review" if state == "awaiting_review" else "apply"
                    link = reverse(f"admin:data_importcandidate_{page}", args=[candidate.pk])
                    following = out_of_date if published_since else step.format(candidate=link)
                    self.assertIn(f"Harris Candidate {candidate.pk} is {state}", output)
                    self.assertIn(
                        f"Recover the county writer in Django admin {recovery} first. "
                        f"After that: {following}",
                        output,
                    )
                    CountyWriter.objects.all().delete()
                    ImportCandidate.objects.all().delete()

    def test_an_active_writer_leaves_the_step_of_a_waiting_candidate_as_it_is(self):
        candidate = self.candidate("awaiting_review")
        self.hold_writer(candidate.operation)

        mocked_import, output = self.run_check()

        mocked_import.assert_not_called()
        link = reverse("admin:data_importcandidate_review", args=[candidate.pk])
        self.assertIn(
            f"Not starting another import. Review it, then apply it in Django admin {link}.",
            output,
        )
        self.assertNotIn("county writer", output)
