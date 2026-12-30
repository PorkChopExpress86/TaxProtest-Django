"""The source cleanup keeps the copy of each base root that the next import starts from (#382).

Cases run imports of a fake county one after another, let 91 days pass and run the scheduled
cleanup. The imports record no source files, because one that is still there
would keep its folder.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from django.db import connection
from django.test.utils import CaptureQueriesContext

from counties.common.import_audit import audited_operation
from counties.common.import_source_selection import (
    read_only_source_root,
    warn_of_newer_version,
    working_source_root,
)
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation
from counties.common.tests.fake_county import FAKE_COUNTY
from counties.common.tests.test_import_source_selection import SourceVersionTestCase
from counties.common.tests.test_scheduled_source_cleanup import clean_up, days_ago


class NewestCopyTestCase(SourceVersionTestCase):
    def use_new_root(self, **files: str) -> None:
        ImportAuditEntry.objects.all().delete()  # each protects its operation
        super().use_new_root(**files)

    def clean_up(self) -> ImportOperation:
        """Run the scheduled cleanup when every import so far ended 91 days ago."""
        ImportOperation.objects.update(finished_at=days_ago(91))
        return clean_up(FAKE_COUNTY)

    def run_candidate_import(self, state: str, *, fails: bool = False) -> ImportOperation:
        """Run an import that downloads nothing and leaves a candidate in ``state``.

        The import keeps the status it ended with when an operator decides on its candidate.
        With ``fails`` that is ``failed``, as when only the publication failed.
        """
        ended = {"prepared": "prepared", "blocked": "partial"}.get(state, "awaiting_review")
        if fails:
            ended = "failed"
        operation = self.run_import()
        ImportOperation.objects.filter(pk=operation.pk).update(status=ended)
        ImportCandidate.objects.create(
            operation=operation, county=FAKE_COUNTY, storage_schema=f"candidate_{operation.pk.hex}"
        )
        self.decide(operation, state)
        return operation

    def decide(self, operation: ImportOperation, state: str) -> None:
        """Move the import's candidate to ``state``, as decided 91 days ago."""
        when = {"rejected": "rejected_at", "superseded": "superseded_at"}.get(state)
        ImportCandidate.objects.filter(operation=operation).update(
            state=state, **({when: days_ago(91)} if when else {})
        )

    def assert_copies(self, *imports: ImportOperation, root: Path | None = None) -> None:
        """Just ``imports`` still have their copy of the base root."""
        folders = ((root or self.root) / ".imports").iterdir()
        self.assertEqual({path.name for path in folders}, {str(each.pk) for each in imports})

    def results(self, operation: ImportOperation) -> list[list[str]]:
        """The result of each folder, for each audit entry of the import, oldest first."""
        return [
            [item["result"] for item in entry.evidence["working_sources"]]
            for entry in operation.audit_entries.order_by("pk")
        ]


class ReplacedCopyTests(NewestCopyTestCase):
    def test_a_copy_goes_once_a_newer_import_has_its_own(self):
        for case, base in (("a file", {"a.zip": "old"}), ("an empty base root", {})):
            with self.subTest(case):
                self.use_new_root(**base)
                first = self.run_import({"a.zip": "1"})
                second = self.run_import({"a.zip": "2"})

                cleanup = self.clean_up()

                self.assert_copies(second)
                self.assertEqual(cleanup.evidence["stale_operations"], [str(first.pk)])
                self.assertEqual((self.results(first), self.results(second)), ([["removed"]], []))

                self.clean_up()

                self.assert_copies(second)
                self.assertEqual((self.results(first), self.results(second)), ([["removed"]], []))

                third = self.run_import()

                self.assertEqual(self.contents(self.copy_of(third)), {"a.zip": "2"})
                self.assertEqual((third.status, third.warnings), ("completed", []))

                self.clean_up()

                self.assert_copies(third)
                self.assertEqual(self.results(second), [["removed"]])

    def test_a_base_root_reached_through_a_link(self):
        link = self.temp / "linked"
        link.symlink_to(self.root)
        self.root = link
        self.run_import()
        newest = self.run_import()

        self.clean_up()

        self.assert_copies(newest)

    def test_each_base_root_has_a_newest_copy_of_its_own(self):
        downloads, extracted = self.root, Path(tempfile.mkdtemp(dir=self.temp))

        def import_from(*roots: Path) -> ImportOperation:
            with audited_operation(FAKE_COUNTY, "fixture") as operation:
                for root in roots:
                    working_source_root(root)
            return operation

        only_downloads = import_from(downloads)
        only_extracted = import_from(extracted)
        self.clean_up()
        self.assert_copies(only_downloads, root=downloads)
        self.assert_copies(only_extracted, root=extracted)

        both = import_from(downloads, extracted)
        newest_downloads = import_from(downloads)
        self.clean_up()

        self.assert_copies(newest_downloads, root=downloads)
        self.assert_copies(both, root=extracted)
        self.assertEqual(self.results(both), [["removed", "protected"]])
        self.assertEqual(self.results(newest_downloads), [])


