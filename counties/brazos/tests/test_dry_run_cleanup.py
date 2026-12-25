"""The source cleanup removes the folders that an import without a candidate left (#386).

Cases run the real commands on synthetic archives. Then a newer import runs, and the cleanup when
every import so far ended 91 days ago. A folder stays for a recorded file only while that file is
there, and what a dry run recorded does not count.
"""

from __future__ import annotations

from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.test_bcad_archives import (
    JULY,
    OLDER_PARCELS,
    OLDER_VALUE,
    YEAR,
    EnrichmentTestCase,
)
from counties.common.models import ImportOperation


class RemovedFolderTests(EnrichmentTestCase):
    def setUp(self):
        super().setUp()
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.stage_gis(OLDER_PARCELS)

    def dry_run(self, command: str) -> ImportOperation:
        self.run_command(command, "--year", str(YEAR), "--dry-run")
        operation = ImportOperation.objects.filter(intent="preview").latest("started_at")
        self.assertEqual(operation.status, "completed")
        return operation

    def assert_kept(self, operation: ImportOperation, *, downloads: bool, extracted: bool) -> None:
        self.assertEqual(
            [
                (root / ".imports" / str(operation.pk)).is_dir()
                for root in (self.downloads, self.extracted)
            ],
            [downloads, extracted],
        )

    def assert_kept_after_a_newer_import(
        self, operation: ImportOperation, *, downloads: bool, extracted: bool
    ) -> None:
        self.assert_kept(operation, downloads=True, extracted=True)
        self.assertTrue(operation.evidence["sources"])
        newer = self.enrich()

        self.clean_up_91_days_later()

        self.assert_kept(newer, downloads=True, extracted=True)
        self.assert_kept(operation, downloads=downloads, extracted=extracted)
        (entry,) = operation.audit_entries.all()
        self.assertEqual(entry.kind, "working_source_cleanup")
        self.assertEqual(
            [item["result"] for item in entry.evidence["working_sources"]],
            ["protected" if kept else "removed" for kept in (downloads, extracted)],
        )

    def test_both_folders_of_a_dry_run(self):
        for command in ("load_brazos_cad", "refresh_brazos_annual"):
            with self.subTest(command):
                self.assert_kept_after_a_newer_import(
                    self.dry_run(command), downloads=False, extracted=False
                )

    def test_both_folders_of_an_enrichment_that_deleted_its_extracted_files(self):
        self.assert_kept_after_a_newer_import(self.apply(), downloads=False, extracted=False)

    def test_the_extracted_files_that_an_enrichment_kept_stay(self):
        self.assert_kept_after_a_newer_import(
            self.apply("--keep-extracted"), downloads=False, extracted=True
        )

    def test_the_zip_that_a_history_import_recorded_stays_without_the_extracted_folder(self):
        history = self.import_history("--all-accounts")

        self.assert_kept_after_a_newer_import(history, downloads=True, extracted=False)

        copy = self.downloads / ".imports" / str(history.pk)
        self.assertTrue((copy / certified_archive_name(YEAR)).is_file())
