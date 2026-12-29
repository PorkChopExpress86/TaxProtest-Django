from __future__ import annotations

import geopandas as gpd
import shapely
from django.core.management.base import CommandError
from django.test import SimpleTestCase
from shapely.geometry import MultiPolygon, Point, Polygon, box

from counties.brazoria.gis_coordinates import interpret_gis_coordinates, normalize_prop_id


def _square(longitude: float = -95.43, latitude: float = 29.17) -> Polygon:
    return box(longitude - 0.0001, latitude - 0.0001, longitude + 0.0001, latitude + 0.0001)


def _layer(prop_ids: list[object], shapes: list[object]) -> gpd.GeoDataFrame:
    """A parcel layer in BCAD's coordinate system, from shapes in longitude and latitude."""
    return gpd.GeoDataFrame({"prop_id": prop_ids}, geometry=shapes, crs=4326).to_crs(2278)


class GisCoordinateTests(SimpleTestCase):
    def test_normalize_prop_id_zero_pads_and_rejects_bad_values(self):
        self.assertEqual(normalize_prop_id(647864), "000000647864")
        self.assertIsNone(normalize_prop_id(0))
        self.assertIsNone(normalize_prop_id(None))
        self.assertIsNone(normalize_prop_id(1.5))

    def test_duplicate_conflicting_ids_are_excluded_from_unambiguous_coordinates(self):
        frame = _layer(
            [10013, 10013, 10014, 0, None, 10015],
            [_square(), _square(-95.44, 29.18), *[_square()] * 3, _square(-97.0)],
        )
        evidence = interpret_gis_coordinates(frame)
        self.assertEqual(evidence.repeated_source_ids, ("000000010013",))
        self.assertNotIn("000000010013", evidence.unambiguous_coordinates)
        self.assertIn("000000010014", evidence.unambiguous_coordinates)
        self.assertEqual(evidence.zero_id_records, 2)
        self.assertEqual(evidence.invalid_coordinate_records, 1)

    def _place(self, shape: object) -> Point:
        """Where the property of a parcel is put, as the database keeps it: to seven decimals."""
        evidence = interpret_gis_coordinates(_layer([10013], [shape]))
        latitude, longitude = evidence.coordinates["000000010013"]
        return Point(round(float(longitude), 7), round(float(latitude), 7))

    def test_a_parcel_is_placed_at_its_centre(self):
        shape = Polygon([(-95.44, 29.17), (-95.42, 29.17), (-95.435, 29.18), (-95.44, 29.18)])
        centre = _layer([10013], [shape]).geometry.centroid.to_crs(4326).iloc[0]
        place = self._place(shape)
        self.assertAlmostEqual(place.x, centre.x, places=6)
        self.assertAlmostEqual(place.y, centre.y, places=6)

    def test_a_parcel_whose_centre_is_outside_it_is_placed_inside_it(self):
        shape = Polygon(
            [
                (-95.44, 29.17),
                (-95.43, 29.17),
                (-95.43, 29.171),
                (-95.439, 29.171),
                (-95.439, 29.18),
                (-95.44, 29.18),
            ]
        )
        self.assertFalse(shape.contains(shape.centroid))
        self.assertTrue(shape.contains(self._place(shape)))

    def test_a_shape_in_two_parts_is_placed_inside_one_of_them(self):
        shape = MultiPolygon([_square(-95.44), _square(-95.42)])
        self.assertTrue(shape.contains(self._place(shape)))

    def test_a_self_crossing_shape_is_placed_inside_itself(self):
        shape = Polygon([(-95.44, 29.17), (-95.42, 29.19), (-95.42, 29.17), (-95.44, 29.175)])
        self.assertFalse(shape.is_valid)
        self.assertTrue(shapely.make_valid(shape).contains(self._place(shape)))

    def test_a_point_outside_the_county_limits_is_not_usable(self):
        inside = [(-95.4, 28.71), (-95.4, 29.69), (-95.99, 29.17), (-94.91, 29.17)]
        outside = [(-95.4, 28.69), (-95.4, 29.71), (-96.01, 29.17), (-94.89, 29.17)]
        places = inside + outside
        ids = list(range(1, len(places) + 1))
        evidence = interpret_gis_coordinates(_layer(ids, [_square(*place) for place in places]))
        self.assertEqual(sorted(evidence.coordinates), [str(i).zfill(12) for i in ids[:4]])
        self.assertEqual(evidence.invalid_coordinate_records, 4)

    def test_a_shape_without_a_point_inside_it_is_counted(self):
        no_area = Polygon([(-95.44, 29.17), (-95.42, 29.17), (-95.44, 29.17)])
        evidence = interpret_gis_coordinates(
            _layer([1, 2, 3, 4], [None, Polygon(), no_area, _square()])
        )
        self.assertEqual(list(evidence.coordinates), ["000000000004"])
        self.assertEqual(evidence.invalid_coordinate_records, 3)

    def test_a_layer_without_a_coordinate_reference_system_is_refused(self):
        layer = gpd.GeoDataFrame({"prop_id": [10013]}, geometry=[_square()])
        with self.assertRaisesMessage(
            CommandError, "BCAD parcel layer has no coordinate reference system."
        ):
            interpret_gis_coordinates(layer)
