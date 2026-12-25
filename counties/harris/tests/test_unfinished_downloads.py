"""What imports and ``etl_pipeline cleanup`` make of downloads that have not finished (#374)."""

import shutil
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from counties.common import import_source_digests as source_digests
from counties.common.import_source_digests import file_digest
from counties.common.models import ImportOperation
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings
from counties.harris.etl_pipeline.tests.test_source_reuse import _write_archive

ARCHIVE = "Real_acct_owner.zip"
PART = "Parcels.zip.part"

#: The nine archives of the HCAD source catalog, and the folders that they are extracted to.
NAMES = (
    "Real_acct_owner",
    "Real_acct_ownership_history",
    "Real_building_land",
    "Real_jur_exempt",
    "Code_description_real",
    "PP_files",
    "Code_description_pp",
    "Hearing_files",
    "Parcels",
)


class DownloadInProgressTests(TestCase):
    """An import runs while ``Parcels.zip`` is still arriving in the download folder."""

    def setUp(self):
        self.start()

    def start(self) -> None:
        """Start a case over: folders of its own, and no earlier import."""
        ImportOperation.objects.all().delete()
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(self.settings(**_runtime_settings(root)))
        self.downloads = Path(root) / "downloads"
        self.extracted = Path(root) / "extracted"
        # The only zip, and its name comes after the ``.part``: an import that reads both reads
        # the ``.part`` first.
        _write_archive(self.downloads / ARCHIVE)
        self.part = self.downloads / PART
        self.part.write_bytes(b"the first half")

    def run_import(self, *options: str) -> ImportOperation:
        call_command(
            "etl_pipeline",
            "run",
            "--skip-download",
            "--scope=property-only",
            "--year=2026",
            "--dry-run",
            *options,
            stdout=StringIO(),
        )
        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual(operation.status, "completed")
        return operation

    def copied(self, operation: ImportOperation, root: Path) -> set[str]:
        copy = root / ".imports" / str(operation.pk)
        return {str(path.relative_to(copy)) for path in copy.rglob("*") if path.is_file()}

    def test_an_import_leaves_it_out_and_does_not_touch_it(self):
        history = self.downloads / "assessment_history" / "2026"
        _write_archive(history / ARCHIVE)
        (history / "Hearing_files.zip.part").write_bytes(b"the first half")
        before = self.part.stat()

        operation = self.run_import()

        finished = {ARCHIVE, f"assessment_history/2026/{ARCHIVE}"}
        self.assertEqual(self.copied(operation, self.downloads), finished)
        self.assertEqual(set(operation.evidence["base_sources"][str(self.downloads)]), finished)
        self.assertEqual(self.part.read_bytes(), b"the first half")
        self.assertEqual(self.part.stat().st_mtime_ns, before.st_mtime_ns)

    def end_the_download_at(self, module, function: str):
        """Rename the ``.part`` when the import first calls ``function``, just before it runs."""
        real = getattr(module, function)

        def call(*args, **kwargs):
            if self.part.exists():
                self.part.rename(self.downloads / "Parcels.zip")
            return real(*args, **kwargs)

        return patch.object(module, function, call)

    def test_an_import_succeeds_when_the_download_ends_during_it(self):
        for moment, module, function in (
            ("while the folder is copied", shutil, "copy2"),
            ("while digests are read", source_digests, "_hash"),
        ):
            with self.subTest(moment):
                self.start()

                with self.end_the_download_at(module, function):
                    operation = self.run_import()

                self.assertIn(ARCHIVE, self.copied(operation, self.downloads))
                self.assertEqual((self.downloads / "Parcels.zip").read_bytes(), b"the first half")
                self.assertFalse(self.part.exists())

    def test_an_import_never_looks_at_the_unfinished_file(self):
        """Any look at it can fail, because the file can lose its name just before."""
        looked_at: set[str] = set()

        def recording(module, function: str):
            real = getattr(module, function)

            def call(path, *args, **kwargs):
                looked_at.add(Path(path).name)
                return real(path, *args, **kwargs)

            return patch.object(module, function, call)

        with (
            recording(source_digests, "_stat_key"),
            recording(source_digests, "_hash"),
            recording(shutil, "copy2"),
        ):
            self.run_import()

        self.assertIn(ARCHIVE, looked_at)
        self.assertNotIn(PART, looked_at)

    def import_that_kept_it(self) -> ImportOperation:
        """Run an import, then give it the ``.part`` as an import before #374 kept it."""
        operation = self.run_import()
        copy = self.downloads / ".imports" / str(operation.pk)
        shutil.copy2(self.part, copy / PART)
        for key, folder in (("base_sources", self.downloads), ("retained_source_digests", copy)):
            operation.evidence[key][str(folder)][PART] = file_digest(self.part)
        operation.save()
        return operation

    def test_an_import_does_not_take_the_one_that_an_earlier_import_kept(self):
        for case, change, expected in (
            ("it is still there", lambda: None, {ARCHIVE}),
            ("it has grown", lambda: self.part.write_bytes(b"more"), {ARCHIVE}),
            ("it is gone", lambda: self.part.unlink(), {ARCHIVE}),
            (
                "it is whole",
                lambda: self.part.rename(self.downloads / "Parcels.zip"),
                {ARCHIVE, "Parcels.zip"},
            ),
        ):
            with self.subTest(case):
                self.start()
                earlier = self.import_that_kept_it()
                change()

                operation = self.run_import()

                root = str(self.downloads)
                self.assertEqual(operation.evidence["reused_from"][root], str(earlier.pk))
                self.assertEqual(self.copied(operation, self.downloads), expected)
                self.assertEqual(set(operation.evidence["base_sources"][root]), expected)

    def test_an_extracted_file_with_such_a_name_is_a_source_like_any_other(self):
        placed = self.extracted / "Real_acct_owner"
        placed.mkdir(parents=True)
        shutil.unpack_archive(self.downloads / ARCHIVE, placed)
        (placed / "notes.part").write_text("from an archive")

        operation = self.run_import("--skip-extract")

        name = "Real_acct_owner/notes.part"
        self.assertIn(name, self.copied(operation, self.extracted))
        self.assertIn(name, operation.evidence["base_sources"][str(self.extracted)])


