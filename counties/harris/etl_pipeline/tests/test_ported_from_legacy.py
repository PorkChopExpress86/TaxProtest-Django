"""Tests ported from the legacy ``test_residential_etl.py`` and
``test_load_gis_data.py`` suites to cover edge cases the pipeline
integration tests didn't yet exercise.

These cover:
- Condo/multifamily/auxiliary state-class exclusion (not just A1 vs F1)
- ``refresh_property_readiness`` requiring a building with rooms, but not GIS
- ``load_gis_parcels`` account-map linking, non-residential exclusion,
  parcel-id clobbering, and centroid-before-reprojection CRS ordering
"""

from __future__ import annotations

import tempfile
import warnings
from decimal import Decimal
from pathlib import Path

import geopandas as gpd
from django.test import TestCase
from shapely.geometry import Point

from counties.harris.etl_pipeline.gis_loader import load_gis_parcels
from counties.harris.etl_pipeline.readiness import refresh_property_readiness
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.residential import is_residential_state_class


class StateClassExclusionTests(TestCase):
    """Ported from test_bulk_load_properties_excludes_condo_and_multifamily_rows.

    The pipeline integration test only covers A1 vs F1; this test verifies
    that Z4 (condo), B1 (multifamily), and A3 (auxiliary) are also excluded
    at the residential-classification level.
    """

    def test_condo_multifamily_and_auxiliary_classes_are_not_residential(self) -> None:
        self.assertTrue(is_residential_state_class("A1"))
        self.assertTrue(is_residential_state_class("A2"))
        self.assertTrue(is_residential_state_class("A4"))
        self.assertTrue(is_residential_state_class("E1"))
        self.assertFalse(is_residential_state_class("A3"))
        self.assertFalse(is_residential_state_class("B1"))
        self.assertFalse(is_residential_state_class("B2"))
        self.assertFalse(is_residential_state_class("Z1"))
        self.assertFalse(is_residential_state_class("Z4"))


class RefreshPropertyReadinessTests(TestCase):
    """Ported from test_refresh_property_readiness_requires_rooms_building_and_gis.

    The readiness logic moved from etl.py to etl_pipeline/readiness.py;
    this test verifies the requirement (rooms + building) and non-residential
    exclusion still hold. Coordinates are not required: a house without a
    parcel polygon stays searchable.
    """

    def _create_property(
        self, *, account_number, with_gis=True, state_class="A1"
    ) -> PropertyRecord:
        return PropertyRecord.objects.create(
            address=f"{account_number} ST",
            city="Houston",
            zipcode="77001",
            value=Decimal("250000"),
            account_number=account_number,
            owner_name="Owner",
            assessed_value=Decimal("245000"),
            building_area=Decimal("2000"),
            land_area=Decimal("8000"),
            state_class=state_class,
            is_residential=state_class != "F1",
            latitude=Decimal("29.7600000") if with_gis else None,
            longitude=Decimal("-95.3700000") if with_gis else None,
        )

    def _create_building(self, prop, with_rooms=True) -> BuildingDetail:
        return BuildingDetail.objects.create(
            property=prop,
            account_number=prop.account_number,
            building_number=1,
            quality_code="C",
            condition_code="AV",
            year_built=2005,
            heat_area=Decimal("2000"),
            bedrooms=3 if with_rooms else None,
            bathrooms=Decimal("2.0") if with_rooms else None,
            is_active=True,
        )

    def test_readiness_requires_rooms_and_building_but_not_gis(self) -> None:
        ready_prop = self._create_property(account_number="READY001")
        self._create_building(ready_prop)

        missing_gis_prop = self._create_property(account_number="WAIT001", with_gis=False)
        self._create_building(missing_gis_prop)

        non_residential = self._create_property(account_number="OFFICE001", state_class="F1")
        self._create_building(non_residential)

        results = refresh_property_readiness()

        ready_prop.refresh_from_db()
        missing_gis_prop.refresh_from_db()
        non_residential.refresh_from_db()

        self.assertEqual(results.ready_properties_set, 2)
        self.assertTrue(ready_prop.is_data_ready)
        self.assertTrue(missing_gis_prop.is_data_ready)
        self.assertFalse(non_residential.is_data_ready)


