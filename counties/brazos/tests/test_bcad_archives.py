"""BCAD archives replaced between two imports, through the commands an operator runs.

An import starts from the files the previous one kept. These tests publish or preview one
archive, put another in its place, and read what the next command used.
"""

from __future__ import annotations

import tempfile
import zipfile
from decimal import Decimal
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from counties.brazos.models import PropertyAccount
from counties.brazos.parsers.pacs import ENTITY_INFO_DESCRIPTION
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.test_import_brazos_assessment_history import _entity_info_line
from counties.brazos.tests.test_load_brazos_gis import write_fixture_shapefile
from counties.brazos.tests.test_property_coverage import write_pacs
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import AssessmentHistory

YEAR = 2026
PROP_ID = "000000010013"
JULY = "2026-07-23_002022_"
NESTED_SEPTEMBER = "2026 CERTIFICATION EXPORT/2026-09-01_101500_"
OLDER_VALUE = 250000
NEWER_VALUE = 300000


class ReplacedArchiveTestCase(TestCase):
    """Real synthetic archives, and the commands and admin pages that publish them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.downloads = self.root / "downloads"
        self.extracted = self.root / "extracted"
        self.downloads.mkdir()
        self.extracted.mkdir()
        override = self.settings(
            BCAD_DOWNLOAD_DIR=str(self.downloads), BCAD_EXTRACT_DIR=str(self.extracted)
        )
        override.enable()
        self.addCleanup(override.disable)

    def stage_cad(self, prefix: str, *, assessed: int) -> None:
        """Put a complete certified archive on disk, each member name starting with ``prefix``."""
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.downloads / certified_archive_name(YEAR), "w") as archive,
        ):
            write_pacs(Path(tmp), [PROP_ID])
            export = Path(tmp) / "extracted" / str(YEAR)
            values = f"{assessed:015d}"
            row = _entity_info_line(
                PROP_ID,
                f"0{YEAR}",
                "G1",
                assessed_raw=values,
                market_raw=values,
                appraised_raw=values,
            )
            (export / ENTITY_INFO_DESCRIPTION.filename).write_text(row + "\n")
            for source in export.iterdir():
                archive.write(source, prefix + source.name)

    def stage_gis(self, member: str) -> None:
        """Put a GIS archive on disk whose shapefile is ``member``."""
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.downloads / f"bcad_gis_{YEAR}.zip", "w") as archive,
        ):
            shapefile = Path(tmp) / Path(member).name
            write_fixture_shapefile(shapefile)
            for source in shapefile.parent.iterdir():
                archive.write(source, str(Path(member).with_name(source.name)))

    def run_command(self, name: str, *flags: str) -> None:
        self.output = StringIO()
        call_command(name, "--skip-download", *flags, stdout=self.output, stderr=self.output)

    def publish(self, name: str, *flags: str) -> ImportCandidate:
        """Run a property import and apply its candidate, approving it when it waits for that."""
        self.run_command(name, "--year", str(YEAR), *flags)
        candidate = ImportCandidate.objects.filter(county="brazos").latest("created_at")
        if candidate.state == "awaiting_review":
            self._approve_and_apply(candidate)
            candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        return candidate

    def _approve_and_apply(self, candidate: ImportCandidate) -> None:
        user, _ = get_user_model().objects.get_or_create(
            username="reviewer", defaults={"is_staff": True, "is_superuser": True}
        )
        self.client.force_login(user)
        url = reverse("admin:data_importcandidate_review", args=[candidate.pk])
        binding = self.client.get(url).context["form"]["binding"].value()
        decision = {"decision": "approved", "reason": "Verified fixture", "binding": binding}
        self.assertEqual(self.client.post(url, decision).status_code, 302)
        response = self.client.post(
            reverse("admin:data_importcandidate_apply", args=[candidate.pk]),
            {"reason": "Publish fixture"},
        )
        self.assertEqual(response.status_code, 302)

    def files_kept_by(self, operation: ImportOperation) -> dict[str, bytes]:
        return {
            str(path): path.read_bytes()
            for root in (self.downloads, self.extracted)
            for path in (root / ".imports" / str(operation.pk)).rglob("*")
            if path.is_file()
        }


class CertifiedArchiveReplacedTests(ReplacedArchiveTestCase):
    """Only the certified archive on disk is read after an earlier one left its files (#283)."""

    def _import_history(self, *flags: str) -> ImportOperation:
        self.run_command(
            "import_brazos_assessment_history",
            "--start-year",
            str(YEAR),
            "--end-year",
            str(YEAR),
            *flags,
        )
        return ImportOperation.objects.filter(intent="assessment_history").latest("started_at")

    def _history(self) -> list[Decimal]:
        return list(
            AssessmentHistory.objects.filter(county="brazos", tax_year=YEAR).values_list(
                "assessed_value", flat=True
            )
        )

    def test_history_after_a_published_refresh_loads_only_the_new_archive(self):
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.stage_gis("Parcels.shp")
        published = self.publish("refresh_brazos_annual").operation
        kept = self.files_kept_by(published)
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)

        operation = self._import_history()

        self.assertEqual(self._history(), [Decimal(NEWER_VALUE)])
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertTrue(
            operation.evidence["sources"][1]["path"].endswith(
                NESTED_SEPTEMBER + ENTITY_INFO_DESCRIPTION.filename
            )
        )
        self.assertEqual(self.files_kept_by(published), kept)

    def test_skip_extract_loads_the_files_a_published_refresh_left(self):
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.stage_gis("Parcels.shp")
        self.publish("refresh_brazos_annual")

        operation = self._import_history("--skip-extract")

        self.assertEqual(self._history(), [Decimal(OLDER_VALUE)])
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_property_imports_accept_a_new_layout_after_a_dry_run_of_the_older_one(self):
        self.stage_gis("Parcels.shp")
        for command in ("load_brazos_cad", "refresh_brazos_annual"):
            with self.subTest(command):
                self.stage_cad(JULY, assessed=OLDER_VALUE)
                self.run_command(command, "--year", str(YEAR), "--dry-run")
                self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)

                self.publish(command)

                account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
                self.assertEqual(account.assessed_value, NEWER_VALUE)
