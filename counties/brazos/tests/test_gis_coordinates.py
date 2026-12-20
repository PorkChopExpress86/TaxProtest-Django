"""Focused geospatial evidence tests shared by both Brazos GIS consumers."""

from __future__ import annotations

from django.core.management import CommandError
from django.test import SimpleTestCase

from counties.brazos.gis_coordinates import interpret_gis_coordinates, normalize_prop_id


class GisCoordinateInterpretationTests(SimpleTestCase):
    def test_reports_normalized_duplicate_and_invalid_coordinate_evidence(self):
        import geopandas as gpd
        from shapely.geometry import Point, Polygon

        parcel = Polygon(
            [
                (3556000, 10120000),
                (3557500, 10120000),
                (3557500, 10120400),
                (3556000, 10120400),
            ]
        )
        source = gpd.GeoDataFrame(
            {"PROP_ID": [10013, 10013, None, 10055]},
            geometry=[parcel, Point(3557000, 10120200), Point(0, 0), Point()],
            crs="EPSG:2277",
        )

        evidence = interpret_gis_coordinates(source)

        self.assertEqual(evidence.source_records, 4)
        self.assertEqual(evidence.usable_coordinate_records, 1)
        self.assertEqual(evidence.distinct_source_ids, 2)
        self.assertEqual(evidence.duplicate_source_ids, 1)
        self.assertEqual(evidence.invalid_coordinate_records, 1)
        self.assertEqual(set(evidence.coordinates), {"000000010013"})

        expected = gpd.GeoSeries([Point(3557000, 10120200)], crs="EPSG:2277").to_crs(epsg=4326)
        latitude, longitude = evidence.coordinates["000000010013"]
        self.assertAlmostEqual(float(latitude), float(expected.y.iloc[0]), places=7)
        self.assertAlmostEqual(float(longitude), float(expected.x.iloc[0]), places=7)

    def test_normalize_prop_id_rejects_booleans_negatives_and_fractions(self):
        self.assertEqual(normalize_prop_id(10013), "000000010013")
        self.assertEqual(normalize_prop_id("10013"), "000000010013")
        self.assertEqual(normalize_prop_id(10013.0), "000000010013")
        for bad in (None, True, False, 0, -5, 10013.5, float("nan"), 10**12, "abc"):
            self.assertIsNone(normalize_prop_id(bad))

    def test_rejects_missing_prop_id_or_missing_crs_and_handles_empty_frame(self):
        import geopandas as gpd
        from shapely.geometry import Point

        no_prop = gpd.GeoDataFrame({"OTHER": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326")
        with self.assertRaises(CommandError):
            interpret_gis_coordinates(no_prop)

        no_crs = gpd.GeoDataFrame({"PROP_ID": [1]}, geometry=[Point(0, 0)])
        with self.assertRaises(CommandError):
            interpret_gis_coordinates(no_crs)

        empty = gpd.GeoDataFrame({"PROP_ID": []}, geometry=[], crs="EPSG:4326")
        evidence = interpret_gis_coordinates(empty)
        self.assertEqual(evidence.source_records, 0)
        self.assertEqual(evidence.usable_coordinate_records, 0)

    def test_out_of_bounds_coordinates_are_counted_invalid_not_stored(self):
        import geopandas as gpd
        from shapely.geometry import Point

        source = gpd.GeoDataFrame(
            {"PROP_ID": [10013, 10014]},
            geometry=[Point(-96.3, 30.6), Point(200.0, 95.0)],
            crs="EPSG:4326",
        )
        evidence = interpret_gis_coordinates(source)
        self.assertEqual(set(evidence.coordinates), {"000000010013"})
        self.assertEqual(evidence.usable_coordinate_records, 1)
        self.assertEqual(evidence.invalid_coordinate_records, 1)
