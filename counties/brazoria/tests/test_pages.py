from __future__ import annotations

from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.brazoria.adapter import adapter
from counties.brazoria.models import (
    BrazoriaPropertySnapshot,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyLand,
    SnapshotOutcome,
)
from counties.common.tax_models import (
    AssessmentHistory,
    PropertyJurisdictionExemption,
    TaxUnitRate,
)

SUBJECT = "000000010013"


def seed_report_ready(county_subject: str = SUBJECT) -> None:
    BrazoriaPropertySnapshot.objects.create(
        tax_year=2025,
        outcome=SnapshotOutcome.COMPLETED,
        cad_source_year=2025,
    )
    identities = [county_subject, "000000020001", "000000020002", "000000020003"]
    for index, prop_id in enumerate(identities):
        PropertyAccount.objects.create(
            prop_id=prop_id,
            tax_year=2025,
            owner_name="TARGET OWNER" if prop_id == county_subject else f"COMP {index}",
            situs_address=f"{100 + index} MAIN ST",
            situs_city="ANGLETON",
            situs_zip="77515",
            latitude=Decimal("29.1700000") + Decimal(index) / Decimal("10000"),
            longitude=Decimal("-95.4300000"),
            coordinate_source="brazoria-cad-parcel",
            coordinate_source_year=2025,
            living_area=Decimal("2000"),
            year_built=1980,
            class_code="4",
            assessed_value=Decimal("300000") if prop_id == county_subject else Decimal("250000"),
            total_value=Decimal("300000") if prop_id == county_subject else Decimal("250000"),
            land_value=Decimal("50000"),
            improvement_value=Decimal("250000"),
        )
        PropertyLand.objects.create(
            prop_id=prop_id, tax_year=2025, land_seq=1, acreage=Decimal("0.2500")
        )
        PropertyImprovement.objects.create(
            prop_id=prop_id,
            tax_year=2025,
            imp_id="000000000001",
            improvement_type="R",
            year_built=1980,
        )
        PropertyBuildingCharacteristic.objects.create(
            prop_id=prop_id,
            tax_year=2025,
            imp_id="000000000001",
            bedrooms=3,
            bathrooms=Decimal("2"),
        )
        PropertyExtraFeature.objects.create(
            prop_id=prop_id,
            tax_year=2025,
            imp_id="000000000001",
            detail_seq=1,
            feature_type="Fireplace",
            feature_value="10",
        )


def seed_tax_and_history(county_subject: str = SUBJECT) -> None:
    TaxUnitRate.objects.create(
        county="brazoria",
        tax_year=2025,
        tax_unit_code="GBC",
        tax_unit_name="Brazoria County",
        adopted_rate=Decimal("0.00260463"),
    )
    for code, name in (("CAD", "Brazoria Central Appraisal District"), ("GBC", "Brazoria County")):
        PropertyJurisdictionExemption.objects.create(
            county="brazoria",
            account_number=county_subject,
            tax_year=2025,
            tax_unit_code=code,
            tax_unit_name=name,
            exemption_code="",
            taxable_value=Decimal("300000"),
            assessed_value=Decimal("300000"),
        )
    AssessmentHistory.objects.create(
        county="brazoria",
        account_number=county_subject,
        tax_year=2025,
        assessed_value=Decimal("300000"),
        appraised_value=Decimal("300000"),
        market_value=Decimal("300000"),
    )


