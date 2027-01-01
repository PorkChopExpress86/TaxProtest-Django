import csv
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from counties.common.tax_models import AssessmentHistory
from counties.common.tests.test_shared_pages import harris_report_ready_subject
from counties.common.tests.test_shared_route_characterization import (
    page_history_rows,
    pdf_history_lines,
)
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.tests.test_readiness import add_distant_report_pool


class PropertySearchViewTests(TestCase):
    def setUp(self):
        PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="123 Main St",
            city="Houston",
            zipcode="77001",
            owner_name="Alice Anderson",
            account_number="0001",
            street_number="123",
            street_name="Main St",
            value=150000,
        )
        PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="456 Oak St",
            city="Houston",
            zipcode="77001",
            owner_name="Bob Brown",
            account_number="0002",
            street_number="456",
            street_name="Oak St",
            value=125000,
        )

    def test_index_filters_and_sorts(self):
        response = self.client.get(
            reverse("index"),
            {"zip_code": "77001", "sort": "owner_name", "dir": "desc"},
        )
        self.assertEqual(response.status_code, 200)
        results = response.context["results"]
        self.assertTrue(results)
        self.assertEqual(results[0]["owner_name"], "Bob Brown")

    def test_index_bulk_loads_related_buildings_and_features(self):
        for i in range(5):
            prop = PropertyRecord.objects.create(
                is_residential=True,
                is_data_ready=True,
                address=f"{i} Search St",
                city="Houston",
                zipcode="77333",
                owner_name=f"Search Owner {i}",
                account_number=f"SEARCH{i:04d}",
                street_number=str(i),
                street_name="Search St",
                value=100000 + i,
            )
            BuildingDetail.objects.create(
                property=prop,
                account_number=prop.account_number,
                building_number=1,
                bedrooms=3,
                bathrooms=2,
                quality_code="C",
                is_active=True,
            )
            ExtraFeature.objects.create(
                property=prop,
                account_number=prop.account_number,
                feature_number=1,
                feature_code="POOL",
                feature_description="Pool",
                is_active=True,
            )

        # Four batched reads, publication provenance, and the snapshot savepoint pair.
        with self.assertNumQueries(7):
            response = self.client.get(reverse("index"), {"zip_code": "77333"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["results"]), 5)

    def test_search_names_up_to_ten_kinds_of_feature_and_says_how_many_more(self):
        prop = PropertyRecord.objects.get(account_number="0001")
        for number in range(1, 13):
            ExtraFeature.objects.create(
                property=prop,
                account_number=prop.account_number,
                feature_number=number,
                feature_code="X",
                feature_description=f"Kind {number:02d}",
                is_active=number <= 6,
            )
        kinds = [f"Kind {number:02d}" for number in range(1, 13)]
        for count, expected in (
            (6, ", ".join(kinds[:6])),
            (10, ", ".join(kinds[:10])),
            (12, ", ".join(kinds[:10]) + ", +2 more"),
        ):
            with self.subTest(kinds=count):
                prop.extra_features.filter(feature_number__lte=count).update(is_active=True)
                page = self.client.get(reverse("index"), {"zip_code": "77001"})
                [row] = [r for r in page.context["results"] if r["account_number"] == "0001"]
                self.assertEqual(row["features"], expected)
                self.assertContains(page, expected)
                export = self.client.get(reverse("export_csv"), {"zip_code": "77001"})
                [line] = [
                    line
                    for line in csv.DictReader(StringIO(export.content.decode()))
                    if line["Account Number"] == "0001"
                ]
                self.assertEqual(line["Features"], expected)

    def test_export_csv_returns_rows(self):
        response = self.client.get(reverse("export_csv"), {"zip_code": "77001"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        content = response.content.decode().splitlines()
        self.assertGreaterEqual(len(content), 3)  # header + rows
        self.assertIn("Account Number", content[0])

    def test_export_csv_requires_meaningful_filter(self):
        response = self.client.get(reverse("export_csv"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("meaningful search criteria", response.content.decode())

    def test_export_csv_rejects_short_text_filters(self):
        response = self.client.get(reverse("export_csv"), {"last_name": "Al"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("meaningful search criteria", response.content.decode())

    def test_export_csv_bulk_loads_related_data(self):
        for i in range(5):
            prop = PropertyRecord.objects.create(
                is_residential=True,
                is_data_ready=True,
                address=f"{i} Bulk St",
                city="Houston",
                zipcode="77111",
                owner_name=f"Bulk Owner {i}",
                account_number=f"BULK{i:04d}",
                street_number=str(i),
                street_name="Bulk St",
                value=100000 + i,
            )
            BuildingDetail.objects.create(
                property=prop,
                account_number=prop.account_number,
                building_number=1,
                bedrooms=3,
                bathrooms=2,
                quality_code="C",
                is_active=True,
            )
            ExtraFeature.objects.create(
                property=prop,
                account_number=prop.account_number,
                feature_number=1,
                feature_code="POOL",
                feature_description="Pool",
                is_active=True,
            )

        # The keys, three batched reads and the snapshot savepoint pair; no per-property queries.
        with self.assertNumQueries(6):
            response = self.client.get(reverse("export_csv"), {"zip_code": "77111"})

        self.assertEqual(response.status_code, 200)

    def test_export_csv_escapes_formula_like_text_fields(self):
        PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="789 Formula St",
            city="Houston",
            zipcode="77222",
            owner_name="=2+2",
            account_number="FORMULA1",
            street_number="@789",
            street_name="+Formula St",
            value=100000,
        )

        response = self.client.get(reverse("export_csv"), {"zip_code": "77222"})

        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(StringIO(response.content.decode())))
        self.assertEqual(rows[1][1], "'=2+2")
        self.assertEqual(rows[1][2], "'@789")
        self.assertEqual(rows[1][3], "'+Formula St")


class SimilarPropertiesViewTests(TestCase):
    def setUp(self):
        self.target = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="16213 Wall St",
            city="Houston",
            zipcode="77040",
            owner_name="Target Owner",
            account_number="TGT123",
            street_number="16213",
            street_name="Wall St",
            assessed_value=400000,
            building_area=2000,
            latitude=29.8,
            longitude=-95.5,
        )
        BuildingDetail.objects.create(
            property=self.target,
            account_number=self.target.account_number,
            building_number=1,
            heat_area=2000,
            bedrooms=4,
            bathrooms=2,
            is_active=True,
        )
        AssessmentHistory.objects.create(
            account_number=self.target.account_number,
            tax_year=2026,
            assessed_value=380000,
        )
        AssessmentHistory.objects.create(
            account_number=self.target.account_number,
            tax_year=2025,
            assessed_value=360000,
        )

        self.low_ppsf_property = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="123 Value Ln",
            city="Houston",
            zipcode="77040",
            owner_name="Low PPSF",
            account_number="LOW001",
            street_number="123",
            street_name="Value Ln",
            assessed_value=300000,
            building_area=2000,
        )
        self.low_ppsf_building = BuildingDetail.objects.create(
            property=self.low_ppsf_property,
            account_number=self.low_ppsf_property.account_number,
            building_number=1,
            heat_area=2000,
            is_active=True,
        )

        self.high_ppsf_property = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="456 Premium Dr",
            city="Houston",
            zipcode="77040",
            owner_name="High PPSF",
            account_number="HIGH001",
            street_number="456",
            street_name="Premium Dr",
            assessed_value=600000,
            building_area=2000,
        )
        self.high_ppsf_building = BuildingDetail.objects.create(
            property=self.high_ppsf_property,
            account_number=self.high_ppsf_property.account_number,
            building_number=1,
            heat_area=2000,
            is_active=True,
        )

    @patch("counties.harris.adapter.find_similar_properties")
    def test_similar_results_sorted_by_similarity_score(self, mock_find_similar):
        mock_find_similar.return_value = [
            {
                "property": self.low_ppsf_property,
                "building": self.low_ppsf_building,
                "features": [],
                "distance": 0.5,
                "similarity_score": 80,
            },
            {
                "property": self.high_ppsf_property,
                "building": self.high_ppsf_building,
                "features": [],
                "distance": 0.9,
                "similarity_score": 85,
            },
        ]

        response = self.client.get(reverse("similar_properties", args=[self.target.account_number]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["subject"].key, self.target.account_number)
        comps = response.context["comps"]
        self.assertEqual(comps[0].key, self.high_ppsf_property.account_number)
        self.assertEqual(comps[0].match_label, "Best match")
        self.assertEqual(comps[1].key, self.low_ppsf_property.account_number)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_similar_properties_invalid_query_params_use_defaults(self, mock_find_similar):
        mock_find_similar.return_value = []

        response = self.client.get(
            reverse("similar_properties", args=[self.target.account_number]),
            {"max_distance": "not-a-number", "max_results": "many", "min_score": "low"},
        )

        self.assertEqual(response.status_code, 200)
        mock_find_similar.assert_called_once_with(
            account_number=self.target.account_number,
            max_distance_miles=10.0,
            max_results=20,
            min_score=30.0,
        )
        self.assertEqual(response.context["max_distance"], 10.0)
        self.assertEqual(response.context["max_results"], 20)
        self.assertEqual(response.context["min_score"], 30.0)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_similar_properties_extreme_query_params_are_clamped(self, mock_find_similar):
        mock_find_similar.return_value = []

        response = self.client.get(
            reverse("similar_properties", args=[self.target.account_number]),
            {"max_distance": "9999", "max_results": "9999", "min_score": "-50"},
        )

        self.assertEqual(response.status_code, 200)
        mock_find_similar.assert_called_once_with(
            account_number=self.target.account_number,
            max_distance_miles=50.0,
            max_results=100,
            min_score=0.0,
        )
        self.assertEqual(response.context["max_distance"], 50.0)
        self.assertEqual(response.context["max_results"], 100)
        self.assertEqual(response.context["min_score"], 0.0)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_similar_properties_includes_assessment_history(self, mock_find_similar):
        mock_find_similar.return_value = []

        response = self.client.get(reverse("similar_properties", args=[self.target.account_number]))

        self.assertEqual(response.status_code, 200)
        history = response.context["assessment_history"]
        self.assertEqual([row["tax_year"] for row in history], [2026, 2025])
        self.assertContains(response, "Assessment History")
        self.assertContains(response, "Market Value Trend")
        self.assertContains(response, "$380,000")
        self.assertIsNotNone(response.context["assessment_history_chart"])

    @patch("counties.harris.adapter.find_similar_properties")
    def test_similar_properties_hides_history_when_absent(self, mock_find_similar):
        AssessmentHistory.objects.all().delete()
        mock_find_similar.return_value = []

        response = self.client.get(reverse("similar_properties", args=[self.target.account_number]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["assessment_history"], [])
        self.assertIsNone(response.context["assessment_history_chart"])
        self.assertNotContains(response, "Market Value Trend")


class ProtestRecommendationTests(TestCase):
    """Tests for PPSF-based protest recommendation logic."""

    def setUp(self):
        # Target property: $150/sqft (high PPSF)
        self.target_high = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="100 Target St",
            city="Houston",
            zipcode="77001",
            owner_name="Target Owner High",
            account_number="TARGET001",
            street_number="100",
            street_name="Target St",
            assessed_value=300000,
            latitude=29.760,
            longitude=-95.370,
        )
        BuildingDetail.objects.create(
            property=self.target_high,
            account_number="TARGET001",
            building_number=1,
            heat_area=2000,
            is_active=True,
        )

        # Target property: $120/sqft (near median)
        self.target_neutral = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="200 Target St",
            city="Houston",
            zipcode="77001",
            owner_name="Target Owner Neutral",
            account_number="TARGET002",
            street_number="200",
            street_name="Target St",
            assessed_value=240000,
            latitude=29.761,
            longitude=-95.371,
        )
        BuildingDetail.objects.create(
            property=self.target_neutral,
            account_number="TARGET002",
            building_number=1,
            heat_area=2000,
            is_active=True,
        )

        # Comparable properties with various PPSF values
        comps_data = [
            ("COMP001", 100, 1800, 180000),  # $100/sqft
            ("COMP002", 101, 1900, 209000),  # $110/sqft
            ("COMP003", 102, 2000, 240000),  # $120/sqft
            ("COMP004", 103, 2100, 262500),  # $125/sqft
            ("COMP005", 104, 2200, 286000),  # $130/sqft
        ]

        for acct, street_num, area, value in comps_data:
            prop = PropertyRecord.objects.create(
                is_residential=True,
                is_data_ready=True,
                address=f"{street_num} Comp St",
                city="Houston",
                zipcode="77001",
                owner_name=f"Owner {acct}",
                account_number=acct,
                street_number=str(street_num),
                street_name="Comp St",
                assessed_value=value,
                latitude=29.760 + (street_num - 100) * 0.001,
                longitude=-95.370,
            )
            BuildingDetail.objects.create(
                property=prop,
                account_number=acct,
                building_number=1,
                heat_area=area,
                is_active=True,
            )

    @patch("counties.harris.adapter.find_similar_properties")
    def test_strong_protest_recommendation(self, mock_find_similar):
        """Test that high PPSF generates 'strong' recommendation."""
        # Mock comparables with lower PPSF
        mock_find_similar.return_value = [
            {
                "property": PropertyRecord.objects.get(account_number="COMP001"),
                "building": BuildingDetail.objects.get(account_number="COMP001"),
                "features": [],
                "distance": 0.5,
                "similarity_score": 75,
            },
            {
                "property": PropertyRecord.objects.get(account_number="COMP002"),
                "building": BuildingDetail.objects.get(account_number="COMP002"),
                "features": [],
                "distance": 0.6,
                "similarity_score": 70,
            },
            {
                "property": PropertyRecord.objects.get(account_number="COMP003"),
                "building": BuildingDetail.objects.get(account_number="COMP003"),
                "features": [],
                "distance": 0.7,
                "similarity_score": 68,
            },
        ]

        response = self.client.get(reverse("similar_properties", args=["TARGET001"]))

        self.assertEqual(response.status_code, 200)
        recommendation = response.context["recommendation"]
        self.assertEqual(recommendation.level, "strong")
        self.assertIn("Recommend protesting", recommendation.headline)
        self.assertIsNotNone(recommendation.median)
        self.assertEqual(recommendation.comparable_count, 3)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_neutral_recommendation(self, mock_find_similar):
        """Test that PPSF close to median generates 'neutral' recommendation."""
        mock_find_similar.return_value = [
            {
                "property": PropertyRecord.objects.get(account_number="COMP002"),
                "building": BuildingDetail.objects.get(account_number="COMP002"),
                "features": [],
                "distance": 0.5,
                "similarity_score": 75,
            },
            {
                "property": PropertyRecord.objects.get(account_number="COMP003"),
                "building": BuildingDetail.objects.get(account_number="COMP003"),
                "features": [],
                "distance": 0.6,
                "similarity_score": 72,
            },
            {
                "property": PropertyRecord.objects.get(account_number="COMP004"),
                "building": BuildingDetail.objects.get(account_number="COMP004"),
                "features": [],
                "distance": 0.7,
                "similarity_score": 70,
            },
        ]

        response = self.client.get(reverse("similar_properties", args=["TARGET002"]))

        self.assertEqual(response.status_code, 200)
        recommendation = response.context["recommendation"]
        self.assertEqual(recommendation.level, "neutral")
        self.assertIn("Borderline", recommendation.headline)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_insufficient_data_no_recommendation(self, mock_find_similar):
        """Test that fewer than 3 comparables shows no recommendation."""
        mock_find_similar.return_value = [
            {
                "property": PropertyRecord.objects.get(account_number="COMP001"),
                "building": BuildingDetail.objects.get(account_number="COMP001"),
                "features": [],
                "distance": 0.5,
                "similarity_score": 75,
            },
            {
                "property": PropertyRecord.objects.get(account_number="COMP002"),
                "building": BuildingDetail.objects.get(account_number="COMP002"),
                "features": [],
                "distance": 0.6,
                "similarity_score": 70,
            },
        ]

        response = self.client.get(reverse("similar_properties", args=["TARGET001"]))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["recommendation"])
        self.assertContains(response, "Not Enough Data for Recommendation")

    @patch("counties.harris.adapter.find_similar_properties")
    def test_recommendation_with_missing_ppsf(self, mock_find_similar):
        """Test that comparables without PPSF are excluded from calculation."""
        # Create a comp without assessed value
        prop_no_value = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="999 No Value St",
            city="Houston",
            zipcode="77001",
            owner_name="No Value Owner",
            account_number="COMPNOVAL",
            street_number="999",
            street_name="No Value St",
            assessed_value=None,  # Missing value
            latitude=29.765,
            longitude=-95.370,
        )
        BuildingDetail.objects.create(
            property=prop_no_value,
            account_number="COMPNOVAL",
            building_number=1,
            heat_area=2000,
            is_active=True,
        )

        mock_find_similar.return_value = [
            {
                "property": PropertyRecord.objects.get(account_number="COMP001"),
                "building": BuildingDetail.objects.get(account_number="COMP001"),
                "features": [],
                "distance": 0.5,
                "similarity_score": 75,
            },
            {
                "property": PropertyRecord.objects.get(account_number="COMP002"),
                "building": BuildingDetail.objects.get(account_number="COMP002"),
                "features": [],
                "distance": 0.6,
                "similarity_score": 70,
            },
            {
                "property": PropertyRecord.objects.get(account_number="COMP003"),
                "building": BuildingDetail.objects.get(account_number="COMP003"),
                "features": [],
                "distance": 0.7,
                "similarity_score": 68,
            },
            {
                "property": prop_no_value,
                "building": BuildingDetail.objects.get(account_number="COMPNOVAL"),
                "features": [],
                "distance": 0.8,
                "similarity_score": 65,
            },
        ]

        response = self.client.get(reverse("similar_properties", args=["TARGET001"]))

        self.assertEqual(response.status_code, 200)
        # Should only count 3 properties with valid PPSF, excluding the one without assessed value
        recommendation = response.context["recommendation"]
        self.assertIsNotNone(recommendation)
        self.assertEqual(recommendation.comparable_count, 3)


