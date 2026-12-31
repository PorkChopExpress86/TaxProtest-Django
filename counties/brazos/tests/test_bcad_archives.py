"""Which BCAD archive an import used, through the commands an operator runs.

An import starts from the files the previous one kept. Most of these tests publish or preview
one archive, put another in its place, and read what the next command used.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from counties.brazos.models import (
    BrazosPropertySnapshot,
    CoordinateEnrichmentAudit,
    PropertyAccount,
    SnapshotOutcome,
)
from counties.brazos.parsers.pacs import ENTITY_INFO_DESCRIPTION
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.damaged_archives import (
    break_last_checksum,
    cut_out_bytes,
    encrypt_last_member,
    repack_as_deflate64,
    require_newer_zip_version,
    write_corrupt_compressed_archive,
    write_undecodable_name_archive,
)
from counties.brazos.tests.fake_bcad import FakeBcad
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

#: BCAD's 2025 and 2026 certified GIS archives hold their one shapefile at these paths.
OLDER_PARCELS = "20260422/Parcels_20260422.shp"
NEWER_PARCELS = "20260811/Parcels20260811.shp"
#: The subject's longitude in the older and newer fixtures, converted with pyproj directly.
OLDER_LONGITUDE = -96.33895
NEWER_LONGITUDE = -96.27557

#: The portal's link text for the archive each stage downloads.
CAD_LINK = f"Download {YEAR} Certified Data"
GIS_LINK = f"{YEAR} Certified Shapefiles Download"

#: What makes ``enrich_brazos_coordinates`` write the coordinates it measured.
APPLY = ("--apply", "--minimum-match-rate", "0.5")


class BcadArchiveTestCase(TestCase):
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

    def stage_gis(self, *shapefiles: str, newer: bool = False, extra: tuple[str, ...] = ()) -> None:
        """Put a GIS archive on disk that holds ``shapefiles`` and ``extra`` unrelated members."""
        with zipfile.ZipFile(self.gis_archive, "w") as archive:
            for member in shapefiles:
                folder, name = re.fullmatch(r"(.*[/\\])?(.+)", member).groups(default="")
                with tempfile.TemporaryDirectory() as tmp:
                    write_fixture_shapefile(Path(tmp) / name, east_feet=20_000 if newer else 0)
                    for source in Path(tmp).iterdir():
                        # Not ``write``, which would change a backslash on some systems.
                        archive.writestr(folder + source.name, source.read_bytes())
            for member in extra:
                archive.writestr(member, b"" if member.endswith("/") else b"unrelated")

    @property
    def gis_archive(self) -> Path:
        return self.downloads / f"bcad_gis_{YEAR}.zip"

    def run_command(self, name: str, *flags: str, download: bool = False) -> None:
        self.output = StringIO()
        if not download:
            flags = ("--skip-download", *flags)
        call_command(name, *flags, stdout=self.output, stderr=self.output)

    @contextmanager
    def portal(self, link_text: str, archive: bytes) -> Iterator[FakeBcad]:
        """Stand in for BCAD: each page has one ``link_text`` link, which serves ``archive``."""
        bcad = FakeBcad()
        bcad.links = dict.fromkeys(bcad.links, [(link_text, "/served.zip")])
        bcad.files["https://brazoscad.org/served.zip"] = archive
        with bcad.online():
            yield bcad

    def longitude(self, tax_year: int) -> float | None:
        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=tax_year)
        return None if account.longitude is None else round(float(account.longitude), 5)

    def reviewer(self) -> User:
        """The operator, logged in to the admin pages."""
        user, _ = User.objects.get_or_create(
            username="reviewer", defaults={"is_staff": True, "is_superuser": True}
        )
        self.client.force_login(user)
        return user

    def publish_home_that_imports_lose(self) -> None:
        """Publish a home that no archive holds, so each import waits for review."""
        BrazosPropertySnapshot.objects.get_or_create(
            is_active=True,
            defaults={
                "tax_year": YEAR - 1,
                "outcome": SnapshotOutcome.PARTIAL,
                "cad_source_year": YEAR - 1,
            },
        )
        year = BrazosPropertySnapshot.objects.get(is_active=True).tax_year
        PropertyAccount.objects.create(prop_id="000000088888", tax_year=year, owner_name="Lost")

    def publish(self, name: str, *flags: str, download: bool = False) -> ImportCandidate:
        """Run a property import and apply its candidate, approving it when it waits for that."""
        self.reviewer()
        self.run_command(name, "--year", str(YEAR), *flags, download=download)
        candidate = ImportCandidate.objects.filter(county="brazos").latest("created_at")
        if candidate.state == "awaiting_review":
            self._approve_and_apply(candidate)
            candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        return candidate

    def _review(self, candidate: ImportCandidate, decision: str) -> None:
        self.reviewer()
        url = reverse("admin:data_importcandidate_review", args=[candidate.pk])
        binding = self.client.get(url).context["form"]["binding"].value()
        form = {"decision": decision, "reason": "Verified fixture", "binding": binding}
        self.assertEqual(self.client.post(url, form).status_code, 302)

    def _approve_and_apply(self, candidate: ImportCandidate) -> None:
        self._review(candidate, "approved")
        self._apply(candidate)

    def _apply(self, candidate: ImportCandidate) -> None:
        response = self.client.post(
            reverse("admin:data_importcandidate_apply", args=[candidate.pk]),
            {"reason": "Publish fixture"},
        )
        self.assertEqual(response.status_code, 302)

    def import_history(self, *flags: str, download: bool = False) -> ImportOperation:
        self.run_command(
            "import_brazos_assessment_history",
            "--start-year",
            str(YEAR),
            "--end-year",
            str(YEAR),
            *flags,
            download=download,
        )
        return ImportOperation.objects.filter(intent="assessment_history").latest("started_at")

    def history(self) -> list[Decimal]:
        return list(
            AssessmentHistory.objects.filter(county="brazos", tax_year=YEAR).values_list(
                "assessed_value", flat=True
            )
        )

    def files_kept_by(self, operation: ImportOperation) -> dict[str, bytes]:
        return {
            str(path): path.read_bytes()
            for root in (self.downloads, self.extracted)
            for path in (root / ".imports" / str(operation.pk)).rglob("*")
            if path.is_file()
        }


class CertifiedArchiveReplacedTests(BcadArchiveTestCase):
    """Only the certified archive on disk is read after an earlier one left its files (#283)."""

    def test_history_after_a_published_refresh_loads_only_the_new_archive(self):
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.stage_gis("Parcels.shp")
        published = self.publish("refresh_brazos_annual").operation
        kept = self.files_kept_by(published)
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)

        operation = self.import_history()

        self.assertEqual(self.history(), [Decimal(NEWER_VALUE)])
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

        operation = self.import_history("--skip-extract")

        self.assertEqual(self.history(), [Decimal(OLDER_VALUE)])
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


