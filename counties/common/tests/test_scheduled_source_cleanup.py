"""The monthly source cleanup removes what may go, and names the candidates that wait (#338).

Cases run the scheduled task or the command, then read the stored Import operation, its audit
entries and the files left on disk. The warning is written out here as a literal from the ticket.
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import tempfile
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from celery.schedules import crontab
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from counties.common.candidate_lifecycle import prepare, recover
from counties.common.county_registry import register
from counties.common.import_audit import audited_operation
from counties.common.import_recovery import ReplayRejected, replay_binding
from counties.common.import_writers import WriterConflict
from counties.common.models import (
    CountyWriter,
    ImportAuditEntry,
    ImportCandidate,
    ImportOperation,
)
from counties.common.tasks import cleanup_import_sources
from counties.common.tests.candidate_contract import (
    BrazosCandidateContract,
    HarrisCandidateContract,
)
from counties.common.tests.fake_county import (
    FAKE_COUNTY,
    fake_county_registration,
    registered_fake_county,
)
from counties.common.tests.test_blocked_candidate_atomicity import WorkerSession
from counties.harris.tests.test_default_import_year import (
    BUILDINGS,
    OWNERS,
    DefaultImportYearTestCase,
)

REASON = "Scheduled monthly source cleanup"
OTHER_COUNTY = "dallas"
WAITING = (
    "Import candidates waiting for 30 days or more: {}. Each keeps its import files. Apply the "
    "ones you need and reject the others under Import candidates in Django admin."
)


class ScheduleTests(TestCase):
    def test_beat_cleans_up_both_counties_on_the_first_of_each_month(self):
        from taxprotest.celery import app

        app.loader.import_default_modules()
        folders = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            override_settings(
                **{
                    name: str(folders / name)
                    for name in (
                        "HCAD_DOWNLOAD_DIR",
                        "HCAD_EXTRACT_DIR",
                        "BCAD_DOWNLOAD_DIR",
                        "BCAD_EXTRACT_DIR",
                    )
                }
            )
        )
        self.assertEqual(app.conf.timezone, "America/Chicago")
        for county in ("harris", "brazos"):
            with self.subTest(county):
                entry = app.conf.beat_schedule[f"clean-up-{county}-import-sources-monthly"]
                self.assertEqual(entry["schedule"], crontab(day_of_month="1", hour=4, minute=0))
                self.assertEqual(entry["options"], {"expires": 12 * 60 * 60})

                task = app.tasks[entry["task"]]
                operation_id = task.apply(kwargs=entry["kwargs"], throw=True).get()

                operation = ImportOperation.objects.get(county=county)
                self.assertEqual(str(operation.pk), operation_id)
                self.assertEqual(operation.intent, "source_cleanup")

        output = StringIO()
        call_command("check_deployment_readiness", stdout=output)
        self.assertIn("[OK] Celery beat schedule verified", output.getvalue())


def days_ago(days: int) -> datetime:
    return timezone.now() - timedelta(days=days)


def clean_up(county: str) -> ImportOperation:
    """Run the scheduled task and return the operation it recorded."""
    operation_id = cleanup_import_sources.apply(args=[county], throw=True).get()
    return ImportOperation.objects.get(pk=operation_id)


def recorded(*paths: Path) -> list[dict[str, str]]:
    return [{"path": str(path), "sha256": "0"} for path in paths]


class CleanupTestCase(TestCase):
    """Imports of a fake county, each with one file in each of its own two folders."""

    maxDiff = None

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(registered_fake_county(source_roots=lambda: self.roots(FAKE_COUNTY)))
        register(
            fake_county_registration(
                slug=OTHER_COUNTY,
                writer_lock_key=742198,
                source_roots=lambda: self.roots(OTHER_COUNTY),
            )
        )

    def roots(self, county: str) -> tuple[Path, Path]:
        return self.root / county / "downloads", self.root / county / "extracted"

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("roll")
        return path

    def files(self) -> set[Path]:
        return {path for path in self.root.rglob("*") if not path.is_dir()}

    def operation(self, *, finished: int = 200, county: str = FAKE_COUNTY) -> ImportOperation:
        """An import that ended ``finished`` days ago and left its two folders."""
        operation = ImportOperation.objects.create(
            county=county, intent="annual", status="published", finished_at=days_ago(finished)
        )
        folders = [root / ".imports" / str(operation.pk) for root in self.roots(county)]
        for folder in folders:
            self.write(folder / "roll.txt")
        operation.evidence = {"working_sources": [str(folder) for folder in folders]}
        operation.save(update_fields=["evidence"])
        return operation

    def candidate(
        self,
        state: str,
        *,
        created: int = 200,
        retired: int | None = None,
        lists: list[Path] | None = None,
        county: str = FAKE_COUNTY,
    ) -> ImportCandidate:
        """An import's candidate, created and retired so many days ago.

        It lists its own two files, or the ones given.
        """
        operation = self.operation(finished=created, county=county)
        candidate = ImportCandidate.objects.create(
            operation=operation,
            county=county,
            state=state,
            storage_schema=f"{county}_candidate_{uuid4().hex}",
            sources=recorded(*(self.own_files(operation) if lists is None else lists)),
            superseded_at=None if retired is None or state != "superseded" else days_ago(retired),
            rejected_at=None if retired is None or state != "rejected" else days_ago(retired),
        )
        # The model sets the creation time itself.
        ImportCandidate.objects.filter(pk=candidate.pk).update(created_at=days_ago(created))
        candidate.refresh_from_db()
        return candidate

    def own_files(self, operation: ImportOperation) -> list[Path]:
        return [Path(folder) / "roll.txt" for folder in operation.evidence["working_sources"]]

    def assert_names(self, *candidates: ImportCandidate) -> None:
        """A cleanup gives one warning that names just ``candidates``, or none without any."""
        cleanup = clean_up(FAKE_COUNTY)
        named = "; ".join(
            f"{candidate.pk} ({candidate.state}, {candidate.created_at.date().isoformat()})"
            for candidate in candidates
        )
        self.assertEqual(cleanup.warnings, [WAITING.format(named)] if candidates else [])
        self.assertEqual(cleanup.status, "completed_with_warnings" if candidates else "completed")

    def results(self, operation: ImportOperation, kind: str) -> list[list[str]]:
        """The result of each file or folder, for each audit entry of ``kind``, oldest first."""
        key = {"source_cleanup": "sources", "working_source_cleanup": "working_sources"}[kind]
        return [
            [item["result"] for item in entry.evidence[key]]
            for entry in operation.audit_entries.filter(kind=kind).order_by("pk")
        ]


class RemovalTests(CleanupTestCase):
    def test_files_go_90_days_after_the_dataset_was_superseded(self):
        due = self.candidate("superseded", retired=90)
        kept = self.candidate("superseded", retired=89)

        cleanup = clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), set(self.own_files(kept.operation)))
        self.assertEqual(
            (cleanup.status, cleanup.origin, cleanup.actor, cleanup.evidence["reason"]),
            ("completed", "celery", "", REASON),
        )
        self.assertEqual(cleanup.evidence["retired_candidates"], [str(due.pk)])
        self.assertEqual(cleanup.evidence["stale_operations"], [str(due.operation_id)])
        self.assertEqual(self.results(due.operation, "source_cleanup"), [["removed"] * 2])
        self.assertEqual(self.results(due.operation, "working_source_cleanup"), [["removed"] * 2])
        self.assertEqual(
            {(entry.actor, entry.reason) for entry in due.operation.audit_entries.all()},
            {("", REASON)},
        )
        self.assertFalse(kept.operation.audit_entries.exists())

    def test_a_second_run_adds_no_audit_entry(self):
        self.candidate("superseded", retired=90)
        self.operation()
        clean_up(FAKE_COUNTY)
        self.assertEqual(self.files(), set())
        entries = list(ImportAuditEntry.objects.order_by("pk").values())
        self.assertEqual(len(entries), 3)

        repeated = clean_up(FAKE_COUNTY)

        self.assertEqual(list(ImportAuditEntry.objects.order_by("pk").values()), entries)
        self.assertEqual((repeated.status, repeated.warnings), ("completed", []))
        self.assertEqual(repeated.evidence["retired_candidates"], [])
        self.assertEqual(repeated.evidence["stale_operations"], [])

    def test_a_candidate_whose_remaining_files_a_newer_one_lists_gets_no_audit_entry(self):
        old = self.candidate("superseded", retired=90)
        gone, shared = self.own_files(old.operation)
        gone.unlink()
        gone.parent.rmdir()
        newer = self.candidate("published", created=5)
        newer.sources += recorded(shared)
        newer.save(update_fields=["sources"])
        before = self.files()

        cleanup = clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), before)
        self.assertIn(shared, before)
        self.assertFalse(old.operation.audit_entries.exists())
        self.assertEqual(cleanup.evidence["retired_candidates"], [])
        self.assertEqual(cleanup.evidence["stale_operations"], [])

    def test_an_entry_lists_every_file_and_folder_with_its_result(self):
        due = self.candidate("superseded", retired=90)
        gone, own = self.own_files(due.operation)
        shutil.rmtree(gone.parent)
        shared = self.write(own.with_name("shared.txt"))
        placed = self.write(self.root / FAKE_COUNTY / "downloads" / "roll.zip")
        due.sources = recorded(gone, own, shared, placed)
        due.save(update_fields=["sources"])
        newer = self.candidate("published", lists=[shared])

        clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), {shared, placed, *self.own_files(newer.operation)})
        self.assertEqual(
            self.results(due.operation, "source_cleanup"),
            [["unavailable", "removed", "protected", "unmanaged"]],
        )
        # Its one folder left holds a protected file, so nothing was done to its folders.
        self.assertEqual(self.results(due.operation, "working_source_cleanup"), [])

    def test_a_file_that_could_not_be_removed_goes_in_the_next_run(self):
        due = self.candidate("superseded", retired=90)
        with (
            patch("pathlib.Path.unlink", side_effect=OSError("disk denied")),
            patch("shutil.rmtree", side_effect=OSError("disk denied")),
        ):
            failed = clean_up(FAKE_COUNTY)
        files = self.own_files(due.operation)
        self.assertEqual(self.files(), set(files))
        self.assertEqual(failed.status, "completed_with_warnings")
        self.assertEqual(
            failed.warnings,
            [
                f"Source cleanup failed for {path}: disk denied"
                for path in (*files, *(file.parent for file in files))
            ],
        )

        repeated = clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), set())
        self.assertEqual((repeated.status, repeated.warnings), ("completed", []))
        for kind in ("source_cleanup", "working_source_cleanup"):
            self.assertEqual(self.results(due.operation, kind), [["failed"] * 2, ["removed"] * 2])
            entries = due.operation.audit_entries.filter(kind=kind).order_by("pk")
            self.assertEqual(
                [entry.result for entry in entries], ["completed_with_warnings", "completed"]
            )

    def test_the_warning_and_the_retired_candidates_are_stored_before_the_first_file_goes(self):
        waiting = self.candidate("prepared", created=30)
        due = self.candidate("superseded", retired=90)
        stored = []
        unlink = Path.unlink

        def read_then_unlink(path: Path) -> None:
            stored.append(ImportOperation.objects.get(intent="source_cleanup"))
            unlink(path)

        with patch("pathlib.Path.unlink", read_then_unlink):
            clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), set(self.own_files(waiting.operation)))
        named = f"{waiting.pk} (prepared, {waiting.created_at.date().isoformat()})"
        self.assertEqual(stored[0].warnings, [WAITING.format(named)])
        self.assertEqual(stored[0].evidence.get("retired_candidates"), [str(due.pk)])

    def killed(self, state: str, retired: int | None = None) -> ImportOperation:
        """An import whose worker died after it saved its candidate, so its end is not recorded.

        The candidate lists no files, so only the folders can go.
        """
        operation = self.candidate(state, retired=retired, lists=[]).operation
        operation.finished_at = None
        operation.save(update_fields=["finished_at"])
        return operation

    def test_a_killed_imports_folders_go_90_days_after_its_candidate_was_given_up(self):
        for state in ("superseded", "rejected"):
            with self.subTest(state):
                due = self.killed(state, retired=90)
                kept = [
                    self.killed(state, retired=89),
                    self.killed(state),
                    *(
                        self.killed(other)
                        for other in ("prepared", "awaiting_review", "approved", "published")
                    ),
                ]

                cleanup = clean_up(FAKE_COUNTY)

                self.assertEqual(
                    self.files(), {file for operation in kept for file in self.own_files(operation)}
                )
                self.assertEqual(cleanup.evidence["stale_operations"], [str(due.pk)])
                self.assertEqual(self.results(due, "working_source_cleanup"), [["removed"] * 2])
                due.refresh_from_db()
                self.assertIsNone(due.finished_at, "The cleanup does not know when it ended.")
                ImportAuditEntry.objects.all().delete()
                ImportCandidate.objects.all().delete()
                ImportOperation.objects.all().delete()
                shutil.rmtree(self.root / FAKE_COUNTY)

    def test_an_unfinished_import_without_a_candidate_keeps_its_folders(self):
        """Nothing says how long ago it stopped."""
        unfinished = self.operation()
        unfinished.finished_at, unfinished.status = None, "failed"
        unfinished.save(update_fields=["finished_at", "status"])

        clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), set(self.own_files(unfinished)))

    def test_an_unfinished_import_whose_worker_lives_keeps_its_folders(self):
        due = self.killed("superseded", retired=90)
        worker = WorkerSession()
        self.addCleanup(worker.close)
        worker.keep_operation_alive(due)

        clean_up(FAKE_COUNTY)
        self.assertEqual(self.files(), set(self.own_files(due)))

        worker.close()
        clean_up(FAKE_COUNTY)
        self.assertEqual(self.files(), set())

    def test_a_running_import_refuses_the_cleanup(self):
        due = self.candidate("superseded", retired=90)
        running = ImportOperation.objects.create(county=FAKE_COUNTY, intent="annual")
        worker = WorkerSession()
        self.addCleanup(worker.close)
        worker.hold_county_writer(running)

        with self.assertRaisesMessage(WriterConflict, f"Active writer: {running.pk}"):
            clean_up(FAKE_COUNTY)

        refused = ImportOperation.objects.get(intent="source_cleanup")
        self.assertEqual((refused.status, refused.origin), ("failed", "celery"))
        self.assertIsNotNone(refused.finished_at)
        self.assertEqual(self.files(), set(self.own_files(due.operation)))
        self.assertFalse(ImportAuditEntry.objects.exists())

        worker.close()
        CountyWriter.objects.update(operation=None, backend_pid=None)
        clean_up(FAKE_COUNTY)
        self.assertEqual(self.files(), set())

    def test_no_query_reads_candidate_evidence(self):
        due = self.candidate("superseded", retired=90)
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{due.storage_schema}"')
        self.candidate("rejected", retired=10)
        for state in ("published", "prepared", "awaiting_review", "approved", "blocked"):
            self.candidate(state)
        self.candidate("published", county=OTHER_COUNTY)

        with CaptureQueriesContext(connection) as queries:
            cleanup = clean_up(FAKE_COUNTY)

        self.assertEqual(cleanup.evidence["dropped_schemas"], [due.storage_schema])
        self.assertEqual(self.results(due.operation, "source_cleanup"), [["removed"] * 2])
        candidate_queries = [
            query["sql"] for query in queries if '"data_importcandidate"."sources"' in query["sql"]
        ]
        self.assertTrue(any("FOR UPDATE" in sql for sql in candidate_queries))
        self.assertEqual(
            [q["sql"] for q in queries if '"data_importcandidate"."evidence"' in q["sql"]], []
        )


class KeptFileTests(CleanupTestCase):
    """What stays, however old it is, beside a file that goes in the same run."""

    def assert_only_removes(self, *files: Path) -> None:
        before = self.files()
        self.assertLessEqual(set(files), before)

        warnings = clean_up(FAKE_COUNTY).warnings

        self.assertEqual(before - self.files(), set(files))
        self.assertNotIn("Source cleanup failed", "".join(warnings))

    def test_files_of_every_candidate_not_retired_for_90_days(self):
        due = self.candidate("rejected", retired=90)
        for state in ("prepared", "awaiting_review", "approved", "blocked", "published"):
            self.candidate(state)
            self.candidate(state, lists=[])
        for state in ("superseded", "rejected"):
            self.candidate(state, retired=89, lists=[])
            self.candidate(state, retired=None)

        self.assert_only_removes(*self.own_files(due.operation))

    def test_a_file_that_another_countys_candidate_or_an_import_without_one_lists(self):
        due = self.candidate("superseded", retired=90)
        first, second = self.own_files(due.operation)
        listed = [self.write(path.with_name("listed.txt")) for path in (first, second)]
        due.sources += recorded(*listed)
        due.save(update_fields=["sources"])
        self.candidate("published", county=OTHER_COUNTY, lists=listed[:1])
        history = self.operation()
        history_file, other_file = self.own_files(history)
        history.evidence["sources"] = recorded(listed[1], history_file)
        history.save(update_fields=["evidence"])

        self.assert_only_removes(first, second, other_file)

    def test_the_files_of_another_county(self):
        due = self.candidate("superseded", retired=90)
        other = self.candidate("superseded", retired=200, county=OTHER_COUNTY)
        self.operation(county=OTHER_COUNTY)

        self.assert_only_removes(*self.own_files(due.operation))

        self.assertFalse(other.operation.audit_entries.exists())

    def test_what_a_link_leads_to(self):
        due = self.candidate("superseded", retired=90)
        first, second = self.own_files(due.operation)
        file_link = first.with_name("linked.txt")
        file_link.symlink_to(self.write(self.root / "elsewhere" / "original.txt"))
        folder_link = first.with_name("linked")
        folder_link.symlink_to(self.root / "elsewhere")
        shutil.rmtree(second.parent)
        self.write(self.root / "moved" / "roll.txt")
        second.parent.symlink_to(self.root / "moved")
        due.sources += recorded(file_link, folder_link / "original.txt")
        due.save(update_fields=["sources"])

        self.assert_only_removes(first, file_link)

    def test_a_recorded_folder_that_is_not_the_imports_own(self):
        operation = self.operation()
        own, _ = self.own_files(operation)
        downloads, extracted = self.roots(FAKE_COUNTY)
        self.write(downloads / "roll.zip")
        failed = self.operation(finished=10)
        operation.evidence["working_sources"] = [
            str(own.parent),
            str(downloads),
            str(downloads / ".imports"),
            str(extracted / ".imports" / str(failed.pk)),
            str(own.parent / ".." / ".."),
            str(self.root),
        ]
        operation.save(update_fields=["evidence"])

        self.assert_only_removes(own)

    def test_a_folder_an_import_made_below_a_root(self):
        """An option of an import can name such a folder. The county does not register it."""
        operation = self.operation()
        own = self.own_files(operation)
        downloads, _ = self.roots(FAKE_COUNTY)
        below = downloads / "assessment_history" / ".imports" / str(operation.pk)
        self.write(below / "roll.zip")
        operation.evidence["working_sources"].append(str(below))
        operation.save(update_fields=["evidence"])

        self.assert_only_removes(*own)


class HistoryRootTests(CleanupTestCase):
    """The folders in which a history import keeps its files, as the county registers them."""

    def setUp(self):
        super().setUp()
        self.history_root = self.roots(FAKE_COUNTY)[0] / "history"
        for slug, key in ((FAKE_COUNTY, 742199), (OTHER_COUNTY, 742198)):
            register(
                fake_county_registration(
                    slug=slug,
                    writer_lock_key=key,
                    source_roots=lambda slug=slug: self.roots(slug),
                    history_roots=lambda slug=slug: (self.roots(slug)[0] / "history",),
                )
            )

    def history(
        self, *, finished: int = 90, status: str = "completed", county: str = FAKE_COUNTY
    ) -> tuple[ImportOperation, Path]:
        """A history import, and the one file that it kept and recorded."""
        root = self.roots(county)[0] / "history"
        operation = ImportOperation.objects.create(
            county=county,
            intent="assessment_history",
            status=status,
            finished_at=days_ago(finished),
        )
        # The model sets the start itself.
        ImportOperation.objects.filter(pk=operation.pk).update(started_at=days_ago(finished))
        file = self.write(root / ".imports" / str(operation.pk) / "2024" / "roll.zip")
        operation.evidence = {
            "base_sources": {str(root): {}},
            "working_sources": [str(file.parent.parent)],
            "sources": recorded(file),
            "retained_source_digests": {str(file.parent.parent): {"2024/roll.zip": "0"}},
        }
        operation.save(update_fields=["evidence"])
        return operation, file

    def test_all_but_the_newest_go_90_days_after_they_ended(self):
        due, _ = self.history(finished=90)
        _, recent = self.history(finished=89)
        _, newest = self.history(finished=88)
        self.history(finished=100, status="failed")
        _, other = self.history(finished=200, county=OTHER_COUNTY)
        self.history(finished=95)

        clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), {recent, newest, other})
        self.assertEqual(self.results(due, "working_source_cleanup"), [["removed"]])

    def test_the_newest_stays_however_old_it_is_and_whatever_failed_since(self):
        _, newest = self.history(finished=400)
        self.history(finished=200, status="failed")

        clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), {newest})

    def test_a_folder_stays_while_another_import_lists_a_file_in_it(self):
        for lister in ("a candidate", "an import without one", "one of another county"):
            with self.subTest(lister):
                _, listed = self.history(finished=200)
                _, newest = self.history(finished=100)
                if lister == "a candidate":
                    self.candidate("awaiting_review", lists=[listed])
                else:
                    county = FAKE_COUNTY if lister == "an import without one" else OTHER_COUNTY
                    other = self.operation(finished=10, county=county)
                    other.evidence["sources"] = recorded(listed)
                    other.save(update_fields=["evidence"])

                clean_up(FAKE_COUNTY)

                self.assertLessEqual({listed, newest}, self.files())
                ImportCandidate.objects.all().delete()
                ImportOperation.objects.all().delete()

    def test_a_folder_stays_while_the_newest_cannot_replace_a_file_in_it(self):
        def lacks_it(newest: ImportOperation, file: Path) -> None:
            newest.evidence["retained_source_digests"] = {str(file.parent.parent): {}}

        def has_one_that_no_import_loaded(newest: ImportOperation, file: Path) -> None:
            newest.evidence["retained_source_digests"] = {
                str(file.parent.parent): {"2024/roll.zip": "1"}
            }

        def has_one_loaded_only_for_another_year(newest: ImportOperation, file: Path) -> None:
            has_one_that_no_import_loaded(newest, file)
            other = self.write(file.parent.parent / "2023" / "roll.zip")
            newest.evidence["sources"] = [{"path": str(other), "sha256": "1"}]

        def did_not_record_its_files(newest: ImportOperation, file: Path) -> None:
            del newest.evidence["retained_source_digests"]

        def lost_it(newest: ImportOperation, file: Path) -> None:
            file.unlink()

        for change in (
            lacks_it,
            has_one_that_no_import_loaded,
            has_one_loaded_only_for_another_year,
            did_not_record_its_files,
            lost_it,
        ):
            with self.subTest(change.__name__):
                old, only_one = self.history(finished=200)
                newest, file = self.history(finished=100)
                change(newest, file)
                newest.save(update_fields=["evidence"])

                clean_up(FAKE_COUNTY)

                self.assertTrue(only_one.exists())
                self.assertFalse(old.audit_entries.exists())
                ImportOperation.objects.all().delete()

    def test_what_it_recorded_outside_its_own_history_folder_stays(self):
        history, own = self.history(finished=200)
        _, newest = self.history(finished=100)
        registered = self.operation(finished=200)
        kept, other = self.own_files(registered)
        history.evidence["sources"] += recorded(kept)
        history.save(update_fields=["evidence"])

        clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), {newest, kept})


class DryRunTests(CleanupTestCase):
    """The files that a dry run recorded are the source of no published row (#386)."""

    def dry_run(
        self, *, status: str = "completed", finished: int = 90, county: str = FAKE_COUNTY
    ) -> ImportOperation:
        """A dry run that recorded the file in each of its two folders."""
        operation = self.operation(finished=finished, county=county)
        operation.intent, operation.status = "preview", status
        operation.evidence["sources"] = recorded(*self.own_files(operation))
        operation.save(update_fields=["intent", "status", "evidence"])
        return operation

    def test_both_folders_go_90_days_after_it_ended_however_it_ended(self):
        for status in ("completed", "completed_with_warnings", "partial", "failed"):
            with self.subTest(status):
                dry_run = self.dry_run(status=status)
                evidence = dry_run.evidence

                clean_up(FAKE_COUNTY)

                self.assertEqual(self.files(), set())
                self.assertEqual(self.results(dry_run, "working_source_cleanup"), [["removed"] * 2])
                dry_run.refresh_from_db()
                self.assertEqual(dry_run.evidence, evidence)

    def test_both_folders_stay_until_then_and_so_do_those_of_another_county(self):
        recent = self.dry_run(finished=89)
        other = self.dry_run(finished=200, county=OTHER_COUNTY)

        clean_up(FAKE_COUNTY)

        self.assertEqual(self.files(), {*self.own_files(recent), *self.own_files(other)})

    def test_a_folder_stays_while_another_import_lists_a_file_in_it(self):
        def waiting_candidate(path: Path) -> None:
            self.candidate("awaiting_review", lists=[path])

        def import_without_a_candidate(path: Path) -> None:
            history = self.operation(finished=10)
            history.evidence["sources"] = recorded(path)
            history.save(update_fields=["evidence"])

        for listed_by in (waiting_candidate, import_without_a_candidate):
            with self.subTest(listed_by.__name__):
                dry_run = self.dry_run()
                listed, other = self.own_files(dry_run)
                beside = self.write(listed.with_name("beside.txt"))
                listed_by(listed)
                before = self.files()

                clean_up(FAKE_COUNTY)

                self.assertEqual(before - self.files(), {other})
                self.assertTrue(beside.is_file())
                self.assertEqual(
                    self.results(dry_run, "working_source_cleanup"), [["protected", "removed"]]
                )


class GoneFileTests(CleanupTestCase):
    """A recorded file keeps the folder that it is in only while it is there (#386)."""

    def recording(self, *names: str) -> tuple[ImportOperation, list[Path], Path]:
        """An import that recorded files of these names in its folder of extracted files.

        Returns it with the paths of the recorded files, and of one more file beside them.
        """
        operation = self.operation()
        downloaded, beside = self.own_files(operation)
        shutil.rmtree(downloaded.parent)
        files = [self.write(beside.parent / name) for name in names]
        operation.evidence["sources"] = recorded(*files)
        operation.save(update_fields=["evidence"])
        return operation, files, beside

    def test_a_folder_goes_once_every_recorded_file_in_it_is_gone(self):
        operation, files, beside = self.recording("layer/a.shp", "layer/a.dbf")
        for gone in files:
            clean_up(FAKE_COUNTY)
            self.assertTrue(beside.is_file())
            self.assertFalse(operation.audit_entries.exists())
            gone.unlink()

        clean_up(FAKE_COUNTY)

        self.assertFalse(beside.parent.exists())
        self.assertEqual(
            self.results(operation, "working_source_cleanup"), [["unavailable", "removed"]]
        )

    def test_a_recorded_file_that_cannot_be_read_is_not_gone(self):
        def shut(path: Path) -> None:
            self.addCleanup(path.parent.chmod, path.parent.stat().st_mode)
            path.parent.chmod(0)

        def damage(path: Path) -> None:
            lstat = os.lstat

            def fail_for_it(asked, **options):
                if Path(asked) == path:
                    raise OSError(errno.EIO, "Input/output error")
                return lstat(asked, **options)

            self.enterContext(patch("os.lstat", fail_for_it))

        for make_unreadable in (shut, damage):
            with self.subTest(make_unreadable.__name__):
                operation, (recorded_file,), beside = self.recording("layer/a.shp")
                make_unreadable(recorded_file)

                cleanup = clean_up(FAKE_COUNTY)

                self.assertTrue(beside.is_file())
                self.assertEqual((cleanup.status, cleanup.warnings), ("completed", []))
                self.assertFalse(operation.audit_entries.exists())
                recorded_file.parent.chmod(0o755)
                self.assertTrue(recorded_file.is_file())


class WaitingCandidateTests(CleanupTestCase):
    def test_a_candidate_waiting_for_30_days_is_named(self):
        for state in ("prepared", "awaiting_review", "approved"):
            with self.subTest(state):
                candidate = self.candidate(state, created=29)
                self.assert_names()

                ImportCandidate.objects.update(created_at=days_ago(30))
                candidate.refresh_from_db()
                self.assert_names(candidate)
                files = self.own_files(candidate.operation)
                self.assertTrue(all(path.is_file() for path in files))

                for path in files:
                    shutil.rmtree(path.parent)
                self.assert_names(candidate)
                candidate.delete()

    def test_a_blocked_candidate_is_named_while_one_of_its_folders_exists(self):
        candidate = self.candidate("blocked", created=30, lists=[])
        downloads, extracted = (path.parent for path in self.own_files(candidate.operation))
        self.assert_names(candidate)

        shutil.rmtree(downloads)
        self.assert_names(candidate)

        shutil.rmtree(extracted)
        self.assert_names()

    def test_a_blocked_candidate_whose_worker_recorded_no_folder_is_not_named(self):
        candidate = self.candidate("blocked")
        ImportOperation.objects.filter(pk=candidate.operation_id).update(evidence={})

        self.assert_names()

    def test_a_blocked_candidate_without_its_own_folders_is_not_named_for_inherited_files(self):
        published = self.candidate("published")
        inherited = self.own_files(published.operation)
        blocked = self.candidate("blocked", created=30, lists=inherited)
        self.assert_names(blocked)
        for path in self.own_files(blocked.operation):
            shutil.rmtree(path.parent)

        self.assert_names()

        self.assertTrue(all(path.is_file() for path in inherited))

    def test_waiting_candidates_share_one_warning_oldest_first(self):
        newer = self.candidate("blocked", created=40)
        older = self.candidate("prepared", created=50)

        self.assert_names(older, newer)

    def test_the_command_prints_every_warning(self):
        waiting = self.candidate("prepared")
        due = self.candidate("superseded", retired=90)
        output = StringIO()
        with patch("pathlib.Path.unlink", side_effect=OSError("disk denied")):
            call_command(
                "cleanup_import_sources", county=FAKE_COUNTY, reason="By hand", stdout=output
            )

        operation = ImportOperation.objects.get(origin="command")
        dated = f"{waiting.pk} (prepared, {waiting.created_at.date().isoformat()})"
        self.assertEqual(
            output.getvalue().splitlines(),
            [
                WAITING.format(dated),
                *(
                    f"Source cleanup failed for {path}: disk denied"
                    for path in self.own_files(due.operation)
                ),
                f"Source cleanup operation: {operation.pk}; audit available in admin",
            ],
        )

    def test_no_decided_candidate_and_none_of_another_county_is_named(self):
        self.candidate("published")
        self.candidate("superseded", retired=10)
        self.candidate("rejected", retired=10)
        for state in ("prepared", "awaiting_review", "approved", "blocked"):
            self.candidate(state, county=OTHER_COUNTY)
        self.assert_names()

        self.assert_names(self.candidate("prepared"))


class AdminDecisions:
    """An operator who follows the warning in Django admin."""

    county: str

    def names(self) -> list[str]:
        """The ids that a cleanup of the county names, in its order."""
        return re.findall(r"([0-9a-f-]{36}) \(", "".join(clean_up(self.county).warnings))

    def left_waiting(self, candidate: ImportCandidate, days: int = 30) -> ImportCandidate:
        ImportCandidate.objects.filter(pk=candidate.pk).update(created_at=days_ago(days))
        return candidate

    def review(self, candidate: ImportCandidate, decision: str) -> str:
        url = reverse("admin:data_importcandidate_review", args=[candidate.pk])
        binding = self.client.get(url).context["form"]["binding"].value()
        self.client.post(url, {"decision": decision, "reason": "Decided", "binding": binding})
        candidate.refresh_from_db()
        return candidate.state

    def apply(self, candidate: ImportCandidate) -> str:
        url = reverse("admin:data_importcandidate_apply", args=[candidate.pk])
        self.client.post(url, {"reason": "Needed"})
        candidate.refresh_from_db()
        return candidate.state


class NamedCandidateContract(AdminDecisions):
    """Each county's own candidates stop being named once an operator decides."""

    def prepare_next(self, **publication) -> ImportCandidate:
        """Prepare a candidate that needs no review, because it loses no published record."""
        self.write_candidate_rows(ready=True)
        with audited_operation(self.county, "fixture") as operation:
            prepared = prepare(operation, self.fixture_load(operation), **publication)
        return ImportCandidate.objects.get(pk=prepared.candidate.pk)

    def setUp(self):
        super().setUp()
        self.client.force_login(self.reviewer)
        self.left_waiting(self.candidate)

    def test_rejecting_a_candidate_that_awaits_review_ends_the_warning(self):
        self.assertEqual(self.candidate.state, "awaiting_review")
        self.assertEqual(self.names(), [str(self.candidate.pk)])

        self.assertEqual(self.review(self.candidate, "rejected"), "rejected")

        self.assertEqual(self.names(), [])

    def test_applying_an_approved_or_prepared_candidate_ends_the_warning(self):
        self.assertEqual(self.review(self.candidate, "approved"), "approved")
        self.assertEqual(self.names(), [str(self.candidate.pk)])
        self.assertEqual(self.apply(self.candidate), "published")
        self.assertEqual(self.names(), [])

        for decide, ending in (
            (lambda candidate: self.review(candidate, "rejected"), "rejected"),
            (self.apply, "published"),
        ):
            prepared = self.left_waiting(self.prepare_next())
            self.assertEqual(prepared.state, "prepared")
            self.assertEqual(self.names(), [str(prepared.pk)])
            self.assertEqual(decide(prepared), ending)
            self.assertEqual(self.names(), [])

    def test_a_dataset_whose_files_were_removed_cannot_be_recovered(self):
        self.review(self.candidate, "approved")
        self.apply(self.candidate)
        self.prepare_next(automatic_publication=True, reason="Newer")
        ImportCandidate.objects.filter(pk=self.candidate.pk).update(superseded_at=days_ago(90))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.state, "superseded")
        files = [Path(source["path"]) for source in self.candidate.sources]
        self.assertTrue(files and all(path.is_file() for path in files))

        clean_up(self.county)

        self.assertFalse(any(path.exists() for path in files))
        with self.assertRaisesMessage(ReplayRejected, "Retained source unavailable"):
            recover(
                self.candidate,
                user=self.reviewer,
                reason="Restore",
                binding=replay_binding(self.candidate),
            )
        self.assertEqual(ImportOperation.objects.get(origin="admin_recovery").status, "failed")


