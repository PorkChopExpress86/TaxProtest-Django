"""The living area that ``enrich_brazos_address_points --apply`` gives a home that it places (#585).

BCAD's parcel layer, which has the living area of other homes, leaves these homes out. Theirs comes
from the improvement rows of the certified export.
"""

from __future__ import annotations

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.brazos.models import (
    AddressPointEnrichmentAudit,
    BrazosPropertySnapshot,
    PropertyAccount,
    PropertyImprovement,
    PropertyImprovementDetail,
    SnapshotOutcome,
)
from counties.brazos.readiness import BrazosActiveSnapshotReadiness
from counties.brazos.tests.fake_address_points import FakeAddressPoints, feature
from counties.brazos.tests.test_older_coordinates import YEAR as LAYER_YEAR
from counties.brazos.tests.test_older_coordinates import LayerTestCase
from counties.common.models import ImportOperation
from counties.common.tests.similarity_scenarios import BRAZOS_TAX_YEAR as YEAR
from counties.common.tests.similarity_scenarios import brazos_property

SUBJECT = "BS0000000001"


class PlacedHomeTestCase(TestCase):
    def setUp(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=YEAR, outcome=SnapshotOutcome.COMPLETED, cad_source_year=YEAR
        )
        # Without a property that the parcel layer placed, ``--apply`` is refused.
        PropertyAccount.objects.create(
            prop_id="in the layer",
            tax_year=YEAR,
            latitude=Decimal("30.6"),
            longitude=Decimal("-96.3"),
            coordinate_source="bcad-certified-gis",
        )
        self.service = FakeAddressPoints(feature("12", "HERON", "ST"))
        self.output = StringIO()

    def add_home(self, prop_id: str, *rows: tuple[str, str | None], **fields) -> None:
        """A home that a point can place, whose improvement "2" has these detail rows."""
        PropertyAccount.objects.create(
            **{"prop_id": prop_id, "tax_year": YEAR, "situs_address": "12 HERON ST", **fields}
        )
        self.add_improvement(prop_id, "2", *rows)

    def add_improvement(
        self,
        prop_id: str,
        imp_id: str,
        *rows: tuple[str, str | None],
        improvement_type: str = "R",
        year: int = YEAR,
    ) -> None:
        PropertyImprovement.objects.create(
            prop_id=prop_id, imp_id=imp_id, tax_year=year, improvement_type=improvement_type
        )
        self.add_rows(prop_id, imp_id, *rows, year=year)

    @staticmethod
    def add_rows(
        prop_id: str, imp_id: str, *rows: tuple[str, str | None], year: int = YEAR
    ) -> None:
        for seq, (description, quantity) in enumerate(rows, start=1):
            PropertyImprovementDetail.objects.create(
                prop_id=prop_id,
                imp_id=imp_id,
                tax_year=year,
                detail_seq=seq,
                detail_description=description,
                detail_quantity=quantity and Decimal(quantity),
            )

    def run_command(self, *options: str) -> str:
        self.output = StringIO()
        with self.service.online():
            call_command(
                "enrich_brazos_address_points", "--year", str(YEAR), *options, stdout=self.output
            )
        return self.output.getvalue()

    def apply(self) -> str:
        return self.run_command("--apply", "--minimum-match-rate", "0")

    def area(self, prop_id: str, year: int = YEAR) -> Decimal | None:
        return PropertyAccount.objects.get(prop_id=prop_id, tax_year=year).living_area