class ApprovedCandidateReplacedTests(BcadArchiveTestCase):
    """A newer download is not lost with the approved candidate that it was made for (#647)."""

    def test_an_import_before_the_rejection_keeps_the_newer_download(self):
        self.publish_home_that_imports_lose()
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)
        newer = (self.downloads / certified_archive_name(YEAR)).read_bytes()
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        load = ("load_brazos_cad", "--year", str(YEAR))
        with self.portal(CAD_LINK, newer):
            self.run_command(*load, "--force", download=True)
        old = ImportCandidate.objects.get()
        self._review(old, "approved")
        PropertyAccount.objects.create(prop_id="000000099999", tax_year=YEAR - 1)
        self._apply(old)
        old.refresh_from_db()
        self.assertEqual(old.state, "approved")

        self.run_command(*load)
        self._review(old, "rejected")

        old.refresh_from_db()
        self.assertEqual(old.state, "rejected")
        new = ImportCandidate.objects.exclude(pk=old.pk).get()
        self.assertEqual(new.operation.warnings, [])
        self._approve_and_apply(new)
        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        self.assertEqual(account.assessed_value, NEWER_VALUE)


class Deflate64ArchiveTests(BcadArchiveTestCase):
    """Property imports read archives that ``zipfile`` cannot decompress (#314)."""

    def _stage_deflate64_archives(self) -> None:
        self.stage_cad(JULY, assessed=NEWER_VALUE)
        self.stage_gis(NEWER_PARCELS, newer=True)
        repack_as_deflate64(self.downloads / certified_archive_name(YEAR))
        repack_as_deflate64(self.gis_archive)

    def test_an_annual_refresh_publishes_deflate64_archives(self):
        self._stage_deflate64_archives()

        self.publish("refresh_brazos_annual")

        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        self.assertEqual(account.assessed_value, NEWER_VALUE)
        self.assertEqual(self.longitude(YEAR), NEWER_LONGITUDE)

    def test_skip_extract_refuses_files_a_deflate64_archive_does_not_hold(self):
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        export = self.extracted / str(YEAR)
        with zipfile.ZipFile(self.downloads / certified_archive_name(YEAR)) as archive:
            archive.extractall(export)
        self.stage_cad(JULY, assessed=NEWER_VALUE)
        repack_as_deflate64(self.downloads / certified_archive_name(YEAR))

        with self.assertRaisesMessage(
            CommandError,
            f"Selected input {JULY}{ENTITY_INFO_DESCRIPTION.filename} differs from retained "
            "archive",
        ):
            self.run_command("load_brazos_cad", "--year", str(YEAR), "--skip-extract")

        self.assertFalse(PropertyAccount.objects.exists())

    def test_a_damaged_deflate64_archive_is_refused_when_its_files_were_extracted_before(self):
        self.stage_cad(JULY, assessed=NEWER_VALUE)
        archive = self.downloads / certified_archive_name(YEAR)
        with zipfile.ZipFile(archive) as contents:
            contents.extractall(self.extracted / str(YEAR))
        repack_as_deflate64(archive)
        with zipfile.ZipFile(archive) as contents:
            member = max(contents.infolist(), key=lambda info: info.compress_size)
        data = bytearray(archive.read_bytes())
        start = member.header_offset + 30 + len(member.filename)
        data[start : start + 8] = b"\xff" * 8
        archive.write_bytes(data)

        with self.assertRaisesMessage(CommandError, archive.name):
            self.run_command("load_brazos_cad", "--year", str(YEAR), "--skip-extract")

        self.assertFalse(PropertyAccount.objects.exists())


