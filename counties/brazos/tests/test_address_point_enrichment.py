"""``enrich_brazos_address_points`` measures which properties the address points and the US Census
geocoder can place, and with ``--apply`` places them."""

from __future__ import annotations

import re
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import requests
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from counties.brazos.address_matching import match_addresses
from counties.brazos.address_points import ADDRESS_POINTS_URL
from counties.brazos.census_geocoder import CENSUS_GEOCODER_URL
from counties.brazos.models import (
    AddressPointEnrichmentAudit,
    BrazosPropertySnapshot,
    CoordinateEnrichmentAudit,
    PropertyAccount,
    PropertyImprovement,
    SnapshotOutcome,
)
from counties.brazos.tests.fake_address_points import FakeAddressPoints, feature
from counties.common.import_writers import FencedWriter
from counties.common.models import CountyWriter, ImportOperation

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

    def add_parcel(self) -> None:
        """A property that the parcel layer placed: without one, ``--apply`` is refused."""
        self.add_account(
            "in the layer",
            "1 EGRET ST",
            latitude=Decimal("30.6"),
            longitude=Decimal("-96.3"),
            coordinate_source="bcad-certified-gis",
            coordinate_source_year=YEAR,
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
            "no_address_point=2; no_house_number=1\n",
            output,
        )
        self.assertIn(
            "Total coverage: placed_accounts=3; unplaced_accounts=5; match_rate=0.3750; ", output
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
                "unplaced_accounts": 1,
                "match_rate": 0.5,
                "address_points": {
                    "placed_accounts": 1,
                    "exact": 1,
                    "building": 0,
                    "no_street_type": 0,
                    "unplaced_accounts": 1,
                    "direction": 0,
                    "points_apart": 0,
                    "no_address_point": 1,
                    "no_house_number": 0,
                },
                "geocoder": {
                    "asked_accounts": 1,
                    "placed_accounts": 0,
                    "exact": 0,
                    "not_exact": 0,
                    "unplaced_accounts": 1,
                    "no_match": 1,
                    "tie": 0,
                    "outside_county": 0,
                    "shared_position_accounts": 0,
                },
                "living_area": {"from_export": 0, "from_parcel_layer": 0, "unknown": 1},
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
        self.assertFalse(AddressPointEnrichmentAudit.objects.exists())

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

        self.add_account("latitude only", "12 HERON ST", latitude=Decimal("30.6"))
        self.add_account("longitude only", "12 HERON ST", longitude=Decimal("-96.3"))
        self.assertIn("eligible_accounts=3; placed_accounts=3", self.measure())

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


class ApplyTests(AddressPointTestCase):
    """What ``--apply`` writes, and what it refuses."""

    def setUp(self):
        super().setUp()
        self.service.features = [
            feature("12", "HERON", "ST", y=30.65, x=-96.35),
            feature("14", "HERON", "ST", y=30.66, x=-96.36),
        ]
        self.add_account("1", "12 HERON ST")
        self.add_account("2", "14 HERON ST 7")
        self.add_account("3", "16 HERON ST")
        self.add_parcel()

    def apply(self, minimum: str = "0.6", year: int = YEAR) -> str:
        self.output = StringIO()
        with self.service.online():
            call_command(
                "enrich_brazos_address_points",
                *("--year", str(year), "--apply", "--minimum-match-rate", minimum),
                stdout=self.output,
            )
        return self.output.getvalue()

    def location(self, prop_id: str) -> tuple[object, ...]:
        return PropertyAccount.objects.values_list(
            "latitude", "longitude", "coordinate_source", "coordinate_source_year"
        ).get(prop_id=prop_id, tax_year=YEAR)

    def assert_refused(self, message: str, **request) -> None:
        """An apply fails with ``message``, and leaves the rows and the audit table as they were."""
        models = (PropertyAccount, BrazosPropertySnapshot, AddressPointEnrichmentAudit)
        before = [list(model.objects.order_by("pk").values()) for model in models]
        with self.assertRaisesRegex(CommandError, message):
            self.apply(**request)
        after = [list(model.objects.order_by("pk").values()) for model in models]
        self.assertEqual(after, before)

    def test_places_each_property_that_a_point_answers(self):
        others = ("latitude", "longitude", "coordinate_source", "coordinate_source_year")

        def everything_else() -> list[dict]:
            rows = list(PropertyAccount.objects.order_by("prop_id").values())
            return [{name: row[name] for name in row if name not in others} for row in rows]

        before = everything_else(), list(BrazosPropertySnapshot.objects.values())

        output = self.apply()

        placed = ("brazos-911-address-point", 2026)
        self.assertEqual(self.location("1"), (Decimal("30.65"), Decimal("-96.35"), *placed))
        self.assertEqual(self.location("2"), (Decimal("30.66"), Decimal("-96.36"), *placed))
        self.assertEqual(self.location("3"), (None, None, "", None))
        self.assertEqual((everything_else(), list(BrazosPropertySnapshot.objects.values())), before)
        self.assertIn("eligible_accounts=3; placed_accounts=2; exact=1; building=1;", output)
        self.assertIn("Address-point enrichment applied: 2 properties placed.", output)
        self.assertNotIn("no property was changed", output)

    def test_leaves_every_other_property_as_it_was(self):
        parcel = (Decimal("30.6"), Decimal("-96.3"), "bcad-certified-gis", YEAR)
        self.add_account("business", "12 HERON ST", improvement="")
        self.add_account("mobile home", "12 HERON ST", improvement="M")
        self.add_account(
            "parcel",
            "12 HERON ST",
            **dict(
                zip(
                    ("latitude", "longitude", "coordinate_source", "coordinate_source_year"),
                    parcel,
                    strict=True,
                )
            ),
        )
        self.add_account("1", "12 HERON ST", year=YEAR - 1)

        self.apply()

        self.assertEqual(self.location("parcel"), parcel)
        for prop_id in ("business", "mobile home"):
            self.assertEqual(self.location(prop_id), (None, None, "", None))
        self.assertIsNone(PropertyAccount.objects.get(tax_year=YEAR - 1).latitude)
        self.assertEqual(AddressPointEnrichmentAudit.objects.get().updated_count, 2)

    def test_source_year_is_that_of_the_points(self):
        for row in self.service.features:
            row["attributes"]["date_acq"] = "2024-04-08"
        self.apply()
        self.assertEqual(self.location("1")[2:], ("brazos-911-address-point", 2024))

    def test_leaves_one_audit_row(self):
        self.apply("0.6")

        audit = AddressPointEnrichmentAudit.objects.get()
        self.assertEqual(
            (audit.snapshot, audit.target_year, audit.outcome, audit.updated_count, audit.reason),
            (self.snapshot, YEAR, "applied", 2, ""),
        )
        self.assertEqual(audit.minimum_match_rate, Decimal("0.6"))
        operation = ImportOperation.objects.get()
        self.assertEqual(audit.evidence, {"source_year": 2026, **operation.evidence["measured"]})
        self.assertEqual(audit.evidence["placed_accounts"], 2)
        self.assertEqual(audit.evidence["address_points"]["no_address_point"], 1)
        self.assertEqual(
            (operation.intent, operation.status, operation.requested_year),
            ("address_point_enrichment", "completed", YEAR),
        )
        self.assertEqual(operation.evidence["address_point_audit_id"], audit.pk)
        self.assertEqual(operation.evidence["updated_count"], 2)
        self.assertEqual(operation.evidence["minimum_match_rate"], 0.6)
        self.assertFalse(CoordinateEnrichmentAudit.objects.exists())

    def test_completed_snapshot_is_enriched_and_stays_as_it_was(self):
        BrazosPropertySnapshot.objects.update(
            outcome=SnapshotOutcome.COMPLETED, gis_source_year=YEAR
        )
        before = BrazosPropertySnapshot.objects.values().get()
        self.apply()
        self.assertIsNotNone(self.location("1")[0])
        self.assertEqual(BrazosPropertySnapshot.objects.values().get(), before)

    def test_minimum_share_is_required_and_is_a_share(self):
        with self.service.online(), self.assertRaisesRegex(CommandError, "--minimum-match-rate"):
            call_command("enrich_brazos_address_points", "--year", str(YEAR), "--apply")
        for minimum in ("-0.1", "1.1", "nan"):
            with self.subTest(minimum):
                self.assert_refused("between 0 and 1", minimum=minimum)
        self.assertEqual(self.service.queries, [])
        self.assertIsNone(self.location("1")[0])
        self.assertFalse(AddressPointEnrichmentAudit.objects.exists())

    def test_share_below_the_minimum_is_refused(self):
        self.assert_refused("below the required minimum", minimum="0.67")
        self.assertIn("placed_accounts=2;", self.output.getvalue())
        operation = ImportOperation.objects.get()
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.evidence["measured"]["placed_accounts"], 2)
        self.assertEqual(operation.evidence["minimum_match_rate"], 0.67)

    def test_share_equal_to_the_minimum_is_applied(self):
        PropertyAccount.objects.filter(prop_id="2").delete()
        self.apply("0.5")
        self.assertIsNotNone(self.location("1")[0])

    def test_run_that_places_nothing_is_refused_at_any_minimum(self):
        self.service.features = [feature("99", "EGRET", "ST")]
        self.assert_refused("places a property", minimum="0")
        PropertyAccount.objects.filter(latitude=None).delete()
        self.assert_refused("No property .* without coordinates", minimum="0")

    def test_year_that_is_not_published_is_refused_before_any_request(self):
        self.assert_refused("2025 is not the year of the published", year=YEAR - 1)
        self.assertEqual(self.service.queries, [])

    def test_apply_before_the_parcel_layer_is_refused_before_any_request(self):
        """Every home would be placed by its address, also the ones that have a parcel."""
        layer = PropertyAccount.objects.filter(prop_id="in the layer")
        for name, change in (
            ("earlier run of this command", {"coordinate_source": "brazos-911-address-point"}),
            ("no position", {"latitude": None, "longitude": None, "coordinate_source": ""}),
            ("other year", {"tax_year": YEAR - 1, "coordinate_source": "bcad-certified-gis"}),
        ):
            with self.subTest(name):
                ImportOperation.objects.all().delete()
                layer.update(**change)
                self.assert_refused("parcel layer is not loaded")
                self.assertEqual(self.service.queries, [])
                self.assertEqual(ImportOperation.objects.get().status, "failed")

    def test_that_refusal_names_a_heading_of_the_guide(self):
        PropertyAccount.objects.filter(prop_id="in the layer").delete()
        with self.assertRaises(CommandError) as raised:
            self.apply()

        named = re.search(r'see "(.+)" in (docs/\S+\.md)\.$', str(raised.exception))
        self.assertIsNotNone(named, str(raised.exception))
        heading, guide = named.groups()
        self.assertEqual(heading, "A lost file of a Brazos import")
        self.assertIn(f"\n#### {heading}\n", (Path(settings.BASE_DIR) / guide).read_text())

    def test_parcel_layer_of_an_earlier_year_is_enough(self):
        PropertyAccount.objects.filter(prop_id="in the layer").update(
            coordinate_source_year=YEAR - 1
        )
        self.assertIn("2 properties placed", self.apply())

    def test_measurement_needs_no_parcel_layer(self):
        PropertyAccount.objects.filter(prop_id="in the layer").delete()
        self.assertIn("placed_accounts=2;", self.measure())

    def test_city_of_a_property_chooses_between_two_points(self):
        self.service.features.append(
            feature("12", "HERON", "ST", y=30.75, post_comm="COLLEGE STATION")
        )
        PropertyAccount.objects.filter(prop_id="1").update(situs_city="COLLEGE STATION")
        self.apply()
        self.assertEqual(self.location("1")[0], Decimal("30.75"))

    def test_snapshot_that_is_replaced_while_the_points_are_read_is_refused(self):
        answer = self.service._answer

        def replace_and_answer(query: dict[str, str]) -> dict:
            BrazosPropertySnapshot.objects.update(tax_year=YEAR + 1)
            return answer(query)

        with (
            patch.object(self.service, "_answer", replace_and_answer),
            self.assertRaisesRegex(CommandError, "2026 is not the year of the published"),
        ):
            self.apply()
        self.assertIsNone(self.location("1")[0])
        self.assertFalse(AddressPointEnrichmentAudit.objects.exists())

    def test_position_that_a_property_gets_after_the_measurement_stays(self):
        parcel = (Decimal("30.6"), Decimal("-96.3"), "bcad-certified-gis", YEAR)

        def match_then_place(points, addresses):
            matches = match_addresses(points, addresses)
            latitude, longitude, source, source_year = parcel
            PropertyAccount.objects.filter(prop_id="1").update(
                latitude=latitude,
                longitude=longitude,
                coordinate_source=source,
                coordinate_source_year=source_year,
            )
            return matches

        with patch(
            "counties.brazos.address_point_enrichment.match_addresses", new=match_then_place
        ):
            self.apply()

        self.assertEqual(self.location("1"), parcel)
        self.assertEqual(self.location("2")[2], "brazos-911-address-point")
        self.assertEqual(AddressPointEnrichmentAudit.objects.get().updated_count, 1)

    def test_run_that_lost_the_county_writer_places_nothing(self):
        answer = self.service._answer

        def recover_writer_and_answer(query: dict[str, str]) -> dict:
            CountyWriter.objects.filter(county="brazos").update(operation=None, backend_pid=None)
            return answer(query)

        with (
            patch.object(self.service, "_answer", recover_writer_and_answer),
            self.assertRaisesRegex(FencedWriter, "has been fenced"),
        ):
            self.apply()

        self.assertIsNone(self.location("1")[0])
        self.assertFalse(AddressPointEnrichmentAudit.objects.exists())

    def test_second_run_finds_only_what_is_still_without_a_position(self):
        self.apply()
        first = self.location("1")
        self.service.features = [
            feature("12", "HERON", "ST", y=30.7),
            feature("16", "HERON", "ST", y=30.67),
        ]
        self.assertIn("eligible_accounts=1; placed_accounts=1;", self.apply("1"))
        self.assertEqual(self.location("1"), first)
        self.assertEqual(self.location("3")[0], Decimal("30.67"))
        self.assertEqual(AddressPointEnrichmentAudit.objects.count(), 2)

    def test_audit_row_that_cannot_be_written_undoes_the_positions(self):
        with (
            patch.object(
                AddressPointEnrichmentAudit.objects, "create", side_effect=DatabaseError("full")
            ),
            self.assertRaisesRegex(DatabaseError, "full"),
        ):
            self.apply()
        self.assertIsNone(self.location("1")[0])
        self.assertEqual(ImportOperation.objects.get().status, "failed")


