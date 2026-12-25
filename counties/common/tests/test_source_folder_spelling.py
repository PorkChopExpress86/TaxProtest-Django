"""Two paths that lead to the same base root are the same folder (#414).

Each case runs imports of a fake county, one after another, over a base root that is named by its
own path or through a link. The Harris commands are in the county's test of the same name.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from counties.common.tests.test_import_writers import UNAVAILABLE
from counties.common.tests.test_newest_copy_cleanup import NewestCopyTestCase

#: The path configured for the first imports of a case, then the one for the rest.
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

    def test_a_lost_download_is_named_by_the_import_that_made_it(self):
        """Not by the import that carried it on, which started with it."""
        for paths in CHANGED + UNCHANGED:
            with self.case(*paths, **{"c.zip": "c old"}) as second:
                downloader = self.run_import({"c.zip": "c new"})
                follower = self.run_import()
                self.assertEqual(self.contents(self.copy_of(follower)), {"c.zip": "c new"})
                shutil.rmtree(self.copy_of(follower))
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
