"""``show_import_sources`` names the folder that the next import starts from, and what to do.

Cases run imports of a fake county, one after another, and then the command. A real import right
after it shows whether the command was right. The county's own commands are in the tests of the
same name for each county.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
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
from counties.common.import_source_digests import tree_digests
from counties.common.import_source_selection import choose_sources
from counties.common.import_states import CandidateState, LegacyOperationStatus, OperationStatus
from counties.common.import_writers import (
    read_only_source_root,
    warn_of_newer_version,
    working_source_root,
)
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
from counties.common.tests.fake_county import FAKE_COUNTY, fake_county_registration
from counties.common.tests.test_newest_copy_cleanup import NewestCopyTestCase

UUID = r"[0-9a-f-]{36}"
STARTS_FROM_A_FOLDER = re.compile(rf"The next import starts from the folder of import ({UUID})")
STARTS_FROM_THE_BASE_ROOT = "The next import starts from the download folder itself"
STOPS = "The next import stops"
FULL_IMPORT = "run a full import that downloads"
STEP = re.compile(
    r"(?:If nobody (?:has that version any more|can put that folder back|can)|To load newer ones): "
    r"(?!the step is not known|this command knows no step)(.*)\. Then run"
)
STEP_FOR_A_FOLDER = re.compile(
    r"If an import or a review stops because a file in it is lost for good: "
    r"(reject candidate \S+ \(\w+\)|(?:delete this folder and )?run a full import that downloads)"
)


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

                self.assertIn(f"import: no, because {reason}", about)
                read = "lost for good" in about
                self.assertEqual(read, state in ("approved", "superseded"))

    def test_an_import_whose_worker_stopped(self):
        good = self.run_import()
        dead = self.run_import()
        ImportOperation.objects.filter(pk=dead.pk).update(status="running", finished_at=None)

        output = self.assert_the_next_import_starts_from(good)

        about = self.part_about(self.copy_of(dead), output)
        self.assertIn("no, because it has not recorded how it ended", about)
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
                none = self.temp / "none"
                roots = (none, self.root) if extracted else (self.root, none)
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


REJECT, DELETE_AND_IMPORT, IMPORT = "reject", "delete, full import", "full import"
DELETE_AND_REPEAT, REPEAT = "delete, repeat", "repeat"
INTACT, DAMAGED, GONE, NOT_RECORDED = "intact", "damaged", "gone", "not recorded"
ENDED, STOPPED, LIVE = "ended", "worker stopped", "still running"
REUSABLE = "failed, marked reusable"

#: The step for the folder that the next import would start from, by whether its root is a
#: registered one and by its candidate's state.
STEPS: dict[tuple[bool, str | None], dict[str, str]] = {
    **{
        (True, state): {DAMAGED: REJECT, GONE: REJECT, NOT_RECORDED: IMPORT}
        for state in ("prepared", "awaiting_review", "blocked")
    },
    **{
        (True, state): {DAMAGED: DELETE_AND_IMPORT, GONE: IMPORT, NOT_RECORDED: IMPORT}
        for state in (None, "approved", "published")
    },
    (False, None): {DAMAGED: DELETE_AND_REPEAT, GONE: REPEAT, NOT_RECORDED: REPEAT},
}
#: The step for a damaged folder that the next import does not start from.
STEPS_FOR_OTHER_FOLDERS = {
    "prepared": REJECT,
    "awaiting_review": REJECT,
    "approved": DELETE_AND_IMPORT,
    "superseded": DELETE_AND_IMPORT,
}

_DECIDED = {"approved", "rejected", "published", "superseded"}
#: The candidate states that can stand beside a status, where the status limits them.
STATES_BESIDE: dict[str, set[str | None]] = {
    "running": {None, "preparing", "blocked"},
    "completed": {None},
    "completed_with_warnings": {None},
    "partial": {None, "blocked", "rejected"},
    "prepared": {"prepared", *_DECIDED},
    "awaiting_review": {"awaiting_review", *_DECIDED},
    "blocked": {"blocked", "rejected"},
    "published": {"published", "superseded"},
    REUSABLE: {None},
}


def cannot_occur(
    status: str, state: str | None, how: str, trouble: str, registered: bool, recovery: bool
) -> str | None:
    """Say why no import leaves this combination, or return ``None``."""
    if status == "already_applied":
        return "an operation that applies a candidate keeps no files"
    if not registered and state is not None:
        return "only imports from the registered roots prepare a candidate"
    if not registered and status in ("partial", "prepared", "awaiting_review", "blocked"):
        return "without a candidate, a status of one is not used"
    if not registered and status in ("published", REUSABLE):
        return "no import from another root publishes, or marks its files"
    if recovery and state is None:
        return "a recovery prepares a candidate"
    if recovery and status in ("partial", "published", "validated"):
        return "a recovery does not publish, and does not end partial"
    if status in STATES_BESIDE and state not in STATES_BESIDE[status]:
        return "the status is saved with another candidate state, or without a candidate"
    if state == "preparing" and status not in ("running", "failed"):
        return "the transaction that saves the status ends the preparing"
    if how == ENDED:
        return "the end is saved with another status" if status == "running" else None
    if trouble in (INTACT, DAMAGED):
        return "the files are recorded as the import ends"
    if status in ("completed", "completed_with_warnings", "partial", "validated", REUSABLE):
        return "the status is saved together with the end"
    if status == "failed" and state != "blocked":
        return "before its end, only an incomplete load is failed, and it blocks its candidate"
    if status == "blocked" and state == "rejected":
        return "the decision first ends the stopped import as failed"
    if how == LIVE and (status, state) == ("published", "superseded"):
        return "the next publication needs the county writer, which the import holds"
    if how == LIVE and status != "published" and state in _DECIDED:
        return "a decision needs the county writer, which the import holds"
    return None


class StepTableTests(ShowImportSourcesTestCase):
    """The step for every way in which the newest import can have ended, followed for real.

    The download folder holds version 0 of two zips. One import kept version 1 of both, and the
    newest one version 2. A download after it gives version 3.
    """

    def start_over(self, *, registered: bool) -> ImportOperation:
        self.use_new_root(**{"a.zip": "0", "b.zip": "0"})
        base = self.base = self.root
        register(fake_county_registration(source_roots=lambda: (base, self.extracted)))
        self.names = ("a.zip", "b.zip")
        if not registered:
            self.root = base / "history"
            self.names = ("2025/a.zip", "2026/b.zip")
            self.write(self.root, dict.fromkeys(self.names, "0"))
        return self.download("1")

    def download(self, version: str) -> ImportOperation:
        return self.run_import(dict.fromkeys(self.names, version))

    def test_the_table(self):
        self.reviewer = get_user_model().objects.create_superuser("reviewer")
        seen: dict[tuple[bool, str | None, str], set[str | None]] = {}
        others: dict[str | None, set[str | None]] = {}
        reasons = set()
        for case in product(
            (*OperationStatus, *LegacyOperationStatus, REUSABLE),
            (None, *CandidateState),
            (ENDED, STOPPED, LIVE),
            (INTACT, DAMAGED, GONE, NOT_RECORDED),
            (True, False),
            (False, True),
        ):
            if reason := cannot_occur(*case):
                reasons.add(reason)
                continue
            status, state, how, trouble, registered, recovery = case
            with self.subTest(
                status, state=state, how=how, trouble=trouble, root=registered, recovery=recovery
            ):
                step, other = self.assert_the_steps_work(*case)
                seen.setdefault((registered, state, trouble), set()).add(step)
                if trouble == DAMAGED:
                    others.setdefault(state, set()).add(other)
        # Each reason is needed, and each step was printed and followed.
        self.assertEqual(len(reasons), 15)
        for (registered, state, trouble), steps in seen.items():
            step = STEPS.get((registered, state), {}).get(trouble)
            self.assertLessEqual(steps, {None, step}, (registered, state, trouble))
            if step is not None:
                self.assertIn(step, steps, (registered, state, trouble))
        self.assertLessEqual({(*key, each) for key in STEPS for each in STEPS[key]}, set(seen))
        for state, steps in others.items():
            step = STEPS_FOR_OTHER_FOLDERS.get(state or "")
            self.assertLessEqual(steps, {None, step}, state)
            if step is not None:
                self.assertIn(step, steps, state)

    def assert_the_steps_work(
        self,
        status: str,
        state: str | None,
        how: str,
        trouble: str,
        registered: bool,
        recovery: bool,
    ) -> tuple[str | None, str | None]:
        """Return the step for the next import, and else the one for the newest folder."""
        before = self.start_over(registered=registered)
        with audited_operation(FAKE_COUNTY, "recovery" if recovery else "fixture") as newest:
            copy = working_source_root(self.root)
            self.write(copy, dict.fromkeys(self.names, "2"))
            newest.save()
            if state is not None:
                self.add_candidate(newest, state)
            if how == LIVE:
                newest.status = status
                newest.save()
                if trouble == GONE:
                    shutil.rmtree(copy)
                output = self.show()
                self.assertNotRegex(output, STEP)
                self.assertNotRegex(output, STEP_FOR_A_FOLDER)
        if how == LIVE:
            self.assert_the_next_import_agrees(self.show())
            return None, None
        self.leave(newest, status, how, trouble)

        output = self.show()

        about = self.about_the_root(output)
        if step := STEP.search(about):
            followed = self.follow(step[1], newest)
            self.assert_no_newer_zip_is_lost(before, followed)
            self.assert_the_next_import_agrees(self.show())
            return followed, None
        if trouble != INTACT:  # so the next import starts from the folder before it
            self.assertEqual(STARTS_FROM_A_FOLDER.findall(about), [str(before.pk)], about)
        self.assert_the_next_import_agrees(output)
        step = STEP_FOR_A_FOLDER.search(self.part_about(copy, about)) if copy.is_dir() else None
        if trouble != DAMAGED or step is None:
            return None, None
        followed = self.follow(step[1], newest)
        self.assert_the_next_import_agrees(self.show())
        return None, followed

    def leave(self, operation: ImportOperation, status: str, how: str, trouble: str) -> None:
        """Store how the import ended, and do the damage."""
        operation.status = status
        if status == REUSABLE:
            operation.status = "failed"
            operation.evidence["sources_reusable"] = True
        if how == STOPPED:
            operation.finished_at = None
        if how == STOPPED or trouble == NOT_RECORDED:
            del operation.evidence["retained_source_digests"]
        operation.save()
        if trouble == GONE:
            shutil.rmtree(self.copy_of(operation))
        elif trouble == DAMAGED:
            (self.copy_of(operation) / self.names[0]).unlink()

    def add_candidate(self, operation: ImportOperation, state: str) -> None:
        ImportCandidate.objects.create(
            operation=operation,
            county=FAKE_COUNTY,
            state=state,
            storage_schema=f"{FAKE_COUNTY}_candidate_{operation.pk.hex}",
            published_at=timezone.now() if state in ("published", "superseded") else None,
        )

    def about_the_root(self, output: str) -> str:
        return output.split(f": {self.root}\n")[1].split("\n\n")[0]

    def follow(self, step: str, newest: ImportOperation) -> str:
        """Do what ``step`` says about the newest import's folder, and name it."""
        if rejecting := re.match(rf"reject candidate ({UUID}) ", step):
            self.reject(ImportCandidate.objects.get(pk=rejecting[1]))
            return REJECT
        delete = "delete this folder and "
        deleting = step.startswith(delete)
        if deleting:
            for candidate in ImportCandidate.objects.filter(operation=newest):
                with self.assertRaises(ImportReviewRejected):
                    self.reject(candidate)
            shutil.rmtree(self.copy_of(newest))
        step = step.removeprefix(delete)
        if step == FULL_IMPORT:
            with audited_operation(FAKE_COUNTY, "full import"):
                self.write(working_source_root(self.base), {"a.zip": "3", "b.zip": "3"})
                working_source_root(self.extracted, extracted=True)
            return DELETE_AND_IMPORT if deleting else IMPORT
        self.assertEqual(
            step,
            "run the fixture import again, with a download, for all that the folder held "
            "(2025, 2026)",
        )
        self.download("3")
        return DELETE_AND_REPEAT if deleting else REPEAT

    def reject(self, candidate: ImportCandidate) -> None:
        review_candidate(
            candidate,
            user=self.reviewer,
            reason="Its files are lost",
            decision="rejected",
            expected_binding=captured_binding(candidate),
        )

    def assert_no_newer_zip_is_lost(self, before: ImportOperation, followed: str) -> None:
        """The next import uses the newest version on disk, or its warning names the newer one."""
        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            for name in self.names:
                warn_of_newer_version(working_source_root(self.root) / name)
        for name in self.names:
            used = (self.copy_of(operation) / name).read_text()
            self.assertEqual(used, "1" if followed == REJECT else "3")
            for folder in (self.root / ".imports").iterdir():
                other = folder / name
                if other.is_file() and other.read_text() > used:
                    self.assertIn(f"not {other} ", "".join(operation.warnings))
        if followed == REJECT:
            self.assertEqual(operation.evidence["reused_from"], {str(self.root): str(before.pk)})

    def assert_the_next_import_agrees(self, output: str) -> None:
        named = STARTS_FROM_A_FOLDER.search(self.about_the_root(output))
        operation = self.run_import()
        reused = operation.evidence.get("reused_from", {}).get(str(self.root))
        self.assertEqual(reused, named and named[1], output)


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

        self.assertIn(f"the files of import {prior.pk} were not recorded.", output)
        self.assertIn(f"To load newer ones: {FULL_IMPORT}.", output)
        self.assertIn(
            "no, because it has not recorded its files",
            self.part_about(self.copy_of(prior), output),
        )

    def test_files_that_were_only_added_need_no_other_step(self):
        prior = self.run_import({"a.zip": "1"})
        self.write(self.copy_of(prior), {"b.zip": "x"})

        output = self.assert_the_next_import_stops(
            "added: b.zip\n  Remove what was added. Then run this command again."
        )

        self.assertNotIn("If nobody has", output)

    def test_a_waiting_candidate_whose_files_may_be_in_another_folder(self):
        """Its folder can be whole there, so it is not to be rejected."""
        base_root = self.root
        elsewhere = Path(tempfile.mkdtemp(dir=self.temp))
        for folder in (base_root, elsewhere):
            self.write(folder, {"a.zip": "old"})
        self.root = self.temp / "link"
        self.root.symlink_to(elsewhere)
        prior = self.run_candidate_import("prepared")
        self.root.unlink()
        self.root.symlink_to(base_root)
        self.root = base_root

        output = self.assert_the_next_import_starts_from(None)

        self.assertIn(
            f"import {prior.pk} are gone, or lie in another folder that its path led to then.",
            output,
        )
        self.assertIn(f"put that folder back: {FULL_IMPORT}.", output)

    def test_a_folder_below_a_registered_one_of_which_nothing_is_known(self):
        base_root, self.root = self.root, self.root / "history"
        self.write(self.root, {"2025/a.zip": "old"})
        prior = self.run_import()
        shutil.rmtree(self.copy_of(prior))
        del prior.evidence["retained_source_digests"]
        prior.save()
        self.root = base_root

        output = self.show()

        self.assertIn("put that folder back: this command knows no step that repairs it.", output)
        self.assertNotIn(FULL_IMPORT, output)

    def test_an_unreadable_file_in_the_download_folder_without_a_kept_copy(self):
        for earlier in ("none", "failed"):
            with self.subTest(earlier):
                self.use_new_root(**{"b.zip": "old"})
                if earlier == "failed":
                    self.run_import(fails=True)
                with patch(
                    "counties.common.import_source_digests._hash",
                    self.refusing_to_read(self.root / "b.zip"),
                ):
                    output = self.assert_the_next_import_stops(
                        "Permission denied", "Make that file readable."
                    )
                self.assertNotIn("starts from the download folder itself", output)
                self.assertNotIn("If nobody can", output)

    def test_a_file_name_that_is_not_utf_8_and_cannot_be_read(self):
        name = os.fsdecode(b"caf\xe9.zip")
        self.write(self.root, {name: "x"})
        # As ``os.open`` words it; ``str`` of an ``OSError`` already escapes its file name.
        error = OSError(f"cannot read {self.root / name}")
        with patch("counties.common.import_source_digests._hash", side_effect=error):
            output = self.show()
        self.assertIn(rf"The next import stops: cannot read {self.root}/caf\udce9.zip", output)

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