class EnrichmentTestCase(BcadArchiveTestCase):
    """Enriches the 2027 CAD year from the 2026 GIS archive."""

    TARGET = YEAR + 1

    def setUp(self):
        super().setUp()
        self.activate_target()

    def activate_target(self) -> None:
        self.activate_partial(self.TARGET)
        PropertyAccount.objects.get_or_create(prop_id=PROP_ID, tax_year=self.TARGET)

    @staticmethod
    def activate_partial(tax_year: int) -> None:
        BrazosPropertySnapshot.objects.filter(is_active=True).update(is_active=False)
        BrazosPropertySnapshot.objects.create(
            tax_year=tax_year, outcome=SnapshotOutcome.PARTIAL, cad_source_year=tax_year
        )

    def enrich(self, *flags: str, download: bool = False) -> ImportOperation:
        self.run_command(
            "enrich_brazos_coordinates",
            "--year",
            str(self.TARGET),
            "--source-year",
            str(YEAR),
            *flags,
            download=download,
        )
        return self.latest_enrichment()

    def apply(self, *flags: str, download: bool = False) -> ImportOperation:
        return self.enrich(*APPLY, *flags, download=download)

    def latest_enrichment(self) -> ImportOperation:
        return ImportOperation.objects.filter(intent__startswith="coordinate_").latest("started_at")

    def clean_up_91_days_later(self) -> None:
        with patch(
            "counties.common.import_retention.timezone.now",
            return_value=timezone.now() + timedelta(days=91),
        ):
            call_command(
                "cleanup_import_sources", county="brazos", reason="Expired", stdout=StringIO()
            )

    def assert_refused(self, *flags: str) -> str:
        """Run a command that must fail before it changes a row, and return its error."""
        before = (self.longitude(self.TARGET), CoordinateEnrichmentAudit.objects.count())
        with self.assertRaises(CommandError) as raised:
            self.enrich(*flags)
        self.assertEqual(self.latest_enrichment().status, "failed")
        self.assertEqual(
            (self.longitude(self.TARGET), CoordinateEnrichmentAudit.objects.count()), before
        )
        return str(raised.exception)


class GisArchiveReplacedTests(EnrichmentTestCase):
    """Coordinates come only from the GIS archive on disk (#284)."""

    def test_apply_after_an_analysis_uses_only_the_new_archive(self):
        for newer in (NEWER_PARCELS, "20260811/Parcels_20260422.shp"):
            with self.subTest(newer):
                self.stage_gis(OLDER_PARCELS)
                self.enrich()
                self.stage_gis(newer, newer=True)

                self.apply()

                self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)

    def test_apply_after_an_apply_that_kept_its_files_uses_only_the_new_archive(self):
        self.stage_gis(OLDER_PARCELS)
        self.apply("--keep-extracted")
        self.assertEqual(self.longitude(self.TARGET), OLDER_LONGITUDE)
        self.stage_gis(NEWER_PARCELS, newer=True)

        self.apply()

        self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)

    def test_apply_after_a_published_refresh_uses_only_the_new_archive(self):
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.stage_gis(OLDER_PARCELS)
        published = self.publish("refresh_brazos_annual").operation
        kept = self.files_kept_by(published)
        self.activate_target()
        self.stage_gis(NEWER_PARCELS, newer=True)

        self.apply()

        self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)
        self.assertEqual(self.files_kept_by(published), kept)

    def test_apply_with_a_forced_download_uses_only_the_new_archive(self):
        self.stage_gis(NEWER_PARCELS, newer=True)
        newer = self.gis_archive.read_bytes()
        self.stage_gis(OLDER_PARCELS)
        self.enrich()

        with self.portal(GIS_LINK, newer):
            self.apply("--force", download=True)

        self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)

    def test_an_archive_that_cannot_be_extracted_leaves_no_older_shapefile(self):
        self.stage_gis(OLDER_PARCELS)
        self.apply("--keep-extracted")
        self.gis_archive.write_bytes(b"not a zip")

        self.assert_refused(*APPLY)

        working = self.extracted / ".imports" / str(self.latest_enrichment().pk)
        self.assertTrue(working.is_dir())
        self.assertEqual(list(working.rglob("*.shp")), [])

    def test_property_imports_publish_a_renamed_shapefile(self):
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.stage_gis(OLDER_PARCELS)
        self.publish("refresh_brazos_annual")
        self.assertEqual(self.longitude(YEAR), OLDER_LONGITUDE)
        self.stage_gis(NEWER_PARCELS, newer=True)

        self.publish("refresh_brazos_annual")

        self.assertEqual(self.longitude(YEAR), NEWER_LONGITUDE)

        self.publish("load_brazos_cad")
        self.stage_gis("20261001/Parcels20261001.shp")

        self.publish("load_brazos_gis")

        self.assertEqual(self.longitude(YEAR), OLDER_LONGITUDE)