class LivingAreaTests(PlacedHomeTestCase):
    def test_area_is_every_main_area_and_second_floor_row(self):
        self.add_home("one floor", ("MAIN AREA", "1500"), ("GARAGE", "400"))
        self.add_home("two floors", ("MAIN AREA", "1500"), ("SECOND FLOOR", "700.5"))
        self.add_home(
            "wings",
            *(("MAIN AREA", "1000"), ("MAIN AREA", "250"), ("PORCH", "90")),
            *(("SECOND FLOOR", "300"), ("SECOND FLOOR", "50.25")),
        )

        self.apply()

        self.assertEqual(self.area("one floor"), 1500)
        self.assertEqual(self.area("two floors"), Decimal("2200.5"))
        self.assertEqual(self.area("wings"), Decimal("1600.25"))

    def test_area_is_that_of_all_residential_buildings_and_mobile_homes(self):
        self.add_home("1", ("MAIN AREA", "1500"))
        self.add_improvement("1", "10", ("MAIN AREA", "900"))
        for imp_id, other in (("0", "C"), ("11", "I"), ("12", "NHS"), ("13", "")):
            self.add_improvement("1", imp_id, ("MAIN AREA", "7000"), improvement_type=other)
        # An improvement's id can be used again by another property, and in another year.
        self.add_home("2", ("MAIN AREA", "1100"))
        self.add_rows("another property", "10", ("MAIN AREA", "3"))
        self.add_improvement("2", "10", ("MAIN AREA", "8000"), improvement_type="C")
        self.add_improvement("1", "1", ("MAIN AREA", "5"), year=YEAR - 1)
        self.add_improvement("1", "0", ("MAIN AREA", "4"), year=YEAR - 1)
        self.add_rows("1", "10", ("MAIN AREA", "6"), year=YEAR - 1)
        self.add_home("3", ("MAIN AREA", "1000"), ("SECOND FLOOR", "200"))
        self.add_improvement("3", "3", ("MAIN AREA", "800"), improvement_type="M")

        self.apply()

        self.assertEqual(self.area("1"), 2400)
        self.assertEqual(self.area("2"), 1100)
        self.assertEqual(self.area("3"), 2000)

    def test_a_building_without_an_area_does_not_hide_that_of_another(self):
        self.add_home("1", ("GARAGE", "400"))
        self.add_improvement("1", "3", ("MAIN AREA", "900"))
        self.add_home("2")
        self.add_improvement("2", "1", ("MAIN AREA", "1200"), improvement_type="M")

        output = self.apply()

        self.assertEqual(self.area("1"), 900)
        self.assertEqual(self.area("2"), 1200)
        self.assertIn("living_area_from_export=2;", output)

    def test_a_property_with_only_a_mobile_home_is_not_placed(self):
        self.add_home("house", ("MAIN AREA", "1500"))
        PropertyAccount.objects.create(prop_id="M", tax_year=YEAR, situs_address="12 HERON ST")
        self.add_improvement("M", "1", ("MAIN AREA", "1200"), improvement_type="M")

        self.apply()

        account = PropertyAccount.objects.get(prop_id="M")
        self.assertEqual((account.latitude, account.living_area), (None, None))

    def test_buildings_that_do_not_fit_together_end_the_run(self):
        self.add_home("1", ("MAIN AREA", "60000000"))
        self.add_improvement("1", "3", ("MAIN AREA", "60000000"), improvement_type="M")
        before = list(PropertyAccount.objects.order_by("pk").values())

        with self.assertRaisesRegex(CommandError, "property 1 a living area of 120000000"):
            self.apply()

        self.assertEqual(list(PropertyAccount.objects.order_by("pk").values()), before)

    def test_home_without_a_usable_area_is_placed_without_one(self):
        self.add_home("no rows")
        self.add_home("no quantity", ("MAIN AREA", None))
        self.add_home("zero", ("MAIN AREA", "0"))
        self.add_home("below zero", ("MAIN AREA", "-5"))

        output = self.apply()

        for account in PropertyAccount.objects.all():
            with self.subTest(account.prop_id):
                self.assertIsNotNone(account.latitude)
                self.assertIsNone(account.living_area)
        self.assertIn("living_area_from_export=0;", output)
        self.assertIn("living_area_unknown=4", output)

    def test_living_area_of_the_parcel_layer_stays(self):
        # The layer gives a home with several parcels a living area but no position.
        self.add_home("several parcels", ("MAIN AREA", "1500"), living_area=1800)
        self.add_home("zero in the layer", ("MAIN AREA", "1500"), living_area=0)
        position = {"latitude": Decimal("30.6"), "longitude": Decimal("-96.3")}
        self.add_home("parcel", ("MAIN AREA", "1500"), living_area=1900, **position)
        self.add_home("parcel without", ("MAIN AREA", "1500"), **position)

        self.apply()

        self.assertEqual(self.area("several parcels"), 1800)
        self.assertEqual(self.area("zero in the layer"), 0)
        self.assertEqual(self.area("parcel"), 1900)
        self.assertIsNone(self.area("parcel without"))

    def test_property_that_is_not_placed_gets_no_living_area(self):
        self.add_home("placed", ("MAIN AREA", "1500"))
        self.add_home("no point", ("MAIN AREA", "1500"), situs_address="99 HERON ST")
        self.add_home("last year", ("MAIN AREA", "1500"), tax_year=YEAR - 1)
        self.add_improvement("last year", "2", ("MAIN AREA", "1500"), year=YEAR - 1)
        PropertyAccount.objects.create(prop_id="shop", tax_year=YEAR, situs_address="12 HERON ST")
        self.add_improvement("shop", "1", ("MAIN AREA", "1500"), improvement_type="C")

        self.apply()

        self.assertEqual(self.area("placed"), 1500)
        self.assertIsNone(self.area("no point"))
        self.assertIsNone(self.area("last year", YEAR - 1))
        self.assertIsNone(self.area("shop"))

    def test_report_and_evidence_count_where_the_living_areas_come_from(self):
        self.add_home("1", ("MAIN AREA", "1500"))
        self.add_home("2", ("MAIN AREA", "1500"))
        self.add_home("3", ("MAIN AREA", "1500"), living_area=1800)
        self.add_home("4", ("MAIN AREA", "1500"), living_area=0)
        self.add_home("5")
        self.add_home("no point", ("MAIN AREA", "1500"), situs_address="99 HERON ST")
        self.add_home("no point either", situs_address="99 HERON ST")
        counts = {"from_export": 2, "from_parcel_layer": 2, "unknown": 1}
        reported = (
            "living_area_from_export=2; living_area_from_parcel_layer=2; living_area_unknown=1"
        )

        self.assertIn(reported, self.run_command())
        self.assertIsNone(self.area("1"))
        self.assertIn(reported, self.apply())

        for operation in ImportOperation.objects.all():
            self.assertEqual(operation.evidence["measured"]["living_area"], counts)
        self.assertEqual(AddressPointEnrichmentAudit.objects.get().evidence["living_area"], counts)

    def test_living_area_that_does_not_fit_ends_the_run_and_names_the_property(self):
        self.add_home("1", ("MAIN AREA", "1500"))
        self.add_home("2", ("MAIN AREA", "99999999.99"), ("SECOND FLOOR", "0.01"))
        before = list(PropertyAccount.objects.order_by("pk").values())

        for options in ((), ("--apply", "--minimum-match-rate", "0")):
            with (
                self.subTest(options),
                self.assertRaisesRegex(CommandError, "property 2 .*100,?000,?000.00"),
            ):
                self.run_command(*options)
            self.assertIn("placed_accounts=2;", self.output.getvalue())
            self.assertEqual(list(PropertyAccount.objects.order_by("pk").values()), before)
            operation = ImportOperation.objects.latest("started_at")
            self.assertEqual(operation.status, "failed")
            self.assertEqual(operation.evidence["measured"]["placed_accounts"], 2)
        self.assertFalse(AddressPointEnrichmentAudit.objects.exists())

    def test_home_that_the_geocoder_places_gets_its_area_too(self):
        self.add_home("street", ("MAIN AREA", "1500"), situs_address="14 EGRET ST")
        self.service.geocoder.places["14 EGRET ST"] = "Exact -96.37,30.67"

        self.assertIn("living_area_from_export=1;", self.apply())

        self.assertEqual(self.area("street"), 1500)

    def test_area_of_a_home_that_the_geocoder_places_must_fit_too(self):
        self.add_home("street", ("MAIN AREA", "100000000"), situs_address="14 EGRET ST")
        self.service.geocoder.places["14 EGRET ST"] = "Exact -96.37,30.67"

        with self.assertRaisesRegex(CommandError, "property street a living area of 100000000"):
            self.apply()

        self.assertIsNone(PropertyAccount.objects.get(prop_id="street").latitude)

    def test_largest_living_area_is_stored(self):
        self.add_home("1", ("MAIN AREA", "99999999.99"))
        self.apply()
        self.assertEqual(self.area("1"), Decimal("99999999.99"))

    def test_living_area_that_would_not_be_written_ends_no_run(self):
        too_large = ("MAIN AREA", "100000000")
        self.add_home("1", ("MAIN AREA", "1500"))
        self.add_home("no point", too_large, situs_address="99 HERON ST")
        self.add_home("several parcels", too_large, living_area=1800)
        self.apply()
        self.assertEqual(self.area("1"), 1500)
        self.assertEqual(self.area("several parcels"), 1800)

    def test_queries_do_not_grow_with_the_homes(self):
        counts = []
        self.add_home("0", ("MAIN AREA", "1500"))
        self.apply()  # The first operation of a county also creates its writer.
        for start, end in ((1, 2), (2, 30)):
            for number in range(start, end):
                self.add_home(str(number), ("MAIN AREA", "1500"), ("SECOND FLOOR", "500"))
            with CaptureQueriesContext(connection) as queries:
                self.apply()
            counts.append(len(queries))
        self.assertEqual(self.area("29"), 2000)
        self.assertEqual(counts[0], counts[1])


