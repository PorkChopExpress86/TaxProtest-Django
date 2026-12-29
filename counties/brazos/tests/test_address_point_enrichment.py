"""``enrich_brazos_address_points`` measures which properties the address points can place."""

from __future__ import annotations

from decimal import Decimal
from io import StringIO

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from counties.brazos.address_points import ADDRESS_POINTS_URL
from counties.brazos.models import (
    BrazosPropertySnapshot,
    CoordinateEnrichmentAudit,
    PropertyAccount,
    PropertyImprovement,
    SnapshotOutcome,
)
from counties.brazos.tests.fake_address_points import FakeAddressPoints, feature
from counties.common.models import ImportOperation

YEAR = 2026


class AddressPointTestCase(TestCase):
    def setUp(self):
        self.snapshot = BrazosPropertySnapshot.objects.create(
            tax_year=YEAR, outcome=SnapshotOutcome.PARTIAL, cad_source_year=YEAR
        )
        self.service = FakeAddressPoints()

    def add_account(
        self, prop_id: str, address: str, *, improvement: str = "R", year: int = YEAR, **fields
    ) -> PropertyAccount:
        """A property that owns one improvement of type ``improvement``, or none."""
        if improvement:
            PropertyImprovement.objects.create(
                prop_id=prop_id, imp_id="1", tax_year=year, improvement_type=improvement
            )
        return PropertyAccount.objects.create(
            prop_id=prop_id, tax_year=year, situs_address=address, **fields
        )

    def measure(self, year: int = YEAR) -> str:
        output = StringIO()
        with self.service.online():
            call_command("enrich_brazos_address_points", "--year", str(year), stdout=output)
        return output.getvalue()

    def assert_fails(self, message: str, year: int = YEAR) -> ImportOperation:
        """The command fails with ``message``, stores it, and reports no measurement."""
        output = StringIO()
        with self.service.online(), self.assertRaisesRegex(CommandError, message):
            call_command("enrich_brazos_address_points", "--year", str(year), stdout=output)
        self.assertNotIn("coverage", output.getvalue())
        operation = ImportOperation.objects.get()
        self.assertEqual(operation.status, "failed")
        self.assertRegex(operation.errors[0], message)
        self.assertNotIn("measured", operation.evidence)
        return operation


