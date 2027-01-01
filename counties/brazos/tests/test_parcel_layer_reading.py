"""How an import reads BCAD's parcel layer: from one copy, and only its own columns (#720)."""

from __future__ import annotations

import json
import tempfile
import zipfile
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import geopandas as gpd
from django.core.management import CommandError
from shapely.geometry import Point

from counties.brazos.models import PropertyAccount
from counties.brazos.tests.test_older_coordinates import KEPT, YEAR, LayerTestCase
from counties.brazos.tests.test_parcel_layer_accounts import BUILDING, BUILDING_STORED
from counties.common.models import ImportOperation
from counties.common.tests.layer_reads import watched_layer_reads

LOAD = "counties.brazos.gis_refresh._update_accounts"
ADDRESS = ["situs_num", "situs_stre", "situs_st_1", "situs_st_2", "situs_unit"]


class ParcelLayerReadingTests(LayerTestCase):
    def setUp(self):
        super().setUp()
        self.stage_certified([KEPT])
        self.write_layer(PROP_ID=KEPT)

    def write_layer(self, **columns: object) -> None:
        """Put a layer of one parcel on disk that has these columns and two that nobody reads."""
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.gis_archive, "w") as archive,
        ):
            values = {"owner": "A", **columns, "addr_city": "BRYAN"}
            gpd.GeoDataFrame(
                {name: [value] for name, value in values.items()},
                geometry=[Point(3576000, 10120000)],
                crs="EPSG:2277",
            ).to_file(Path(tmp) / "Parcels.shp")
            for source in Path(tmp).iterdir():
                archive.write(source, source.name)

    def test_both_readings_use_one_copy_and_the_evidence_names_the_retained_files(self):
        address = dict(zip(ADDRESS, ("7", "N", "LAYER", "RD", "B"), strict=True))
        self.write_layer(PROP_ID=KEPT, **address, **BUILDING)
        with watched_layer_reads() as reads:
            operation = self.publish("refresh_brazos_annual").operation
            self.assertEqual(reads.left(), [])

        self.assertEqual(
            [columns for _, columns in reads.layers],
            [["PROP_ID", *BUILDING, "geometry"], ["PROP_ID", *ADDRESS, *BUILDING, "geometry"]],
        )
        self.assertEqual(len(reads.copies()), 1)
        recorded = [Path(source["path"]) for source in operation.evidence["sources"]]
        self.assertIn("Parcels.shp", [path.name for path in recorded])
        self.assertNotIn(str(reads.folder), json.dumps(operation.evidence))
        account = PropertyAccount.objects.get()
        self.assertEqual(
            (account.living_area, account.year_built, account.state_class, account.class_code),
            BUILDING_STORED,
        )

    def test_nothing_is_left_of_the_copy_when_the_load_fails_or_is_interrupted(self):
        for error in (ValueError("failed"), KeyboardInterrupt()):
            with self.subTest(type(error).__name__), watched_layer_reads() as reads:
                with patch(LOAD, side_effect=error), self.assertRaises(type(error)):
                    self.run_command("refresh_brazos_annual", "--year", str(YEAR))
                self.assertEqual(len(reads.layers), 2)
                self.assertEqual(len(reads.copies()), 1)
                self.assertEqual(reads.left(), [])
                self.assertEqual(self.latest_operation().status, "failed")

    def test_without_room_for_the_copy_the_import_stores_no_warning(self):
        full = namedtuple("Usage", "total used free")(10**9, 10**9, 0)
        with (
            watched_layer_reads() as reads,
            patch("shutil.disk_usage", return_value=full),
            self.assertLogs("counties.common.map_layers", "WARNING") as logged,
        ):
            operation = self.publish("refresh_brazos_annual").operation

        self.assertEqual((len(reads.layers), reads.copies()), (2, set()))
        self.assertEqual(len(logged.output), 1)
        self.assertEqual(operation.warnings, [])

    def test_only_an_upper_case_property_id_is_accepted(self):
        for name in ("prop_id", "Prop_Id"):
            self.write_layer(**{name: KEPT})
            with (
                self.subTest(name),
                watched_layer_reads() as reads,
                self.assertRaisesMessage(
                    CommandError, "Unusable requested GIS: BCAD GIS source has no PROP_ID column."
                ),
            ):
                self.run_command("refresh_brazos_annual", "--year", str(YEAR))
            self.assertEqual([columns for _, columns in reads.layers], [["geometry"]])

    def test_the_coordinate_enrichment_reads_the_ids_alone_from_a_copy(self):
        with watched_layer_reads() as reads:
            self.publish_enriched([KEPT])
            self.assertEqual(reads.left(), [])

        self.assertEqual([columns for _, columns in reads.layers], [["PROP_ID", "geometry"]])
        self.assertEqual(len(reads.copies()), 1)
        operation = ImportOperation.objects.get(intent="coordinate_enrichment")
        self.assertNotIn(str(reads.folder), json.dumps(operation.evidence))