class GeocoderTestCase(AddressPointTestCase):
    """Five properties without a position. The county has the street of each, and one address."""

    def setUp(self):
        super().setUp()
        self.geocoder = self.service.geocoder
        self.service.features = [
            feature("12", "HERON", "ST", y=30.65, x=-96.35),
            feature("18", "HERON", "ST", st_predir="W"),
            feature("20", "HERON", "ST"),
            feature("20", "HERON", "ST", y=30.75),
        ]
        self.add_account("1", "12 HERON ST")
        self.add_account("2", "14 HERON ST 7", situs_city="BRYAN", situs_zip="77801")
        self.add_account("3", "14 HERON ST 8", situs_city="BRYAN", situs_zip="77801")
        self.add_account("4", "20 (PVT) HERON ST")
        self.add_account("5", "18 E HERON ST")
        self.add_parcel()
        self.geocoder.places = {
            "12 HERON ST": "Exact -96.39,30.69",
            "14 HERON ST": "Non_Exact -96.36,30.67",
            "18 E HERON ST": "Exact -96.38,30.68",
            "20 HERON ST": "Exact -96.370429147083,30.671424041365",
        }

    def run_command(self, *options: str) -> str:
        output = StringIO()
        with self.service.online():
            call_command(
                "enrich_brazos_address_points", "--year", str(YEAR), *options, stdout=output
            )
        return output.getvalue()

    def positions(self) -> dict[str, list]:
        return {
            prop_id: position
            for prop_id, *position in PropertyAccount.objects.values_list(
                "prop_id",
                "latitude",
                "longitude",
                "coordinate_source",
                "coordinate_source_year",
            )
            if prop_id != "in the layer"
        }


