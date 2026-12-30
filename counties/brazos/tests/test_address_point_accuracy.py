"""``enrich_brazos_address_points --check-accuracy`` measures the match on homes with a parcel."""

from __future__ import annotations

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from counties.brazos.models import (
    AddressPointEnrichmentAudit,
    BrazosPropertySnapshot,
    PropertyAccount,
)
from counties.brazos.tests.fake_address_points import feature
from counties.brazos.tests.test_address_point_enrichment import YEAR, AddressPointTestCase
from counties.common.models import ImportOperation

#: Degrees of latitude in one metre, on the sphere that the match uses.
DEGREE = 1 / 111_195.08
#: Where the parcel of each home is.
SOUTH, WEST = 30.6, -96.3
NOTHING_CHANGED = "Analysis complete; no property was changed."


class AccuracyTests(AddressPointTestCase):
    def add_home(self, number: int, street: str = "HERON ST", **fields) -> None:
        """A home with a parcel at ``number`` of a street."""
        position = {
            "latitude": Decimal(str(SOUTH)),
            "longitude": Decimal(str(WEST)),
            "coordinate_source": "bcad-certified-gis",
            "coordinate_source_year": YEAR,
        }
        self.add_account(f"{street} {number}", f"{number} {street}", **position | fields)

    def add_point(self, number: int, metres: float, name: str = "HERON", kind: str = "ST", **parts):
        """An address point that is ``metres`` north of the parcels."""
        point = feature(str(number), name, kind, x=WEST, y=SOUTH + metres * DEGREE, **parts)
        self.service.features.append(point)

    def add_exact(self, *distances: float) -> None:
        """A home for each distance, whose own address point is that far away."""
        for number, metres in enumerate(distances, start=len(self.service.features) + 1):
            self.add_home(number)
            self.add_point(number, metres)

    def check(self, *flags: str, year: int = YEAR) -> list[str]:
        output = StringIO()
        with self.service.online():
            call_command(
                "enrich_brazos_address_points",
                *("--year", str(year), "--check-accuracy", *flags),
                stdout=output,
            )
        return output.getvalue().splitlines()

    def accuracy(self) -> dict:
        return ImportOperation.objects.latest("started_at").evidence["accuracy"]

    def exact(self) -> dict:
        self.check()
        return self.accuracy()["tiers"]["exact"]

    def test_each_tier_has_its_own_distances_and_each_reason_its_count(self):
        self.add_exact(10, 20, 60)
        # Another unit: the tier "building", with an even number of homes.
        for number, metres in ((101, 30), (102, 41)):
            self.add_home(number)
            self.add_point(number, metres, unit="7")
        self.add_home(201, "E HERON ST")
        self.add_point(201, 5, st_predir="W")
        self.add_home(202)
        self.add_point(202, 5)
        self.add_point(202, 500)
        self.add_home(203)
        self.add_account(
            "no number",
            "HERON ST",
            latitude=Decimal("30.6"),
            longitude=Decimal("-96.3"),
            coordinate_source="bcad-certified-gis",
        )

        lines = self.check()

        self.assertEqual(
            lines[-5:],
            [
                "Accuracy: source_year=2026; target_year=2026; compared_accounts=9; "
                "placed_accounts=5; unplaced_accounts=4; direction=1; points_apart=1; "
                "no_address_point=1; no_house_number=1",
                "Accuracy of exact: placed_accounts=3; median_m=20.0; p95_m=60.0; max_m=60; "
                "over_1_km=0",
                "Accuracy of building: placed_accounts=2; median_m=35.5; p95_m=41.0; max_m=41; "
                "over_1_km=0",
                "Accuracy of no_street_type: placed_accounts=0",
                NOTHING_CHANGED,
            ],
        )
        distances = ("placed_accounts", "median_m", "p95_m", "max_m", "over_1_km")
        self.assertEqual(
            self.accuracy(),
            {
                "compared_accounts": 9,
                "placed_accounts": 5,
                "unplaced_accounts": 4,
                "direction": 1,
                "points_apart": 1,
                "no_address_point": 1,
                "no_house_number": 1,
                "tiers": {
                    "exact": dict(zip(distances, (3, 20.0, 60.0, 60, 0), strict=True)),
                    "building": dict(zip(distances, (2, 35.5, 41.0, 41, 0), strict=True)),
                    "no_street_type": {"placed_accounts": 0},
                },
            },
        )

    def test_the_percentile_of_twenty_homes_is_the_nineteenth(self):
        self.add_exact(*range(10, 210, 10))

        exact = self.exact()

        self.assertEqual((exact["median_m"], exact["p95_m"], exact["max_m"]), (105.0, 190.0, 200))

    def test_one_home_is_its_own_median_and_percentile(self):
        self.add_exact(12.34)

        exact = self.exact()

        self.assertEqual((exact["median_m"], exact["p95_m"], exact["max_m"]), (12.3, 12.3, 12))

    def test_over_one_kilometre_starts_above_1000_metres(self):
        self.add_exact(999)
        self.assertEqual(self.exact()["over_1_km"], 0)
        # Rounded to a metre this is 1,000, and it is over the limit.
        self.add_exact(1000.4, 1001)

        exact = self.exact()

        self.assertEqual((exact["over_1_km"], exact["max_m"]), (2, 1001))

    def test_compares_only_homes_of_the_year_with_a_position_from_the_layer(self):
        self.add_exact(10)
        self.add_home(2, "EGRET ST", coordinate_source="brazos-911-address-point")
        self.add_home(3, "EGRET ST", coordinate_source="us-census-geocoder")
        self.add_home(
            4,
            "EGRET ST",
            latitude=None,
            longitude=None,
            coordinate_source="",
            coordinate_source_year=None,
        )
        self.add_home(5, "EGRET ST", improvement="C")
        self.add_home(6, "EGRET ST", improvement="")
        self.add_home(7, "EGRET ST", year=YEAR - 1)
        # Home 4 had a parcel in the year before.
        self.add_home(4, "EGRET ST", year=YEAR - 1)
        self.add_home(8, "EGRET ST", coordinate_source_year=YEAR - 1)
        for number in range(2, 9):
            self.add_point(number, 10, name="EGRET")

        self.check()

        # The home of an earlier year's layer counts too.
        self.assertEqual(self.accuracy()["compared_accounts"], 2)
        self.assertEqual(self.accuracy()["placed_accounts"], 2)

    def test_changes_nothing_and_does_not_ask_the_geocoder(self):
        self.add_exact(10)
        self.add_home(50)
        before = list(PropertyAccount.objects.order_by("pk").values())

        self.check()

        self.assertEqual(self.service.geocoder.batches, [])
        self.assertEqual(list(PropertyAccount.objects.order_by("pk").values()), before)
        self.assertFalse(AddressPointEnrichmentAudit.objects.exists())
        operation = ImportOperation.objects.get()
        self.assertEqual(
            (operation.intent, operation.status, operation.requested_year),
            ("address_point_accuracy", "completed", YEAR),
        )
        self.assertNotIn("measured", operation.evidence)
        self.assertNotIn("geocoder", operation.evidence)
        self.assertEqual(operation.evidence["points_read"], 1)

    def test_more_homes_need_no_more_queries(self):
        self.add_exact(10)
        self.check()  # The first operation of a county also creates its writer.
        queries = []
        for count in (1, 30):
            self.add_exact(*[10] * count)
            with CaptureQueriesContext(connection) as captured:
                self.check()
            queries.append(len(captured))
        self.assertEqual(*queries)

    def assert_refused(self, message: str, *flags: str, year: int = YEAR) -> None:
        with self.assertRaises(CommandError) as raised:
            self.check(*flags, year=year)
        self.assertEqual(str(raised.exception), message)
        self.assertEqual(self.service.queries, [])

    def test_is_not_combined_with_apply_or_a_minimum(self):
        self.add_exact(10)
        for flags in (
            ("--apply",),
            ("--minimum-match-rate", "0"),
            ("--apply", "--minimum-match-rate", "0.5"),
        ):
            with self.subTest(flags):
                self.assert_refused(
                    "--check-accuracy cannot be combined with --apply or --minimum-match-rate.",
                    *flags,
                )
        self.assertFalse(ImportOperation.objects.exists())

    def test_is_refused_without_a_home_that_has_a_parcel(self):
        self.add_account("no position", "12 HERON ST")
        message = (
            "No home of 2026 has a position from BCAD's parcel layer, so there is nothing to "
            "compare."
        )

        self.assert_refused(message)

        operation = ImportOperation.objects.get()
        self.assertEqual((operation.status, operation.errors), ("failed", [message]))

    def test_is_refused_for_another_year_and_without_a_snapshot(self):
        self.add_exact(10)
        self.assert_refused(
            "2025 is not the year of the published Brazos property snapshot, which is 2026.",
            year=YEAR - 1,
        )
        BrazosPropertySnapshot.objects.update(is_active=False)
        self.assert_refused("No Brazos property snapshot is published.")

    def test_a_failure_of_the_service_reports_nothing(self):
        self.add_exact(10)
        self.service.answers = [500] * 3

        with self.assertRaises(CommandError):
            self.check()

        operation = ImportOperation.objects.get()
        self.assertEqual(operation.status, "failed")
        self.assertNotIn("accuracy", operation.evidence)