class CleanupTests(TestCase):
    """A download or an extraction that was killed leaves ``<name>.part`` or ``<name>.partial``."""

    #: What cleanup must keep: copies of imports, a history zip, and what an operator placed.
    OTHERS = {
        "downloads/.imports/1/Parcels.zip.part",
        "downloads/assessment_history/2026/Real_acct_owner.zip",
        "downloads/mine.zip.part",
        "extracted/.imports/1/Parcels.partial/a.txt",
        "extracted/mine.partial/a.txt",
    }

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(self.settings(**_runtime_settings(str(self.root))))

    def files(self) -> set[str]:
        return {
            str(path.relative_to(self.root))
            for folder in ("downloads", "extracted")
            for path in (self.root / folder).rglob("*")
            if path.is_file()
        }

    def test_cleanup_removes_the_unfinished_files_with_the_finished_ones(self):
        zips = {f"downloads/{name}.zip" for name in NAMES}
        parts = {f"downloads/{name}.zip.part" for name in NAMES}
        folders = {f"extracted/{name}/a.txt" for name in NAMES}
        partials = {f"extracted/{name}.partial/a.txt" for name in NAMES}
        for options, removed in (
            ((), folders | partials),
            (("--downloads",), zips | parts | folders | partials),
            (("--downloads", "--no-extracts"), zips | parts),
            (("--no-extracts",), set()),
        ):
            # A first download that was killed leaves no finished file beside the unfinished one.
            for before in (zips | parts | folders | partials, parts | partials):
                with self.subTest(options=options, finished_too=zips <= before):
                    for folder in ("downloads", "extracted"):
                        shutil.rmtree(self.root / folder, ignore_errors=True)
                    for name in before | self.OTHERS:
                        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
                        (self.root / name).write_text("x")

                    call_command("etl_pipeline", "cleanup", *options, stdout=StringIO())

                    self.assertEqual(self.files(), (before - removed) | self.OTHERS)
