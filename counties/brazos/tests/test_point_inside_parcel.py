"""An import places a property inside its parcel, or names the one it cannot place (#586)."""

from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path

from counties.brazos.models import PropertyAccount
from counties.brazos.tests.test_bcad_archives import PROP_ID, YEAR, BcadArchiveTestCase
from counties.common.models import ImportOperation

SUBJECT = int(PROP_ID)
OTHER = 10055
EAST, NORTH = 3556000, 10120000
#: Corners in feet from (EAST, NORTH): an L whose centre is outside it, a square, and a line.
L_SHAPE = ((0, 0), (1000, 0), (1000, 100), (100, 100), (100, 1000), (0, 1000))
SQUARE = ((5000, 0), (5100, 0), (5100, 100), (5000, 100))
LINE = ((0, 0), (100, 0), (200, 0))


def refused(prop_id: str) -> str:
    return (
        "BCAD's parcel layer has a parcel shape with no point inside it for 1 property, which gets "
        f"no coordinates: {prop_id}."
    )


class PointInsideParcelImportTests(BcadArchiveTestCase):
    def stage(self, parcels: dict[int, tuple[tuple[int, int], ...]]) -> None:
        """Put archives on disk: one certified property, and a layer of ``parcels``."""
        import geopandas as gpd
        from shapely.geometry import Polygon

        self.stage_cad("", assessed=250000)
        with tempfile.TemporaryDirectory() as tmp:
            gpd.GeoDataFrame(
                {"PROP_ID": list(parcels)},
                geometry=[
                    Polygon([(EAST + x, NORTH + y) for x, y in corners])
                    for corners in parcels.values()
                ],
                crs="EPSG:2277",
            ).to_file(Path(tmp) / "Parcels.shp")
            with zipfile.ZipFile(self.gis_archive, "w") as archive:
                for source in Path(tmp).iterdir():
                    archive.write(source, source.name)

    def test_an_import_stores_a_point_inside_an_l_shaped_parcel(self):
        import geopandas as gpd
        from shapely.geometry import Point

        self.stage({SUBJECT: L_SHAPE, OTHER: LINE})

        operation = self.publish("refresh_brazos_annual").operation

        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        stored = Point(float(account.longitude), float(account.latitude))
        point = gpd.GeoSeries([stored], crs="EPSG:4326").to_crs(epsg=2277).iloc[0]
        east, north = point.x - EAST, point.y - NORTH
        self.assertTrue(0 < east < 1000 and 0 < north < 1000, (east, north))
        self.assertTrue(east < 100 or north < 100, (east, north))
        self.assertEqual(operation.warnings, [refused("000000010055")])
        self.assertEqual(
            operation.evidence["inspection"]["gis"],
            {"source_records": 2, "usable_coordinate_records": 1, "invalid_coordinate_records": 1},
        )

    def test_a_property_whose_shape_is_refused_loads_without_coordinates(self):
        self.stage({SUBJECT: LINE, OTHER: SQUARE})

        operation = self.publish("refresh_brazos_annual").operation

        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        self.assertEqual((account.latitude, account.longitude), (None, None))
        self.assertEqual((account.coordinate_source, account.coordinate_source_year), ("", None))
        self.assertEqual(operation.warnings, [refused(PROP_ID)])

    def test_a_dry_run_prints_the_warning_once(self):
        self.stage({SUBJECT: LINE, OTHER: SQUARE})

        self.run_command("refresh_brazos_annual", "--year", str(YEAR), "--dry-run")

        operation = ImportOperation.objects.filter(county="brazos").latest("started_at")
        self.assertEqual(operation.warnings, [refused(PROP_ID)])
        self.assertEqual(self.output.getvalue().count(refused(PROP_ID)), 1)
