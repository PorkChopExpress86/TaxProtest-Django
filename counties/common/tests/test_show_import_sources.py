"""``show_import_sources`` names the folder that the next import starts from, and what to do.

Cases run imports of a fake county, one after another, and then the command. A real import right
after it shows whether the command was right. The county's own commands are in the tests of the
same name for each county.
"""

from __future__ import annotations

import os
import re
import shutil
from io import StringIO
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from counties.common.county_registry import register
from counties.common.import_audit import audited_operation
from counties.common.import_review import (
    ImportReviewRejected,
    captured_binding,
    review_candidate,
)
from counties.common.import_states import CandidateState, LegacyOperationStatus, OperationStatus
from counties.common.import_writers import read_only_source_root, working_source_root
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
from counties.common.tests.fake_county import FAKE_COUNTY, fake_county_registration
from counties.common.tests.test_newest_copy_cleanup import NewestCopyTestCase

UUID = r"[0-9a-f-]{36}"
STARTS_FROM_A_FOLDER = re.compile(rf"The next import starts from the folder of import ({UUID})")
STARTS_FROM_THE_BASE_ROOT = "The next import starts from the download folder itself"
STOPS = "The next import stops"
FULL_IMPORT = "run a full import that downloads"


def show(*arguments: str) -> str:
    output = StringIO()
    call_command("show_import_sources", *arguments, stdout=output)
    return output.getvalue()