class GeocoderTests(GeocoderTestCase):
    """The US Census geocoder is asked for what the county's address points do not place."""

    def test_asks_once_for_every_property_that_the_points_leave(self):
        """Not for the one whose direction the county contradicts, nor for one without a number."""
        self.add_account("6", "HERON ST")
        self.add_account("7", "")
        self.add_account("business", "14 HERON ST", improvement="")

        self.measure()

        self.assertEqual(
            self.geocoder.batches,
            [
                [
                    ["1", "14 HERON ST", "BRYAN", "TX", "77801"],
                    ["2", "14 HERON ST", "BRYAN", "TX", "77801"],
                    ["3", "20 HERON ST", "", "TX", ""],
                ]
            ],
        )

    def test_asks_nothing_when_the_points_leave_nothing(self):
        PropertyAccount.objects.filter(prop_id__in=("2", "3", "4")).delete()
        output = self.measure()
        self.assertEqual(self.geocoder.batches, [])
        self.assertIn("Geocoder coverage: asked_accounts=0; placed_accounts=0;", output)
        self.assertNotIn("ignores the unit", output)

    def test_large_batch_is_split_at_the_limit_of_the_service(self):
        with patch("counties.brazos.census_geocoder.BATCH_ADDRESSES", 2):
            output = self.measure()
        self.assertEqual([len(batch) for batch in self.geocoder.batches], [2, 1])
        self.assertIn("Geocoder coverage: asked_accounts=3; placed_accounts=3;", output)

    def test_reports_each_source_apart(self):
        for number, place in enumerate(("Tie", "No_Match", "Exact -95.36,29.76"), start=30):
            self.add_account(str(number), f"{number} HERON ST")
            self.geocoder.places[f"{number} HERON ST"] = place

        output = self.measure()

        self.assertIn(
            "eligible_accounts=8; placed_accounts=1; exact=1; building=0; no_street_type=0; "
            "unplaced_accounts=7; direction=1; points_apart=1; no_address_point=5; "
            "no_house_number=0\n",
            output,
        )
        self.assertIn(
            "Geocoder coverage: asked_accounts=6; placed_accounts=3; exact=1; not_exact=2; "
            "unplaced_accounts=3; no_match=1; tie=1; outside_county=1; "
            "shared_position_accounts=2\n",
            output,
        )
        self.assertIn(
            "Total coverage: placed_accounts=4; unplaced_accounts=4; match_rate=0.5000; ", output
        )

    def test_says_that_the_units_of_a_building_share_a_position(self):
        self.assertIn(
            "The US Census geocoder works out a position along the street from the house number, "
            "and ignores the unit. So the units of one building share a position: 2 of the 3 "
            "properties that it can place have the same position as another one.",
            self.measure(),
        )

    def test_leaves_what_was_asked_on_the_import_operation(self):
        self.measure()
        evidence = ImportOperation.objects.get().evidence
        self.assertEqual(
            evidence["geocoder"],
            {"service": CENSUS_GEOCODER_URL, "benchmark": "Public_AR_Current"},
        )
        self.assertEqual(evidence["measured"]["geocoder"]["not_exact"], 2)

    def test_apply_names_the_source_of_each_position(self):
        output = self.run_command("--apply", "--minimum-match-rate", "0.8")

        geocoded = ["us-census-geocoder", YEAR]
        self.assertEqual(
            self.positions(),
            {
                "1": [Decimal("30.65"), Decimal("-96.35"), "brazos-911-address-point", YEAR],
                "2": [Decimal("30.67"), Decimal("-96.36"), *geocoded],
                "3": [Decimal("30.67"), Decimal("-96.36"), *geocoded],
                "4": [Decimal("30.6714240"), Decimal("-96.3704291"), *geocoded],
                "5": [None, None, "", None],
            },
        )
        self.assertIn("Address-point enrichment applied: 4 properties placed.", output)
        audit = AddressPointEnrichmentAudit.objects.get()
        self.assertEqual(audit.updated_count, 4)
        self.assertEqual(audit.evidence["address_points"]["placed_accounts"], 1)
        self.assertEqual(audit.evidence["geocoder"]["placed_accounts"], 3)

    def test_geocoded_position_has_the_target_year_and_not_that_of_the_points(self):
        for row in self.service.features:
            row["attributes"]["date_acq"] = "2024-04-08"
        self.run_command("--apply", "--minimum-match-rate", "0")
        self.assertEqual(self.positions()["1"][3], 2024)
        self.assertEqual(self.positions()["2"][3], YEAR)

    def test_minimum_share_counts_both_sources(self):
        with self.assertRaisesRegex(CommandError, "0.8000 is below the required minimum of 0.81"):
            self.run_command("--apply", "--minimum-match-rate", "0.81")
        self.assertIsNone(self.positions()["2"][0])

    def test_geocoder_alone_can_place_properties(self):
        self.service.features = [feature("99", "EGRET", "ST")]
        self.run_command("--apply", "--minimum-match-rate", "0")
        self.assertEqual(self.positions()["1"][2], "us-census-geocoder")

    def test_second_run_asks_only_for_what_is_still_without_a_position(self):
        del self.geocoder.places["20 HERON ST"]
        self.run_command("--apply", "--minimum-match-rate", "0")
        first = self.positions()
        self.geocoder.batches.clear()
        self.geocoder.places["20 HERON ST"] = "Exact -96.37,30.68"
        # The county now has the address of two properties that the geocoder placed.
        self.service.features.append(feature("14", "HERON", "ST"))

        self.run_command("--apply", "--minimum-match-rate", "0")

        self.assertEqual([len(batch) for batch in self.geocoder.batches], [1])
        self.assertEqual(self.positions(), {**first, "4": self.positions()["4"]})
        self.assertEqual(self.positions()["4"][0], Decimal("30.68"))