class PlacedHomePagesTests(PlacedHomeTestCase):
    """A home that the parcel layer leaves out, before and after it is placed."""

    def setUp(self):
        super().setUp()
        improvement = {"year_built": 2006, "building": {}}
        for number in range(1, 5):
            brazos_property(
                f"BC000000000{number}",
                improvements=(improvement,),
                acreage=("0.25",),
                living_area=Decimal(2000 + 50 * number),
            )
        neighbour = PropertyAccount.objects.get(prop_id="BC0000000001")
        self.service.features = [
            feature("12", "HERON", "ST", y=float(neighbour.latitude), x=float(neighbour.longitude))
        ]
        # What the certified export alone gives a property.
        brazos_property(
            SUBJECT,
            improvements=(improvement,),
            acreage=("0.25",),
            situs_address="12 HERON ST",
            latitude=None,
            longitude=None,
            coordinate_source="",
            coordinate_source_year=None,
            living_area=None,
            year_built=None,
            class_code="",
        )
        PropertyImprovementDetail.objects.filter(prop_id=SUBJECT).delete()
        self.add_rows(SUBJECT, f"IMP-{SUBJECT}-1", ("MAIN AREA", "1500"), ("SECOND FLOOR", "643"))

    def test_placed_home_is_compared_as_a_residence_and_is_report_ready(self):
        readiness = BrazosActiveSnapshotReadiness()
        before = readiness.project(SUBJECT)
        self.assertEqual((before.comparison_mode, before.has_equity_facts), (None, False))

        self.apply()

        after = readiness.project(SUBJECT)
        self.assertEqual(
            (after.comparison_mode, after.has_equity_facts, after.report_ready),
            ("residential", True, True),
        )

    def test_pages_of_a_placed_home_use_its_living_area(self):
        self.apply()
        for name in ("brazos_similar_properties", "brazos_protest_analysis"):
            with self.subTest(name):
                page = self.client.get(reverse(name, args=[SUBJECT]))
                self.assertEqual(len(page.context["comps"]), 4)
                self.assertContains(page, "2,143")
        # As a neighbour's comparable too.
        page = self.client.get(reverse("brazos_similar_properties", args=["BC0000000001"]))
        self.assertIn(SUBJECT, {comp.key for comp in page.context["comps"]})


