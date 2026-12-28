"""Contract tests for the Brazos annual-refresh module."""

from __future__ import annotations

import tempfile
from dataclasses import replace
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse

from counties.brazos.cad_refresh import CadRefreshStage
from counties.brazos.gis_refresh import GisRefreshStage
from counties.brazos.models import BrazosPropertySnapshot, PropertyAccount, SnapshotOutcome
from counties.brazos.portal import BCAD_PORTAL_URL, GIS_PORTAL_URL
from counties.brazos.property_import import (
    BrazosPropertyImport,
    PropertyImportMode,
    PropertyImportRequest,
    PropertyImportResult,
    RefreshOptions,
    StagePreparation,
    StageResult,
)
from counties.brazos.tests.fake_bcad import FakeBcad
from counties.common.import_writers import county_writer
from counties.common.models import ImportCandidate, ImportOperation


def _valid_sources(root: Path) -> None:
    from counties.brazos.tests.test_property_coverage import write_gis, write_pacs

    write_pacs(root, ["000000010013"], equity=True)
    source = root / "extracted" / "2026"
    for path in source.glob("*.TXT"):
        path.write_text(path.read_text().replace("2026", "2025"))
    source.rename(source.with_name("2025"))
    write_gis(root, ["000000010013"])
    source = root / "extracted" / "gis" / "2026"
    source.rename(source.with_name("2025"))


class _Stage:
    def __init__(self, name: str, *, source_year: int, target_year: int, delegate=None):
        self.name = name
        self.source_year = source_year
        self.target_year = target_year
        self.persisted = False
        self.cleaned = False
        self.delegate = delegate

    def prepare(self, options: RefreshOptions) -> StagePreparation:
        if self.delegate is not None:
            return replace(
                self.delegate.prepare(options),
                source_year=self.source_year,
                target_year=self.target_year,
            )
        return StagePreparation(
            name=self.name,
            source_year=self.source_year,
            target_year=self.target_year,
            payload=None,
            cleanup_paths=(Path(self.name),),
        )

    def inspect(self, preparation: StagePreparation, operation: ImportOperation) -> StageResult:
        if self.delegate is not None:
            return self.delegate.inspect(preparation, operation)
        return StageResult(name=self.name, metrics={"inspected": 1})

    def persist(self, preparation: StagePreparation) -> StageResult:
        self.persisted = True
        if self.delegate is not None:
            return self.delegate.persist(preparation)
        return StageResult(name=self.name, metrics={"loaded": 1})

    def cleanup(self, preparation: StagePreparation) -> None:
        self.cleaned = True


class _FailingGisStage(_Stage):
    def persist(self, preparation: StagePreparation) -> StageResult:
        self.persisted = True
        raise RuntimeError("GIS enrichment failed")


def _run_annual(cad: _Stage, gis: _Stage, options: RefreshOptions) -> PropertyImportResult:
    return BrazosPropertyImport(cad, gis).run(
        PropertyImportRequest(mode=PropertyImportMode.ANNUAL, options=options)
    )


class AnnualRefreshOnlineDryRunTests(TestCase):
    def test_discovery_selects_online_sources_without_claiming_a_validated_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cad = CadRefreshStage()
            gis = GisRefreshStage()
            writer = ImportOperation.objects.create(county="brazos", intent="preview")
            bcad = FakeBcad()
            bcad.links[BCAD_PORTAL_URL] = [("2026 Certified Data", "/cad.zip")]
            bcad.links[GIS_PORTAL_URL] = [("2026 Certified Shapefiles Download", "/gis.zip")]

            with (
                bcad.online(),
                county_writer(writer),
                self.settings(
                    BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                    BCAD_EXTRACT_DIR=str(root / "extracted"),
                ),
            ):
                cad_source = cad.prepare(RefreshOptions(dry_run=True))
                gis_source = gis.prepare(RefreshOptions(tax_year=2026, dry_run=True))

            self.assertEqual(cad_source.target_year, 2026)
            self.assertEqual(gis_source.target_year, 2026)
            self.assertIsNone(gis_source.payload.shapefile_path)
            self.assertFalse((root / "downloads" / "bcad_certified_2026.zip").exists())
            self.assertFalse((root / "downloads" / "bcad_gis_2026.zip").exists())


