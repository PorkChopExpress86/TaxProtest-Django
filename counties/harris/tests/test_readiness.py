"""Harris readiness: the web serves exactly what coverage qualification measures."""

from decimal import Decimal
from uuid import uuid4

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import (
    AssessmentHistory,
    PropertyJurisdictionExemption,
    TaxUnitRate,
)
from counties.harris.adapter import adapter
from counties.harris.etl_pipeline.candidate import outcome_populations
from counties.harris.models import BuildingDetail, PropertyRecord

OUTCOMES = {
    "search": "search_ready",
    "comparable": "comparable_ready",
    "report": "report_ready",
    "tax": "tax_impact_ready",
}


def publish_year(year):
    ImportCandidate.objects.create(
        county="harris",
        operation=ImportOperation.objects.create(
            county="harris", intent="full", status="published"
        ),
        state="published",
        storage_schema=f"harris_candidate_{uuid4().hex}",
        evidence={"property_source_year": year},
        property_source_year=year,
    )


def harris_property(
    key,
    *,
    residential=True,
    data_ready=True,
    located=True,
    equity=True,
    rooms=True,
    exemption_year=None,
):
    prop = PropertyRecord.objects.create(
        account_number=key,
        is_residential=residential,
        is_data_ready=data_ready,
        latitude=29.7 if located else None,
        longitude=-95.4 if located else None,
        assessed_value=250000 if equity else None,
    )
    BuildingDetail.objects.create(
        property=prop,
        account_number=key,
        building_number=1,
        heat_area=1800 if equity else None,
        bedrooms=3 if rooms else None,
        bathrooms=2 if rooms else None,
    )
    if exemption_year is not None:
        PropertyJurisdictionExemption.objects.create(
            county="harris",
            tax_year=exemption_year,
            account_number=key,
            tax_unit_code="A",
            taxable_value=250000,
        )
    return prop


def add_distant_report_pool(count=3):
    """Qualifying records far outside any similarity radius, so reports have a pool."""
    for number in range(count):
        prop = harris_property(f"POOL{number}")
        prop.latitude, prop.longitude = 31.5, -97.0
        prop.save(update_fields=["latitude", "longitude"])


def tax_impact(key, median):
    """The tax impact a report asks for ``key``, at the given comparable median."""
    return adapter.tax_impact(adapter.get_subject(key), adapter.capabilities(key), median)


class HarrisReadinessContractTests(TestCase):
    def setUp(self):
        publish_year(2026)
        TaxUnitRate.objects.create(
            county="harris", tax_year=2026, tax_unit_code="A", adopted_rate=Decimal("0.01")
        )
        for number in range(4):
            harris_property(f"TAX{number}", exemption_year=2026)
        harris_property("NO-EXEMPTION")
        harris_property("NO-COORDINATES", located=False)
        harris_property("NO-EQUITY", equity=False)
        harris_property("COMMERCIAL", residential=False)
        harris_property("INCOMPLETE", data_ready=False, located=False, rooms=False)

    def test_adapter_capabilities_equal_coverage_population_membership(self):
        populations = outcome_populations(adapter.published_year())
        for key in PropertyRecord.objects.values_list("account_number", flat=True):
            capabilities = adapter.capabilities(key)
            for outcome, attribute in OUTCOMES.items():
                with self.subTest(key=key, outcome=outcome):
                    population = populations[outcome]
                    ready = getattr(capabilities, attribute)
                    self.assertEqual(ready, key in population.eligible)
                    if not ready:
                        self.assertEqual(
                            capabilities.reasons[outcome], "; ".join(population.exclusions[key])
                        )

    def test_properties_outside_the_search_invariant_are_never_search_ready(self):
        for key in ("COMMERCIAL", "INCOMPLETE"):
            with self.subTest(key=key):
                self.assertFalse(adapter.capabilities(key).search_ready)

    def test_report_is_refused_with_the_coverage_reason(self):
        response = self.client.get(reverse("protest_analysis", args=["NO-EQUITY"]))
        self.assertContains(response, "Positive assessed value, living area and coordinates")
        self.assertIsNone(response.context.get("dossier"))

    def test_a_house_without_coordinates_is_searchable_and_its_report_names_the_gap(self):
        capabilities = adapter.capabilities("NO-COORDINATES")
        self.assertTrue(capabilities.search_ready)
        self.assertFalse(capabilities.comparable_ready)
        self.assertFalse(capabilities.report_ready)
        self.assertEqual(
            capabilities.reasons["report"],
            "This property does not have location data required for similarity search.",
        )
        response = self.client.get(reverse("protest_analysis", args=["NO-COORDINATES"]))
        self.assertContains(response, "does not have location data")
        self.assertIsNone(response.context.get("dossier"))

    def test_missing_coordinates_never_explain_an_unready_record(self):
        reasons = adapter.capabilities("INCOMPLETE").reasons
        self.assertEqual(reasons["search"], "Active bedroom/bathroom facts unavailable")