class GisArchiveEvidenceTests(EnrichmentTestCase):
    """An enrichment records the shapefile it used and the archive that held it."""

    def test_sources_list_only_the_files_of_the_shapefile_used(self):
        self.stage_gis(OLDER_PARCELS, extra=("20260422/README.txt",))

        for flags in ((), APPLY):
            with self.subTest(flags=flags):
                sources = self.enrich(*flags).evidence["sources"]

                self.assertEqual(
                    sorted(Path(source["path"]).name for source in sources),
                    [f"Parcels_20260422.{kind}" for kind in ("cpg", "dbf", "prj", "shp", "shx")],
                )
                self.assertEqual(
                    {frozenset(source) for source in sources},
                    {frozenset(("path", "sha256", "source_year", "target_year"))},
                )

    def test_the_archive_is_recorded_beside_the_sources(self):
        self.stage_gis(OLDER_PARCELS)
        digest = hashlib.sha256(self.gis_archive.read_bytes()).hexdigest()

        for flags in ((), APPLY):
            with self.subTest(flags=flags):
                operation = self.enrich(*flags)

                working = self.downloads / ".imports" / str(operation.pk) / self.gis_archive.name
                self.assertEqual(
                    operation.evidence["archive"], {"path": str(working), "sha256": digest}
                )

    def test_no_archive_is_recorded_when_none_is_on_disk(self):
        self.stage_gis(OLDER_PARCELS)
        with zipfile.ZipFile(self.gis_archive) as archive:
            archive.extractall(self.extracted / "gis" / str(YEAR))
        self.gis_archive.unlink()

        operation = self.apply("--skip-extract")

        self.assertEqual(self.longitude(self.TARGET), OLDER_LONGITUDE)
        self.assertNotIn("archive", operation.evidence)
        self.assertEqual(CoordinateEnrichmentAudit.objects.get().cleanup_state, "retained")

    def test_a_source_year_that_is_not_earlier_is_recorded_when_it_is_refused(self):
        self.stage_gis(OLDER_PARCELS)
        with self.assertRaisesMessage(CommandError, "requires an earlier GIS source year"):
            self.run_command("enrich_brazos_coordinates", "--year", str(YEAR))

        self.assertTrue(self.latest_enrichment().evidence["sources"])
        self.assertIn("archive", self.latest_enrichment().evidence)

    def test_source_cleanup_removes_an_enrichment_s_copy_of_the_archive(self):
        self.stage_gis(OLDER_PARCELS)
        older, newer = (
            self.downloads / ".imports" / str(self.apply().pk) / self.gis_archive.name
            for _ in range(2)
        )
        self.assertTrue(older.is_file())

        self.clean_up_91_days_later()

        self.assertFalse(older.parent.exists())
        self.assertTrue(newer.is_file())


class GisArchiveContentsTests(EnrichmentTestCase):
    """A GIS archive must hold one shapefile, and extracted files must be from the zip on disk."""

    def test_an_archive_with_several_shapefiles_is_refused_by_every_command(self):
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.stage_gis(OLDER_PARCELS)
        self.publish("refresh_brazos_annual")
        self.activate_target()
        self.stage_gis("layers/Abstract.shp", "layers/Parcels.shp", newer=True)

        for flags in ((), APPLY):
            with self.subTest("enrich_brazos_coordinates", flags=flags):
                error = self.assert_refused(*flags)
                self.assertIn("layers/Abstract.shp", error)
                self.assertIn("layers/Parcels.shp", error)
        self.activate_partial(YEAR)
        for command in ("load_brazos_gis", "refresh_brazos_annual"):
            with self.subTest(command):
                with self.assertRaises(CommandError) as raised:
                    self.run_command(command, "--year", str(YEAR))
                self.assertIn("layers/Abstract.shp", str(raised.exception))
                self.assertIn("layers/Parcels.shp", str(raised.exception))
        self.assertEqual(self.longitude(YEAR), OLDER_LONGITUDE)

    def test_good_archives_with_unusual_members_apply_and_can_be_reused(self):
        for case, member, extra in (
            ("backslashes", "20260422\\Parcels_20260422.shp", ()),
            ("second sidecar", OLDER_PARCELS, ("metadata/Parcels_20260422.prj",)),
            ("macOS files", OLDER_PARCELS, ("__MACOSX/20260422/._Parcels_20260422.shp",)),
            ("folder named like a shapefile", "Parcels.shp/Parcels_20260422.shp", ()),
            ("folder named like a sidecar", OLDER_PARCELS, ("20260422/Parcels_20260422.old/",)),
        ):
            with self.subTest(case):
                PropertyAccount.objects.filter(tax_year=self.TARGET).update(longitude=None)
                self.stage_gis(member, extra=extra)
                self.apply("--keep-extracted")
                self.assertEqual(self.longitude(self.TARGET), OLDER_LONGITUDE)

                operation = self.apply("--skip-extract")

                self.assertEqual((operation.status, operation.warnings), ("completed", []))
                self.assertEqual(
                    CoordinateEnrichmentAudit.objects.latest("pk").cleanup_state, "retained"
                )

    def test_skip_extract_refuses_files_that_are_not_from_the_archive(self):
        self.stage_gis(OLDER_PARCELS)
        self.apply("--keep-extracted")

        for case in ("replaced", "not a zip"):
            if case == "replaced":
                self.stage_gis(OLDER_PARCELS, newer=True)
            else:
                self.gis_archive.write_bytes(b"not a zip")
            for flags in ((), APPLY):
                with self.subTest(case, flags=flags):
                    error = self.assert_refused("--skip-extract", *flags)

                    self.assertIn("Parcels_20260422.", error)
                    self.assertIn(self.gis_archive.name, error)
                    self.assertIn("run again without --skip-extract", error)
                    evidence = self.latest_enrichment().evidence
                    self.assertTrue(evidence["sources"])
                    self.assertEqual(
                        evidence["archive"]["sha256"],
                        hashlib.sha256(self.gis_archive.read_bytes()).hexdigest(),
                    )

        self.stage_gis(NEWER_PARCELS, newer=True)
        self.apply()
        self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)