class AnnualRefreshYearContractTests(TestCase):
    def test_source_year_mismatch_stops_before_any_persistence(self):
        cad = _Stage("cad", source_year=2025, target_year=2025, delegate=CadRefreshStage())
        gis = _Stage("gis", source_year=2024, target_year=2025, delegate=GisRefreshStage())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _valid_sources(root)
            with self.settings(
                BCAD_DOWNLOAD_DIR=str(root / "downloads"), BCAD_EXTRACT_DIR=str(root / "extracted")
            ):
                with self.assertRaisesRegex(CommandError, "GIS source year 2024"):
                    _run_annual(
                        cad,
                        gis,
                        RefreshOptions(tax_year=2025, skip_download=True, skip_extract=True),
                    )

        self.assertFalse(cad.persisted)
        self.assertFalse(gis.persisted)
        self.assertFalse(cad.cleaned)
        self.assertFalse(gis.cleaned)

    def test_dry_run_validates_sources_without_persisting_or_cleaning(self):
        cad = _Stage("cad", source_year=2025, target_year=2025)
        gis = _Stage("gis", source_year=2025, target_year=2025)

        result = _run_annual(cad, gis, RefreshOptions(dry_run=True))

        self.assertEqual((result.workflow_state, result.tax_year), ("validated", 2025))
        for inspected in (result.cad, result.gis):
            self.assertEqual(inspected.metrics, {"inspected": 1})
        self.assertFalse(cad.persisted)
        self.assertFalse(gis.persisted)
        self.assertFalse(cad.cleaned)
        self.assertFalse(gis.cleaned)


