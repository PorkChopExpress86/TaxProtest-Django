"""Two paths that lead to the same base root are the same folder (#414).

Each case runs imports of a fake county, one after another, over a base root that is named by its
own path or through a link. The Harris commands are in the county's test of the same name.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tests.fake_county import FAKE_COUNTY
from counties.common.tests.test_import_source_selection import UNAVAILABLE
from counties.common.tests.test_newest_copy_cleanup import NewestCopyTestCase

#: The two paths of a case, in the order in which they are first configured.
CHANGED = (("own path", "link"), ("link", "own path"))
UNCHANGED = (("own path", "own path"), ("link", "link"))


class SourceFolderSpellingTests(NewestCopyTestCase):
    @contextmanager
    def case(self, first: str, second: str, **files: str) -> Iterator[Path]:
        """Start over with the first path configured, and give the second one."""
        with self.subTest(first=first, second=second):
            self.use_new_root(**files)
            link = self.temp / f"link-{self.root.name}"
            link.symlink_to(self.root)
            paths = {"own path": self.root, "link": link}
            self.root = paths[first]
            yield paths[second]

    def test_what_is_stored_names_the_folder_as_configured(self):
        for paths in CHANGED:
            with self.case(*paths, **{"a.zip": "old"}) as second:
                first, prior = self.root, self.run_import({"a.zip": "new"})
                self.root = second

                operation = self.run_import()

                self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "new"})
                self.assertEqual(operation.evidence["reused_from"], {str(second): str(prior.pk)})
                prior.refresh_from_db()
                for root, each in ((first, prior), (second, operation)):
                    copy = str(root / ".imports" / str(each.pk))
                    self.assertEqual(list(each.evidence["base_sources"]), [str(root)])
                    self.assertEqual(each.evidence["working_sources"], [copy])
                    self.assertEqual(list(each.evidence["retained_source_digests"]), [copy])

    def test_a_newer_copy_made_under_the_other_path_wins(self):
        for paths in CHANGED:
            with self.case(*paths, **{"a.zip": "old"}) as second:
                first = self.root
                self.run_import({"a.zip": "1"})
                self.root = second
                self.run_import({"a.zip": "2"})
                self.root = first

                operation = self.run_import()

                self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "2"})

    def download_and_carry_on(self) -> tuple[ImportOperation, ImportOperation]:
        """Run an import that downloads "c new", and one that starts with it."""
        downloader = self.run_import({"c.zip": "c new"})
        follower = self.run_import()
        self.assertEqual(self.contents(self.copy_of(follower)), {"c.zip": "c new"})
        return downloader, follower

    def test_a_rejected_download_is_named_by_the_import_that_made_it(self):
        """Not by the rejected import that carried it on, which started with it."""
        for paths in CHANGED + UNCHANGED:
            with self.case(*paths, **{"c.zip": "c old"}) as second:
                downloader, follower = self.download_and_carry_on()
                for each in (downloader, follower):
                    ImportCandidate.objects.create(
                        operation=each,
                        county=FAKE_COUNTY,
                        state="rejected",
                        storage_schema=f"candidate_{each.pk.hex}",
                    )
                self.root = second

                self.assert_next_imports_say(
                    "the files of an import that ended rejected are not reused", downloader
                )

    def test_a_lost_download_is_named_by_the_import_that_made_it(self):
        for paths in CHANGED + UNCHANGED:
            with self.case(*paths, **{"c.zip": "c old"}) as second:
                downloader, follower = self.download_and_carry_on()
                for each in (downloader, follower):
                    shutil.rmtree(self.copy_of(each))
                self.root = second

                self.assert_next_imports_say(UNAVAILABLE, downloader, lost=follower)

    def test_a_cleanup_keeps_only_the_newest_copy_of_a_folder(self):
        for paths in CHANGED:
            with self.case(*paths, **{"a.zip": "old"}) as second:
                self.run_import({"a.zip": "1"})
                self.root = second
                newest = self.run_import({"a.zip": "2"})

                self.clean_up()

                self.assert_copies(newest)

    def test_an_import_of_which_only_the_publication_failed_counts_under_both_paths(self):
        for paths in CHANGED:
            with self.case(*paths, **{"a.zip": "old"}) as second:
                good = self.run_import({"a.zip": "new"})
                failed = self.run_candidate_import("prepared", fails=True)
                self.root = second

                self.clean_up()

                self.assert_copies(good, failed)

                operation = self._use_archive()

                self.assertEqual(operation.evidence["reused_from"], {str(second): str(failed.pk)})
                self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "new"})
                self.assertEqual((operation.status, operation.warnings), ("completed", []))

                self.clean_up()

                # The candidate that still waits keeps its files, and the copy before it goes.
                self.assert_copies(failed, operation)

    def assert_nothing_newer_after_a_cleanup(self, *, uses: str) -> None:
        """Run an import, a cleanup and two imports. None warns of a newer file than ``uses``."""
        for before in (lambda: None, self.clean_up, lambda: None):
            before()
            operation = self._use_archive()
            self.assertEqual((self.copy_of(operation) / "a.zip").read_text(), uses)
            self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_an_older_download_is_not_called_later_once_its_copy_expired(self):
        for paths in CHANGED:
            with self.case(*paths, **{"a.zip": "old"}) as second:
                self.run_import({"a.zip": "n1"})
                self.run_import({"a.zip": "n2"})
                self.run_import()  # so that the next import starts from another copy than n2's
                self.root = second

                self.assert_nothing_newer_after_a_cleanup(uses="n2")

    def test_a_download_before_the_operator_changed_the_base_file_is_not_called_later(self):
        for paths in CHANGED:
            with self.case(*paths, **{"a.zip": "old", "b.zip": "b"}) as second:
                self.run_import({"a.zip": "n1"})
                self.write(self.root, {"a.zip": "chosen"})
                self.run_import()
                self.write(self.root, {"a.zip": "old"})
                self.root = second

                self.assert_nothing_newer_after_a_cleanup(uses="old")

    def test_a_lost_copy_made_under_the_other_path_is_passed_over_and_reported(self):
        for paths in CHANGED:
            with self.case(*paths, **{"a.zip": "old"}) as second:
                self.run_import({"a.zip": "v1"})
                lost = self.run_import({"a.zip": "v2"})
                shutil.rmtree(self.copy_of(lost))
                self.root = second

                operation = self._use_archive()

                self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "v1"})
                (warning,) = operation.warnings
                self.assertIn(
                    f"which import {lost.pk} downloaded later: {UNAVAILABLE}",
                    warning,
                )


class RepointedLinkTests(NewestCopyTestCase):
    """One or two imports ran through a link to another folder, and it leads to the base root now.

    They kept their copies in the other folder, so the base root's own newest copy still counts.
    They can still cause a warning that a copy is unavailable, when a file was the same in both
    folders.
    """

    BASE = {"a.zip": "old"}
    OTHER_FOLDERS: dict[str, dict[str, str | None]] = {
        "the same files": {"a.zip": "old"},
        "different files": {"a.zip": "other"},
        "no files": {},
        "files of other names": {"b.zip": "b"},
    }

    def import_through_a_link(
        self,
        files: dict[str, str | None],
        downloads: dict[str, str | None] | None = None,
        *,
        times: int = 1,
    ) -> ImportOperation:
        """Import from another folder with ``files``, and point the link at the base root."""
        base_root = self.root
        self.other = Path(tempfile.mkdtemp(dir=self.temp))
        self.write(self.other, files)
        link = self.temp / f"link-{base_root.name}"
        link.symlink_to(self.other)
        self.root = link
        for _ in range(times):
            operation = self.run_import(downloads)
        self.root = base_root
        link.unlink()
        link.symlink_to(base_root)
        return operation

    def test_the_next_imports_start_from_the_base_root_s_own_copy(self):
        for case, files in self.OTHER_FOLDERS.items():
            with self.subTest(case):
                self.use_new_root(**self.BASE)
                self.run_import({"a.zip": "new"})
                self.import_through_a_link(files)

                for _ in range(2):
                    operation = self._use_archive()

                    self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "new"})
                    self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_a_cleanup_keeps_the_base_root_s_own_copy(self):
        for case, files in self.OTHER_FOLDERS.items():
            with self.subTest(case):
                self.use_new_root(**self.BASE)
                own = self.run_import({"a.zip": "new"})
                through_link = self.import_through_a_link(files)

                self.clean_up()

                self.assert_copies(own)
                self.assert_copies(through_link, root=self.other)
                self.assertEqual(self.contents(self.copy_of(self.run_import())), {"a.zip": "new"})

    def test_a_download_that_is_not_reused_is_still_reported(self):
        for case, files in self.OTHER_FOLDERS.items():
            with self.subTest(case):
                self.use_new_root(**self.BASE)
                failed = self.run_import({"a.zip": "new"}, fails=True)
                self.import_through_a_link(files, times=2)

                operation = self._use_archive()

                self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "old"})
                self.assertIn(
                    f"which import {failed.pk} downloaded later: the files of an import that "
                    "ended failed are not reused",
                    "".join(operation.warnings),
                )

    def test_a_download_of_the_same_version_elsewhere_does_not_hide_it(self):
        self.use_new_root(**self.BASE)
        self.run_import({"a.zip": "n1"})
        failed = self.run_import({"a.zip": "n2"}, fails=True)
        self.import_through_a_link({"a.zip": "old"}, {"a.zip": "n1"})

        operation = self._use_archive()

        self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "n1"})
        (warning,) = operation.warnings
        self.assertIn(
            f"which import {failed.pk} downloaded later: the files of an import that ended failed "
            "are not reused",
            warning,
        )
