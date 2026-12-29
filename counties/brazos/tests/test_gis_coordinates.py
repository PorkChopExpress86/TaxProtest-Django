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

    def test_counts_the_rows_with_id_zero_and_those_with_an_unusable_id(self):
        import geopandas as gpd
        from shapely.geometry import Point

        nan = float("nan")
        for name, prop_ids, zero, unusable in (
            ("whole numbers", [10013, 0, 0, -5, 10**12, 10**12 - 1], 2, 2),
            ("a blank among whole numbers", [10013.0, 0.0, nan, 10013.5], 1, 2),
            ("text", ["10013", " 0010055 ", "0", "000", "", "abc"], 2, 2),
            ("text of a decimal number", ["10013", "10013.0", "1.0013E4", "0.0"], 0, 3),
            ("mixed", [10013, 0, None, -5, False, True, nan], 1, 5),
        ):
            with self.subTest(name):
                layer = gpd.GeoDataFrame(
                    {"PROP_ID": prop_ids},
                    geometry=[Point(3556000, 10120000)] * len(prop_ids),
                    crs="EPSG:2277",
                )
                evidence = interpret_gis_coordinates(layer)
                self.assertEqual(
                    (evidence.zero_id_records, evidence.unusable_id_records), (zero, unusable)
                )
                self.assertEqual(evidence.source_records, len(prop_ids))

        empty = gpd.GeoDataFrame({"PROP_ID": []}, geometry=[], crs="EPSG:4326")
        evidence = interpret_gis_coordinates(empty)
        self.assertEqual((evidence.zero_id_records, evidence.unusable_id_records), (0, 0))


class PointInsideParcelTests(SimpleTestCase):
    """A property's position is a point inside its parcel (#586). Shapes are in feet, EPSG:2277."""

    ORIGIN = (3556000, 10120000)

    def polygon(self, *corners: tuple[float, float]):
        from shapely.geometry import Polygon

        east, north = self.ORIGIN
        return Polygon([(east + x, north + y) for x, y in corners])

    def interpret(self, *shapes, prop_ids: list[int] | None = None):
        import geopandas as gpd

        prop_ids = prop_ids or list(range(1, len(shapes) + 1))
        return interpret_gis_coordinates(
            gpd.GeoDataFrame({"PROP_ID": prop_ids}, geometry=list(shapes), crs="EPSG:2277")
        )

    def stored_point(self, evidence, prop_id: int = 1):
        """The position as the seven-decimal columns store it, back in the layer's own feet."""
        import geopandas as gpd
        from shapely.geometry import Point

        latitude, longitude = evidence.coordinates[normalize_prop_id(prop_id)]
        stored = Point(round(float(longitude), 7), round(float(latitude), 7))
        return gpd.GeoSeries([stored], crs="EPSG:4326").to_crs(epsg=2277).iloc[0]

    def test_an_l_shaped_parcel_is_placed_inside_the_l(self):
        parcel = self.polygon((0, 0), (1000, 0), (1000, 100), (100, 100), (100, 1000), (0, 1000))
        self.assertFalse(parcel.contains(parcel.centroid))

        self.assertTrue(parcel.contains(self.stored_point(self.interpret(parcel))))

    def test_a_parcel_that_holds_its_centre_is_placed_there(self):
        # The centre of a triangle is the mean of its corners. A point on its surface is elsewhere.
        parcel = self.polygon((0, 0), (3000, 0), (0, 600))

        point = self.stored_point(self.interpret(parcel))

        east, north = self.ORIGIN
        self.assertAlmostEqual(point.x, east + 1000, delta=0.05)
        self.assertAlmostEqual(point.y, north + 200, delta=0.05)

    def test_a_parcel_of_several_parts_is_placed_inside_one_of_them(self):
        from shapely.geometry import MultiPolygon

        west = self.polygon((0, 0), (100, 0), (100, 100), (0, 100))
        east = self.polygon((900, 0), (1000, 0), (1000, 100), (900, 100))

        point = self.stored_point(self.interpret(MultiPolygon([west, east])))

        self.assertEqual([west.contains(point), east.contains(point)].count(True), 1)

    def test_an_invalid_shape_is_placed_inside_the_area_it_draws(self):
        # The outline crosses itself, and draws two triangles. Without a repair, the point is the
        # first corner, about 700 feet from them.
        parcel = self.polygon((0, 300), (500, 800), (500, 900), (700, 800), (700, 1000))
        self.assertFalse(parcel.is_valid)
        crossing = (1700 / 3, 2600 / 3)
        drawn = [
            self.polygon((500, 800), (500, 900), crossing),
            self.polygon((700, 800), (700, 1000), crossing),
        ]

        point = self.stored_point(self.interpret(parcel))

        self.assertTrue(any(part.contains(point) for part in drawn))

    def test_a_shape_that_holds_no_point_is_refused_and_named(self):
        from shapely.geometry import Polygon

        parcel = self.polygon((0, 0), (100, 0), (100, 100), (0, 100))
        line = self.polygon((0, 0), (100, 0), (200, 0))
        unbounded = self.polygon((0, 0), (100, 0), (float("inf"), 100))

        # An empty or missing shape is only counted, and a PROP_ID of 0 is no property.
        evidence = self.interpret(
            parcel, unbounded, line, line, Polygon(), None, prop_ids=[1, 3, 2, 0, 4, 5]
        )

        self.assertEqual(set(evidence.coordinates), {"000000000001"})
        self.assertEqual(evidence.refused_shape_ids, ("000000000002", "000000000003"))
        self.assertEqual(evidence.invalid_coordinate_records, 4)