class AnnualRefreshPublicationTests(TestCase):
    def test_gis_failure_rolls_back_cad_rebuild_and_retains_extracts(self):
        from counties.brazos.models import PropertyAccount

        PropertyAccount.objects.create(
            prop_id="000000010013",
            tax_year=2025,
            owner_name="Original owner",
            situs_address="100 Original Street",
            assessed_value=Decimal("100000"),
        )
        cad = _Stage("cad", source_year=2025, target_year=2025, delegate=CadRefreshStage())
        gis = _FailingGisStage(
            "gis", source_year=2025, target_year=2025, delegate=GisRefreshStage()
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _valid_sources(root)
            with self.settings(
                BCAD_DOWNLOAD_DIR=str(root / "downloads"), BCAD_EXTRACT_DIR=str(root / "extracted")
            ):
                with self.assertRaisesRegex(RuntimeError, "GIS enrichment failed"):
                    _run_annual(
                        cad,
                        gis,
                        RefreshOptions(tax_year=2025, skip_download=True, skip_extract=True),
                    )

        restored = PropertyAccount.objects.get(prop_id="000000010013", tax_year=2025)
        self.assertEqual(restored.owner_name, "Original owner")
        self.assertEqual(restored.situs_address, "100 Original Street")
        self.assertEqual(restored.assessed_value, Decimal("100000"))
        self.assertTrue(cad.persisted)
        self.assertTrue(gis.persisted)
        self.assertFalse(cad.cleaned)
        self.assertFalse(gis.cleaned)


class AnnualRefreshCommandTests(TestCase):
    """Exercise the public command against real PACS and GIS file formats."""

    @staticmethod
    def _line(length: int, fields: dict[tuple[int, int], str]) -> str:
        chars = [" "] * length
        for (start, end), value in fields.items():
            value = value[: end - start]
            chars[start : start + len(value)] = list(value)
        return "".join(chars)

    def _write_cad_source(self, extract_dir: Path) -> None:
        extract_dir.mkdir(parents=True)
        (extract_dir / "APPRAISAL_INFO.TXT").write_text(
            self._line(
                9082,
                {
                    (0, 12): "000000010013",
                    (17, 22): "2025",
                    (608, 678): "CAD owner",
                    (753, 873): "1 Certified Way",
                    (873, 923): "Bryan",
                    (923, 925): "TX",
                    (978, 983): "77801",
                },
            )
            + "\n",
            encoding="utf-8",
        )
        (extract_dir / "APPRAISAL_ENTITY_INFO.TXT").write_text(
            self._line(
                418,
                {
                    (0, 12): "000000010013",
                    (12, 17): "2025",
                    (41, 53): "000000237993",
                    (53, 63): "BRZ001",
                    (63, 113): "BRAZOS COUNTY",
                    (148, 163): "000000000250000",
                    (163, 178): "000000000250000",
                },
            )
            + "\n",
            encoding="utf-8",
        )
        files = {
            "APPRAISAL_LAND_DETAIL.TXT": self._line(
                184,
                {
                    (0, 12): "000000010013",
                    (12, 16): "2025",
                },
            ),
            "APPRAISAL_IMPROVEMENT_INFO.TXT": self._line(
                49,
                {
                    (0, 12): "000000010013",
                    (12, 16): "2025",
                    (16, 28): "000000000001",
                },
            ),
            "APPRAISAL_IMPROVEMENT_DETAIL.TXT": self._line(
                622,
                {
                    (0, 12): "000000010013",
                    (12, 16): "2025",
                    (16, 28): "000000000001",
                },
            ),
            "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT": self._line(
                87,
                {
                    (0, 12): "000000010013",
                    (12, 16): "2025",
                    (16, 28): "000000000001",
                },
            ),
        }
        for filename, contents in files.items():
            (extract_dir / filename).write_text(contents + "\n", encoding="utf-8")

    @staticmethod
    def _write_gis_source(shapefile_path: Path) -> None:
        import geopandas as gpd
        from shapely.geometry import Point

        gpd.GeoDataFrame(
            {
                "PROP_ID": [10013],
                "situs_num": ["5000"],
                "situs_stre": ["SILVER HILL"],
                "situs_st_1": ["RD"],
                "situs_st_2": [""],
                "situs_unit": [""],
                "state_cd": ["E1"],
                "living_are": [1800.0],
                "class_cd": ["RV3"],
                "yr_built": [1980],
                "yr_blt": [1980],
            },
            geometry=[Point(3556000, 10120000)],
            crs="EPSG:2277",
        ).to_file(shapefile_path)

    def _stage_sources(self, root: Path) -> tuple[Path, Path, Path]:
        download_dir = root / "downloads"
        extract_root = root / "extracted"
        download_dir.mkdir()

        cad_extract = extract_root / "2025"
        gis_extract = extract_root / "gis" / "2025"
        self._write_cad_source(cad_extract)
        gis_extract.mkdir(parents=True)
        self._write_gis_source(gis_extract / "parcels.shp")
        with ZipFile(download_dir / "bcad_certified_2025.zip", "w") as archive:
            for source in cad_extract.iterdir():
                archive.write(source, source.name)
        return download_dir, cad_extract, gis_extract

    def _review_and_apply(self, candidate):
        user = get_user_model().objects.create_superuser("annual-reviewer", password="test")
        self.client.force_login(user)
        review_url = reverse("admin:data_importcandidate_review", args=[candidate.pk])
        binding = self.client.get(review_url).context["form"]["binding"].value()
        self.assertEqual(
            self.client.post(
                review_url,
                {"decision": "approved", "reason": "Verified annual fixture", "binding": binding},
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("admin:data_importcandidate_apply", args=[candidate.pk]),
                {"reason": "Publish annual fixture"},
            ).status_code,
            302,
        )

    def test_command_publishes_cad_and_gis_as_one_complete_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            download_dir, cad_extract, gis_extract = self._stage_sources(root)

            with self.settings(
                BCAD_DOWNLOAD_DIR=str(download_dir),
                BCAD_EXTRACT_DIR=str(root / "extracted"),
            ):
                call_command(
                    "refresh_brazos_annual",
                    "--skip-download",
                    "--skip-extract",
                    "--year",
                    "2025",
                )
                candidate = ImportCandidate.objects.get(county="brazos")
                self.assertEqual(candidate.state, "awaiting_review")
                self.assertFalse(PropertyAccount.objects.exists())
                operation = candidate.operation
                self._review_and_apply(candidate)

            account = PropertyAccount.objects.get(prop_id="000000010013", tax_year=2025)
            self.assertEqual(account.owner_name, "CAD owner")
            self.assertEqual(account.assessed_value, Decimal("250000"))
            self.assertEqual(account.situs_address, "5000 SILVER HILL RD")
            self.assertEqual(account.state_class, "E1")
            self.assertIsNotNone(account.latitude)
            self.assertIsNotNone(account.longitude)
            self.assertEqual(account.coordinate_source_year, 2025)
            snapshot = BrazosPropertySnapshot.objects.get(is_active=True)
            self.assertEqual(snapshot.outcome, SnapshotOutcome.COMPLETED)
            self.assertEqual(snapshot.tax_year, 2025)
            self.assertEqual(snapshot.cad_source_year, 2025)
            self.assertEqual(snapshot.gis_source_year, 2025)
            working = root / "extracted" / ".imports" / str(operation.pk)
            self.assertTrue((working / "2025").exists())
            self.assertTrue((working / "gis" / "2025").exists())
            self.assertTrue(cad_extract.exists())
            self.assertTrue(gis_extract.exists())

    def test_command_rolls_back_and_retains_both_sources_when_gis_fails(self):
        PropertyAccount.objects.create(
            prop_id="000000010013",
            tax_year=2025,
            owner_name="Prior snapshot",
            situs_address="100 Existing Street",
            assessed_value=Decimal("100000"),
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            download_dir, cad_extract, gis_extract = self._stage_sources(root)

            with (
                self.settings(
                    BCAD_DOWNLOAD_DIR=str(download_dir),
                    BCAD_EXTRACT_DIR=str(root / "extracted"),
                ),
                patch(
                    "counties.brazos.gis_refresh." "GisRefreshStage.persist",
                    side_effect=RuntimeError("forced GIS failure"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "forced GIS failure"):
                    call_command(
                        "refresh_brazos_annual",
                        "--skip-download",
                        "--skip-extract",
                        "--year",
                        "2025",
                    )

            restored = PropertyAccount.objects.get(prop_id="000000010013", tax_year=2025)
            self.assertEqual(restored.owner_name, "Prior snapshot")
            self.assertEqual(restored.situs_address, "100 Existing Street")
            self.assertEqual(restored.assessed_value, Decimal("100000"))
            self.assertTrue(cad_extract.exists())
            self.assertTrue(gis_extract.exists())

    def test_keep_extracted_is_accepted_warns_and_a_successful_refresh_keeps_its_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            download_dir, cad_extract, gis_extract = self._stage_sources(root)
            stderr = StringIO()

            with self.settings(
                BCAD_DOWNLOAD_DIR=str(download_dir),
                BCAD_EXTRACT_DIR=str(root / "extracted"),
            ):
                call_command(
                    "refresh_brazos_annual",
                    "--skip-download",
                    "--skip-extract",
                    "--year",
                    "2025",
                    "--keep-extracted",
                    stderr=stderr,
                )
                candidate = ImportCandidate.objects.get(county="brazos")
                self.assertEqual(candidate.state, "awaiting_review")
                self._review_and_apply(candidate)

            self.assertIn("--keep-extracted has no effect", stderr.getvalue())
            self.assertTrue(PropertyAccount.objects.filter(tax_year=2025).exists())
            self.assertTrue(cad_extract.exists())
            self.assertTrue(gis_extract.exists())
