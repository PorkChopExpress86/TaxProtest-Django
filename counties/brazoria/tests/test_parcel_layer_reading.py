"""How an import reads BCAD's parcel layer: from one copy, and only its own columns (#720)."""

from __future__ import annotations

import json
import tempfile
import zipfile
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import geopandas as gpd
from shapely.geometry import box

from counties.brazoria.tests import test_state_codes as layers
from counties.brazoria.tests.helpers import PROP
from counties.common.models import ImportOperation
from counties.common.tests.layer_reads import watched_layer_reads

LOAD = "counties.brazoria.parcel_layer._update_accounts"
COLUMNS = ["prop_id", "situs_disp", "state_cd", "geometry"]


class ParcelLayerReadingTests(layers.ParcelLayerTestCase):
    def setUp(self):
        super().setUp()
        self.stage(layers.parcel(PROP, "B2"), layers.parcel(layers.OTHER))

    def stage_columns(self, **columns: object) -> None:
        """Put a layer of one parcel on disk whose columns have exactly these names."""
        layer: Path = self.downloads / "brazoria_parcels_w_owner.zip"
        with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(layer, "w") as archive:
            gpd.GeoDataFrame(
                {name: [value] for name, value in columns.items()},
                geometry=[box(3100000, 13600000, 3100050, 13600050)],
                crs=2278,
            ).to_file(Path(tmp) / "PARCELS_W_OWNER.shp")
            for source in Path(tmp).iterdir():
                archive.write(source, source.name)

    def test_both_readings_use_one_copy_and_the_evidence_names_the_retained_files(self):
        with watched_layer_reads() as reads:
            operation = self.publish().operation
            self.assertEqual(reads.left(), [])

        self.assertEqual([columns for _, columns in reads.layers], [COLUMNS, COLUMNS])
        self.assertEqual(len(reads.copies()), 1)
        recorded = [Path(source["path"]) for source in operation.evidence["sources"]]
        self.assertIn("PARCELS_W_OWNER.shp", [path.name for path in recorded])
        self.assertEqual([path for path in recorded if not path.is_file()], [])
        self.assertNotIn(str(reads.folder), json.dumps(operation.evidence))
        self.assertEqual(self.account().state_class, "B2")

    def test_nothing_is_left_of_the_copy_when_the_load_fails_or_is_interrupted(self):
        for error in (ValueError("failed"), KeyboardInterrupt()):
            with self.subTest(type(error).__name__), watched_layer_reads() as reads:
                with patch(LOAD, side_effect=error), self.assertRaises(type(error)):
                    self.run_import()
                self.assertEqual(len(reads.layers), 2)
                self.assertEqual(len(reads.copies()), 1)
                self.assertEqual(reads.left(), [])
                self.assertEqual(ImportOperation.objects.latest("started_at").status, "failed")

    def test_without_room_for_the_copy_the_import_stores_no_warning(self):
        full = namedtuple("Usage", "total used free")(10**9, 10**9, 0)
        with (
            watched_layer_reads() as reads,
            patch("shutil.disk_usage", return_value=full),
            self.assertLogs("counties.common.map_layers", "WARNING") as logged,
        ):
            operation = self.run_import("--dry-run")

        self.assertEqual((len(reads.layers), reads.copies()), (1, set()))
        self.assertEqual(len(logged.output), 1)
        self.assertEqual(operation.warnings, [])

    def test_a_column_name_in_mixed_case_gives_the_position_but_no_value(self):
        cases = (
            (("prop_id", "situs_disp", "state_cd"), "B2"),
            (("PROP_ID", "SITUS_DISP", "STATE_CD"), "B2"),
            (("prop_id", "Situs_Disp", "State_Cd"), ""),
            (("prop_id",), ""),
        )
        for names, state_class in cases:
            with self.subTest(names):
                layer = dict(zip(names, (int(PROP), "9 LAYER ST", "B2"), strict=False))
                self.stage_columns(**layer)
                with watched_layer_reads() as reads:
                    self.assertEqual(self.layer_warnings(self.publish().operation), [])
                    self.assertEqual(reads.left(), [])
                read = [name for name in names if name in (name.lower(), name.upper())]
                self.assertEqual(reads.layers[0][1], [*read, "geometry"])
                account = self.account()
                self.assertIsNotNone(account.latitude)
                self.assertEqual(account.state_class, state_class)

    def test_a_property_id_in_mixed_case_is_found_for_the_positions_alone(self):
        self.stage_columns(Prop_Id=int(PROP), state_cd="B2")

        read = self.run_import().candidate.evidence["gis"]

        self.assertEqual((read["usable_coordinate_records"], read["matched"]), (1, 0))