class WithoutGeocoderTests(GeocoderTestCase):
    """``--skip-geocoder`` sends no address to the US Census geocoder (#693)."""

    NOT_ASKED = {"asked": False, "not_asked_accounts": 3}

    def test_measures_the_address_points_alone_and_says_so(self):
        output = self.run_command("--skip-geocoder")

        self.assertEqual(self.geocoder.batches, [])
        self.assertIn(
            "Geocoder coverage: the US Census geocoder was not asked; not_asked_accounts=3\n",
            output,
        )
        self.assertNotIn("asked_accounts=0", output)
        self.assertIn(
            "Total coverage: placed_accounts=1; unplaced_accounts=4; match_rate=0.2000; ", output
        )
        evidence = ImportOperation.objects.get().evidence
        self.assertEqual(evidence["geocoder"], {"asked": False})
        self.assertEqual(evidence["measured"]["geocoder"], self.NOT_ASKED)

    def test_places_what_the_points_place_and_the_audit_row_says_so(self):
        self.run_command("--skip-geocoder", "--apply", "--minimum-match-rate", "0.2")

        self.assertEqual(self.geocoder.batches, [])
        nowhere = [None, None, "", None]
        self.assertEqual(
            self.positions(),
            {
                "1": [Decimal("30.65"), Decimal("-96.35"), "brazos-911-address-point", YEAR],
                **dict.fromkeys(("2", "3", "4", "5"), nowhere),
            },
        )
        audit = AddressPointEnrichmentAudit.objects.get()
        self.assertEqual(audit.updated_count, 1)
        self.assertEqual(audit.evidence["geocoder"], self.NOT_ASKED)
        self.assertEqual(audit.evidence["placed_accounts"], 1)

    def test_a_refusal_does_not_say_that_the_geocoder_places_nothing(self):
        self.service.features = [feature("99", "EGRET", "ST")]
        with self.assertRaisesMessage(
            CommandError,
            "The county's address points place no property, and the US Census geocoder was not "
            "asked. No property was changed.",
        ):
            self.run_command("--skip-geocoder", "--apply", "--minimum-match-rate", "0")
        self.assertEqual(self.geocoder.batches, [])


