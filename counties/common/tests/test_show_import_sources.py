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
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import copy_context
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
from counties.common.import_source_selection import (
    choose_sources,
    read_only_source_root,
    scratch_root,
    warn_of_newer_version,
    working_source_root,
)
from counties.common.import_states import CandidateState, LegacyOperationStatus, OperationStatus
from counties.common.import_writers import fail_operation
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
from counties.common.tests.fake_county import FAKE_COUNTY, fake_county_registration
from counties.common.tests.test_newest_copy_cleanup import NewestCopyTestCase
from counties.common.tests.test_scheduled_source_cleanup import clean_up, days_ago

UUID = r"[0-9a-f-]{36}"
STARTS_FROM_A_FOLDER = re.compile(rf"The next import starts from the folder of import ({UUID})")
STARTS_FROM_THE_BASE_ROOT = "The next import starts from the download folder itself"
STOPS = "The next import stops"
REMOVED = "Removed from the download folder since then, so the next import starts without"
FULL_IMPORT = "run a full import that downloads"
STEP = re.compile(
    r"(?:If nobody (?:has that version any more|can put that folder back|can)|To load newer ones): "
    r"(?!the step is not known|this command knows no step)(.*)\. Then run"
)
STEP_FOR_A_FOLDER = re.compile(
    r"If an import or a review stops because a file in it is lost for good: "
    r"(reject candidate \S+ \(\w+\)|(?:delete this folder and )?run .*? that downloads"
    r"|(?:delete this folder and )?run .*?folder held \([^)]*\))"
)
NOT_READ = (
    "Not checked: whether every file in the download folder can be read and has a name in valid "
    "UTF-8. If not, the next import stops."
)
REPEAT_IMPORT = (
    "run the fixture import again, with a download and the same folder options, for all that the "
    "folder held (2025, 2026)"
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

    def part_about_the_start(self, output: str) -> str:
        """What the output says about the start of an import from the download folder."""
        return output.split(f": {self.root}\n")[1].split("\n\n")[0]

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

        self.assertIn("Changed in the download folder since then, which wins: a.zip\n", output)
        self.assertIn(f"{REMOVED}: c.zip\n", output)

    def test_files_only_removed_from_the_download_folder_since(self):
        names = [f"{number}.zip" for number in range(1, 7)]
        self.use_new_root(**dict.fromkeys(("a.zip", *names), "old"))
        prior = self.run_import({"a.zip": "new"})
        self.write(self.root, dict.fromkeys(names))

        output = self.assert_the_next_import_starts_from(prior)

        self.assertNotIn("Changed in the", output)
        self.assertIn(f"{REMOVED}: 1.zip, 2.zip, 3.zip, 4.zip, 5.zip and 1 more\n", output)
        following = self.copy_of(ImportOperation.objects.latest("started_at"))
        self.assertEqual([path.name for path in following.iterdir()], ["a.zip"])

    def test_every_file_removed_from_the_download_folder_since(self):
        """The import before kept both files, and the next one still starts without them."""
        self.use_new_root(**{"a.zip": "old", "b.zip": "old"})
        prior = self.run_import()
        self.write(self.root, {"a.zip": None, "b.zip": None})

        output = self.assert_the_next_import_starts_from(None)

        self.assertIn(f"needs nothing that import {prior.pk} kept", output)
        self.assertIn(f"{REMOVED}: a.zip, b.zip\n", output)
        following = self.copy_of(ImportOperation.objects.latest("started_at"))
        self.assertEqual(list(following.iterdir()), [])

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

    def test_without_reading_the_files_nothing_is_said_to_be_removed(self):
        self.use_new_root()
        prior = self.run_import()
        shutil.rmtree(self.copy_of(prior))

        output = self.show("--no-hash")

        self.assertIn(f"needs nothing that import {prior.pk} kept", output)
        self.assertNotIn("Removed from", output)

    def test_a_folder_of_extracted_files_is_removed_when_none_of_its_files_is_left(self):
        files = {f"{folder}/{name}.txt": "old" for folder in "xyz" for name in ("one", "two")}
        self.use_new_root(**files)
        none = self.temp / "none"
        register(fake_county_registration(source_roots=lambda: (none, self.root)))
        prior = self.run_import(extracted=True)
        self.write(self.root, {"x/one.txt": None, "y/one.txt": None, "y/two.txt": None})

        output = self.show()

        self.assertEqual(STARTS_FROM_A_FOLDER.findall(output), [str(prior.pk)])
        self.assertIn(
            "Changed in the folder of extracted files since then, which wins: x\n", output
        )
        self.assertIn(
            "Removed from the folder of extracted files since then, so the next import starts "
            "without: y\n",
            output,
        )
        following = self.copy_of(self.run_import(extracted=True))
        self.assertEqual(
            [str(path.relative_to(following)) for path in sorted(following.rglob("*.txt"))],
            ["x/two.txt", "z/one.txt", "z/two.txt"],
        )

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
        self.assertEqual(
            re.findall("whether every file in the (.*) can be read", self.show("--no-hash")),
            ["download folder", "folder of extracted files", "folder of extracted files"],
        )


REJECT, DELETE_AND_IMPORT, IMPORT = "reject", "delete, full import", "full import"
DELETE_AND_REPEAT, REPEAT = "delete, repeat", "repeat"
ENDED, STOPPED, LIVE = "ended", "worker stopped", "still running"
REUSABLE = "failed, marked reusable"
#: What is wrong with the newest import's two folders. "Damaged" lacks a zip of the first one.
INTACT, DAMAGED, GONE, SECOND_GONE = "intact", "damaged", "both gone", "second gone"
UNRECORDED = "not recorded"
UNRECORDED_GONE = "not recorded, both gone"
UNRECORDED_SECOND_GONE = "not recorded, second gone"
RECORDED = (INTACT, DAMAGED, GONE, SECOND_GONE)
TROUBLES = (*RECORDED, UNRECORDED, UNRECORDED_GONE, UNRECORDED_SECOND_GONE)

#: The step when the next import would start from the newest one's folders, by whether the roots
#: are the registered ones and by its candidate's state. An intact folder needs none.
STEPS: dict[tuple[bool, str | None], dict[str, str | None]] = {
    **{
        (True, state): {
            DAMAGED: REJECT,
            GONE: REJECT,
            SECOND_GONE: REJECT,
            UNRECORDED: IMPORT,
            UNRECORDED_GONE: IMPORT,
            UNRECORDED_SECOND_GONE: IMPORT,
        }
        for state in ("prepared", "awaiting_review", "approved", "blocked")
    },
    **{
        (True, state): {
            DAMAGED: DELETE_AND_IMPORT,
            GONE: IMPORT,
            SECOND_GONE: IMPORT,
            UNRECORDED: IMPORT,
            UNRECORDED_GONE: IMPORT,
            UNRECORDED_SECOND_GONE: IMPORT,
        }
        for state in (None, "published")
    },
    (False, None): {
        DAMAGED: DELETE_AND_REPEAT,
        GONE: REPEAT,
        SECOND_GONE: REPEAT,
        UNRECORDED: REPEAT,
        UNRECORDED_GONE: None,  # nothing says what the folders held
        UNRECORDED_SECOND_GONE: REPEAT,
    },
}
#: The step under a folder of an import whose files no import starts from, by its candidate's
#: state: when its files were recorded, and when not. It has none for any other state.
STEPS_FOR_READ_FOLDERS = {
    "prepared": (REJECT, IMPORT),
    "awaiting_review": (REJECT, IMPORT),
    "approved": (REJECT, IMPORT),
    "published": (DELETE_AND_IMPORT, IMPORT),
    "superseded": (DELETE_AND_IMPORT, IMPORT),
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
        # For a root that was registered then, see the test of a root registered no more.
        return "only imports from the registered roots prepare a candidate"
    if not registered and recovery:
        return "a recovery starts from the registered roots"
    if not registered and status in ("partial", "prepared", "awaiting_review", "blocked"):
        return "without a candidate, a status of one is not used"
    if not registered and status in ("published", REUSABLE):
        return "no import from another root publishes, or marks its files"
    if recovery and state is None and status not in ("running", "failed"):
        return "a recovery that ends without a candidate has failed"
    if recovery and status in ("partial", "published", "validated"):
        return "a recovery does not publish, and does not end partial"
    if status in STATES_BESIDE and state not in STATES_BESIDE[status]:
        return "the status is saved with another candidate state, or without a candidate"
    if state == "preparing" and status not in ("running", "failed"):
        return "the transaction that saves the status ends the preparing"
    if how == ENDED:
        return "the end is saved with another status" if status == "running" else None
    if trouble in RECORDED:
        return "the files are recorded as the import ends"
    if status in ("completed", "completed_with_warnings", "partial", "validated", REUSABLE):
        return "the status is saved together with the end"
    if status == "failed" and state != "blocked":
        return "before its end, only an incomplete load is failed, and it blocks its candidate"
    if status == "blocked" and state == "rejected":
        return "the decision first ends the stopped import as failed"
    if how == LIVE and (
        (status, state) == ("published", "superseded")
        or (status != "published" and state in _DECIDED)
    ):
        return (
            "a decision or publication needs the county writer: an import that lost it with its "
            "database session counts here as a stopped one"
        )
    return None


class StepTableTests(ShowImportSourcesTestCase):
    """The step for every way in which the newest import can have ended, followed for real.

    Each import has two base roots with two files each. They hold version 0, one import kept
    version 1, and the newest one version 2. A download after it gives version 3.
    """

    def start_over(self, *, registered: bool) -> ImportOperation:
        self.use_new_root()
        base, extracted = self.root, Path(tempfile.mkdtemp(dir=self.temp))
        register(fake_county_registration(source_roots=lambda: (base, extracted)))
        self.registered = (base, extracted)
        self.names = ("a.zip", "b.zip")
        self.members = ("x/a.txt", "y/b.txt")
        self.roots = self.registered
        if not registered:
            self.roots = (base / "history", extracted / "history")
            self.names = ("2025/a.zip", "2026/b.zip")
            self.members = ("2025/a.txt", "2026/b.txt")
        self.root = self.roots[0]
        self.write(self.roots[0], dict.fromkeys(self.names, "0"))
        self.write(self.roots[1], dict.fromkeys(self.members, "0"))
        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            self.download("1")
        return operation

    def download(self, version: str) -> None:
        """Write ``version`` of every file into the running import's copies."""
        downloads, extracted = self.roots
        self.write(working_source_root(downloads), dict.fromkeys(self.names, version))
        self.write(
            working_source_root(extracted, extracted=True), dict.fromkeys(self.members, version)
        )

    def folders(self, operation: ImportOperation) -> tuple[Path, Path]:
        first, second = (root / ".imports" / str(operation.pk) for root in self.roots)
        return first, second

    def test_the_table(self):
        self.reviewer = get_user_model().objects.create_superuser("reviewer")
        reasons = set()
        seen = set()
        read = set()
        for case in product(
            (*OperationStatus, *LegacyOperationStatus, REUSABLE),
            (None, *CandidateState),
            (ENDED, STOPPED, LIVE),
            TROUBLES,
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
                if how == LIVE:
                    self.assert_no_step_while_it_runs(*case)
                elif self.assert_the_steps_work(*case):
                    seen.add((registered, state, trouble))
                elif trouble in (DAMAGED, UNRECORDED):
                    read.add(state)
        # Each reason is needed, and each entry of the two tables was met.
        self.assertEqual(len(reasons), 15)
        self.assertLessEqual({(*key, trouble) for key in STEPS for trouble in STEPS[key]}, seen)
        self.assertLessEqual(set(STEPS_FOR_READ_FOLDERS) - {"published"}, read)

    @contextmanager
    def newest(self, status: str, state: str | None, recovery: bool) -> Iterator[ImportOperation]:
        with audited_operation(FAKE_COUNTY, "recovery" if recovery else "fixture") as operation:
            self.download("2")
            operation.save()
            if state is not None:
                self.add_candidate(operation, state)
            yield operation

    def assert_no_step_while_it_runs(
        self,
        status: str,
        state: str | None,
        how: str,
        trouble: str,
        registered: bool,
        recovery: bool,
    ) -> None:
        self.start_over(registered=registered)
        with self.newest(status, state, recovery) as newest:
            newest.status = status
            newest.save()
            self.remove(newest, trouble)
            output = self.show()
            self.assertNotRegex(output, STEP)
            self.assertNotRegex(output, STEP_FOR_A_FOLDER)
        self.assert_the_next_import_agrees(self.show())

    def assert_the_steps_work(
        self,
        status: str,
        state: str | None,
        how: str,
        trouble: str,
        registered: bool,
        recovery: bool,
    ) -> bool:
        """Follow the steps. Say whether the next import would start from the newest one."""
        before = self.start_over(registered=registered)
        with self.newest(status, state, recovery) as newest:
            pass
        self.leave(newest, status, how, trouble)

        output = self.show()

        # Read before any step is followed, because following one changes it.
        steps = STEP.findall(output)
        under_folders = [
            (found := STEP_FOR_A_FOLDER.search(self.part_about(folder, about))) and found[1]
            for folder, about in zip(
                self.folders(newest), self.about_the_roots(output), strict=True
            )
            if folder.is_dir()
        ]
        is_start = any(start != str(before.pk) for start in self.starts(output).values())
        expected = STEPS[registered, state].get(trouble) if is_start else None
        recorded = trouble in RECORDED
        if is_start and recorded:
            under = STEPS[registered, state][DAMAGED]
        else:
            under = STEPS_FOR_READ_FOLDERS.get(state or "", (None, None))[not recorded]
        self.assertEqual({self.kind_of(step) for step in steps}, {expected} - {None}, output)
        self.assertEqual(
            [step and self.kind_of(step) for step in under_folders],
            [under] * len(under_folders),
            output,
        )
        self.assertEqual(
            "knows no step" in output,
            trouble in (UNRECORDED_GONE, UNRECORDED_SECOND_GONE) and not registered and is_start,
        )

        step = steps[0] if steps else None
        if step is None:
            self.assert_the_next_import_agrees(output)
            step = under_folders[0] if under_folders and trouble != INTACT else None
        if step is not None:
            self.follow(step, newest)
            # A rejected recovery only declines to go back, so its files are no newer download.
            declined = recovery and state in ("prepared", "awaiting_review", "approved")
            self.assert_no_newer_zip_is_lost(
                self.kind_of(step), except_of=newest if declined else None
            )
            after = self.show()
            self.assertNotRegex(after, STEP)
            self.assert_the_next_import_agrees(after)
        return is_start

    def leave(self, operation: ImportOperation, status: str, how: str, trouble: str) -> None:
        """Store how the import ended, and do the damage."""
        operation.status = status
        if status == REUSABLE:
            operation.status = "failed"
            operation.evidence["sources_reusable"] = True
        if how == STOPPED:
            operation.finished_at = None
        if trouble not in RECORDED:
            del operation.evidence["retained_source_digests"]
        operation.save()
        self.remove(operation, trouble)

    def remove(self, operation: ImportOperation, trouble: str) -> None:
        first, second = self.folders(operation)
        if trouble == DAMAGED:
            (first / self.names[0]).unlink()
        if trouble in (GONE, UNRECORDED_GONE):
            shutil.rmtree(first)
        if trouble in (GONE, UNRECORDED_GONE, SECOND_GONE, UNRECORDED_SECOND_GONE):
            shutil.rmtree(second)

    def add_candidate(self, operation: ImportOperation, state: str) -> None:
        ImportCandidate.objects.create(
            operation=operation,
            county=FAKE_COUNTY,
            state=state,
            storage_schema=f"{FAKE_COUNTY}_candidate_{operation.pk.hex}",
            published_at=timezone.now() if state in ("published", "superseded") else None,
        )

    def about_the_roots(self, output: str) -> list[str]:
        return [output.split(f": {root}\n")[1].split("\n\n")[0] for root in self.roots]

    def starts(self, output: str) -> dict[str, str]:
        """The import whose folder each root starts from. A root that is used itself has none."""
        return {
            str(root): named[1]
            for root, about in zip(self.roots, self.about_the_roots(output), strict=True)
            if (named := STARTS_FROM_A_FOLDER.search(about))
        } or {"": ""}

    @staticmethod
    def kind_of(step: str) -> str:
        kinds = {
            f"delete this folder and {FULL_IMPORT}": DELETE_AND_IMPORT,
            FULL_IMPORT: IMPORT,
            f"delete this folder and {REPEAT_IMPORT}": DELETE_AND_REPEAT,
            REPEAT_IMPORT: REPEAT,
        }
        return REJECT if step.startswith("reject candidate ") else kinds[step]

    def follow(self, step: str, newest: ImportOperation) -> None:
        """Do what ``step`` says about the newest import's folder."""
        kind = self.kind_of(step)
        if kind == REJECT:
            (named,) = re.findall(rf"reject candidate ({UUID}) ", step)
            self.reject(ImportCandidate.objects.get(pk=named))
            return
        if kind in (DELETE_AND_IMPORT, DELETE_AND_REPEAT):
            for candidate in ImportCandidate.objects.filter(operation=newest):
                with self.assertRaises(ImportReviewRejected):
                    self.reject(candidate)
            shutil.rmtree(self.folders(newest)[0])
        with audited_operation(FAKE_COUNTY, "the import of the step"):
            self.download("3")

    def reject(self, candidate: ImportCandidate) -> None:
        review_candidate(
            candidate,
            user=self.reviewer,
            reason="Its files are lost",
            decision="rejected",
            expected_binding=captured_binding(candidate),
        )

    def assert_no_newer_zip_is_lost(
        self, followed: str, *, except_of: ImportOperation | None
    ) -> None:
        """The next import uses the newest version on disk, or its warning names the newer one."""
        downloads = self.roots[0]
        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            for name in self.names:
                warn_of_newer_version(working_source_root(downloads) / name)
            working_source_root(self.roots[1], extracted=True)
        for name in self.names:
            used = (self.folders(operation)[0] / name).read_text()
            self.assertEqual(used, "1" if followed == REJECT else "3")
            for folder in (downloads / ".imports").iterdir():
                other = folder / name
                if except_of is not None and folder.name == str(except_of.pk):
                    continue
                if other.is_file() and other.read_text() > used:
                    self.assertIn(f"not {other} ", "".join(operation.warnings))

    def assert_the_next_import_agrees(self, output: str) -> None:
        starts = self.starts(output)
        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            working_source_root(self.roots[0])
            working_source_root(self.roots[1], extracted=True)
        self.assertEqual(operation.evidence.get("reused_from", {"": ""}), starts, output)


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
            str(self.copy_of(prior)),
            "missing: a.zip; changed: b.zip; added: c.zip",
            "restore the same version of the others",
            f"If nobody has that version any more: delete this folder and {FULL_IMPORT}. Then",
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

        outputs = (self.show("--no-hash"), self.assert_the_next_import_starts_from(None))
        for output in outputs:
            self.assertIn(f"itself, and needs nothing that import {prior.pk} kept.", output)
            part = self.part_about_the_start(output)
            self.assertEqual(NOT_READ in part, output == outputs[0])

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

    def test_a_candidate_of_a_root_that_is_registered_no_more(self):
        """A full import now uses the folder above, so neither step is known to repair this."""
        above, self.root = self.root, self.root / "downloads"
        self.write(self.root, {"a.zip": "old"})
        prior = self.run_candidate_import("prepared")
        (self.copy_of(prior) / "a.zip").unlink()
        self.root = above  # which is the registered download folder

        output = self.show()

        self.assertIn("missing: a.zip", output)
        self.assertIn("any more: this command knows no step that repairs it.", output)
        self.assertNotRegex(output, STEP)
        self.assertNotRegex(output, STEP_FOR_A_FOLDER)

    def test_an_added_file_that_cannot_be_read_is_to_be_removed(self):
        prior = self.run_import({"a.zip": "1"})
        added = self.copy_of(prior) / "b.zip"
        added.write_text("x")
        with patch("counties.common.import_source_digests._hash", self.refusing_to_read(added)):
            output = self.assert_the_next_import_stops(
                f"Remove that file: import {prior.pk} did not leave it there. Then run"
            )
        self.assertNotIn("If nobody can", output)
        self.assertNotIn("Make that file readable", output)

        added.unlink()
        self.assert_the_next_import_starts_from(prior)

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
                    self.assertEqual(NOT_READ in output, output == outputs[1])

                self.assert_the_next_import_starts_from(ending)

    def test_an_import_that_ends_just_after_it_was_found(self):
        # In a context of its own, like another process. The import and the command each keep
        # digests in a context variable, and overlapping in one context would leave it set for later
        # tests.
        other_process = copy_context()
        running = audited_operation(FAKE_COUNTY, "fixture")
        ending = other_process.run(running.__enter__)
        other_process.run(working_source_root, self.root)
        ending.status = "prepared"
        ending.save()

        def end_after_choosing(*args, **kwargs):
            selection = choose_sources(*args, **kwargs)
            if ImportOperation.objects.get(pk=ending.pk).finished_at is None:
                other_process.run(running.__exit__, None, None, None)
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

        self.assertIn(f"Import {running.pk} of {FAKE_COUNTY} is running.", output)
        self.assertEqual(STARTS_FROM_A_FOLDER.findall(output), [str(good.pk)])
        self.assertNotIn("is running", self.show())

    def test_it_says_that_a_county_writer_must_be_recovered(self):
        dead = self.run_import()
        CountyWriter.objects.filter(county=FAKE_COUNTY).update(operation=dead, backend_pid=1)

        self.assertIn(
            "until its county writer is recovered under Imports in Django admin. Import "
            f"{dead.pk} still holds it.",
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

    def assert_supplies(self, operation: ImportOperation, reason: str | None) -> None:
        about = self.part_about(self.copy_of(operation), self.show())
        answer = "yes" if reason is None else f"no, because {reason}"
        self.assertIn(f"Supplies its files to a later import: {answer}", about)
        self.assertEqual("lost for good" in about, reason is None, about)

    def test_an_older_folder_supplies_nothing_unless_the_newer_import_can_be_rejected(self):
        older = self.run_import({"a.zip": "1"})
        self.assert_supplies(older, None)
        newer = self.run_candidate_import("prepared")
        for state, reason in (
            ("prepared", None),
            ("awaiting_review", None),
            ("blocked", None),
            ("approved", None),
            ("published", "an import that took effect later counts instead"),
            ("rejected", None),
        ):
            with self.subTest(state):
                self.decide(newer, state)
                self.assert_supplies(older, reason)
        self.assertEqual(STARTS_FROM_A_FOLDER.findall(self.show()), [str(older.pk)])

        newest = self.run_import({"a.zip": "3"})
        self.assert_supplies(older, "an import that took effect later counts instead")
        self.assert_supplies(newest, None)

    def test_an_older_folder_supplies_nothing_when_the_newest_one_is_gone(self):
        """The next import does not go back to it, but starts from the download folder itself."""
        self.write(self.root, {"a.zip": "0"})
        older = self.run_import({"a.zip": "1"})
        newest = self.run_import({"a.zip": "2"})
        shutil.rmtree(self.copy_of(newest))

        self.assert_supplies(older, "an import that took effect later counts instead")

        self.assertNotIn("reused_from", self.run_import().evidence)

    def test_a_registered_folder_inside_the_other_one(self):
        """The deeper one says what a folder below both of them holds."""
        for inner_is_extracted in (True, False):
            with self.subTest(inner_is_extracted=inner_is_extracted):
                self.use_new_root(**{"in/history/x/1.txt": "old", "in/history/x/2.txt": "old"})
                outer, inner = self.root, self.root / "in"
                roots = (outer, inner) if inner_is_extracted else (inner, outer)
                register(fake_county_registration(source_roots=lambda roots=roots: roots))
                self.root = inner / "history"
                prior = self.run_import(extracted=inner_is_extracted)
                self.write(self.root, {"x/1.txt": "new"})

                about = self.show().split(f": {self.root}\n")[1].split("\n\n")[0]

                named = STARTS_FROM_A_FOLDER.findall(about)
                self.assertEqual(named, [] if inner_is_extracted else [str(prior.pk)])
                operation = self.run_import(extracted=inner_is_extracted)
                self.assertEqual("reused_from" in operation.evidence, not inner_is_extracted)

    def test_a_folder_that_no_import_made(self):
        for name in ("not an id", "9a9fbf1e-6a0c-4b8e-8f39-0f4a7f1f2c11"):
            (self.root / ".imports" / name).mkdir(parents=True)

        output = self.show()

        self.assertEqual(output.count("no, because no import of the county has this id"), 2)

    def test_which_folders_no_cleanup_removes(self):
        """A cleanup long after the imports shows that the command is right."""
        registered = self.root
        old = self.run_import({"a.zip": "1"})
        with audited_operation(FAKE_COUNTY, "fixture") as scratch:
            scratch_root(self.root).mkdir(parents=True)
            about = self.part_about(self.copy_of(scratch), self.show())
            self.assertNotIn("No cleanup", about, "It can still note its folder.")
            # As when its database session ended while its worker goes on.
            with patch("counties.common.import_writers._lock_held", return_value=False):
                output = self.show()
            self.assertIn(f"Import {scratch.pk} still holds it.", output)
            self.assertNotIn("No cleanup", self.part_about(self.copy_of(scratch), output))
        # Killed: what an import notes is stored only when it ends or prepares a candidate.
        killed = self.run_import()
        ImportOperation.objects.filter(pk=killed.pk).update(
            status="running", finished_at=None, evidence={}
        )
        about = self.part_about(self.copy_of(killed), self.show())
        self.assertIn("No cleanup", about)
        killed.refresh_from_db()
        fail_operation(killed, "Its worker stopped")
        newest = self.run_import({"a.zip": "2"})
        unknown = registered / ".imports" / "9a9fbf1e-6a0c-4b8e-8f39-0f4a7f1f2c11"
        self.write(unknown, {"a.zip": "3"})
        below = self.root = registered / "history"
        self.write(below, {"b.zip": "1"})
        old_below = self.run_import()
        newest_below = self.run_import({"b.zip": "2"})

        self.root = registered
        output = self.show()
        said = {
            folder
            for part in output.split("    /")[1:]
            if "No cleanup removes this folder" in part
            and (folder := Path("/" + part.splitlines()[0])).parent.name == ".imports"
        }

        never = {unknown, self.copy_of(scratch), self.copy_of(killed)} | {
            below / ".imports" / str(operation.pk) for operation in (old_below, newest_below)
        }
        self.assertEqual(said, never)
        self.clean_up()
        self.assertFalse(self.copy_of(old).exists())
        for folder in (self.copy_of(newest), *never):
            self.assertTrue(folder.is_dir(), folder)

    def test_a_cleanup_and_an_import_killed_with_a_candidate(self):
        """A cleanup takes the folder 90 days after its candidate was superseded or rejected."""
        for state in CandidateState:
            with self.subTest(state.value):
                self.use_new_root(**{"a.zip": "1"})
                killed = self.run_candidate_import(state.value)
                about = self.part_about(self.copy_of(killed), self.show())
                self.assertNotIn("No cleanup", about, "Its end is recorded.")
                ImportOperation.objects.filter(pk=killed.pk).update(finished_at=None)
                if state == "preparing":
                    ImportOperation.objects.filter(pk=killed.pk).update(status="running")
                ImportCandidate.objects.update(
                    storage_schema=f"{FAKE_COUNTY}_candidate_{killed.pk.hex}"
                )

                about = self.part_about(self.copy_of(killed), self.show())
                self.assertNotIn("No cleanup", about)

                for text in ("2", "3"):  # the next import, and a newer copy than any other
                    self.run_import({"a.zip": text})
                ImportOperation.objects.filter(finished_at__isnull=False).update(
                    finished_at=days_ago(91)
                )
                if state in ("preparing", "blocked"):
                    self.decide(killed, "rejected")
                clean_up(FAKE_COUNTY)
                waits = state in ("prepared", "awaiting_review", "approved", "published")
                self.assertEqual(self.copy_of(killed).exists(), waits)

    def test_a_cleanup_removes_a_folder_noted_through_a_link(self):
        link = self.temp / "link"
        link.symlink_to(self.root)
        registered, self.root = self.root, link
        old = self.run_import({"a.zip": "1"})
        self.root = registered
        self.run_import({"a.zip": "2"})

        self.assertNotIn("No cleanup", self.part_about(self.copy_of(old), self.show()))

        self.clean_up()
        self.assertFalse(self.copy_of(old).exists())

    def test_an_older_folder_supplies_when_the_newest_may_be_in_another_folder(self):
        """An import passes over the newer one."""
        older = self.run_import({"a.zip": "1"})
        base_root, self.root = self.root, self.temp / "link"
        self.root.symlink_to(tempfile.mkdtemp(dir=self.temp))
        self.run_import({"a.zip": "2"})
        self.root.unlink()
        self.root.symlink_to(base_root)
        self.root = base_root

        self.assert_supplies(older, None)
        self.assert_the_next_import_starts_from(older)

    def test_a_name_that_is_not_utf_8_in_the_download_folder_stops_an_import(self):
        for earlier in ("none", "kept"):
            with self.subTest(earlier):
                self.use_new_root(**{"a.zip": "old"})
                if earlier == "kept":
                    self.run_import()
                bad = self.root / os.fsdecode(b"caf\xe9.zip")
                bad.write_text("x")

                output = self.assert_the_next_import_stops(
                    rf"The next import stops: The name of {self.root}/caf\xe9.zip is not valid "
                    "UTF-8. Rename or remove the file, then import again."
                )

                self.assertNotIn("If nobody can", output)
                self.assertIn(NOT_READ, self.show("--no-hash"))
                bad.unlink()
                self.assert_an_import_starts_where_the_command_says()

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
            f"to a later import.\n  {NOT_READ}",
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
        self.assertIn("in that folder are missing, changed, added or unreadable, and", output)
        self.assertIn(" since. If all changed, the next import", output)
        self.assertNotIn("as that import left them", output)
        self.assertIn(NOT_READ, self.part_about_the_start(output))

        shutil.rmtree(self.copy_of(prior))
        output = self.show("--no-hash")
        self.assertIn(STARTS_FROM_THE_BASE_ROOT, output)
        self.assertIn("another version of every file that import kept", output)
        self.assertIn(NOT_READ, self.part_about_the_start(output))

    def test_every_county_is_shown_by_default(self):
        output = show("--no-hash")

        for county in ("brazos", "harris", FAKE_COUNTY):
            self.assertIn(f"{county} download folder: ", output)