class ProtestAnalysisViewTests(TestCase):
    def setUp(self):
        add_distant_report_pool()
        self.target = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="16213 Wall St",
            city="Houston",
            zipcode="77040",
            owner_name="Target Owner",
            account_number="PROTEST_TGT",
            street_number="16213",
            street_name="Wall St",
            assessed_value=370000,
            building_area=2000,
            latitude=29.8,
            longitude=-95.5,
        )
        self.target_building = BuildingDetail.objects.create(
            property=self.target,
            account_number=self.target.account_number,
            building_number=1,
            heat_area=2000,
            bedrooms=4,
            bathrooms=2,
            quality_code="B",
            year_built=2005,
            is_active=True,
        )
        AssessmentHistory.objects.create(
            account_number=self.target.account_number,
            tax_year=2026,
            assessed_value=355000,
            appraised_value=374000,
            market_value=390000,
            prior_appraised_value=340000,
            prior_market_value=360000,
            new_construction_value=0,
            cap_account="Y",
        )
        AssessmentHistory.objects.create(
            account_number=self.target.account_number,
            tax_year=2025,
            assessed_value=340000,
            appraised_value=340000,
            market_value=360000,
        )
        self.comp = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="100 Similar Ln",
            city="Houston",
            zipcode="77040",
            owner_name="Comp Owner",
            account_number="PROTEST_CMP",
            street_number="100",
            street_name="Similar Ln",
            assessed_value=320000,
            building_area=2000,
            latitude=29.81,
            longitude=-95.5,
        )
        self.comp_building = BuildingDetail.objects.create(
            property=self.comp,
            account_number=self.comp.account_number,
            building_number=1,
            heat_area=2000,
            bedrooms=4,
            bathrooms=2,
            quality_code="B",
            year_built=2004,
            is_active=True,
        )

    def _similar_result(self, prop, building, score=75.0, distance=0.5):
        return {
            "property": prop,
            "building": building,
            "features": [],
            "distance": distance,
            "similarity_score": score,
            "score_breakdown": [
                {
                    "name": "living_area",
                    "label": "Living Area",
                    "similarity": 1.0,
                    "points": 24.0,
                    "weight": 24.0,
                }
            ],
        }

    def test_404_for_unknown_account(self):
        response = self.client.get(reverse("protest_analysis", args=["DOESNOTEXIST"]))
        self.assertEqual(response.status_code, 404)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_200_and_required_context_keys_present(self, mock_find):
        mock_find.return_value = [self._similar_result(self.comp, self.comp_building)]
        response = self.client.get(reverse("protest_analysis", args=[self.target.account_number]))
        self.assertEqual(response.status_code, 200)
        ctx = response.context
        for key in [
            "subject",
            "comps",
            "comp_rows",
            "equity",
            "min_score",
            "pdf_url",
            "tax_impact",
        ]:
            self.assertIn(key, ctx, f"Missing context key: {key}")
        equity = ctx["equity"]
        for attr in [
            "subject_value_per_sqft",
            "median_comp_value_per_sqft",
            "equity_gap_per_sqft",
            "estimated_savings",
            "comps_below_subject",
            "qualifying_comp_count",
        ]:
            self.assertTrue(hasattr(equity, attr), f"Missing equity attribute: {attr}")
        self.assertContains(response, "Tax Impact")

    @patch("counties.harris.adapter.find_similar_properties")
    def test_equity_gap_and_savings_computed_correctly(self, mock_find):
        # target: $370,000 / 2,000 sqft = $185/sqft
        # comp:   $320,000 / 2,000 sqft = $160/sqft
        # gap: 185 - 160 = $25/sqft  |  savings: 25 * 2000 = $50,000
        mock_find.return_value = [self._similar_result(self.comp, self.comp_building)]
        response = self.client.get(reverse("protest_analysis", args=[self.target.account_number]))
        equity = response.context["equity"]
        self.assertAlmostEqual(equity.subject_value_per_sqft, 185.0, places=1)
        self.assertAlmostEqual(equity.median_comp_value_per_sqft, 160.0, places=1)
        self.assertAlmostEqual(equity.equity_gap_per_sqft, 25.0, places=1)
        self.assertAlmostEqual(equity.estimated_savings, 50000.0, places=0)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_min_score_clamped_to_52_when_below(self, mock_find):
        mock_find.return_value = []
        response = self.client.get(
            reverse("protest_analysis", args=[self.target.account_number]),
            {"min_score": "10"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["min_score"], 52.0)
        mock_find.assert_called_with(
            account_number=self.target.account_number,
            max_distance_miles=10.0,
            max_results=50,
            min_score=52.0,
        )

    @patch("counties.harris.adapter.find_similar_properties")
    def test_min_score_defaults_to_70_when_not_provided(self, mock_find):
        mock_find.return_value = []
        response = self.client.get(reverse("protest_analysis", args=[self.target.account_number]))
        self.assertEqual(response.context["min_score"], 70.0)
        mock_find.assert_called_with(
            account_number=self.target.account_number,
            max_distance_miles=10.0,
            max_results=50,
            min_score=70.0,
        )

    @patch("counties.harris.adapter.find_similar_properties")
    def test_report_is_refused_when_subject_missing_assessed_value(self, mock_find):
        self.target.assessed_value = None
        self.target.save()
        mock_find.return_value = []
        response = self.client.get(reverse("protest_analysis", args=[self.target.account_number]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["error"],
            "Positive assessed value, living area and coordinates are required",
        )
        self.assertNotIn("equity", response.context)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_comp_delta_is_negative_when_comp_cheaper_than_subject(self, mock_find):
        # subject: $185/sqft, comp: $160/sqft → delta = -25 (comp is cheaper)
        mock_find.return_value = [self._similar_result(self.comp, self.comp_building)]
        response = self.client.get(reverse("protest_analysis", args=[self.target.account_number]))
        comp_rows = response.context["comp_rows"]
        self.assertEqual(len(comp_rows), 1)
        self.assertAlmostEqual(comp_rows[0].delta, -25.0, places=1)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_comps_below_subject_counted_correctly(self, mock_find):
        # 1 comp at $160/sqft < subject $185/sqft → count = 1
        mock_find.return_value = [self._similar_result(self.comp, self.comp_building)]
        response = self.client.get(reverse("protest_analysis", args=[self.target.account_number]))
        self.assertEqual(response.context["equity"].comps_below_subject, 1)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_protest_analysis_includes_assessment_history(self, mock_find):
        mock_find.return_value = []

        response = self.client.get(reverse("protest_analysis", args=[self.target.account_number]))

        self.assertEqual(response.status_code, 200)
        history = response.context["assessment_history"]
        self.assertEqual([row["tax_year"] for row in history], [2026, 2025])
        self.assertEqual(history[0]["increase_percent"], Decimal("4.41"))
        self.assertEqual(history[0]["cap_status"]["status"], "within_limit")
        self.assertContains(response, "Assessment History")
        self.assertContains(response, "Capped YoY Change")
        self.assertContains(response, "Cap Status")
        self.assertContains(response, "Market Value Trend")
        self.assertIsNotNone(response.context["assessment_history_chart"])

    @patch("counties.harris.adapter.find_similar_properties")
    def test_protest_analysis_displays_score_breakdown(self, mock_find):
        mock_find.return_value = [self._similar_result(self.comp, self.comp_building, score=87.4)]

        response = self.client.get(reverse("protest_analysis", args=[self.target.account_number]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["comps"][0].similarity_score, 87.4)
        self.assertEqual(response.context["comps"][0].score_breakdown[0].label, "Living Area")
        self.assertContains(response, "87.4")
        self.assertContains(response, "Score Details")

    @patch("counties.harris.adapter.find_similar_properties")
    def test_protest_analysis_hides_history_when_absent(self, mock_find):
        AssessmentHistory.objects.all().delete()
        mock_find.return_value = []

        response = self.client.get(reverse("protest_analysis", args=[self.target.account_number]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["assessment_history"], [])
        self.assertIsNone(response.context["assessment_history_chart"])
        self.assertNotContains(response, "Cap Status")


class ProtestAnalysisExportTests(TestCase):
    def setUp(self):
        add_distant_report_pool()
        self.target = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="200 Export Ave",
            city="Houston",
            zipcode="77040",
            owner_name="Export Owner",
            account_number="EXPORT_TGT",
            street_number="200",
            street_name="Export Ave",
            assessed_value=350000,
            building_area=2000,
            latitude=29.8,
            longitude=-95.5,
        )
        self.target_building = BuildingDetail.objects.create(
            property=self.target,
            account_number=self.target.account_number,
            building_number=1,
            heat_area=2000,
            bedrooms=3,
            bathrooms=2,
            quality_code="C",
            year_built=2000,
            is_active=True,
        )
        self.comp = PropertyRecord.objects.create(
            is_residential=True,
            is_data_ready=True,
            address="201 Export Ave",
            city="Houston",
            zipcode="77040",
            owner_name="Comp Owner",
            account_number="EXPORT_CMP",
            street_number="201",
            street_name="Export Ave",
            assessed_value=300000,
            building_area=2000,
            latitude=29.81,
            longitude=-95.5,
        )
        self.comp_building = BuildingDetail.objects.create(
            property=self.comp,
            account_number=self.comp.account_number,
            building_number=1,
            heat_area=2000,
            bedrooms=3,
            bathrooms=2,
            quality_code="C",
            year_built=1999,
            is_active=True,
        )

    def _similar_result(self):
        return {
            "property": self.comp,
            "building": self.comp_building,
            "features": [],
            "distance": 0.5,
            "similarity_score": 76.0,
            "score_breakdown": [
                {
                    "name": "living_area",
                    "label": "Living Area",
                    "similarity": 1.0,
                    "points": 24.0,
                    "weight": 24.0,
                }
            ],
        }

    def test_404_for_unknown_account(self):
        response = self.client.get(reverse("protest_analysis_export", args=["DOESNOTEXIST"]))
        self.assertEqual(response.status_code, 404)

    @patch("counties.harris.adapter.find_similar_properties")
    def test_returns_csv_content_type(self, mock_find):
        mock_find.return_value = []
        response = self.client.get(
            reverse("protest_analysis_export", args=[self.target.account_number])
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])

    @patch("counties.harris.adapter.find_similar_properties")
    def test_csv_filename_contains_account_number(self, mock_find):
        mock_find.return_value = []
        response = self.client.get(
            reverse("protest_analysis_export", args=[self.target.account_number])
        )
        self.assertIn(self.target.account_number, response["Content-Disposition"])

    @patch("counties.harris.adapter.find_similar_properties")
    def test_csv_header_row_has_required_columns(self, mock_find):
        mock_find.return_value = []
        response = self.client.get(
            reverse("protest_analysis_export", args=[self.target.account_number])
        )
        content = response.content.decode()
        header = content.splitlines()[0]
        for col in [
            "address",
            "similarity_score",
            "similarity_label",
            "living_area_sqft",
            "bedrooms",
            "bathrooms",
            "year_built",
            "quality_code",
            "condition_code",
            "assessed_value",
            "value_per_sqft",
            "delta_vs_subject_per_sqft",
            "score_breakdown",
            "tax_year_used",
            "tax_impact_completeness",
            "current_tax_owed",
            "median_tax_owed",
            "estimated_tax_savings",
            "tax_impact_warnings",
        ]:
            self.assertIn(col, header, f"Missing CSV column: {col}")

    @patch("counties.harris.adapter.find_similar_properties")
    def test_csv_data_row_contains_comp_values(self, mock_find):
        mock_find.return_value = [self._similar_result()]
        response = self.client.get(
            reverse("protest_analysis_export", args=[self.target.account_number])
        )
        content = response.content.decode()
        lines = content.splitlines()
        self.assertEqual(len(lines), 2)  # header + 1 data row
        # delta_vs_subject_per_sqft = comp $/sqft - subject $/sqft
        # comp: 300000/2000 = $150/sqft; subject: 350000/2000 = $175/sqft → -25.00
        self.assertIn("201 Export Ave", lines[1])  # full address field
        self.assertIn("150.00", lines[1])  # value_per_sqft
        self.assertIn("-25.00", lines[1])  # delta_vs_subject_per_sqft
        self.assertIn("Living Area", lines[1])

    @patch("counties.harris.adapter.find_similar_properties")
    def test_pdf_export_returns_pdf(self, mock_find):
        mock_find.return_value = [self._similar_result()]

        response = self.client.get(
            reverse("protest_analysis_pdf", args=[self.target.account_number])
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertIn(self.target.account_number, response["Content-Disposition"])
        self.assertIn(
            "Tax Impact \\(Estimated\\)", response.content.decode("latin-1", errors="ignore")
        )


class AssessmentHistoryResultTests(TestCase):
    """The protest page and PDF state each year's change and cap result."""

    KEY = "SHARED001"

    def setUp(self):
        harris_report_ready_subject()
        # 2026 sits on the 20% limit and 2025 on the 10% one. 2024 rose 36%, but no cap was
        # applied to it. 2023 sits on the 10% limit but is above market value. 2022 is flagged
        # with no prior value to find a limit from. The first change is measured on assessed values,
        # the capped change and the cap on appraised ones, so each row's differ.
        for tax_year, assessed, appraised, market, cap_account in (
            (2026, 500000, 396000, 500000, "Y"),
            (2025, 400000, 330000, 400000, "Y"),
            (2024, 310000, 300000, 320000, "N"),
            (2023, 250000, 220000, 210000, "Y"),
            (2022, 205000, 200000, 210000, "Y"),
        ):
            AssessmentHistory.objects.create(
                county="harris",
                account_number=self.KEY,
                tax_year=tax_year,
                assessed_value=assessed,
                appraised_value=appraised,
                market_value=market,
                cap_account=cap_account,
            )

    def test_pdf_states_each_years_change_and_cap_result(self):
        response = self.client.get(reverse("protest_analysis_pdf", args=[self.KEY]))

        self.assertEqual(
            pdf_history_lines(response),
            [
                "2026: Market $500,000, YoY 25.00%, Capped $396,000, YoY 20.00%, Within cap",
                "2025: Market $400,000, YoY 29.03%, Capped $330,000, YoY 10.00%, Within cap",
                "2024: Market $310,000, YoY 24.00%, Capped $300,000, YoY 36.36%, No cap applied",
                "2023: Market $250,000, YoY 21.95%, Capped $220,000, YoY 10.00%, Over cap",
                "2022: Market $205,000, YoY -, Capped $200,000, YoY -, Needs review",
            ],
        )

    def test_page_states_each_years_change_and_cap_result(self):
        response = self.client.get(reverse("protest_analysis", args=[self.KEY]))

        self.assertEqual(
            page_history_rows(response),
            [
                ["2026", "$500,000", "25.00%", "$396,000", "20.00%", "Within cap Limit: 20%"],
                ["2025", "$400,000", "29.03%", "$330,000", "10.00%", "Within cap Limit: 10%"],
                ["2024", "$310,000", "24.00%", "$300,000", "36.36%", "No cap applied"],
                ["2023", "$250,000", "21.95%", "$220,000", "10.00%", "Over cap Limit: 10%"],
                ["2022", "$205,000", "\N{EN DASH}", "$200,000", "\N{EN DASH}", "Needs review"],
            ],
        )
        self.assertContains(response, '<span class="font-semibold text-red-700">Over cap</span>')
        self.assertContains(
            response, '<span class="font-semibold text-green-700">Within cap</span>'
        )

    def test_flagged_rows_off_the_ten_percent_limit_need_review_before_2024(self):
        # A rise of exactly 20% in 2023 and one below the 10% limit in 2022.
        history = AssessmentHistory.objects.filter(county="harris", account_number=self.KEY)
        history.filter(tax_year__gt=2023).delete()
        history.filter(tax_year=2023).update(appraised_value=240000, market_value=260000)
        history.filter(tax_year=2022).update(prior_appraised_value=190000)

        page = self.client.get(reverse("protest_analysis", args=[self.KEY]))
        pdf = self.client.get(reverse("protest_analysis_pdf", args=[self.KEY]))

        self.assertEqual(
            page_history_rows(page),
            [
                ["2023", "$250,000", "21.95%", "$240,000", "20.00%", "Needs review"],
                ["2022", "$205,000", "\N{EN DASH}", "$200,000", "5.26%", "Needs review"],
            ],
        )
        self.assertEqual(
            pdf_history_lines(pdf),
            [
                "2023: Market $250,000, YoY 21.95%, Capped $240,000, YoY 20.00%, Needs review",
                "2022: Market $205,000, YoY -, Capped $200,000, YoY 5.26%, Needs review",
            ],
        )
