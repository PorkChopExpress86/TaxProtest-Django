"""The source cleanup removes what a Harris dry run kept, and no file that is still needed (#386).

Cases run the real commands against a fake HCAD site. Before each cleanup, every import so far
ended 91 days ago. Each release of HCAD's files has values of its own, so the published rows and
an import's own record both name the files that were loaded.
"""

from __future__ import annotations

from datetime import timedelta

from django.core.management import CommandError
from django.urls import reverse
from django.utils import timezone

from counties.common.models import ImportOperation
from counties.harris.tests.test_default_import_year import BUILDINGS
from counties.harris.tests.test_files_after_recovery import (
    FIRST,
    FULL_RUN,
    OLDER,
    SECOND,
    RecoveredFilesTestCase,
)
from counties.harris.tests.test_unrecorded_source_year import BUILDING_RUN, KEPT


class DryRunCleanupTests(RecoveredFilesTestCase):
    def clean_up(self) -> None:
        ImportOperation.objects.update(finished_at=timezone.now() - timedelta(days=91))
        operation = self.run_command(
            "cleanup_import_sources", "--county", "harris", "--reason", "Expired"
        )
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def assert_kept(self, operation: ImportOperation, kept: bool) -> None:
        """Both of the operation's folders are there, or neither is."""
        self.assertEqual([folder.exists() for folder in self.copies(operation)], [kept] * 2)

    def assert_removed(self, dry_run: ImportOperation) -> None:
        """Both folders are gone, and the audit still says what the dry run checked."""
        self.assert_kept(dry_run, False)
        (entry,) = dry_run.audit_entries.all()
        self.assertEqual(entry.kind, "working_source_cleanup")
        self.assertEqual(
            [item["result"] for item in entry.evidence["working_sources"]], ["removed"] * 2
        )
        self.client.force_login(self.operator)
        page = self.client.get(reverse("admin:data_importoperation_change", args=[dry_run.pk]))
        self.assertTrue(dry_run.evidence["sources"])
        for source in dry_run.evidence["sources"]:
            self.assertContains(page, f"{source['path']}: Unavailable.")
            self.assertContains(page, source["sha256"])

    def dry_run(self, *flags: str, status: str = "completed") -> ImportOperation:
        try:
            operation = self.run_command(*FULL_RUN, *flags)
        except CommandError:
            operation = self.last_operation()
        self.assertEqual((operation.intent, operation.status), ("preview", status))
        return operation

    def test_the_folders_of_a_dry_run_go_once_a_newer_import_has_its_own(self):
        self.publish_release(FIRST)
        dry_runs = [
            self.dry_run("--year", "2026", "--dry-run"),
            self.dry_run("--year", "2026", "--skip-load"),
            # HCAD has only the files of 2026.
            self.dry_run("--year", "2027", "--dry-run", status="failed"),
        ]
        self.site[self.url(2026, BUILDINGS)] = 500
        dry_runs.append(
            self.dry_run("--year", "2026", "--dry-run", "--allow-partial", status="partial")
        )
        newer = self.publish_release(SECOND)

        self.clean_up()

        self.assert_kept(newer, True)
        for dry_run in dry_runs:
            with self.subTest(dry_run.status):
                self.assert_removed(dry_run)

    def test_the_newer_buildings_that_a_dry_run_downloaded_are_published(self):
        self.place_zips(OLDER)
        self.publish_release(OLDER, KEPT)
        self.post(SECOND)
        dry_run = self.dry_run("--year", "2026", "--dry-run")
        self.clean_up()
        self.assert_kept(dry_run, True)

        operation = self.run_command(*BUILDING_RUN, KEPT)

        self.assertEqual((operation.status, self.file_warnings(operation)), ("published", []))
        self.assertEqual(self.rows()[1:3], SECOND.rows[1:3])

        self.clean_up()

        self.assert_removed(dry_run)
        self.assert_kept(operation, True)

    def test_restored_buildings_are_published_after_the_folders_of_a_dry_run_went(self):
        first = self.publish_release(FIRST)
        dry_run = self.dry_run(KEPT, "--year", "2026", "--dry-run")
        self.publish_release(SECOND)
        self.clean_up()
        self.assert_removed(dry_run)

        self.restore_and_apply(first)

        self.assert_loads(FIRST, *BUILDING_RUN, KEPT)