class LaterParcelLayerTests(LayerTestCase):
    """What a GIS recovery does with the living area that a placed home has from the export."""

    KEPT, PLACED = 10013, 10088

    def recover(self, prop_ids: list[int], **columns: float) -> PropertyAccount:
        """Publish a snapshot, place one home, load a parcel layer, and return the home."""
        self.publish_enriched([self.KEPT], others=(self.PLACED,), acreage=True)
        home = PropertyAccount.objects.filter(prop_id=f"{self.PLACED:012d}")
        home.update(situs_address="12 HERON ST")
        for model in (PropertyImprovement, PropertyImprovementDetail):
            model.objects.filter(prop_id=f"{self.PLACED:012d}").delete()
        key = {"prop_id": f"{self.PLACED:012d}", "imp_id": "1", "tax_year": LAYER_YEAR}
        PropertyImprovement.objects.create(**key, improvement_type="R")
        PropertyImprovementDetail.objects.create(
            **key, detail_description="MAIN AREA", detail_quantity=1500
        )
        with FakeAddressPoints(feature("12", "HERON", "ST")).online():
            call_command(
                "enrich_brazos_address_points",
                *("--year", str(LAYER_YEAR), "--apply", "--minimum-match-rate", "0"),
                stdout=self.output,
            )
        self.assertEqual(home.get().living_area, 1500)
        self.stage_layer(LAYER_YEAR, prop_ids, **columns)
        self.publish("load_brazos_gis")
        return home.get()

    def test_living_area_of_a_home_that_the_layer_lacks_stays(self):
        home = self.recover([self.KEPT], living_are=1800.0)
        self.assertEqual(home.living_area, 1500)
        self.assertEqual(home.coordinate_source, "brazos-911-address-point")

    def test_living_area_of_the_layer_replaces_it(self):
        for living_area in (1800.0, 0.0):
            with self.subTest(living_area):
                home = self.recover([self.KEPT, self.PLACED], living_are=living_area)
                self.assertEqual(home.living_area, living_area)
                self.assertEqual(home.coordinate_source, "bcad-certified-gis")