class UndecodableFileNameTests(EnrichmentTestCase):
    """An archive with a file name that cannot be decoded is refused by name (#317)."""

    def test_every_command_that_needs_the_archive_names_it(self):
        cad = self.downloads / certified_archive_name(YEAR)
        for command, year, archive in (
            ("enrich_brazos_coordinates", self.TARGET, self.gis_archive),
            ("load_brazos_gis", YEAR, self.gis_archive),
            ("load_brazos_cad", YEAR, cad),
            ("refresh_brazos_annual", YEAR, cad),
        ):
            with self.subTest(command):
                self.activate_partial(year)
                write_undecodable_name_archive(archive, "Parcels.shp", "content")

                with self.assertRaisesMessage(CommandError, archive.name):
                    self.run_command(command, "--year", str(year))

                operation = ImportOperation.objects.latest("started_at")
                self.assertEqual(operation.status, "failed")
                self.assertIn(archive.name, operation.errors[0])


class DamagedArchiveTests(EnrichmentTestCase):
    """A property import that cannot read its archive names it and says why (#326).

    Each kind of damage has a test of its own, because an import that is not a dry run holds
    hundreds of database locks until the test ends.
    """

    def setUp(self):
        super().setUp()
        self.activate_partial(YEAR)
        PropertyAccount.objects.create(prop_id=PROP_ID, tax_year=YEAR)
        self.cad_archive = self.downloads / certified_archive_name(YEAR)

    def property_rows(self) -> list[dict]:
        return [
            row
            for model in (PropertyAccount, BrazosPropertySnapshot)
            for row in model.objects.order_by("pk").values()
        ]

    def assert_named(self, damage: Callable[[Path], object], reason: str, *flags: str) -> None:
        """Damage each archive an import reads, beside good extracted files, and import it."""
        for command, archive in (
            ("load_brazos_cad", self.cad_archive),
            ("load_brazos_gis", self.gis_archive),
            ("refresh_brazos_annual", self.cad_archive),
            ("refresh_brazos_annual", self.gis_archive),
        ):
            self.stage_cad(JULY, assessed=NEWER_VALUE)
            self.stage_gis(NEWER_PARCELS, newer=True)
            for good, folder in ((self.cad_archive, ""), (self.gis_archive, "gis")):
                with zipfile.ZipFile(good) as contents:
                    contents.extractall(self.extracted / folder / str(YEAR))
            damage(archive)
            for mode, candidate_states in (((), ["blocked"]), (("--dry-run",), [])):
                with self.subTest(command, archive=archive.name, mode=mode):
                    before = self.property_rows()

                    with self.assertRaises(CommandError) as raised:
                        self.run_command(command, "--year", str(YEAR), *flags, *mode)

                    operation = ImportOperation.objects.latest("started_at")
                    self.assertEqual(operation.status, "failed")
                    for error in (str(raised.exception), operation.errors[0]):
                        self.assertIn(reason, error)
                        self.assertIn(archive.name, error)
                    self.assertEqual(self.property_rows(), before)
                    candidates = ImportCandidate.objects.filter(operation=operation)
                    self.assertEqual(
                        list(candidates.values_list("state", flat=True)), candidate_states
                    )

    def test_a_file_name_that_cannot_be_decoded(self):
        self.assert_named(
            lambda archive: write_undecodable_name_archive(archive, "Parcels.shp", "content"),
            "Archive holds a file name that cannot be decoded",
            "--skip-extract",
        )

    def test_corrupt_compressed_data(self):
        self.assert_named(
            lambda archive: write_corrupt_compressed_archive(archive, "Parcels.shp"),
            "Archive has corrupt compressed data",
            "--skip-extract",
        )

    def assert_corrupt_data_named(self, method: int, reason: str, *flags: str) -> None:
        self.assert_named(
            lambda archive: write_corrupt_compressed_archive(archive, "Parcels.shp", method),
            reason,
            *flags,
        )

    def test_corrupt_lzma_data(self):
        self.assert_corrupt_data_named(zipfile.ZIP_LZMA, "Archive has corrupt compressed data")

    def test_corrupt_lzma_data_beside_extracted_files(self):
        self.assert_corrupt_data_named(
            zipfile.ZIP_LZMA, "Archive has corrupt compressed data", "--skip-extract"
        )

    def test_corrupt_zstandard_data(self):
        self.assert_corrupt_data_named(zipfile.ZIP_ZSTANDARD, "Archive has corrupt compressed data")

    def test_corrupt_zstandard_data_beside_extracted_files(self):
        self.assert_corrupt_data_named(
            zipfile.ZIP_ZSTANDARD, "Archive has corrupt compressed data", "--skip-extract"
        )

    def test_corrupt_bzip2_data(self):
        self.assert_corrupt_data_named(zipfile.ZIP_BZIP2, "Archive cannot be read or extracted")

    def test_corrupt_bzip2_data_beside_extracted_files(self):
        self.assert_corrupt_data_named(
            zipfile.ZIP_BZIP2, "Archive cannot be read or extracted", "--skip-extract"
        )

    def test_an_encrypted_file(self):
        self.assert_named(encrypt_last_member, "Archive is encrypted", "--skip-extract")

    def test_a_newer_zip_version(self):
        self.assert_named(require_newer_zip_version, "Archive cannot be read", "--skip-extract")

    def test_a_newer_zip_version_that_7z_extracts(self):
        self.assert_named(require_newer_zip_version, "Archive cannot be read")

    def test_a_file_that_is_not_a_zip(self):
        self.assert_named(
            lambda archive: archive.write_bytes(b"not a zip"),
            "Archive is not a valid zip",
            "--skip-extract",
        )

    def test_a_zip_cut_short(self):
        self.assert_named(
            lambda archive: archive.write_bytes(archive.read_bytes()[:-30]),
            "Archive is not a valid zip",
            "--skip-extract",
        )

    def test_bytes_missing_from_the_start(self):
        self.assert_named(
            lambda archive: cut_out_bytes(archive, 0),
            "Archive is not a valid zip",
            "--skip-extract",
        )

    def test_bytes_missing_from_the_middle(self):
        self.assert_named(
            lambda archive: cut_out_bytes(archive, archive.stat().st_size // 2),
            "Archive is not a valid zip",
        )

    def test_a_wrong_checksum(self):
        self.assert_named(break_last_checksum, "Invalid archive integrity", "--skip-extract")


class ForcedDownloadTests(EnrichmentTestCase):
    """The zip ``--force`` downloaded is not displaced by the older one in the base root (#318)."""

    def setUp(self):
        super().setUp()
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)
        self.newer_certified = (self.downloads / certified_archive_name(YEAR)).read_bytes()
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        with self.portal(CAD_LINK, self.newer_certified):
            self.import_history("--all-accounts", "--force", download=True)
        self.assertEqual(self.history(), [Decimal(NEWER_VALUE)])
        self.stage_gis(NEWER_PARCELS, newer=True)
        self.newer_parcels = self.gis_archive.read_bytes()
        self.stage_gis(OLDER_PARCELS)
        self.older_parcels = self.gis_archive.read_bytes()

    def force(self, *flags: str) -> ImportOperation:
        with self.portal(GIS_LINK, self.newer_parcels):
            return self.apply("--force", *flags, download=True)

    def add_an_unrelated_zip(self) -> None:
        (self.downloads / "bcad_certified_2016.zip").write_bytes(b"unrelated")

    def add_an_account_outside_the_archive(self) -> None:
        PropertyAccount.objects.create(prop_id="000000099999", tax_year=self.TARGET)

    def test_history_keeps_the_newer_archive_when_an_unrelated_zip_is_added(self):
        self.add_an_unrelated_zip()

        for download in (False, True):
            with (
                self.subTest(download=download),
                self.portal(CAD_LINK, self.newer_certified) as bcad,
            ):
                operation = self.import_history("--all-accounts", download=download)

                self.assertEqual(self.history(), [Decimal(NEWER_VALUE)])
                self.assertEqual((operation.status, operation.warnings), ("completed", []))
                self.assertEqual(bcad.downloaded, [])

    def test_a_history_dry_run_reads_the_newer_archive_when_an_unrelated_zip_is_added(self):
        self.add_an_unrelated_zip()
        before = {path for path in self.root.rglob("*") if path.is_file()}

        with patch(
            "counties.brazos.history_year.iter_pacs_records", side_effect=AssertionError
        ) as read_records:
            with self.assertRaises(AssertionError):
                self.import_history("--all-accounts", "--dry-run")

        self.assertTrue(
            str(read_records.call_args.args[0]).endswith(
                NESTED_SEPTEMBER + ENTITY_INFO_DESCRIPTION.filename
            )
        )
        self.assertEqual({path for path in self.root.rglob("*") if path.is_file()}, before)

    def test_enrichment_keeps_the_newer_archive_when_an_unrelated_zip_is_added(self):
        self.force()
        self.add_an_unrelated_zip()

        for download in (False, True):
            with (
                self.subTest(download=download),
                self.portal(GIS_LINK, self.newer_parcels) as bcad,
            ):
                operation = self.apply(download=download)

                self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)
                self.assertEqual((operation.status, operation.warnings), ("completed", []))
                self.assertEqual(bcad.downloaded, [])

    def test_an_apply_after_a_source_cleanup_uses_the_newer_archive(self):
        self.force()
        self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)
        self.clean_up_91_days_later()
        PropertyAccount.objects.update(longitude=None)

        operation = self.apply()

        self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_an_apply_after_one_rejected_only_by_its_threshold_uses_its_download(self):
        self.add_an_account_outside_the_archive()
        with self.assertRaisesMessage(CommandError, "below the required threshold"):
            self.force("--minimum-match-rate", "0.9")
        self.assertIsNone(self.longitude(self.TARGET))

        for flags in (("--skip-extract",), ()):
            with self.subTest(flags=flags):
                PropertyAccount.objects.update(longitude=None)
                operation = self.apply(*flags)

                self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)
                self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_an_apply_after_one_rejected_for_another_reason_warns_of_its_download(self):
        self.add_an_account_outside_the_archive()
        BrazosPropertySnapshot.objects.filter(is_active=True).update(is_active=False)
        with self.assertRaisesMessage(CommandError, "not the active Partial"):
            self.force("--minimum-match-rate", "0.9")
        rejected = self.latest_enrichment()
        self.activate_target()

        operation = self.apply()

        self.assertEqual(self.longitude(self.TARGET), OLDER_LONGITUDE)
        self.assertEqual(operation.status, "completed_with_warnings")
        (warning,) = operation.warnings
        for archive, held_by in (
            (self.older_parcels, operation),
            (self.newer_parcels, rejected),
        ):
            path = self.downloads / ".imports" / str(held_by.pk) / self.gis_archive.name
            self.assertIn(str(path), warning)
            self.assertIn(hashlib.sha256(archive).hexdigest(), warning)
        self.assertIn(warning, self.output.getvalue())

    def test_history_and_cad_imports_warn_of_a_failed_import_s_certified_download(self):
        failed = ImportOperation.objects.get(intent="assessment_history")
        ImportOperation.objects.filter(pk=failed.pk).update(status="failed")
        newer = self.downloads / ".imports" / str(failed.pk) / certified_archive_name(YEAR)

        for command, *flags in (
            (
                "import_brazos_assessment_history",
                "--start-year",
                str(YEAR),
                "--end-year",
                str(YEAR),
            ),
            ("load_brazos_cad", "--year", str(YEAR), "--dry-run"),
        ):
            with self.subTest(command):
                self.run_command(command, *flags)

                operation = ImportOperation.objects.latest("started_at")
                (warning,) = [text for text in operation.warnings if str(newer) in text]
                self.assertIn(hashlib.sha256(self.newer_certified).hexdigest(), warning)
                self.assertIn(warning, self.output.getvalue())

    def test_an_apply_after_the_working_copy_was_removed_names_the_older_archive(self):
        forced = self.force()
        shutil.rmtree(self.downloads / ".imports" / str(forced.pk))

        operation = self.apply()

        self.assertEqual(self.longitude(self.TARGET), OLDER_LONGITUDE)
        self.assertEqual(operation.status, "completed_with_warnings")
        unavailable, older = operation.warnings
        self.assertEqual(
            unavailable,
            f"Retained sources of {forced.pk} are unavailable; copied the base root",
        )
        self.assertIn(self.gis_archive.name, older)
        self.assertIn(hashlib.sha256(self.newer_parcels).hexdigest(), older)

    def test_files_extracted_from_a_lost_download_never_load_beside_the_older_zip(self):
        with self.portal(CAD_LINK, self.newer_certified):
            history = self.import_history(
                "--all-accounts", "--force", "--keep-extracted", download=True
            )
        shutil.rmtree(self.downloads / ".imports" / str(history.pk))
        operation = self.import_history("--all-accounts", "--skip-extract")
        self.assertIn(
            f"History {YEAR}: source_unavailable (kept the earlier load)", operation.warnings
        )
        self.assertEqual(self.history(), [Decimal(NEWER_VALUE)])

        forced = self.force("--keep-extracted")
        shutil.rmtree(self.downloads / ".imports" / str(forced.pk))
        self.assertIn("did not come from", self.assert_refused("--skip-extract", *APPLY))