class HarrisNamedCandidateTests(
    NamedCandidateContract, HarrisCandidateContract, TransactionTestCase
):
    pass


class BrazosNamedCandidateTests(
    NamedCandidateContract, BrazosCandidateContract, TransactionTestCase
):
    pass


class FailedImportTests(AdminDecisions, DefaultImportYearTestCase):
    """Real Harris imports whose downloads fail after 2026 was published."""

    county = "harris"

    def failed_import(self, scope: str, *, days: int) -> ImportCandidate:
        self.run_import(scope, 2026)
        candidate = ImportCandidate.objects.get(operation=self.last_operation())
        self.assertEqual(candidate.state, "blocked")
        return self.left_waiting(candidate, days)

    def folders(self, candidate: ImportCandidate) -> list[Path]:
        return [Path(folder) for folder in candidate.operation.evidence["working_sources"]]

    def test_a_failed_import_is_named_until_it_is_rejected_or_its_folders_are_gone(self):
        self.publish(2026)
        published = ImportCandidate.objects.get(state="published")
        for source_id in (OWNERS, BUILDINGS):
            self.site[self.url(2026, source_id)] = 500
        full = self.failed_import("full", days=31)
        self.assertEqual(full.sources, [])
        buildings = self.failed_import("building-only", days=30)
        inherited = [Path(source["path"]) for source in buildings.sources]
        self.assertTrue(inherited and all(path.is_file() for path in inherited))
        self.assertEqual(self.names(), [str(full.pk), str(buildings.pk)])

        self.client.force_login(
            get_user_model().objects.create_superuser("operator", password="test")
        )
        self.assertContains(self.client.get(reverse("admin:index")), "Import candidates")
        self.assertEqual(self.review(full, "rejected"), "rejected")
        self.assertEqual(self.names(), [str(buildings.pk)])

        for folder in self.folders(buildings):
            shutil.rmtree(folder)
        self.assertEqual(self.names(), [])

        self.assertTrue(all(folder.is_dir() for folder in self.folders(full)))
        ImportCandidate.objects.filter(pk=full.pk).update(rejected_at=days_ago(90))
        ImportOperation.objects.filter(pk=full.operation_id).update(finished_at=days_ago(90))
        clean_up("harris")
        self.assertFalse(any(folder.exists() for folder in self.folders(full)))
        self.assertTrue(all(Path(source["path"]).is_file() for source in published.sources))

    def test_folders_of_a_stopped_dry_run_and_a_stopped_import_go_90_days_after_they_may(self):
        self.publish(2026)
        stopped = []
        for flags in (("--dry-run",), ()):
            with (
                patch(
                    "counties.harris.etl_pipeline.download.DownloadManager.download_file",
                    side_effect=KeyboardInterrupt,
                ),
                self.assertRaises(KeyboardInterrupt),
            ):
                self.call("etl_pipeline", "run", *flags)
            operation = self.last_operation()
            folders = [Path(folder) for folder in operation.evidence["working_sources"]]
            self.assertTrue(folders and all(folder.is_dir() for folder in folders))
            self.assertFalse(operation.evidence.get("sources"))
            stopped.append((operation, folders))
        (dry_run, previewed), (imported, loaded) = stopped
        candidate = ImportCandidate.objects.get(operation=imported)

        def left_after_cleanup(days: int) -> list[bool]:
            """Clean up as if both ended so many days ago; say whose folders are still there."""
            ImportOperation.objects.filter(pk__in=(dry_run.pk, imported.pk)).update(
                finished_at=days_ago(days)
            )
            clean_up("harris")
            return [all(folder.is_dir() for folder in kept) for kept in (previewed, loaded)]

        self.assertEqual(left_after_cleanup(89), [True, True])
        self.assertEqual(left_after_cleanup(90), [False, True])

        self.client.force_login(self.operator)
        self.assertEqual(self.review(candidate, "rejected"), "rejected")
        for days, left in ((89, True), (90, False)):
            ImportCandidate.objects.filter(pk=candidate.pk).update(rejected_at=days_ago(days))
            self.assertEqual(left_after_cleanup(200), [False, left])
        self.assertFalse(any(folder.exists() for folder in (*previewed, *loaded)))
