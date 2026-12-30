"""Which parcel layer is taken from BCAD's folders, and which archives are refused (#618)."""

from __future__ import annotations

import json
import tempfile
import zipfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import geopandas as gpd
from django.core.management import CommandError, call_command
from django.test import TestCase
from shapely.geometry import box

from counties.brazoria.models import BrazoriaPropertySnapshot
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import PROP, YEAR, write_cad_archive, write_parcel_zip
from counties.brazoria.tests.test_offered_files import LAYER, FakeBcad
from counties.brazoria.tests.test_portal import folder


class BcadWithLayers(FakeBcad):
    """BCAD whose parcel folder holds what a test puts into ``layers``."""

    layers: dict

    def file(self, number: int) -> dict[str, object]:
        _name, _number, _modified, content = self.files["PARCELS"]
        return {"name": LAYER, "id": number, "size": len(content)}

    def _listing(self, code: str) -> bytes:
        if code != "PARCELS":
            return super()._listing(code)
        return json.dumps({"result": 0, "metadata": self.layers}).encode()


class OfferedLayerTests(TestCase):
    """What the import takes when BCAD has more than one ``PARCELS_W_OWNER.zip``."""

    def setUp(self):
        cad.BrazoriaCadImportTests.setUp(self)
        self.bcad = BcadWithLayers(self.root)
        self.bcad.offer_roll()
        self.bcad.offer_layer()

    def refresh(self, *flags: str) -> list[str]:
        """Run the import. Gives the number of each layer whose download it asked for."""
        with patch("counties.brazoria.portal.requests.get", side_effect=self.bcad.get) as get:
            try:
                call_command(
                    "refresh_brazoria_annual",
                    *("--year", str(YEAR), *flags),
                    stdout=StringIO(),
                    stderr=StringIO(),
                )
            finally:
                addresses = [urlparse(call.args[0]) for call in get.call_args_list]
        return [
            parse_qs(address.query)["fileid"][0]
            for address in addresses
            if address.path == "/getpublinkdownload" and "code=PARCELS" in address.query
        ]

    def test_two_layers_in_folders_of_one_depth_are_refused(self):
        file = self.bcad.file
        self.bcad.layers = folder(
            "layers", [], [folder("August", [file(1)]), folder("September", [file(2)])]
        )
        error = "BCAD lists more than one current parcel layer: .*August.*, .*September.*"
        for flags in ((), ("--dry-run",)):
            with self.subTest(flags=flags), self.assertRaisesRegex(CommandError, error):
                self.refresh(*flags)
            self.assertNotIn(LAYER, self.bcad.downloads)
        self.assertFalse(BrazoriaPropertySnapshot.objects.exists())

    def test_the_layer_nearer_the_top_wins(self):
        file = self.bcad.file
        deep = folder("A", [], [folder("B", [file(1)])])
        for name, layers in (
            ("in the top folder", folder("layers", [file(2)], [deep])),
            ("one folder deep", folder("layers", [], [deep, folder("C", [file(2)])])),
        ):
            with self.subTest(name):
                self.bcad.layers = layers
                # With --force the kept layer of the first case is downloaded again.
                self.assertEqual(self.refresh("--force"), ["2"])


class RefusedLayerTests(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp

    def assert_refused(self, error: str) -> None:
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip")
        for flags in ((), ("--dry-run",)):
            with self.subTest(flags=flags), self.assertRaisesRegex(CommandError, error):
                call_command(
                    "refresh_brazoria_annual",
                    *("--year", str(YEAR), "--skip-download", *flags),
                    stdout=StringIO(),
                    stderr=StringIO(),
                )
        self.assertFalse(BrazoriaPropertySnapshot.objects.exists())

    @property
    def layer(self) -> Path:
        return self.downloads / "brazoria_parcels_w_owner.zip"

    def test_a_layer_without_property_ids_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = gpd.GeoDataFrame(
                {"state_cd": ["A1"]}, geometry=[box(3100000, 13600000, 3100050, 13600050)], crs=2278
            )
            frame.to_file(Path(tmp) / "PARCELS_W_OWNER.shp")
            with zipfile.ZipFile(self.layer, "w") as archive:
                for part in Path(tmp).iterdir():
                    archive.write(part, part.name)

        self.assert_refused("BCAD parcel layer has no prop_id column.")

    def test_an_archive_with_two_shapefiles_is_refused(self):
        write_parcel_zip(self.layer, [{"prop_id": int(PROP)}])
        with zipfile.ZipFile(self.layer, "a") as archive:
            for name in archive.namelist():
                archive.writestr(f"older/{name}", archive.read(name))

        self.assert_refused("Expected one shapefile under .*, found 2: .*PARCELS_W_OWNER.shp")