class BrazoriaSharedPagesTests(TestCase):
    def setUp(self):
        seed_report_ready()
        seed_tax_and_history()

    def test_comparables_page_and_report_are_ready_with_tax_and_history(self):
        response = self.client.get(
            reverse("brazoria_similar_properties", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "100 MAIN ST")
        self.assertContains(response, "Property ID")
        response = self.client.get(
            reverse("brazoria_protest_analysis", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Brazoria County Property Tax Protest Analysis")
        self.assertContains(response, "Complete")
        self.assertNotContains(response, "missing")

    def test_the_capped_value_is_the_assessed_value(self):
        """BCAD's appraised value is before any cap, so it must not be shown as the capped one."""
        AssessmentHistory.objects.filter(county="brazoria", account_number=SUBJECT).update(
            appraised_value=Decimal("340000"), market_value=Decimal("350000")
        )

        response = self.client.get(
            reverse("brazoria_protest_analysis", args=[SUBJECT]), {"min_score": "50"}
        )

        self.assertEqual(response.status_code, 200)
        report_year = response.context["assessment_history"][0]
        self.assertEqual(report_year["tax_year"], 2025)
        self.assertEqual(report_year["capped_value"], Decimal("300000"))
        self.assertNotContains(response, "340,000")

    def test_an_assessed_value_stands_in_for_a_missing_unit_base(self):
        """It is the value that owners are taxed on, unlike a county's market value."""
        PropertyJurisdictionExemption.objects.filter(
            county="brazoria", account_number=SUBJECT
        ).update(taxable_value=None)
        capabilities = adapter.capabilities(SUBJECT)
        self.assertTrue(capabilities.tax_impact_ready)

        impact = adapter.tax_impact(adapter.get_subject(SUBJECT), capabilities, Decimal("250000"))

        self.assertTrue(impact.may_show_totals)
        self.assertEqual(impact.estimated_savings, Decimal("130.23"))

    def test_subject_lookup_does_not_judge_readiness(self):
        """Of what a subject lookup could read, only readiness needs the home's land."""
        self.assertTrue(adapter.capabilities(SUBJECT).report_ready)

        with CaptureQueriesContext(connection) as queries:
            found = adapter.get_subject(SUBJECT)

        self.assertEqual(found.key, SUBJECT)
        table = PropertyLand._meta.db_table
        self.assertEqual([query["sql"] for query in queries if table in query["sql"]], [])

    def test_no_subject_for_an_unknown_id_or_without_an_active_snapshot(self):
        self.assertIsNone(adapter.get_subject("000000099999"))
        BrazoriaPropertySnapshot.objects.update(is_active=False)
        self.assertIsNone(adapter.get_subject(SUBJECT))
        response = self.client.get(reverse("brazoria_protest_analysis", args=[SUBJECT]))
        self.assertEqual(response.status_code, 404)

    def test_csv_and_pdf_exports_work(self):
        response = self.client.get(
            reverse("brazoria_protest_analysis_export", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("similarity_score", response.content.decode().splitlines()[0])
        response = self.client.get(
            reverse("brazoria_protest_analysis_pdf", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))
        body = response.content.decode("latin-1", errors="ignore")
        self.assertIn("Brazoria County Property Tax Protest Evidence Report", body)

    def test_search_and_export_show_only_brazoria_rows(self):
        response = self.client.get(reverse("brazoria_index"), {"owner_name": "TARGET"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, SUBJECT)
        self.assertContains(response, "Brazoria County")
        self.assertContains(response, "Partial data")

    def test_missing_adopted_rate_names_the_taxing_unit(self):
        TaxUnitRate.objects.filter(county="brazoria", tax_unit_code="GBC").delete()
        response = self.client.get(
            reverse("brazoria_protest_analysis", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "Adopted 2025 rate unavailable for taxing unit GBC (Brazoria County)"
        )
        self.assertContains(response, "Missing")

    def test_partial_unit_taxes_only_its_share(self):
        import tempfile
        from pathlib import Path

        from counties.brazoria.cad_refresh import CadRefreshStage
        from counties.brazoria.tests.helpers import entity_info_line
        from counties.common.tax_impact import calculate_tax_impact

        PropertyAccount.objects.filter(prop_id=SUBJECT, tax_year=2025).update(
            assessed_value=Decimal("300000")
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "APPRAISAL_ENTITY_INFO.TXT"
            path.write_text(
                "\r\n".join(
                    [
                        entity_info_line(SUBJECT, 2025, entity_code="CAD", assessed=280000),
                        entity_info_line(SUBJECT, 2025, entity_code="GBC", assessed=280000),
                        entity_info_line(
                            SUBJECT,
                            2025,
                            entity_id="000000000099",
                            entity_code="U1",
                            assessed=100000,
                            taxable=100000,
                        ),
                    ]
                )
                + "\r\n",
                encoding="utf-8",
            )
            CadRefreshStage()._load_entity_info(path, 2025)
        account = PropertyAccount.objects.get(prop_id=SUBJECT, tax_year=2025)
        self.assertEqual(account.assessed_value, Decimal("280000"))
        base = PropertyJurisdictionExemption.objects.get(
            county="brazoria", account_number=SUBJECT, tax_unit_code="U1", exemption_code=""
        )
        self.assertEqual(base.taxable_value, Decimal("100000"))
        self.assertEqual(base.assessed_value, Decimal("280000"))
        TaxUnitRate.objects.create(
            county="brazoria", tax_year=2025, tax_unit_code="U1", adopted_rate=Decimal("0.01")
        )
        result = calculate_tax_impact(
            SUBJECT, 2025, Decimal("250000"), county="brazoria", non_levying={"CAD": "district"}
        )
        unit = next(row for row in result.per_unit_breakdown if row["tax_unit_code"] == "U1")
        self.assertEqual(unit["current_taxable_value"], Decimal("100000.00"))
        self.assertEqual(unit["median_taxable_value"], Decimal("89285.71"))