class HarrisCompleteReadinessRuleTests(TestCase):
    def setUp(self):
        publish_year(2026)
        TaxUnitRate.objects.create(
            county="harris", tax_year=2026, tax_unit_code="A", adopted_rate=Decimal("0.01")
        )
        for number in range(4):
            harris_property(f"TAX{number}", exemption_year=2026)

    def test_each_unready_outcome_names_its_missing_input(self):
        harris_property("NO-EQUITY", equity=False)
        harris_property("NO-EXEMPTION")
        harris_property("UNRATED-UNIT", exemption_year=2026)
        PropertyJurisdictionExemption.objects.create(
            county="harris",
            tax_year=2026,
            account_number="UNRATED-UNIT",
            tax_unit_code="B",
            taxable_value=250000,
        )
        expected = {
            "NO-EQUITY": ("report", "Positive assessed value, living area and coordinates"),
            "NO-EXEMPTION": ("tax", "No 2026 jurisdiction and exemption rows for this property"),
            "UNRATED-UNIT": ("tax", "Adopted 2026 rate unavailable for taxing unit B"),
        }
        for key, (outcome, reason) in expected.items():
            with self.subTest(key=key):
                capabilities = adapter.capabilities(key)
                self.assertFalse(getattr(capabilities, OUTCOMES[outcome]))
                self.assertIn(reason, capabilities.reasons[outcome])
        self.assertTrue(adapter.capabilities("TAX0").tax_impact_ready)

    def test_report_support_counts_only_the_qualifying_pool(self):
        PropertyRecord.objects.filter(account_number__in=["TAX2", "TAX3"]).update(
            is_residential=False
        )
        populations = outcome_populations(2026)
        self.assertFalse(populations["report"].supported)
        self.assertFalse(populations["tax"].supported)
        capabilities = adapter.capabilities("TAX0")
        self.assertIn("At least three qualifying comparables", capabilities.reasons["report"])
        self.assertIn("At least three qualifying comparables", capabilities.reasons["tax"])

    def test_a_non_levying_unit_needs_no_rate(self):
        PropertyJurisdictionExemption.objects.create(
            county="harris",
            tax_year=2026,
            account_number="TAX0",
            tax_unit_code="010",
            tax_unit_name="TIRZ 1",
            taxable_value=250000,
        )
        self.assertTrue(adapter.capabilities("TAX0").tax_impact_ready)
        self.assertIn("TAX0", outcome_populations(2026)["tax"].eligible)
        tax = tax_impact("TAX0", Decimal("250000"))
        self.assertEqual(tax.completeness, "complete")
        self.assertEqual(tax.current_tax_owed, Decimal("2500.00"))
        zone = next(row for row in tax.per_unit_breakdown if row["tax_unit_code"] == "010")
        self.assertIn("levies no tax", zone["warning"])
        response = self.client.get(reverse("protest_analysis", args=["TAX0"]))
        self.assertContains(response, "Tax increment reinvestment zone: it levies no tax")
        self.assertContains(response, "Total rate 0.010000")

    def test_unready_tax_impact_names_the_gap_instead_of_pricing(self):
        for code, name in (("B", "HC MUD 999"), ("C", "")):
            PropertyJurisdictionExemption.objects.create(
                county="harris",
                tax_year=2026,
                account_number="TAX0",
                tax_unit_code=code,
                tax_unit_name=name,
                taxable_value=250000,
            )
        gap = "Adopted 2026 rate unavailable for taxing units B (HC MUD 999), C"
        self.assertEqual(adapter.capabilities("TAX0").reasons["tax"], gap)
        tax = tax_impact("TAX0", Decimal("250000"))
        self.assertEqual(tax.completeness, "missing")
        self.assertEqual(tax.current_tax_owed, Decimal("0"))
        self.assertEqual(tax.warnings, [gap])
        response = self.client.get(reverse("protest_analysis", args=["TAX0"]))
        self.assertContains(response, gap)

    def test_a_unit_without_a_base_never_shows_savings_above_the_capped_value(self):
        """HCAD's assessed value is market value, which a capped home's owner is not taxed on."""
        AssessmentHistory.objects.create(
            county="harris",
            account_number="TAX0",
            tax_year=2026,
            assessed_value=Decimal("500000"),
            appraised_value=Decimal("300000"),
            market_value=Decimal("500000"),
        )
        PropertyJurisdictionExemption.objects.filter(account_number="TAX0").update(
            taxable_value=None
        )
        tax = tax_impact("TAX0", Decimal("400000"))
        self.assertEqual(tax.estimated_savings, Decimal("0"))
        self.assertEqual(tax.completeness, "partial")
        self.assertEqual(tax.current_tax_owed, Decimal("0"))
        [unit] = tax.per_unit_breakdown
        self.assertEqual(unit["warning"], "Missing taxable value")
        self.assertIsNone(unit["current_taxable_value"])
        self.assertIn("One or more units are missing current taxable/assessed value.", tax.warnings)
        response = self.client.get(reverse("protest_analysis", args=["TAX0"]))
        self.assertContains(response, "Tax totals unavailable until all applicable")

    def test_one_unit_without_a_base_withholds_the_totals_of_the_others(self):
        AssessmentHistory.objects.create(
            county="harris",
            account_number="TAX0",
            tax_year=2026,
            assessed_value=Decimal("500000"),
        )
        TaxUnitRate.objects.create(
            county="harris", tax_year=2026, tax_unit_code="B", adopted_rate=Decimal("0.02")
        )
        PropertyJurisdictionExemption.objects.create(
            county="harris",
            tax_year=2026,
            account_number="TAX0",
            tax_unit_code="B",
            taxable_value=None,
        )
        tax = tax_impact("TAX0", Decimal("400000"))
        self.assertEqual(tax.completeness, "partial")
        self.assertFalse(tax.may_show_totals)
        self.assertEqual(tax.current_tax_owed, Decimal("2500.00"))
        self.assertEqual(tax.estimated_savings, Decimal("0"))

    def test_dataset_gaps_name_what_has_not_been_imported(self):
        TaxUnitRate.objects.all().delete()
        PropertyJurisdictionExemption.objects.all().delete()
        gaps = (
            "No adopted 2026 tax rates have been imported; "
            "No 2026 jurisdiction and exemption rows have been imported"
        )
        self.assertEqual(adapter.capabilities("TAX0").reasons["tax"], gaps)
        self.assertEqual(outcome_populations(2026)["tax"].reason, gaps)

    def test_tax_becomes_ready_when_rates_arrive_after_publication(self):
        TaxUnitRate.objects.all().delete()
        capabilities = adapter.capabilities("TAX0")
        self.assertFalse(capabilities.tax_impact_ready)
        self.assertEqual(
            capabilities.reasons["tax"], "No adopted 2026 tax rates have been imported"
        )
        TaxUnitRate.objects.create(
            county="harris", tax_year=2026, tax_unit_code="A", adopted_rate=Decimal("0.01")
        )
        self.assertTrue(adapter.capabilities("TAX0").tax_impact_ready)
        self.assertIn("TAX0", outcome_populations(2026)["tax"].eligible)


