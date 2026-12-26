"""``show_import_sources`` names the folders that a real Harris import starts from.

Each case runs the county's commands, then this one, and then an import without a download. The
cases with lost files follow the step that the command names.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from unittest.mock import patch

from django.test import override_settings

from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.harris.etl_pipeline.completeness import CompletenessFailure, CompletenessReport
from counties.harris.models import BuildingDetail
from counties.harris.tests.test_assessment_history_sources import REAL_ZIP, real_account_text
from counties.harris.tests.test_default_import_year import (
    AREAS,
    BUILDINGS,
    OWNERS,
    buildings_zip,
    zipped,
)
from counties.harris.tests.test_newest_copy_cleanup import BUILDINGS_ONLY, FULL, NewestCopyCase

START = re.compile(r"  The next import starts from the (folder of import (\S+):|.* itself)")


class ShowHarrisImportSourcesTests(NewestCopyCase):
    def show(self) -> str:
        return "\n".join(self.call("show_import_sources", "--county", "harris"))

    def starts(self, output: str) -> dict[str, str | None]:
        """The import whose folder each base root starts from, or ``None`` for the root itself."""
        found: dict[str, str | None] = {}
        for root, about in re.findall(
            r"^harris [a-z ]+: (\S+)\n(.*?)(?=\n\n)", output, re.M | re.S
        ):
            start = START.search(about)
            assert start is not None, about
            found[root] = start[2]
        return found

    def assert_an_import_starts_where_the_command_says(
        self, *command: str, expected: ImportOperation | None
    ) -> None:
        output = self.show()
        starts = self.starts(output)
        self.assertEqual(
            starts,
            {
                str(self.root / name): str(expected.pk) if expected else None
                for name in ("downloads", "extracted")
            },
            output,
        )

        self.call(*command, "--skip-download")

        reused = self.last_operation().evidence.get("reused_from", {})
        self.assertEqual({root: reused.get(root) for root in starts}, starts)

    def publish_newer_buildings_than_the_download_folder_has(self) -> ImportOperation:
        self.place("Real_building_land.zip", buildings_zip(2025))
        self.publish(2026)
        return self.last_operation()

    def blocked(self) -> None:
        failure = CompletenessFailure("Quality Code", "Quality Code: only 0.0% populated")
        with patch(
            "counties.harris.etl_pipeline.orchestrator.check_harris_completeness",
            return_value=CompletenessReport(lines=(), failures=(failure,)),
        ):
            self.call(*FULL, "--allow-partial")

    def failed_before_a_candidate(self) -> None:
        with (
            patch(
                "counties.harris.management.commands.load_gis_data.record_sources",
                side_effect=OSError("disk"),
            ),
            self.assertRaises(OSError),
        ):
            self.call("load_gis_data")
        self.assertEqual(self.last_operation().status, "failed")

    def test_after_each_kind_of_import(self):
        published = self.publish_newer_buildings_than_the_download_folder_has()
        self.failed_before_a_candidate()
        self.assert_an_import_starts_where_the_command_says("load_gis_data", expected=published)
        for case in (
            lambda: self.call("load_gis_data"),
            lambda: self.call(*BUILDINGS_ONLY, "--dry-run"),
            lambda: self.call(*FULL, "--prepare-only"),
            self.blocked,
        ):
            case()
            self.assert_an_import_starts_where_the_command_says(
                "load_gis_data", expected=self.last_operation()
            )

    def test_a_recovery_counts_once_it_is_applied(self):
        first = self.publish_newer_buildings_than_the_download_folder_has()
        self.call(*FULL)
        second = self.last_operation()
        recovery = self.recover(first)
        self.assertEqual(recovery.candidate.state, "prepared")
        self.assert_an_import_starts_where_the_command_says("load_gis_data", expected=second)
        self.client.force_login(self.operator)
        self.assertEqual(self.apply(recovery.candidate), "published")

        self.assert_an_import_starts_where_the_command_says("load_gis_data", expected=recovery)

    def test_the_folders_are_now_named_by_another_path(self):
        published = self.publish_newer_buildings_than_the_download_folder_has()
        link = self.root / "link"
        link.symlink_to(self.root)
        self.root = link
        self.enterContext(
            override_settings(
                HCAD_DOWNLOAD_DIR=str(link / "downloads"), HCAD_EXTRACT_DIR=str(link / "extracted")
            )
        )

        self.assert_an_import_starts_where_the_command_says("load_gis_data", expected=published)

    def test_the_folders_of_the_history_import(self):
        history = [self.root / name / "assessment_history" for name in ("downloads", "extracted")]
        for folder in history:
            (folder / "2026").mkdir(parents=True)
        self.place(
            f"assessment_history/2026/{REAL_ZIP}",
            zipped({"real_acct.txt": real_account_text(2026, "newer")}),
        )
        command = (
            "import_assessment_history",
            "--start-year=2026",
            "--end-year=2026",
            "--skip-download",
            "--keep-extracted",
            f"--download-root={history[0]}",
            f"--extract-root={history[1]}",
        )
        self.call(*command)
        first = str(self.last_operation().pk)

        starts = self.starts(self.show())

        self.assertEqual(
            {str(folder): starts[str(folder)] for folder in history},
            dict.fromkeys(map(str, history), first),
        )
        self.call(*command)
        reused = self.last_operation().evidence["reused_from"]
        self.assertEqual(reused, dict.fromkeys(map(str, history), first))

    def test_the_step_for_a_lost_file_of_the_history_import(self):
        command = ("import_assessment_history", "--start-year=2025", "--end-year=2026")
        for year in (2025, 2026):
            (self.root / f"downloads/assessment_history/{year}").mkdir(parents=True)
            self.site[self.url(year, OWNERS)] = zipped(
                {"real_acct.txt": real_account_text(year, "newer")}
            )
        self.call(*command)
        root = self.root / "downloads/assessment_history"
        for gone in (False, True):
            with self.subTest(gone=gone):
                folder = root / ".imports" / str(self.last_operation().pk)
                if gone:
                    shutil.rmtree(folder)
                else:
                    (folder / "2026" / REAL_ZIP).unlink()
                    self.assert_stopped_by_the_copy_of(self.last_operation(), *command)
                step = (
                    "run the assessment_history import again, with a download and the same "
                    "folder options, for all that the folder held (2025, 2026). "
                    "Then run this command again."
                )
                output = self.show()
                if gone:
                    self.assertIn(f"can put that folder back: {step}", output)
                else:
                    self.assertIn(f"any more: delete this folder and {step}", output)
                    shutil.rmtree(folder)

                self.call(*command)

                starts = self.starts(self.show())
                self.assertEqual(starts[str(root)], str(self.last_operation().pk))
                kept = root / ".imports" / str(self.last_operation().pk)
                self.assertEqual(len(list(kept.rglob("*.zip"))), 2)
                AssessmentHistory.objects.all().delete()
                self.call(*command, "--skip-download")
                self.assertEqual(
                    AssessmentHistory.objects.get(
                        account_number="ACCT1", tax_year=2026
                    ).assessed_value,
                    110000,
                )

    def test_the_step_of_the_guide_for_a_folder_outside_the_registered_ones(self):
        self.site[self.url(2026, OWNERS)] = zipped(
            {"real_acct.txt": real_account_text(2026, "newer")}
        )
        outside = [self.root / "elsewhere" / name for name in ("d", "x")]
        for folder in outside:
            folder.mkdir(parents=True)
        command = (
            "import_assessment_history",
            "--start-year=2026",
            "--end-year=2026",
            f"--download-root={outside[0]}",
            f"--extract-root={outside[1]}",
        )
        self.call(*command)
        folder = outside[0] / ".imports" / str(self.last_operation().pk)
        (folder / "2026" / REAL_ZIP).unlink()
        self.assert_stopped_by_the_copy_of(self.last_operation(), *command)
        for path in outside:
            self.assertIn(f"Not checked: {path}, which an import of harris also", self.show())

        shutil.rmtree(folder)
        self.call(*command)

        self.call(*command, "--skip-download")
        self.assertEqual(self.last_operation().warnings, [])

    def lose_the_buildings(self) -> tuple[ImportOperation, Path, str]:
        """Delete the newest building zip that was kept. Return the step that is named."""
        newest = self.last_operation()
        folder = self.download_copy(newest)
        (folder / "Real_building_land.zip").unlink()

        output = self.show()

        self.assertIn("  The next import stops: the folder that it would start from", output)
        self.assertIn(f"    {folder}\n    missing: Real_building_land.zip\n", output)
        self.assert_stopped_by_the_copy_of(newest, *BUILDINGS_ONLY, "--skip-download")
        (step,) = re.findall("If nobody has that version any more: (.*)", output)
        return newest, folder, step

    def assert_the_newer_buildings_load_without_a_download(self) -> None:
        BuildingDetail.objects.update(heat_area=1)
        self.assertNotIn("The next import stops", self.show())
        self.call(*BUILDINGS_ONLY, "--skip-download")
        operation = self.last_operation()
        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assertEqual(operation.warnings, [])

    def test_the_step_for_an_import_without_a_waiting_candidate(self):
        self.publish_newer_buildings_than_the_download_folder_has()
        for load_gis in (False, True):
            with self.subTest(load_gis=load_gis):
                if load_gis:
                    self.call("load_gis_data")
                _, folder, step = self.lose_the_buildings()
                self.assertTrue(
                    step.startswith("delete this folder and run a full import that downloads."),
                    step,
                )

                shutil.rmtree(folder)
                self.assertIn(
                    "are gone.\n"
                    f"    {folder}\n  The files used instead can be older.\n  If nobody can put "
                    "that folder back: run a full import that downloads.",
                    self.show(),
                )
                self.call(*FULL)

                self.assert_the_newer_buildings_load_without_a_download()

    def test_the_step_when_a_waiting_import_recorded_no_files_and_one_folder_is_gone(self):
        """Rejecting it would leave its newer zip unused, and no warning would name that zip."""
        self.publish_newer_buildings_than_the_download_folder_has()
        newer = buildings_zip(2027)
        self.site[self.url(2026, BUILDINGS)] = newer
        self.call(*FULL, "--prepare-only")
        waiting = self.last_operation()
        del waiting.evidence["retained_source_digests"]
        waiting.save()
        shutil.rmtree(self.root / "extracted" / ".imports" / str(waiting.pk))

        output = self.show()

        self.assertEqual(output.count(": run a full import that downloads. Then"), 2, output)
        self.assertNotIn("reject candidate", output)
        under = output.split(f"/.imports/{waiting.pk}\n      Import")[1].split("/.imports/")[0]
        self.assertIn("lost for good: run a full import that downloads\n", under)
        self.call(*FULL)
        self.call(*BUILDINGS_ONLY, "--skip-download")
        self.assert_published(self.last_operation(), year=2026, area=AREAS[2027])

    def test_the_step_for_a_waiting_or_blocked_candidate(self):
        self.client.force_login(self.operator)
        self.publish_newer_buildings_than_the_download_folder_has()
        for case in (lambda: self.call(*FULL, "--prepare-only"), self.blocked):
            case()
            newest, _, step = self.lose_the_buildings()
            candidate = ImportCandidate.objects.get(operation=newest)
            self.assertTrue(step.startswith(f"reject candidate {candidate.pk} "), step)

            self.assertEqual(self.review(candidate, "rejected"), "rejected")

            self.assert_the_newer_buildings_load_without_a_download()
