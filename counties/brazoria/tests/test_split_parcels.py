"""The position of a property with several rows in BCAD's parcel layer (#622)."""

from __future__ import annotations

from decimal import Decimal

import geopandas as gpd
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase
from django.urls import reverse
from shapely.geometry import Point, box
from shapely.geometry.base import BaseGeometry

from counties.brazoria.gis_coordinates import _Parcel, _property_position, interpret_gis_coordinates
from counties.brazoria.models import PropertyAccount
from counties.brazoria.tests import test_state_codes as layers
from counties.brazoria.tests.helpers import COMP_PROPS, PROP
from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate

SPLIT = "BCAD's parcel layer has several parcels for "
FEET = 3937 / 1200  # in a metre
#: Where the first home is, in the feet of the layer.
_HOME = gpd.GeoSeries([Point(-95.43, 29.17)], crs=4326).to_crs(2278).iloc[0]
X, Y = round(_HOME.x), round(_HOME.y)


def square(east: float = 0, north: float = 0, *, side: int = 60) -> BaseGeometry:
    """A square parcel: its centre in metres from the home's place, and its even side in feet."""
    x, y, half = X + round(east * FEET), Y + round(north * FEET), side // 2
    return box(x - half, y - half, x + half, y + half)


def position(shape: BaseGeometry) -> tuple[float, float]:
    point = gpd.GeoSeries([shape.centroid], crs=2278).to_crs(4326).iloc[0]
    return round(point.y, 6), round(point.x, 6)


def rows(prop_id: str, *shapes: BaseGeometry, **values: object) -> list[dict[str, object]]:
    return [{"prop_id": int(prop_id), "plane_shape": shape, **values} for shape in shapes]


def split_warning(*prop_ids: str) -> str:
    count = len(prop_ids)
    affected = "1 property, which gets" if count == 1 else f"{count} properties, which get"
    return f"{SPLIT}{affected} no coordinates: {', '.join(prop_ids)}."


OUTSIDE = square(200_000)
OTHER = rows(layers.OTHER, square(50))


