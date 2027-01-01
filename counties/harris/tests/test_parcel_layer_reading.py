"""How an import reads HCAD's parcel layer: from one copy, and only its own columns (#720)."""

from __future__ import annotations

import json
import tempfile
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import geopandas as gpd
from django.core.management import CommandError
from django.test import SimpleTestCase
from shapely.geometry import Point

from counties.common.tests.layer_reads import watched_layer_reads
from counties.harris.etl_pipeline.gis_loader import inspect_gis_parcels
from counties.harris.models import PropertyRecord
from counties.harris.tests.hcad_imports import (
    NEWER,
    PARCELS,
    DefaultImportYearTestCase,
    parcel_layer,
    zipped,
)

LOAD = "counties.harris.etl_pipeline.gis_loader.CopyTextStream"
GIS_RUN = ("etl_pipeline", "run", "--scope", "gis-only", "--year", "2026")


class ImportTests(DefaultImportYearTestCase):
    def setUp(self):
        super().setUp()
        self.publish(2026)
        # A geodatabase, as HCAD's is: a folder of files.
        self.site[self.url(2026, PARCELS)] = zipped(parcel_layer(NEWER, "Parcels.gdb"))

    def test_both_readings_use_one_copy_and_the_evidence_names_the_retained_files(self):
        with watched_layer_reads() as reads:
            self.call(*GIS_RUN)
            self.assertEqual(reads.left(), [])

        operation = self.last_operation()
        self.assertEqual((operation.status, operation.errors), ("published", []))
        self.assertEqual([columns for _, columns in reads.layers], [["ACCT", "geometry"]] * 2)
        self.assertEqual([path.name for path in reads.copies()], ["Parcels.gdb"])
        self.assertIn("Parcels.gdb", json.dumps(operation.evidence["sources"]))
        self.assertNotIn(str(reads.folder), json.dumps(operation.evidence))
        self.assertAlmostEqual(float(PropertyRecord.objects.get().longitude), NEWER, places=5)

    def test_nothing_is_left_of_the_copy_when_the_load_fails_or_is_interrupted(self):
        for error, raised in (
            (ValueError("failed"), CommandError),
            (KeyboardInterrupt(), KeyboardInterrupt),
        ):
            with self.subTest(type(error).__name__), watched_layer_reads() as reads:
                with patch(LOAD, side_effect=error), self.assertRaises(raised):
                    self.call(*GIS_RUN)
                self.assertEqual(len(reads.layers), 2)
                self.assertEqual(len(reads.copies()), 1)
                self.assertEqual(reads.left(), [])
                self.assertEqual(self.last_operation().status, "failed")

    def test_without_room_for_the_copy_the_import_stores_no_warning(self):
        with watched_layer_reads():
            self.call(*GIS_RUN)
        usual = self.last_operation().warnings
        full = namedtuple("Usage", "total used free")(10**9, 10**9, 0)
        with (
            watched_layer_reads() as reads,
            patch("shutil.disk_usage", return_value=full),
            self.assertLogs("counties.common.map_layers", "WARNING") as logged,
        ):
            self.call(*GIS_RUN)

        self.assertEqual((len(reads.layers), reads.copies()), (2, set()))
        self.assertEqual(len(logged.output), 1)
        self.assertEqual(self.last_operation().warnings, usual)

    def test_the_parcel_command_reads_a_copy_too(self):
        with watched_layer_reads() as reads:
            self.call("load_gis_data", "--url", self.url(2026, PARCELS))
            self.assertEqual(reads.left(), [])

        self.assertEqual(len(reads.layers), 1)
        self.assertEqual(len(reads.copies()), 1)


class ColumnTests(SimpleTestCase):
    def inspect(self, *, crs: str | None = "EPSG:2278", **columns: object):
        with tempfile.TemporaryDirectory() as folder, watched_layer_reads() as self.reads:
            path = Path(folder) / "Parcels.shp"
            gpd.GeoDataFrame(
                {name: [value] for name, value in columns.items()},
                geometry=[Point(3100000, 13800000)],
                crs=crs,
            ).to_file(path)
            return inspect_gis_parcels(str(path))

    def test_it_reads_the_first_account_parcel_and_year_columns_in_any_case(self):
        for columns, account, parcel, read in (
            ({"Acct": "A", "x": "-", "ParcelID": "P"}, "A", "P", ["Acct", "ParcelID"]),
            ({"account": "A", "ACCT_NUM": "B"}, "A", "", ["account"]),
            ({"PRCL_ID": "P", "hcad_num": "A"}, "A", "P", ["PRCL_ID", "hcad_num"]),
            ({"HCAD_NUM_1": "A", "HCAD_NUM": "B"}, "A", "A", ["HCAD_NUM_1"]),
            ({"ACCT": "A", "Tax_Year": 2026, "year": 2025}, "A", "", ["ACCT", "Tax_Year"]),
        ):
            with self.subTest(list(columns)):
                inspection = self.inspect(**columns)

                self.assertEqual(list(inspection.coordinates), [account])
                self.assertEqual(inspection.coordinates[account][2], parcel)
                self.assertEqual(inspection.source_years, (2026,) if "Tax_Year" in columns else ())
                self.assertEqual([names for _, names in self.reads.layers], [[*read, "geometry"]])

    def test_a_layer_without_an_account_column_is_refused_with_all_its_columns(self):
        with self.assertRaises(ValueError) as refused:
            self.inspect(OWNER="A", latitude=1.5, city="HOUSTON")
        self.assertEqual(
            str(refused.exception),
            "Could not find account number column in shapefile. Available columns: "
            "['OWNER', 'latitude', 'city', 'geometry', 'longitude']",
        )
        with self.assertRaises(ValueError) as refused:
            self.inspect(OWNER="A", city="HOUSTON")
        self.assertTrue(
            str(refused.exception).endswith(
                "['OWNER', 'city', 'geometry', 'latitude', 'longitude']"
            )
        )

    def test_a_missing_coordinate_system_is_refused_before_a_missing_column(self):
        with self.assertRaisesMessage(ValueError, "coordinate reference system is missing"):
            self.inspect(OWNER="A", crs=None)