class FailedPublicationTests(BcadArchiveTestCase):
    """Later imports use the zip of an import of which only the publication failed (#409).

    An older zip lies in the download folder. The import that downloads a newer one cannot publish,
    and its candidate is applied in admin afterwards.
    """

    def fail_then_apply(self) -> None:
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)
        self.newer = (self.downloads / certified_archive_name(YEAR)).read_bytes()
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.publish("load_brazos_cad")

        def fail(execute, sql, params, many, context):
            if sql.startswith("ALTER TABLE") and "SET SCHEMA public" in sql:
                raise OSError("Publication connection interrupted")
            return execute(sql, params, many, context)

        with (
            self.portal(CAD_LINK, self.newer),
            connection.execute_wrapper(fail),
            self.assertRaisesMessage(OSError, "Publication connection interrupted"),
        ):
            self.run_command("load_brazos_cad", "--year", str(YEAR), "--force", download=True)
        self.failed = ImportOperation.objects.latest("started_at")
        self.assert_failed_with("prepared")
        self.assertEqual(self.published_value(), OLDER_VALUE)

        self._apply(self.failed.candidate)
        self.assert_failed_with("published")
        self.assertEqual(self.published_value(), NEWER_VALUE)

    def assert_failed_with(self, candidate_state: str) -> None:
        failed = ImportOperation.objects.get(pk=self.failed.pk)
        self.assertEqual((failed.status, failed.candidate.state), ("failed", candidate_state))
        self.assertEqual(failed.errors, ["Publication connection interrupted"])

    def published_value(self) -> int:
        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        assert account.assessed_value is not None
        return int(account.assessed_value)

    def assert_the_next_import_publishes_the_newer_values(self, *, download: bool) -> None:
        self.fail_then_apply()
        PropertyAccount.objects.update(assessed_value=1)

        with self.portal(CAD_LINK, self.newer) as bcad:
            following = self.publish("load_brazos_cad", download=download).operation

        self.assertEqual(bcad.downloaded, [])
        self.assertEqual(self.published_value(), NEWER_VALUE)
        self.assertEqual((following.status, following.warnings), ("published", []))
        self.assert_failed_with("superseded")

    def test_an_import_with_skip_download_after_its_candidate_is_applied(self):
        self.assert_the_next_import_publishes_the_newer_values(download=False)

    def test_an_import_that_may_download_after_its_candidate_is_applied(self):
        self.assert_the_next_import_publishes_the_newer_values(download=True)