class UncountedImportTests(NewestCopyTestCase):
    """An import whose files no later one starts from does not replace the copy before it."""

    def failed(self) -> None:
        self.run_import({"a.zip": "bad"}, fails=True)

    def rejected(self) -> None:
        self.run_candidate_import("rejected")

    def superseded(self) -> None:
        self.run_candidate_import("superseded")

    def only_read_the_files(self) -> None:
        with audited_operation(FAKE_COUNTY, "dry run") as operation:
            with read_only_source_root(self.root):
                pass
        self.assertIn("base_sources", operation.evidence)

    def recorded_no_base_root(self) -> None:
        """Its copy was not made from the base root, so no import starts from it."""
        operation = self.run_import()
        folders = operation.evidence["working_sources"]
        ImportOperation.objects.filter(pk=operation.pk).update(
            evidence={"working_sources": folders}
        )

    def test_the_good_copy_before_it_stays(self):
        for later in (
            self.failed,
            self.rejected,
            self.superseded,
            self.only_read_the_files,
            self.recorded_no_base_root,
        ):
            with self.subTest(later.__name__):
                self.use_new_root(**{"a.zip": "old"})
                good = self.run_import({"a.zip": "new"})
                later()

                self.clean_up()

                self.assert_copies(good)
                self.assertEqual(self.contents(self.copy_of(self.run_import())), {"a.zip": "new"})

    def test_a_failed_import_marked_reusable_does_count(self):
        self.run_import()
        marked = self.run_import(fails=True, reusable=True)

        self.clean_up()

        self.assert_copies(marked)


class WaitingCandidateTests(NewestCopyTestCase):
    """The copy of an import whose candidate is not published does not replace the one before it."""

    def import_twice(self) -> ImportOperation:
        """Run two imports, and return the second one, whose copy replaces the first one's."""
        self.use_new_root(**{"a.zip": "old"})
        self.run_import({"a.zip": "older"})
        return self.run_import({"a.zip": "new"})

    def test_the_copy_before_a_waiting_candidate_stays(self):
        for state in ("prepared", "awaiting_review", "approved", "blocked"):
            with self.subTest(state):
                good = self.import_twice()
                waiting = self.run_candidate_import(state)

                self.clean_up()

                self.assert_copies(good, waiting)

    def test_after_a_rejection_the_next_import_starts_from_the_copy_before_it(self):
        for state in ("prepared", "awaiting_review", "approved", "blocked"):
            with self.subTest(state):
                good = self.import_twice()
                waiting = self.run_candidate_import(state)
                self.clean_up()

                self.decide(waiting, "rejected")
                self.clean_up()

                self.assert_copies(good)
                with audited_operation(FAKE_COUNTY, "fixture") as operation:
                    archive = working_source_root(self.root) / "a.zip"
                    warn_of_newer_version(archive)
                self.assertEqual(archive.read_text(), "new")
                self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_the_copy_before_several_waiting_candidates_stays(self):
        good = self.import_twice()
        waiting = [self.run_candidate_import(state) for state in ("awaiting_review", "prepared")]

        self.clean_up()

        self.assert_copies(good, *waiting)

    def test_the_copy_before_a_candidate_that_was_applied_later_goes(self):
        for state in ("prepared", "awaiting_review"):
            with self.subTest(state):
                self.import_twice()
                applied = self.run_candidate_import(state)
                self.decide(applied, "published")

                self.clean_up()

                self.assert_copies(applied)

    def test_a_failed_import_s_copy_counts_like_that_of_one_that_only_prepared(self):
        for state in ("prepared", "awaiting_review", "approved"):
            with self.subTest(state):
                good = self.import_twice()
                failed = self.run_candidate_import(state, fails=True)

                self.clean_up()

                self.assert_copies(good, failed)

                self.decide(failed, "published")
                self.clean_up()

                self.assert_copies(failed)

    def test_the_copy_before_a_waiting_candidate_goes_once_a_later_import_has_its_own(self):
        self.import_twice()
        waiting = self.run_candidate_import("prepared")
        newest = self.run_import()

        self.clean_up()

        self.assert_copies(waiting, newest)

    def test_one_query_finds_the_copies_without_reading_whole_evidence(self):
        self.run_import()  # makes the county's writer row, which later imports find
        totals = set()
        # No candidate is published, so the search reads on to the oldest import.
        for imports in (1, 6):
            self.use_new_root()
            waiting = [self.run_candidate_import("prepared") for _ in range(imports)]

            with CaptureQueriesContext(connection) as queries:
                self.clean_up()

            self.assert_copies(*waiting)
            (asked,) = [query["sql"] for query in queries if "'base_sources'" in query["sql"]]
            self.assertNotRegex(asked, r"""evidence"(?! ->)""")
            totals.add(len(queries))
        self.assertEqual(len(totals), 1)