def on_disk(root: Path) -> dict[str, tuple[int, int, int]]:
    """Every path under ``root``, with what a write to it or in it changes."""
    return {
        str(path): (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        for path in (root, *root.rglob("*"))
        if (stat := path.lstat())
    }


def rows() -> list[Any]:
    return [
        list(model.objects.order_by("pk").values())
        for model in (ImportOperation, ImportCandidate, CountyWriter)
    ]


class ShowImportSourcesTestCase(NewestCopyTestCase):
    def setUp(self):
        super().setUp()
        self.extracted = self.temp / "extracted files"
        register(fake_county_registration(source_roots=lambda: (self.root, self.extracted)))

    def show(self, *arguments: str) -> str:
        return show("--county", FAKE_COUNTY, *arguments)

    def part_about(self, folder: Path, output: str) -> str:
        """What the output says about one kept folder, as one line."""
        lines = output.split("Kept folders, newest first:")[1].splitlines()
        first = next(place for place, line in enumerate(lines) if line.endswith(folder.name))
        rest = lines[first + 1 :]
        last = next(
            (place for place, line in enumerate(rest) if "/.imports/" in line or not line.strip()),
            len(rest),
        )
        return " ".join(line.strip() for line in rest[:last])

    def assert_an_import_starts_where_the_command_says(self) -> tuple[str | None, str]:
        """Return the id of the import whose folder both name, and the command's output.

        The id is ``None`` when both name the download folder itself.
        """
        output = self.show()
        named = STARTS_FROM_A_FOLDER.search(output)
        self.assertEqual(named is None, STARTS_FROM_THE_BASE_ROOT in output, output)

        operation = self.run_import()

        started_from = operation.evidence.get("reused_from", {}).get(str(self.root))
        self.assertEqual(started_from, named and named[1], output)
        return started_from, output

    def assert_the_next_import_starts_from(self, prior: ImportOperation | None) -> str:
        started_from, output = self.assert_an_import_starts_where_the_command_says()
        self.assertEqual(started_from, str(prior.pk) if prior else None)
        return output

    def assert_the_next_import_stops(self, *said: str) -> str:
        """The command says so, with ``said``, and an import does so."""
        output = self.show()
        for text in (STOPS, *said):
            self.assertIn(text, output)
        with self.assertRaises((RuntimeError, OSError)):
            self.stopped_import()
        return output

    def stopped_import(self) -> None:
        with audited_operation(FAKE_COUNTY, "fixture"):
            working_source_root(self.root)


class NextImportTests(ShowImportSourcesTestCase):
    def test_nothing_was_ever_imported(self):
        output = self.show()

        self.assertIn(f"{FAKE_COUNTY} download folder: {self.root}\n", output)
        self.assertIn(f"{FAKE_COUNTY} folder of extracted files: {self.extracted}\n", output)
        self.assertEqual(output.count("No folder is kept."), 2)
        self.assert_the_next_import_starts_from(None)

    def end_as(
        self, operation: ImportOperation, status: str, state: str | None, kind: str | None = None
    ) -> None:
        if state is not None:
            published = state in ("published", "superseded")
            ImportCandidate.objects.create(
                operation=operation,
                county=FAKE_COUNTY,
                state=state,
                storage_schema=f"{FAKE_COUNTY}_candidate_{operation.pk.hex}",
                published_at=timezone.now() if published else None,
            )
        operation.status = status
        if kind == "recovery":
            operation.intent = "recovery"
        if kind == "reusable":
            operation.evidence["sources_reusable"] = True
        operation.save()

    def test_every_way_in_which_an_import_can_have_ended(self):
        """The one that ended so is the newest, and the one before it completed."""
        used = []
        for status, state, kind in product(
            (*OperationStatus, *LegacyOperationStatus),
            (None, *CandidateState),
            (None, "recovery", "reusable"),
        ):
            with self.subTest(status, state=state, kind=kind):
                self.use_new_root(**{"a.zip": "old"})
                good = self.run_import({"a.zip": "1"})
                newest = self.run_import({"a.zip": "2"})
                self.end_as(newest, status, state, kind)

                started_from, output = self.assert_an_import_starts_where_the_command_says()

                self.assertIn(started_from, (str(good.pk), str(newest.pk)))
                is_used = started_from == str(newest.pk)
                self.assertIn(
                    "Supplies its files to a later import: "
                    + ("yes" if is_used else "no, because "),
                    self.part_about(self.copy_of(newest), output),
                )
                used.append(is_used)
        self.assertEqual(set(used), {True, False})

    def test_why_a_folder_supplies_nothing(self):
        for status, state, kind, reason in (
            ("failed", None, None, "it ended failed"),
            ("already_applied", None, None, "it ended already_applied"),
            ("partial", "rejected", None, "it ended partial and its candidate is rejected"),
            ("published", "superseded", None, "it ended published and its candidate is superseded"),
            (
                "awaiting_review",
                "approved",
                "recovery",
                "it is a recovery import that is not applied",
            ),
        ):
            with self.subTest(reason):
                self.use_new_root()
                operation = self.run_import()
                self.end_as(operation, status, state, kind)

                about = self.part_about(self.copy_of(operation), self.show())

                self.assertIn(f"import: no, because {reason} If", about)

    def test_an_import_whose_worker_stopped(self):
        good = self.run_import()
        dead = self.run_import()
        ImportOperation.objects.filter(pk=dead.pk).update(status="running", finished_at=None)

        output = self.assert_the_next_import_starts_from(good)

        about = self.part_about(self.copy_of(dead), output)
        self.assertIn("no, because it has not ended", about)
        self.assertNotIn("lost for good", about)

    def test_an_applied_recovery_counts_from_when_it_was_applied(self):
        recovery = self.run_import({"a.zip": "restored"})
        later = self.run_import({"a.zip": "later"})
        self.end_as(recovery, "awaiting_review", "awaiting_review", "recovery")
        self.assert_the_next_import_starts_from(later)
        ImportCandidate.objects.update(state="published", published_at=timezone.now())

        output = self.assert_the_next_import_starts_from(recovery)

        places = [output.rindex(str(self.copy_of(each)) + "\n") for each in (recovery, later)]
        self.assertEqual(places, sorted(places))
        self.assertIn(", applied ", self.part_about(self.copy_of(recovery), output))

    def test_an_import_that_only_read_the_files_keeps_nothing(self):
        good = self.run_import({"a.zip": "1"})
        with (
            audited_operation(FAKE_COUNTY, "dry run") as reader,
            read_only_source_root(self.root),
        ):
            pass

        self.assertNotIn(str(reader.pk), self.assert_the_next_import_starts_from(good))

    def test_files_changed_in_the_download_folder_since(self):
        self.use_new_root(**{"a.zip": "old", "b.zip": "old", "c.zip": "old"})
        prior = self.run_import({"a.zip": "new", "b.zip": "new"})
        self.write(self.root, {"a.zip": "by hand", "c.zip": None})

        output = self.assert_the_next_import_starts_from(prior)

        self.assertIn(
            "Changed in the download folder since then, which wins: a.zip, c.zip\n", output
        )

    def test_a_download_folder_that_replaced_every_file(self):
        self.use_new_root(**{"a.zip": "old"})
        prior = self.run_import({"a.zip": "new"})
        self.write(self.root, {"a.zip": "by hand"})
        (self.copy_of(prior) / "a.zip").write_text("damaged, but not needed")

        output = self.assert_the_next_import_starts_from(None)

        self.assertIn(f"needs nothing that import {prior.pk} kept", output)
        self.assertNotIn("The files used instead can be older", output)

    def test_extracted_files_are_compared_a_whole_folder_at_a_time(self):
        """A changed file in the only folder replaces all of it, which no single file would."""
        for extracted in (True, False):
            with self.subTest(extracted=extracted):
                self.use_new_root(**{"x/one.txt": "old", "x/two.txt": "old"})
                roots = (self.temp / "none", self.root) if extracted else (self.root,)
                register(fake_county_registration(source_roots=lambda roots=roots: roots))
                prior = self.run_import(extracted=extracted)
                self.write(self.root, {"x/one.txt": "new"})

                output = self.show()

                operation = self.run_import(extracted=extracted)
                reused = operation.evidence.get("reused_from")
                self.assertEqual(reused, None if extracted else {str(self.root): str(prior.pk)})
                self.assertEqual(STARTS_FROM_A_FOLDER.search(output) is None, extracted, output)

    def test_a_folder_named_by_another_path(self):
        link = self.temp / "link"
        link.symlink_to(self.root)
        self.run_import({"a.zip": "1"})
        base_root, self.root = self.root, link
        prior = self.run_import({"a.zip": "2"})
        self.root = base_root

        output = self.assert_the_next_import_starts_from(prior)

        self.assertIn("All its files are as that import left them.", output)
        self.assertEqual(output.count(f"{FAKE_COUNTY} download folder:"), 1)

    def test_a_base_root_below_a_registered_one(self):
        """The history import of a county has folders of its own."""
        self.write(self.extracted, {"history/2025/x.txt": "old"})
        history = self.extracted / "history"
        with audited_operation(FAKE_COUNTY, "history") as operation:
            working_source_root(history, extracted=True)

        output = self.show()

        self.assertIn(f"{FAKE_COUNTY} folder of extracted files: {history}\n", output)
        self.assertEqual(STARTS_FROM_A_FOLDER.findall(output), [str(operation.pk)])


class LostFileTests(ShowImportSourcesTestCase):
    def damaged(self) -> ImportOperation:
        self.use_new_root(**{"a.zip": "old", "b.zip": "old"})
        self.run_import({"a.zip": "1"})
        prior = self.run_import({"a.zip": "2"})
        self.write(self.copy_of(prior), {"a.zip": None, "b.zip": "x", "c.zip": "x"})
        return prior

    def test_missing_changed_and_added_files_are_named(self):
        prior = self.damaged()

        self.assert_the_next_import_stops(
            str(self.copy_of(prior)), "missing: a.zip; changed: b.zip; added: c.zip"
        )

        self.write(self.copy_of(prior), {"a.zip": "2", "b.zip": "old", "c.zip": None})
        self.assert_the_next_import_starts_from(prior)

    def test_the_step_is_right_for_every_candidate(self):
        """Follow the named step. The next import then starts where the command says."""
        reviewer = get_user_model().objects.create_superuser("reviewer")
        for state in (None, *CandidateState):
            if state in ("rejected", "superseded"):
                continue  # no import starts from the files of such a candidate
            with self.subTest(state):
                prior = self.damaged()
                if state is not None:
                    self.end_as_candidate(prior, state)
                rejecting = self.assert_the_step_is_named(prior)

                if rejecting is None:
                    if state is not None:
                        with self.assertRaises(ImportReviewRejected):
                            self.reject(ImportCandidate.objects.get(), reviewer)
                    shutil.rmtree(self.copy_of(prior))
                    self.assert_the_next_import_starts_from(None)
                else:
                    self.reject(ImportCandidate.objects.get(pk=rejecting), reviewer)
                    before = ImportOperation.objects.get(
                        pk=prior.evidence["reused_from"][str(self.root)]
                    )
                    self.assert_the_next_import_starts_from(before)

    def end_as_candidate(self, operation: ImportOperation, state: str) -> None:
        ImportCandidate.objects.create(
            operation=operation,
            county=FAKE_COUNTY,
            state=state,
            storage_schema=f"{FAKE_COUNTY}_candidate_{operation.pk.hex}",
        )

    def assert_the_step_is_named(self, prior: ImportOperation) -> str | None:
        """Return the id of the candidate to reject, or ``None`` for deleting the folder."""
        output = self.assert_the_next_import_stops()
        (step,) = re.findall("If nobody has that version any more: (.*)", output)
        rejecting = re.match(rf"reject candidate ({UUID}) \(", step)
        if rejecting is None:
            self.assertEqual(
                step, f"delete this folder and {FULL_IMPORT}. Then run this command again."
            )
        return rejecting and rejecting[1]

    def reject(self, candidate: ImportCandidate, reviewer) -> None:
        review_candidate(
            candidate,
            user=reviewer,
            reason="Its files are lost",
            decision="rejected",
            expected_binding=captured_binding(candidate),
        )

    def test_a_folder_deleted_by_hand(self):
        self.use_new_root(**{"a.zip": "old"})
        self.run_import({"a.zip": "1"})
        prior = self.run_import({"a.zip": "2"})
        shutil.rmtree(self.copy_of(prior))

        output = self.assert_the_next_import_starts_from(None)

        self.assertIn(f"the files of import {prior.pk} are gone.", output)
        self.assertIn(f"put that folder back: {FULL_IMPORT}.", output)
        # That import has a folder of its own, so the one after it starts from there.
        self.assertRegex(self.show(), STARTS_FROM_A_FOLDER)

    def test_a_deleted_folder_that_was_empty(self):
        prior = self.run_import()
        shutil.rmtree(self.copy_of(prior))

        for output in (
            self.show("--no-hash"),
            self.assert_the_next_import_starts_from(None),
        ):
            self.assertIn(f"itself, and needs nothing that import {prior.pk} kept.", output)

    def test_a_deleted_folder_of_a_waiting_candidate(self):
        good = self.run_import({"a.zip": "1"})
        prior = self.run_candidate_import("prepared")
        shutil.rmtree(self.copy_of(prior))
        candidate = ImportCandidate.objects.get()

        self.assertIn(f"put that folder back: reject candidate {candidate.pk}", self.show())

        self.decide(prior, "rejected")
        self.assert_the_next_import_starts_from(good)

    def test_a_folder_whose_files_were_not_recorded(self):
        self.use_new_root(**{"a.zip": "old"})
        prior = self.run_import({"a.zip": "2"})
        del prior.evidence["retained_source_digests"]
        prior.save()

        output = self.assert_the_next_import_starts_from(None)

        self.assertIn(f"the files of import {prior.pk} were not recorded when it ended.", output)
        self.assertIn(f"To load newer ones: {FULL_IMPORT}.", output)
        self.assertIn(
            "no, because its files were not recorded when it ended",
            self.part_about(self.copy_of(prior), output),
        )

    def test_a_file_that_cannot_be_read(self):
        self.write(self.root, {"b.zip": "old"})
        prior = self.run_import({"a.zip": "2"})
        for path, is_kept in ((self.copy_of(prior) / "a.zip", True), (self.root / "b.zip", False)):
            with self.subTest(path):
                with patch(
                    "counties.common.import_source_digests._hash", self.refusing_to_read(path)
                ):
                    output = self.assert_the_next_import_stops(str(path))
                self.assertEqual(f"delete this folder and {FULL_IMPORT}. Then" in output, is_kept)

    @staticmethod
    def refusing_to_read(refused: Path):
        def read(path: Path) -> str:
            if path == refused:
                raise PermissionError(13, "Permission denied", str(path))
            return path.read_text()

        return read


class ReadOnlyTests(ShowImportSourcesTestCase):
    def assert_changes_nothing(self, *arguments: str) -> str:
        files, stored = on_disk(self.temp), rows()
        with CaptureQueriesContext(connection) as queries:
            output = self.show(*arguments)
        self.assertEqual((on_disk(self.temp), rows()), (files, stored))
        for query in queries:
            self.assertTrue(query["sql"].startswith("SELECT "), query["sql"])
            self.assertNotRegex(query["sql"], r"advisory_(xact_)?lock|FOR UPDATE")
        return output

    def test_it_changes_nothing_when_the_files_are_intact(self):
        self.run_import({"a.zip": "1"})

        for arguments in ((), ("--no-hash",)):
            self.assertRegex(self.assert_changes_nothing(*arguments), STARTS_FROM_A_FOLDER)

    def test_it_changes_nothing_when_every_import_stops(self):
        prior = self.run_import({"a.zip": "1"})
        (self.copy_of(prior) / "a.zip").unlink()

        self.assertIn(STOPS, self.assert_changes_nothing())

    def test_it_works_while_an_import_runs_and_says_so(self):
        good = self.run_import({"a.zip": "1"})
        with audited_operation(FAKE_COUNTY, "fixture") as running:
            self.write(working_source_root(self.root), {"a.zip": "half"})

            output = self.assert_changes_nothing()

        self.assertIn(f"is running (Active writer: {running.pk})", output)
        self.assertEqual(STARTS_FROM_A_FOLDER.findall(output), [str(good.pk)])
        self.assertNotIn("is running", self.show())

    def test_it_says_that_a_county_writer_must_be_recovered(self):
        dead = self.run_import()
        CountyWriter.objects.filter(county=FAKE_COUNTY).update(operation=dead, backend_pid=1)

        self.assertIn(
            f"until its county writer is recovered under Imports in Django admin (Recovery "
            f"required: {dead.pk})",
            self.assert_changes_nothing(),
        )


class OutputTests(ShowImportSourcesTestCase):
    def test_the_zips_of_each_folder_show_where_a_newer_version_lies(self):
        self.write(self.root, {"a.zip": "old", "notes.txt": "x"})
        failed = self.run_import({"a.zip": "newer"}, fails=True)
        os.utime(self.copy_of(failed) / "a.zip", (1767225600, 1767225600))
        self.write(self.copy_of(failed), {"2025/B.ZIP": "b"})

        output = self.show()

        about = self.part_about(self.copy_of(failed), output)
        self.assertRegex(
            about, r"a\.zip: 5 bytes, modified 202[56]-\d\d-\d\d \d\d:\d\d \w+, recorded SHA-256 "
        )
        self.assertIn("2025/B.ZIP: 1 bytes", about)
        self.assertRegex(output, r"itself:\n    a\.zip: 3 bytes, modified ")
        self.assertNotIn("notes.txt", output)

    def test_a_folder_that_no_import_made(self):
        for name in ("not an id", "9a9fbf1e-6a0c-4b8e-8f39-0f4a7f1f2c11"):
            (self.root / ".imports" / name).mkdir(parents=True)

        output = self.show()

        self.assertEqual(output.count("no, because no import of the county has this id"), 2)

    def test_a_file_name_that_is_not_utf_8_is_escaped(self):
        prior = self.run_import()
        (self.copy_of(prior) / os.fsdecode(b"caf\xe9.zip")).write_text("x")

        output = self.assert_the_next_import_stops(r"added: caf\udce9.zip")

        self.assertIn(r"      caf\udce9.zip: 1 bytes", output)

    def test_without_hashing_it_says_what_it_did_not_check(self):
        prior = self.run_import({"a.zip": "1"})
        (self.copy_of(prior) / "a.zip").write_text("changed")

        with patch("counties.common.import_source_digests._hash", side_effect=AssertionError):
            output = self.show("--no-hash")

        self.assertEqual(STARTS_FROM_A_FOLDER.findall(output), [str(prior.pk)])
        self.assertIn("Not checked: whether files in that folder are missing", output)
        self.assertNotIn("as that import left them", output)

        shutil.rmtree(self.copy_of(prior))
        output = self.show("--no-hash")
        self.assertIn(STARTS_FROM_THE_BASE_ROOT, output)
        self.assertIn("another version of every file that import kept", output)

    def test_every_county_is_shown_by_default(self):
        output = show("--no-hash")

        for county in ("brazos", "harris", FAKE_COUNTY):
            self.assertIn(f"{county} download folder: ", output)