class MeasurementTests(AddressPointTestCase):
    def test_reports_each_tier_and_each_reason(self):
        self.service.features = [
            feature("12", "HERON", "ST", unit="7"),
            feature("14", "HERON", "ST"),
            feature("16", "HERON", "CR"),
            feature("18", "HERON", "ST", st_predir="W"),
            feature("20", "HERON", "ST"),
            feature("20", "HERON", "ST", y=30.75),
        ]
        for prop_id, address in enumerate(
            (
                "12 HERON ST 7",
                "14 HERON ST 7",
                "16 HERON CIR",
                "18 E HERON ST",
                "20 HERON ST",
                "22 HERON ST",
                "24 HERON ST",
                "HERON ST",
            )
        ):
            self.add_account(str(prop_id), address)

        output = self.measure()

        self.assertIn(
            "Address-point coverage: source_year=2026; target_year=2026; points_read=6; "
            "points_without_position=0; eligible_accounts=8; placed_accounts=3; exact=1; "
            "building=1; no_street_type=1; unplaced_accounts=5; direction=1; points_apart=1; "
            "no_address_point=2; no_house_number=1; match_rate=0.3750",
            output,
        )
        self.assertIn("no property was changed", output)

    def test_leaves_the_measurement_on_the_import_operation(self):
        self.service.features = [feature("12", "HERON", "ST")]
        self.add_account("1", "12 HERON ST")
        self.add_account("2", "14 HERON ST")

        self.measure()

        operation = ImportOperation.objects.get()
        self.assertEqual(
            (operation.county, operation.intent, operation.status, operation.requested_year),
            ("brazos", "address_point_analysis", "completed", YEAR),
        )
        evidence = operation.evidence
        self.assertEqual(evidence["service"], ADDRESS_POINTS_URL)
        self.assertEqual(evidence["query"]["where"], "fips=48041")
        self.assertEqual(evidence["points_read"], 1)
        self.assertEqual(evidence["source_year"], 2026)
        self.assertRegex(evidence["points_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            evidence["measured"],
            {
                "eligible_accounts": 2,
                "placed_accounts": 1,
                "placed": {"exact": 1, "building": 0, "no_street_type": 0},
                "unplaced_accounts": 1,
                "unplaced": {
                    "direction": 0,
                    "points_apart": 0,
                    "no_address_point": 1,
                    "no_house_number": 0,
                },
                "match_rate": 0.5,
            },
        )

    def test_digest_tells_two_reads_apart(self):
        self.service.features = [feature("12", "HERON", "ST")]
        for moved in (30.65, 30.65, 30.66):
            self.service.features[0]["geometry"] = {"x": -96.35, "y": moved}
            self.measure()
        first, same, other = (
            operation.evidence["points_sha256"]
            for operation in ImportOperation.objects.order_by("started_at")
        )
        self.assertEqual(first, same)
        self.assertNotEqual(first, other)

    def test_changes_no_property_and_no_snapshot(self):
        self.service.features = [feature("12", "HERON", "ST")]
        self.add_account("1", "12 HERON ST")
        models = (PropertyAccount, PropertyImprovement, BrazosPropertySnapshot)
        before = [list(model.objects.values()) for model in models]

        self.assertIn("exact=1", self.measure())

        self.assertEqual([list(model.objects.values()) for model in models], before)
        self.assertFalse(CoordinateEnrichmentAudit.objects.exists())

    def test_only_a_residential_property_without_coordinates_is_eligible(self):
        self.service.features = [feature("12", "HERON", "ST")]
        self.add_account("business", "12 HERON ST", improvement="")
        self.add_account("mobile home", "12 HERON ST", improvement="M")
        self.add_account("commercial", "12 HERON ST", improvement="C")
        self.add_account(
            "parcel", "12 HERON ST", latitude=Decimal("30.6"), longitude=Decimal("-96.3")
        )
        self.add_account("earlier year", "12 HERON ST", year=YEAR - 1)
        PropertyAccount.objects.create(
            prop_id="parcel", tax_year=YEAR - 1, situs_address="12 HERON ST"
        )
        # Another year's improvement says nothing about this year's property.
        self.add_account("demolished", "12 HERON ST", improvement="")
        PropertyImprovement.objects.create(
            prop_id="demolished", imp_id="1", tax_year=YEAR - 1, improvement_type="R"
        )
        self.assertIn("eligible_accounts=0; placed_accounts=0", self.measure())

        eligible = self.add_account("eligible", "12 HERON ST")
        PropertyImprovement.objects.create(
            prop_id=eligible.prop_id, imp_id="2", tax_year=YEAR, improvement_type="R"
        )
        self.assertIn("eligible_accounts=1; placed_accounts=1", self.measure())

    def test_queries_do_not_grow_with_the_properties(self):
        self.service.features = [feature("12", "HERON", "ST")]
        self.add_account("1", "12 HERON ST")
        self.measure()  # The first operation of a county also creates its writer.
        self.service.queries = []
        with CaptureQueriesContext(connection) as few:
            self.measure()
        for prop_id in range(2, 12):
            self.add_account(str(prop_id), "12 HERON ST")
        requests_before = len(self.service.queries)

        with CaptureQueriesContext(connection) as many:
            self.assertIn("eligible_accounts=11", self.measure())

        self.assertEqual(len(many), len(few))
        self.assertEqual(len(self.service.queries), 2 * requests_before)

    def test_year_that_is_not_published_is_refused_before_any_request(self):
        self.add_account("1", "12 HERON ST", year=YEAR - 1)
        self.assert_fails(
            "2025 is not the year of the published Brazos property snapshot, which is 2026",
            year=YEAR - 1,
        )
        self.assertEqual(self.service.queries, [])

    def test_replaced_snapshot_is_not_the_published_one(self):
        self.snapshot.delete()
        for year, is_active in ((YEAR - 1, False), (YEAR, True)):
            BrazosPropertySnapshot.objects.create(
                tax_year=year,
                outcome=SnapshotOutcome.PARTIAL,
                cad_source_year=year,
                is_active=is_active,
            )
        self.service.features = [feature("12", "HERON", "ST")]
        self.assertIn(f"target_year={YEAR};", self.measure())

    def test_no_published_snapshot_is_refused(self):
        BrazosPropertySnapshot.objects.update(is_active=False)
        self.assert_fails("No Brazos property snapshot is published")


class ReadTests(AddressPointTestCase):
    def setUp(self):
        super().setUp()
        self.add_account("1", "4500 HERON ST")
        self.service.features = [feature(str(number), "HERON", "ST") for number in range(1, 4501)]

    def test_reads_every_page(self):
        self.assertIn("points_read=4500;", self.measure())
        self.assertEqual(
            [query.get("resultOffset") for query in self.service.queries],
            [None, "0", "2000", "4000"],
        )
        self.assertEqual(ImportOperation.objects.get().evidence["measured"]["placed_accounts"], 1)

    def test_failed_request_is_repeated(self):
        error = {"error": {"code": 500, "message": "Error performing query operation"}}
        self.service.answers = [requests.ConnectionError("reset"), 503, None, error]
        self.assertIn("points_read=4500;", self.measure())
        self.assertEqual(len(self.service.queries), 7)

    def test_service_that_cannot_be_reached_fails(self):
        self.service.answers = [requests.ConnectionError("no route")] * 10
        operation = self.assert_fails("Could not read the county's address points.*no route")
        self.assertEqual(len(self.service.queries), 3)
        self.assertEqual(operation.evidence["service"], ADDRESS_POINTS_URL)

    def test_service_that_fails_on_a_later_page_fails(self):
        for answer in (requests.Timeout("too slow"), 500):
            with self.subTest(answer):
                ImportOperation.objects.all().delete()
                self.service.answers = [None, None, *[answer] * 3]
                self.assert_fails("Could not read the county's address points")

    def test_answers_that_are_not_the_whole_county_fail(self):
        row = {**feature("12", "HERON", "ST")}
        row["attributes"] = {**(row["attributes"] or {}), "objectid": 1}
        error = {"error": {"code": 400, "message": "Unable to complete operation."}}
        for name, answers, message in (
            ("error in an answer of status 200", [error] * 3, "Unable to complete operation"),
            ("no count", [{"features": []}] * 3, 'without "count"'),
            ("no points", [{"count": 0}], "holds no points"),
            ("no rows", [None, *[{"count": 3}] * 3], 'without "features"'),
            ("short page", [None, {"features": [row]}], "1 rows where 2,000 were due"),
            (
                "the same rows twice",
                [{"count": 4000}, *[{"features": [row] * 2000}] * 2],
                "the same row twice",
            ),
        ):
            with self.subTest(name):
                ImportOperation.objects.all().delete()
                self.service.answers = list(answers)
                self.assert_fails(message)

    def test_count_that_is_not_the_number_of_rows_fails(self):
        self.service.count = 4000
        self.assert_fails("more rows than the 4,000 it counted")
        ImportOperation.objects.all().delete()
        self.service.count = 4501
        self.assert_fails("500 rows where 501 were due")

    def test_points_of_several_years_or_of_no_year_fail(self):
        for date, message in (
            ("2025-04-08", "of several years: 2025, 2026"),
            (None, "without a date"),
            ("April", "without a date"),
        ):
            with self.subTest(date):
                ImportOperation.objects.all().delete()
                self.service.features[7] = feature("7", "HERON", "ST", date_acq=date)
                self.assert_fails(message)

    def test_point_without_a_position_places_nothing(self):
        self.service.features[-1]["geometry"] = None
        self.service.features[-2] = feature("4499", "HERON", "ST", x="NaN", y="NaN")
        output = self.measure()
        self.assertIn("points_read=4500; points_without_position=2;", output)
        self.assertIn("placed_accounts=0", output)
