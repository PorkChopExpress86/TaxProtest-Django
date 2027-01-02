"""``show_import_sources`` names the folders that a real Brazos import starts from.

An older zip lies in the download folder. After each import that downloads a newer one, the command
runs, and then an enrichment without a download, which loads the files it starts from.
"""

from __future__ import annotations

import re
import shutil
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import connection

from counties.brazos.models import PropertyAccount
from counties.brazos.tests.test_bcad_archives import (
    CAD_LINK,
    GIS_LINK,
    JULY,
    NESTED_SEPTEMBER,
    NEWER_LONGITUDE,
    NEWER_PARCELS,
    NEWER_VALUE,
    OLDER_LONGITUDE,
    OLDER_PARCELS,
    OLDER_VALUE,
    YEAR,
    EnrichmentTestCase,
    certified_archive_name,
)
from counties.brazos.tests.test_files_after_recovery import (
    CAD,
    EARLIER,
    FIRST,
    KEPT,
    PARCELS,
    REFRESH,
    SECOND,
    THIRD,
    Export,
    RecoveredFilesTestCase,
    sha256,
)
from counties.common.models import ImportCandidate, ImportOperation


class ShowBrazosImportSourcesTests(EnrichmentTestCase):
    def show(self) -> str:
        output = StringIO()
        call_command("show_import_sources", county="brazos", stdout=output)
        return output.getvalue()

    def assert_an_import_starts_where_the_command_says(
        self, expected: ImportOperation | None
    ) -> None:
        output = self.show()
        named = re.findall(r"The next import starts from the folder of import (\S+):", output)
        self.assertEqual(named, [str(expected.pk)] * 2 if expected else [], output)
        themselves = re.findall(r"The next import starts from the .* itself", output)
        self.assertEqual(len(themselves), 0 if expected else 2, output)

        operation = self.apply()

        reused = {
            str(root): str(expected.pk) for root in (self.downloads, self.extracted) if expected
        }
        self.assertEqual(operation.evidence.get("reused_from", {}), reused)

    def stage_an_older_gis_zip(self) -> bytes:
        """Put the older zip in the download folder, and return a newer one."""
        self.stage_gis(NEWER_PARCELS, newer=True)
        newer = self.gis_archive.read_bytes()
        self.stage_gis(OLDER_PARCELS)
        return newer

    def test_before_any_import(self):
        self.stage_an_older_gis_zip()

        self.assert_an_import_starts_where_the_command_says(None)

    def test_an_enrichment_rejected_by_its_threshold(self):
        """It ended ``failed``, but its download is used. Any other failed one is not."""
        newer = self.stage_an_older_gis_zip()
        PropertyAccount.objects.create(prop_id="000000099999", tax_year=self.TARGET)
        for error, expected, longitude in (
            ("below the required threshold", True, NEWER_LONGITUDE),
            ("disk", False, OLDER_LONGITUDE),
        ):
            with self.subTest(error):
                ImportOperation.objects.all().delete()
                with (
                    self.portal(GIS_LINK, newer),
                    self.assertRaisesMessage((CommandError, OSError), error),
                    patch(
                        "counties.brazos.coordinate_enrichment.record_sources",
                        side_effect=None if expected else OSError("disk"),
                    ),
                ):
                    self.apply("--minimum-match-rate", "0.9", "--force", download=True)
                enrichment = self.latest_enrichment()
                self.assertEqual(enrichment.status, "failed")

                self.assert_an_import_starts_where_the_command_says(
                    enrichment if expected else None
                )

                self.assertEqual(self.longitude(self.TARGET), longitude)

    def test_an_import_of_which_only_the_publication_failed(self):
        self.stage_an_older_gis_zip()
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)
        newer = (self.downloads / certified_archive_name(YEAR)).read_bytes()
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.publish("load_brazos_cad")

        def fail(execute, sql, params, many, context):
            if sql.startswith("ALTER TABLE") and "SET SCHEMA public" in sql:
                raise OSError("Publication connection interrupted")
            return execute(sql, params, many, context)

        for state in ("prepared", "published"):
            with self.subTest(state):
                with (
                    self.portal(CAD_LINK, newer),
                    connection.execute_wrapper(fail),
                    self.assertRaisesMessage(OSError, "Publication connection interrupted"),
                ):
                    self.run_command(
                        "load_brazos_cad", "--year", str(YEAR), "--force", download=True
                    )
                failed = ImportOperation.objects.latest("started_at")
                if state == "published":
                    self._apply_as_reviewer(failed)
                self.activate_target()
                self.assertEqual((failed.status, failed.candidate.state), ("failed", state))
                self.assertIn(f"; candidate {failed.candidate.pk} {state}", self.show())

                self.assert_an_import_starts_where_the_command_says(failed)

                self.publish("load_brazos_cad")

    def _apply_as_reviewer(self, operation: ImportOperation) -> None:
        user, _ = get_user_model().objects.get_or_create(
            username="reviewer", defaults={"is_staff": True, "is_superuser": True}
        )
        self.client.force_login(user)
        self._apply(operation.candidate)
        operation.candidate.refresh_from_db()