class LoadGisParcelsTests(TestCase):
    """Ported from test_load_gis_parcels_updates_records_with_account_map.

    The GIS loading logic moved from etl.py to etl_pipeline/gis_loader.py.
    This test verifies account-map linking, non-residential exclusion,
    and parcel-id clobbering behavior.
    """

    def test_load_gis_parcels_updates_records_with_account_map(self) -> None:
        prop1 = PropertyRecord.objects.create(
            address="4 MAIN ST",
            city="Houston",
            zipcode="77001",
            account_number="GIS1",
            state_class="A1",
            is_residential=True,
        )
        prop2 = PropertyRecord.objects.create(
            address="5 MAIN ST",
            city="Houston",
            zipcode="77001",
            account_number="GIS2",
            state_class="A1",
            is_residential=True,
        )
        non_res = PropertyRecord.objects.create(
            address="6 COMMERCE ST",
            city="Houston",
            zipcode="77002",
            account_number="GIS_NON",
            state_class="F1",
            is_residential=False,
        )

        rows = [
            ("GIS1", "P1", -95.1, 29.1),
            ("GIS2", "P2", -95.2, 29.2),
            ("GIS2", "P2", -95.2, 29.2),
            ("GIS_NON", "PNR", -95.26, 29.26),
            ("MISSING", "P3", -95.3, 29.3),
            ("", "P4", -95.4, 29.4),
        ]
        with tempfile.TemporaryDirectory() as folder:
            layer = Path(folder) / "parcels.shp"
            gpd.GeoDataFrame(
                {"ACCT": [row[0] for row in rows], "PARCEL_ID": [row[1] for row in rows]},
                geometry=[Point(row[2], row[3]) for row in rows],
                crs="EPSG:4326",
            ).to_file(layer)
            updated = load_gis_parcels(str(layer), chunk_size=2, refresh_readiness=False)

        self.assertEqual(updated, 2)
        prop1.refresh_from_db()
        prop2.refresh_from_db()
        non_res.refresh_from_db()
        self.assertEqual(prop1.parcel_id, "P1")
        self.assertEqual(prop2.parcel_id, "P2")
        self.assertEqual((float(prop1.latitude), float(prop1.longitude)), (29.1, -95.1))
        self.assertEqual((float(prop2.latitude), float(prop2.longitude)), (29.2, -95.2))
        self.assertIsNone(non_res.latitude)
        self.assertIsNone(non_res.longitude)
        self.assertNotEqual(non_res.parcel_id, "PNR")


class CentroidCrsTests(TestCase):
    """Ported from test_load_gis_data.py's CentroidCrsTests.

    Verifies that parcel centroids are computed in the shapefile's
    projected CRS before reprojecting to WGS84, avoiding the geopandas
    "Geometry is in a geographic CRS" warning.
    """

    def _write_polygon_shapefile(self, path: Path):
        import geopandas as gpd
        from shapely.geometry import Polygon

        self.parcel = Polygon(
            [(3100000, 13800000), (3101500, 13800000), (3101500, 13800400), (3100000, 13800400)]
        )
        gpd.GeoDataFrame(
            {"ACCT": ["GISCRS001"], "PARCEL_ID": ["P1"]},
            geometry=[self.parcel],
            crs="EPSG:2278",
        ).to_file(path)

    def test_centroid_is_computed_before_reprojection(self):
        import geopandas as gpd

        PropertyRecord.objects.create(
            address="1 Centroid St",
            city="Houston",
            zipcode="77002",
            account_number="GISCRS001",
            state_class="A1",
            is_residential=True,
        )

        with tempfile.TemporaryDirectory() as tmp:
            shp = Path(tmp) / "parcels.shp"
            self._write_polygon_shapefile(shp)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                load_gis_parcels(str(shp), refresh_readiness=False)

            expected = gpd.GeoSeries([self.parcel], crs="EPSG:2278").centroid.to_crs(epsg=4326)

        self.assertEqual(
            [w for w in caught if "geographic CRS" in str(w.message)],
            [],
            "taking a centroid in EPSG:4326 warns; compute it in the projected CRS first",
        )

        record = PropertyRecord.objects.get(account_number="GISCRS001")
        self.assertAlmostEqual(float(record.latitude), float(expected.y.iloc[0]), places=6)
        self.assertAlmostEqual(float(record.longitude), float(expected.x.iloc[0]), places=6)