class HarrisReportPoolTests(TestCase):
    """The pool query counts exactly the records the readiness rule counts."""

    def pool_record(self, key, *, building=None, **record):
        """A pool member by its $250,000 assessed value and 1,800 sqft building, but as changed."""
        prop = harris_property(key)
        if record:
            PropertyRecord.objects.filter(pk=prop.pk).update(**record)
        if building:
            BuildingDetail.objects.filter(property=prop).update(**building)
        return prop

    def assert_report_ready(self, key, ready):
        self.assertEqual(adapter.capabilities(key).report_ready, ready)
        self.assertEqual(key in outcome_populations(None)["report"].eligible, ready)

    def test_each_fallback_makes_a_member(self):
        for key, facts in {
            "ZERO-ASSESSED": {"assessed_value": 0, "value": 250000},
            "NO-ASSESSED": {"assessed_value": None, "value": 250000},
            "ZERO-HEAT-AREA": {"building": {"heat_area": 0}, "building_area": 1800},
            "NO-HEAT-AREA": {"building": {"heat_area": None}, "building_area": 1800},
        }.items():
            self.pool_record(key, **facts)

        self.assert_report_ready("ZERO-ASSESSED", True)

    def test_records_the_rule_rejects_never_fill_the_pool(self):
        for number in range(3):
            harris_property(f"MEMBER{number}")
        for name, facts in {
            "not residential": {"is_residential": False},
            "not data-ready": {"is_data_ready": False},
            "no latitude": {"latitude": None},
            "no longitude": {"longitude": None},
            "negative assessed value": {"assessed_value": -1, "value": 250000},
            "no value": {"assessed_value": 0, "value": 0},
            "negative living area": {"building": {"heat_area": -1}, "building_area": 1800},
            "no living area": {"building": {"heat_area": 0}, "building_area": 0},
            "only an inactive building": {"building": {"is_active": False}},
        }.items():
            with self.subTest(name):
                outsider = self.pool_record("OUTSIDER", **facts)

                self.assert_report_ready("MEMBER0", False)
                outsider.delete()

    def test_only_the_first_active_building_gives_the_living_area(self):
        for number in range(3):
            harris_property(f"MEMBER{number}")
        prop = self.pool_record("FOURTH", building={"heat_area": 0})
        BuildingDetail.objects.create(
            property=prop, account_number="FOURTH", building_number=2, heat_area=1800
        )
        self.assert_report_ready("MEMBER0", False)

        BuildingDetail.objects.filter(account_number="FOURTH", building_number=1).update(
            is_active=False
        )
        self.assert_report_ready("MEMBER0", True)