class LostFilesWithOtherYearsOfferedTests(RecoveredFilesTestCase):
    """The steps of ``docs/guides/DATABASE.md`` when BCAD lists no GIS archive of the year."""

    PUBLISHED = FIRST
    NEXT_YEAR = Export(5, year=2027)

    def lose_the_certified_zip(self, newest: ImportOperation) -> Path:
        """Delete it from the newest import's folder, check the step, and return the folder."""
        folder = self.downloads / ".imports" / str(newest.pk)
        (folder / self.PUBLISHED.names[0]).unlink()
        with self.assertRaisesMessage(RuntimeError, "missing: bcad_certified_2026.zip"):
            self.run_import(CAD, KEPT)
        output = self.show()
        self.assertIn(
            f"    {folder}\n    missing: bcad_certified_2026.zip\n  Put the files back", output
        )
        self.assertIn("more: delete this folder and run a full import that downloads. ", output)
        return folder

    def show(self) -> str:
        output = StringIO()
        call_command("show_import_sources", county="brazos", stdout=output)
        return output.getvalue()

    def assert_the_refresh_fails(self) -> None:
        self.offered = (self.PUBLISHED, self.NEXT_YEAR)
        self.without_layer = (self.PUBLISHED,)
        self.assert_fails(
            REFRESH, "--year", "2026", "--force", error="BCAD lists no GIS archive for 2026"
        )

    def test_a_newer_gis_archive_beside_that_of_the_published_year(self):
        """The refresh with ``--year`` downloads both files of the published year again (#693)."""
        published = self.publish_export(self.PUBLISHED)
        shutil.rmtree(self.lose_the_certified_zip(published))
        self.offered = (self.PUBLISHED, self.NEXT_YEAR)

        self.run_import(REFRESH, "--year", "2026", "--force")

        self.assertEqual(set(self.downloaded[-2:]), set(self.PUBLISHED.names), self.downloaded)
        self.assert_home(self.PUBLISHED, parcels=True)
        self.assertNotIn("The next import stops", self.show())

    def test_both_zips_of_the_published_year_from_disk(self):
        published = self.publish_export(self.PUBLISHED)
        east = self.longitude(2026)
        folder = self.lose_the_certified_zip(published)
        shutil.copy(folder / self.PUBLISHED.names[1], self.downloads)
        shutil.rmtree(folder)
        self.assert_the_refresh_fails()
        self.assertEqual(self.longitude(2026), east)
        self.place_certified_zip(self.PUBLISHED)

        operation = self.run_import(REFRESH, KEPT, "--year", "2026")

        self.assert_published(operation, self.PUBLISHED)
        self.assertNotIn("The next import stops", self.show())

    # ------------------------------------- which version the refresh from disk takes (#782)

    def place(self, *contents: bytes) -> None:
        """Put these zips of the published year in the download folder, the certified one first."""
        for name, content in zip(FIRST.names, contents, strict=False):
            (self.downloads / name).write_bytes(content)

    def assert_used(
        self, certified: Export, parcels: Export, *, kept: ImportOperation | None, placed: str = ""
    ) -> ImportOperation:
        """The refresh publishes these versions without a warning, and ``show`` tells them before.

        ``kept`` is the import whose folder it names, and ``placed`` the zips that it says win over
        those in there. Without ``kept`` all are from the download folder.
        """
        output = self.show().partition("\n\n")[0]  # The part about the download folder.
        start = f"the folder of import {kept.pk}:" if kept else "the download folder itself"
        self.assertIn(f"The next import starts from {start}", output)
        self.assertEqual(
            re.findall(r"Changed in the download folder since then, which wins: (.*)", output),
            [placed] if placed else [],
        )

        operation = self.run_import(REFRESH, KEPT, "--year", "2026")

        candidate = ImportCandidate.objects.get(operation=operation)
        self.assertEqual((candidate.state, operation.warnings), ("published", []))
        self.assertEqual(
            {
                Path(each["path"]).name: each["sha256"]
                for each in candidate.sources
                if each["path"].endswith(".zip")
            },
            {
                FIRST.names[0]: sha256(certified.certified),
                FIRST.names[1]: sha256(parcels.parcels),
            },
        )
        home = PropertyAccount.objects.get(tax_year=2026)
        self.assertEqual(home.assessed_value, certified.value)
        return operation

    def test_an_unchanged_zip_gives_way_to_the_kept_one(self):
        """The newer zips that a recovery replaced are not loaded, also when put there again."""
        first = self.publish_export(FIRST)
        self.place(SECOND.certified, SECOND.parcels)
        self.assert_used(SECOND, SECOND, kept=None)
        recovery = self.restore_and_apply(first)

        again = self.assert_used(FIRST, FIRST, kept=recovery)
        self.place(SECOND.certified, SECOND.parcels)
        self.assert_used(FIRST, FIRST, kept=again)

    def test_an_unchanged_older_zip_is_loaded_again_after_a_recovery(self):
        self.place(FIRST.certified, FIRST.parcels)
        first = self.assert_used(FIRST, FIRST, kept=None)
        second = self.publish_export(SECOND, REFRESH, "--force")
        self.place(FIRST.certified, FIRST.parcels)
        self.assert_used(SECOND, SECOND, kept=second)

        recovery = self.restore_and_apply(first)

        self.assert_used(FIRST, FIRST, kept=recovery)

    def test_a_changed_zip_wins_over_the_kept_one(self):
        """Each zip by itself, also an older one."""
        second = self.publish_export(SECOND)
        certified, parcels = FIRST.names
        self.place(FIRST.certified)
        mixed = self.assert_used(FIRST, SECOND, kept=second, placed=certified)
        self.place(FIRST.certified, FIRST.parcels)
        self.assert_used(FIRST, FIRST, kept=mixed, placed=parcels)
        self.place(THIRD.certified, THIRD.parcels)
        self.assert_used(THIRD, THIRD, kept=None)

    def make_it_count_as_changed(self, kept: ImportOperation, *names: str) -> ImportOperation:
        """The guide's steps for these zips of the download folder. Return the dry run."""
        folder = self.downloads / ".imports" / str(kept.pk)
        certified, layer = FIRST.names
        saved = {name: (self.downloads / name).read_bytes() for name in names}
        if not (folder / layer).exists():
            saved[layer] = (self.downloads / layer).read_bytes()
            (self.downloads / layer).unlink()
        for name in names:
            if (folder / name).exists():
                shutil.copy(folder / name, self.downloads)
        home = PropertyAccount.objects.values().get(tax_year=2026)

        dry_run = self.run_import(CAD, KEPT, "--year", "2026", "--dry-run")

        self.assertFalse(ImportCandidate.objects.filter(operation=dry_run).exists())
        self.assertEqual(PropertyAccount.objects.values().get(tax_year=2026), home)
        for name, content in saved.items():
            (self.downloads / name).write_bytes(content)
        return dry_run

    def test_an_unchanged_zip_that_was_never_published(self):
        """A dry run with the kept zip in its place makes each zip count as changed."""
        self.place(FIRST.certified, FIRST.parcels)
        kept = self.publish_export(SECOND, REFRESH, "--force")

        for name, parcels in zip(FIRST.names, (SECOND, FIRST), strict=True):
            dry_run = self.make_it_count_as_changed(kept, name)
            kept = self.assert_used(FIRST, parcels, kept=dry_run, placed=name)

    def recover_without_the_gis_zip(self) -> ImportOperation:
        """Restore a roll that had no GIS zip of its year, and lose the files it replaced."""
        first = self.publish_export(FIRST, CAD)
        self.place(SECOND.certified, SECOND.parcels)
        second = self.run_import(REFRESH, KEPT, "--year", "2026")
        recovery = self.restore_and_apply(first)
        shutil.rmtree(self.downloads / ".imports" / str(second.pk))
        return recovery

    def test_an_unchanged_zip_that_a_recovery_cannot_bring_back(self):
        recovery = self.recover_without_the_gis_zip()
        certified, layer = FIRST.names

        dry_run = self.make_it_count_as_changed(recovery, layer)
        mixed = self.assert_used(FIRST, SECOND, kept=dry_run, placed=layer)
        dry_run = self.make_it_count_as_changed(mixed, certified)
        self.assert_used(SECOND, SECOND, kept=dry_run, placed=certified)

    def test_both_unchanged_zips_that_a_recovery_cannot_bring_back(self):
        recovery = self.recover_without_the_gis_zip()

        self.make_it_count_as_changed(recovery, *FIRST.names)

        self.assert_used(SECOND, SECOND, kept=None)

    def test_the_kept_gis_zip_is_of_an_earlier_year(self):
        """That zip does not stand in for the one of the published year."""
        self.publish_export(EARLIER)
        recovery = self.recover_without_the_gis_zip()
        kept = self.downloads / ".imports" / str(recovery.pk)
        self.assertEqual([each.name for each in kept.glob("bcad_gis_*")], [EARLIER.names[1]])

        dry_run = self.make_it_count_as_changed(recovery, FIRST.names[0])

        self.assert_used(SECOND, SECOND, kept=dry_run, placed=", ".join(FIRST.names))

    def test_an_unchanged_zip_without_a_kept_one_stops_the_refresh(self):
        """The recovery left the replaced GIS zip out, and the restored dataset had none."""
        first = self.publish_export(FIRST, CAD)
        self.place(SECOND.certified, SECOND.parcels)
        self.assert_used(SECOND, SECOND, kept=None)
        self.restore_and_apply(first)
        self.assertNotIn("Changed in the download folder", self.show())

        self.assert_fails(REFRESH, KEPT, "--year", "2026", error="no BCAD GIS archive")

    def test_the_gis_zip_after_load_brazos_cad(self):
        published = self.publish_export(self.PUBLISHED)
        east = self.longitude(2026)
        folder = self.lose_the_certified_zip(published)
        shutil.copy(folder / self.PUBLISHED.names[1], folder.parent.parent)
        shutil.rmtree(folder)
        self.assert_the_refresh_fails()

        self.run_import(CAD, "--year", "2026", "--force")
        self.assertIsNone(self.longitude(2026))
        self.run_import(PARCELS, KEPT, "--year", "2026")

        self.assertEqual(self.longitude(2026), east)
        self.assertNotIn("The next import stops", self.show())

    def test_the_gis_zip_is_of_an_earlier_year(self):
        self.publish_export(self.PUBLISHED, CAD)
        self.offered = (EARLIER,)
        enrich = ("--year", "2026", "--source-year", "2025", "--apply")
        rate = ("--minimum-match-rate", "0.5")
        enriched = self.run_import("enrich_brazos_coordinates", *enrich, *rate, "--force")
        east = self.longitude(2026)
        self.assertIsNotNone(east)
        folder = self.lose_the_certified_zip(enriched)
        shutil.copy(folder / EARLIER.names[1], folder.parent.parent)
        shutil.rmtree(folder)
        self.assert_the_refresh_fails()

        self.run_import(CAD, "--year", "2026", "--force")
        self.assertIsNone(self.longitude(2026))
        self.run_import("enrich_brazos_coordinates", *enrich, KEPT, *rate)

        self.assertEqual(self.longitude(2026), east)
        self.assertNotIn("The next import stops", self.show())

    def test_the_gis_zip_went_with_the_folder(self):
        """Stopping at the refresh keeps the coordinates, and the next step would lose them."""
        published = self.publish_export(self.PUBLISHED)
        folder = self.downloads / ".imports" / str(published.pk)
        shutil.rmtree(folder)
        self.assertIn("put that folder back: run a full import that downloads.", self.show())

        self.assert_the_refresh_fails()  # it compares the published rows

        self.assertIsNotNone(self.longitude(2026))
        self.run_import(CAD, "--year", "2026", "--force")
        self.assertIsNone(self.longitude(2026))
        with self.assertRaisesMessage(CommandError, "archive not found"):
            self.run_import(PARCELS, KEPT, "--year", "2026")