class RunningImportTests(ShowImportSourcesTestCase):
    """An import saves its status, and only later the files that it kept."""

    COMMAND = "counties.common.management.commands.show_import_sources"

    def test_an_import_that_saved_its_status_and_is_still_ending(self):
        self.run_import({"a.zip": "1"})
        for status in ("prepared", "awaiting_review", "published"):
            with self.subTest(status):
                with audited_operation(FAKE_COUNTY, "fixture") as ending:
                    self.write(working_source_root(self.root), {"a.zip": "2"})
                    ending.status = status
                    ending.save()
                    outputs = self.show(), self.show("--no-hash")
                for output in outputs:
                    self.assertIn(
                        "Not known until the running import has ended: the next import can then "
                        f"start from its folder.\n    {self.copy_of(ending)}\n",
                        output,
                    )
                    self.assertIn("no, because it has not recorded its files", output)
                    self.assertNotIn("starts from the download folder itself", output)
                    self.assertNotIn("run a full import", output)

                self.assert_the_next_import_starts_from(ending)

    def test_an_import_that_ends_just_after_it_was_found(self):
        running = audited_operation(FAKE_COUNTY, "fixture")
        ending = running.__enter__()
        working_source_root(self.root)
        ending.status = "prepared"
        ending.save()

        def end_after_choosing(*args, **kwargs):
            selection = choose_sources(*args, **kwargs)
            if ImportOperation.objects.get(pk=ending.pk).finished_at is None:
                running.__exit__(None, None, None)
            return selection

        with patch(f"{self.COMMAND}.choose_sources", end_after_choosing):
            output = self.show()

        self.assertIn("Not known until the running import has ended", output)
        self.assertNotIn("run a full import that downloads. Then", output)

    def test_no_step_is_named_for_a_damaged_folder_while_an_import_runs(self):
        prior = self.run_import({"a.zip": "1"})
        (self.copy_of(prior) / "a.zip").unlink()
        with audited_operation(FAKE_COUNTY, "fixture"):
            output = self.show()

        self.assertIn("any more: the step is not known until the running import has ended.", output)
        self.assertNotIn(FULL_IMPORT, output)

    def import_while_the_base_root_is_read(self, downloads: dict[str, str]):
        """Let another import run and end once the command has read the base root."""

        def read(root: Path, *args):
            digests = tree_digests(root, *args)
            if root == self.root and not self.during:
                self.during.append(None)
                self.during[0] = self.run_import(downloads)
            return digests

        self.during: list = []
        return patch("counties.common.import_source_selection.tree_digests", read)

    def test_an_import_that_ends_while_the_download_folder_is_read_counts(self):
        self.use_new_root(**{"a.zip": "0"})
        self.run_import({"a.zip": "1"})
        with self.import_while_the_base_root_is_read({"a.zip": "2"}):
            output = self.show()

        self.assertEqual(STARTS_FROM_A_FOLDER.findall(output), [str(self.during[0].pk)])
        self.assertIn(f":\n    {self.copy_of(self.during[0])}\n  All its files", output)

    def test_an_unreadable_file_of_an_import_that_ends_in_between(self):
        self.use_new_root(**{"a.zip": "0"})
        self.run_candidate_import("prepared")  # its step would be the rejection

        def refuse(path: Path) -> str:
            if self.during and self.during[0] and path.is_relative_to(self.copy_of(self.during[0])):
                raise PermissionError(13, "Permission denied", str(path))
            return path.read_text()

        with (
            self.import_while_the_base_root_is_read({"a.zip": "2"}),
            patch("counties.common.import_source_digests._hash", refuse),
        ):
            output = self.show()

        self.assertIn(
            f"The next import stops: [Errno 13] Permission denied: '{self.copy_of(self.during[0])}",
            output,
        )
        self.assertIn(f"If nobody can: delete this folder and {FULL_IMPORT}. Then", output)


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

    def test_a_zip_that_leads_nowhere(self):
        (self.root / "x.zip").symlink_to(self.root / "gone")

        self.assertIn("    x.zip: cannot be read: No such file or directory\n", self.show())

    def test_why_the_next_import_starts_from_the_download_folder(self):
        self.assertIn("itself: no import kept files for it.", self.show())
        self.run_import(fails=True)

        self.assertIn(
            "itself: no kept folder supplies its files to a later import.\n  Kept folders",
            self.show(),
        )
        self.assertIn(
            "to a later import.\n  Not checked: whether its files can be read.",
            self.show("--no-hash"),
        )

    def test_a_base_root_outside_the_registered_folders(self):
        base_root = self.root
        line = "Not checked: {}, which an import of " + FAKE_COUNTY + " also started from."
        for name in ("still there", "gone"):
            self.root = Path(tempfile.mkdtemp(dir=self.temp))
            with self.subTest(name):
                self.run_import()
                if name == "gone":
                    shutil.rmtree(self.root)
                outside, self.root = self.root, base_root

                output = self.show()

                self.assertEqual(output.count(line.format(outside)), name == "still there")
                self.assertNotIn(f": {outside}\n", output)

    def test_a_root_below_a_registered_one_is_named_as_the_newest_import_named_it(self):
        below = self.root / "history"
        below.mkdir()
        link = self.root / "link"
        link.symlink_to(below)
        base_root = self.root
        for self.root in (below, link):
            self.run_import()
        self.root = base_root

        output = self.show()

        self.assertIn(f"{FAKE_COUNTY} download folder: {link}\n", output)
        self.assertNotIn(f": {below}\n", output)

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