class HarrisReadinessQueryBoundTests(TestCase):
    def queries_for_one_property(self, dataset_size):
        publish_year(2026)
        TaxUnitRate.objects.create(
            county="harris", tax_year=2026, tax_unit_code="A", adopted_rate=Decimal("0.01")
        )
        for number in range(dataset_size):
            harris_property(f"P{number:03d}", exemption_year=2026)
        with CaptureQueriesContext(connection) as queries:
            capabilities = adapter.capabilities("P000")
        self.assertTrue(capabilities.tax_impact_ready)
        self.assertFalse(any("row_to_json" in query["sql"] for query in queries))
        return len(queries)

    def test_unsupported_pool_readiness_does_not_scan_unqualified_records(self):
        def queries(unqualified):
            PropertyRecord.objects.all().delete()
            harris_property("SUBJECT")
            for number in range(unqualified):
                harris_property(f"NO-EQUITY{number:03d}", equity=False)
            with CaptureQueriesContext(connection) as captured:
                capabilities = adapter.capabilities("SUBJECT")
            self.assertIn("At least three qualifying comparables", capabilities.reasons["report"])
            return len(captured)

        self.assertEqual(queries(5), queries(60))

    def test_single_property_readiness_does_not_scale_with_the_dataset(self):
        small = self.queries_for_one_property(5)
        PropertyRecord.objects.all().delete()
        ImportCandidate.objects.all().delete()
        ImportOperation.objects.all().delete()
        TaxUnitRate.objects.all().delete()
        PropertyJurisdictionExemption.objects.all().delete()
        large = self.queries_for_one_property(60)
        self.assertEqual(small, large)

    def test_sparse_zero_heat_area_first_building_does_not_scale_queries(self):
        from counties.harris.models import BuildingDetail

        def queries(unqualified):
            BuildingDetail.objects.all().delete()
            PropertyRecord.objects.all().delete()
            harris_property("SUBJECT")
            for number in range(unqualified):
                acct = f"ZERO1ST{number:03d}"
                prop = PropertyRecord.objects.create(
                    account_number=acct,
                    is_residential=True,
                    is_data_ready=True,
                    assessed_value=Decimal("200000"),
                    building_area=0,
                    latitude=Decimal("29.7604"),
                    longitude=Decimal("-95.3698"),
                )
                BuildingDetail.objects.create(
                    property=prop,
                    account_number=acct,
                    building_number=1,
                    is_active=True,
                    heat_area=0,
                )
                BuildingDetail.objects.create(
                    property=prop,
                    account_number=acct,
                    building_number=2,
                    is_active=True,
                    heat_area=2000,
                )
            with CaptureQueriesContext(connection) as captured:
                capabilities = adapter.capabilities("SUBJECT")
            self.assertFalse(capabilities.report_ready)
            return len(captured)

        self.assertEqual(queries(5), queries(30))

    def test_published_year_reads_column_without_touching_evidence(self):
        from counties.harris.etl_pipeline.candidate import HarrisCandidatePort
        from counties.harris.readiness import published_year

        publish_year(2026)
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(published_year(), 2026)
        self.assertEqual(len(captured), 1)
        sql = captured[0]["sql"]
        self.assertIn("property_source_year", sql)
        self.assertNotIn("evidence", sql)

        with CaptureQueriesContext(connection) as port_queries:
            published = HarrisCandidatePort().published()
        self.assertEqual(published["property_source_year"], 2026)
        self.assertEqual(len(port_queries), 1)
        self.assertNotIn("evidence", port_queries[0]["sql"])

    def test_protest_page_queries_importcandidate_once_for_property_source_year(self):
        publish_year(2026)
        TaxUnitRate.objects.create(
            county="harris", tax_year=2026, tax_unit_code="A", adopted_rate=Decimal("0.01")
        )
        for number in range(4):
            harris_property(f"PROTEST{number}", exemption_year=2026)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse("protest_analysis", args=["PROTEST0"]))
        self.assertEqual(response.status_code, 200)
        candidate_queries = [q["sql"] for q in captured if "data_importcandidate" in q["sql"]]
        self.assertEqual(len(candidate_queries), 1)
        self.assertNotIn("evidence", candidate_queries[0])