class GeocoderFailureTests(GeocoderTestCase):
    """A geocoder that does not answer for every address fails the run, and nothing is placed."""

    def test_failed_request_is_repeated(self):
        self.geocoder.answers = [requests.ConnectionError("reset"), 503]
        self.assertIn("Geocoder coverage: asked_accounts=3; placed_accounts=3;", self.measure())
        self.assertEqual(len(self.geocoder.batches), 3)

    def test_geocoder_that_does_not_answer_fails_the_run(self):
        for answer, message in (
            (requests.ConnectionError("no route"), "no route"),
            (requests.Timeout("too slow"), "too slow"),
            (500, "500 Server Error"),
            ("<html><body>Unavailable</body></html>", "row 1 of the answer cannot be read"),
            ('"1","12 HERON ST","No_Match"\n', "answered for 1 of 3 addresses"),
        ):
            for options in ((), ("--apply", "--minimum-match-rate", "0")):
                with self.subTest(answer, options=options):
                    ImportOperation.objects.all().delete()
                    self.geocoder.batches.clear()
                    self.geocoder.answers = [answer] * 3

                    with self.assertRaisesRegex(
                        CommandError, f"Could not ask the US Census geocoder: .*{message}"
                    ):
                        self.run_command(*options)

                    self.assertEqual(len(self.geocoder.batches), 3)
                    self.assertEqual(
                        {position[0] for position in self.positions().values()}, {None}
                    )
                    self.assertFalse(AddressPointEnrichmentAudit.objects.exists())
                    operation = ImportOperation.objects.get()
                    self.assertEqual(operation.status, "failed")
                    self.assertEqual(operation.evidence["geocoder"]["service"], CENSUS_GEOCODER_URL)
                    self.assertNotIn("measured", operation.evidence)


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