class SplitParcelTests(layers.ParcelLayerTestCase):
    def place(self, prop_id: str = PROP) -> tuple[float, float] | None:
        account = self.account(prop_id)
        if account.latitude is None or account.longitude is None:
            self.assertEqual((account.latitude, account.longitude), (None, None))
            self.assertEqual(account.coordinate_source, "")
            return None
        self.assertEqual(account.coordinate_source, "brazoria-cad-parcel")
        return round(float(account.latitude), 6), round(float(account.longitude), 6)

    def assert_placed(self, expected: BaseGeometry | None, *shapes: BaseGeometry) -> None:
        """An import and a dry run of the shapes agree, and place the home in ``expected``."""
        self.stage(*rows(PROP, *shapes), *OTHER)
        warnings = [] if expected is not None else [split_warning(PROP)]

        preview = self.run_import("--dry-run")
        operation = self.publish().operation

        self.assertEqual(self.place(), expected and position(expected))
        self.assertEqual(self.layer_warnings(preview), warnings)
        self.assertEqual(self.layer_warnings(operation), warnings)
        inspected = operation.evidence["inspection"]["gis"]
        self.assertEqual(preview.evidence["gis"], inspected)
        self.assertEqual(
            inspected,
            {
                "source_records": len(shapes) + 1,
                "usable_coordinate_records": 1 if expected is None else 2,
                "invalid_coordinate_records": sum(shape is OUTSIDE for shape in shapes),
                "unusable_id_records": 0,
            },
        )

    def test_the_larger_of_two_parcels_that_lie_together_has_the_position(self):
        small, large = square(side=40), square(north=300, side=80)
        for shapes in ((small, large), (large, small)):
            with self.subTest(first=shapes[0].area):
                self.assert_placed(large, *shapes)

    def test_a_placed_home_has_its_comparables(self):
        neighbours = [
            row
            for index, prop_id in enumerate(COMP_PROPS, start=1)
            for row in rows(prop_id, square(east=40 * index))
        ]
        self.stage(
            *rows(PROP, square(), square(north=300)), *neighbours, certified=(PROP, *COMP_PROPS)
        )
        self.publish()

        page = self.client.get(reverse("brazoria_similar_properties", args=[PROP]))

        for index in range(1, len(COMP_PROPS) + 1):
            self.assertContains(page, f"OWNER {index}")

    def test_the_parcels_may_lie_500_metres_apart(self):
        near = square(side=80)
        for metres, expected in ((499, near), (501, None)):
            with self.subTest(metres):
                self.assert_placed(expected, near, square(north=metres))

    def test_every_pair_must_lie_together_and_not_only_neighbours(self):
        self.assert_placed(None, square(), square(east=400), square(east=800))

    def test_a_parcel_that_cannot_be_placed_leaves_the_home_without_a_position(self):
        self.assert_placed(None, square(), square(north=300), OUTSIDE)

    def test_of_parcels_with_the_same_area_the_southern_one_has_the_position(self):
        south, north = square(), square(north=300)
        for shapes in ((south, north), (north, south)):
            with self.subTest(first=shapes[0].centroid.y):
                self.assert_placed(south, *shapes)

    def test_two_identical_rows_are_one_place(self):
        self.assert_placed(square(), square(), square())

    def test_the_warning_names_only_the_homes_without_a_position(self):
        far = rows(layers.OTHER, square(), square(north=900))
        self.stage(*rows(PROP, square(), square(north=300)), *far)

        operation = self.publish().operation

        self.assertEqual(self.layer_warnings(operation), [split_warning(layers.OTHER)])
        self.assertIsNotNone(self.place())
        self.assertIsNone(self.place(layers.OTHER))
        self.assertEqual(self.account(layers.OTHER).situs_state, "")

    def test_a_long_list_names_the_first_hundred_and_counts_the_rest(self):
        split = [
            row for number in range(1, 103) for row in rows(str(number), square(), square(900))
        ]
        self.stage(*split, *OTHER)

        (warning,) = self.layer_warnings(self.run_import("--dry-run"))

        self.assertTrue(warning.startswith(f"{SPLIT}102 properties, which get no coordinates: "))
        self.assertTrue(warning.endswith(", 000000000100 and 2 more."), warning)

    def test_only_the_position_is_taken_from_the_rows(self):
        shapes = square(side=80), square(north=300)
        self.stage(*rows(PROP, *shapes, situs="9 LAYER RD", state_cd=layers.TOO_LONG), *OTHER)
        self.publish(command="load_brazoria_cad")
        PropertyAccount.objects.update(situs_address="")

        operation = self.publish(command="load_brazoria_gis").operation

        self.assertEqual(self.layer_warnings(operation), [])
        self.assertEqual(self.place(), position(shapes[0]))
        self.assertEqual(self.account().situs_address, "")
        self.assertEqual(self.account().state_class, "")
        self.assertEqual(self.account(layers.OTHER).situs_address, "100 MAIN ST")

    def test_a_fitting_code_of_a_placed_home_is_not_taken_either(self):
        self.stage(*rows(PROP, square(), square(north=300), state_cd="A1"), *OTHER)

        self.publish()

        self.assertEqual(self.account().state_class, "")
        self.assertEqual(self.account(layers.OTHER).state_class, "A1")

    def test_a_recovery_gives_the_same_position(self):
        self.stage(*rows(PROP, square(), square(north=300, side=80)), *OTHER)
        published = self.publish()
        before = self.place()
        PropertyAccount.objects.update(latitude=29.5, longitude=-95.5)
        user = get_user_model().objects.get(username="brazoria-reviewer")

        operation = recover(
            published, user=user, reason="Restore", binding=replay_binding(published)
        )
        candidate = ImportCandidate.objects.get(operation=operation)
        if candidate.state == "awaiting_review":
            self._review_and_apply(candidate.pk)
        else:
            apply(candidate, user=user, reason="Publish recovery")

        self.assertIsNotNone(before)
        self.assertEqual(self.place(), before)


class PositionRuleTests(SimpleTestCase):
    def test_of_equal_parcels_on_one_latitude_the_western_one_has_the_position(self):
        """No two points of BCAD's layer have exactly the same latitude, so this asks the rule."""
        west, east = (Decimal("29.17"), Decimal("-95.44")), (Decimal("29.17"), Decimal("-95.43"))
        parcels = [_Parcel((0.0, 0.0), 10.0, east), _Parcel((900.0, 0.0), 10.0, west)]

        self.assertEqual(_property_position(parcels), west)
        self.assertEqual(_property_position(parcels[::-1]), west)

    def test_a_layer_in_another_coordinate_system_is_measured_in_feet_too(self):
        near = [square(side=80), square(north=499)]
        far = [square(), square(north=501)]
        layer = gpd.GeoDataFrame(
            {"prop_id": [1, 1, 2, 2]}, geometry=[*near, *far], crs=2278
        ).to_crs(4326)

        evidence = interpret_gis_coordinates(layer)

        self.assertEqual(list(evidence.coordinates), ["000000000001"])
        self.assertEqual(evidence.unplaced_repeated_ids, ("000000000002",))

    def test_a_shape_that_the_plane_cannot_hold_is_only_counted(self):
        good = box(-95.431, 29.169, -95.429, 29.171)
        swapped = box(29.169, -95.431, 29.171, -95.429)
        layer = gpd.GeoDataFrame({"prop_id": [1, 2]}, geometry=[good, swapped], crs=4326)

        evidence = interpret_gis_coordinates(layer)

        self.assertEqual(list(evidence.coordinates), ["000000000001"])
        self.assertEqual(evidence.invalid_coordinate_records, 1)