class RejectedCandidateArchiveTests(BcadArchiveTestCase):
    """A zip that a rejected candidate held is used again, with a warning that says so (#361).

    A ``load_brazos_cad`` downloads the zip and waits for review, because it loses a published
    home. The history import then keeps a copy of the zip, and the candidate is rejected.
    """

    def setUp(self):
        super().setUp()
        self.publish_home_that_imports_lose()
        self.archive = self.downloads / certified_archive_name(YEAR)
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)
        self.rejected_zip = self.archive.read_bytes()
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.other_zip = self.archive.read_bytes()
        self.archive.unlink()

    def load(self, *flags: str, served: bytes) -> ImportOperation:
        """Run ``load_brazos_cad`` without ``--skip-download``. Only ``--force`` downloads."""
        with self.portal(CAD_LINK, served) as bcad:
            self.run_command("load_brazos_cad", "--year", str(YEAR), *flags, download=True)
        self.assertEqual(bool(bcad.downloaded), "--force" in flags)
        return ImportOperation.objects.latest("started_at")

    def reject_with_a_copy_kept(self) -> ImportCandidate:
        candidate = self.load("--force", served=self.rejected_zip).candidate
        self.assertEqual(candidate.state, "awaiting_review")
        self.kept_by = self.import_history("--all-accounts")
        self._review(candidate, "rejected")
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "rejected")
        return candidate

    def warning(self, operation: ImportOperation, candidate: ImportCandidate) -> str:
        used = self.downloads / ".imports" / str(operation.pk) / self.archive.name
        return (
            f"Using {used} (SHA-256 {hashlib.sha256(self.rejected_zip).hexdigest()}). Rejected "
            f"candidate {candidate.pk} held this file, and no published candidate has since"
        )

    def published_value(self, operation: ImportOperation) -> int:
        self._approve_and_apply(operation.candidate)
        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        assert account.assessed_value is not None
        return int(account.assessed_value)

    def test_an_import_that_downloads_nothing_warns_until_the_file_is_published(self):
        candidate = self.reject_with_a_copy_kept()

        operation = self.load(served=self.rejected_zip)

        warning = self.warning(operation, candidate)
        self.assertEqual(operation.warnings, [warning])
        self.assertEqual(self.output.getvalue().count(warning), 1)
        self.assertEqual(
            operation.evidence["reused_from"][str(self.downloads)], str(self.kept_by.pk)
        )
        self.assertEqual(self.published_value(operation), NEWER_VALUE)

        self.assertEqual(self.load(served=self.rejected_zip).warnings, [])

    def test_a_forced_download_of_the_same_file_warns_too(self):
        candidate = self.reject_with_a_copy_kept()

        operation = self.load("--force", served=self.rejected_zip)

        self.assertEqual(operation.warnings, [self.warning(operation, candidate)])

    def test_another_version_put_in_the_download_folder_is_loaded_without_a_warning(self):
        self.reject_with_a_copy_kept()
        self.archive.write_bytes(self.other_zip)

        operation = self.load(served=self.other_zip)

        self.assertEqual(operation.warnings, [])
        self.assertEqual(self.published_value(operation), OLDER_VALUE)

    def test_a_forced_download_of_another_version_is_loaded_without_a_warning(self):
        self.reject_with_a_copy_kept()

        operation = self.load("--force", served=self.other_zip)

        self.assertEqual(operation.warnings, [])
        self.assertEqual(self.published_value(operation), OLDER_VALUE)

    def test_placing_the_zip_that_is_already_there_changes_nothing(self):
        self.archive.write_bytes(self.other_zip)
        candidate = self.reject_with_a_copy_kept()

        self.archive.write_bytes(self.other_zip)
        operation = self.load(served=self.rejected_zip)

        self.assertEqual(operation.warnings, [self.warning(operation, candidate)])
        self.assertEqual(self.published_value(operation), NEWER_VALUE)
