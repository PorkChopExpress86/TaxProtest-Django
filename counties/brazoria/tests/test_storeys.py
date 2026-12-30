"""How many storeys a home has when two homes are compared (#614)."""

from __future__ import annotations

from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from counties.brazoria.adapter import adapter
from counties.brazoria.models import PropertyAccount, PropertyImprovement, PropertyImprovementDetail
from counties.brazoria.similarity import load_scoring_facts
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import PROP, YEAR, write_cad_archive, write_parcel_zip
from counties.brazoria.tests.test_pages import GOOD_HOMES, SUBJECT, seed_report_ready
from counties.common.models import ImportCandidate

ONE, TWO, THREE = "MAIN AREA", "MAIN AREA 2 STORY", "MAIN AREA 3 STORY"
MAIN_HOUSE, OTHER_BUILDING = "000000000001", "000000000002"
HOME = GOOD_HOMES[0]


def add_rows(prop_id: str, *descriptions: str, imp_id: str = MAIN_HOUSE, year: int = 2025) -> None:
    for description in descriptions:
        PropertyImprovementDetail.objects.create(
            prop_id=prop_id,
            imp_id=imp_id,
            tax_year=year,
            detail_seq=PropertyImprovementDetail.objects.count(),
            detail_description=description,
        )


class StoreyTests(TestCase):
    def setUp(self):
        seed_report_ready()
        PropertyImprovementDetail.objects.all().delete()

    def points(self) -> dict[str, float | None]:
        """The points for stories of each comparable home."""
        comps = adapter.find_comps(SUBJECT, max_distance_miles=5.0, max_results=10, min_score=0.0)
        self.assertEqual(sorted(comp.key for comp in comps), GOOD_HOMES)
        return {
            comp.key: part.points
            for comp in comps
            for part in comp.score_breakdown
            if part.name == "stories"
        }

    def test_the_points_follow_the_difference_in_storeys(self):
        for home, rows in zip(GOOD_HOMES, ((ONE,), (ONE, TWO), (ONE, TWO, THREE)), strict=True):
            add_rows(home, *rows)
        one, two, three = GOOD_HOMES
        add_rows(SUBJECT, ONE, TWO)
        self.assertEqual(self.points(), {one: 1.4, two: 4.0, three: 1.4})

        PropertyImprovementDetail.objects.filter(prop_id=SUBJECT, detail_description=TWO).delete()
        self.assertEqual(self.points(), {one: 4.0, two: 1.4, three: 0.0})

    def test_the_highest_storey_counts_and_not_the_number_of_rows(self):
        add_rows(SUBJECT, ONE, TWO)
        for rows, points in (
            ((TWO,), 4.0),
            ((TWO, ONE), 4.0),
            ((ONE, THREE), 1.4),
            ((THREE,), 1.4),
        ):
            with self.subTest(rows):
                PropertyImprovementDetail.objects.filter(prop_id=HOME).delete()
                add_rows(HOME, *rows)
                self.assertEqual(self.points()[HOME], points)

    def test_a_home_without_a_main_area_has_no_component(self):
        no_storey = ("DETACHED LIVING AREA", "2ND STORY DETACHED LIVING", "SECOND FLOOR", "PORCH")
        for known, unknown in ((SUBJECT, HOME), (HOME, SUBJECT)):
            for rows in ((), no_storey):
                with self.subTest(unknown=unknown, rows=rows):
                    PropertyImprovementDetail.objects.all().delete()
                    add_rows(known, ONE)
                    add_rows(unknown, *rows)
                    self.assertIsNone(self.points()[HOME])

    def test_only_the_main_house_of_the_home_in_the_year_counts(self):
        PropertyImprovement.objects.create(
            prop_id=HOME, tax_year=2025, imp_id=OTHER_BUILDING, improvement_type="R"
        )
        add_rows(SUBJECT, ONE)
        add_rows(HOME, ONE)
        add_rows(HOME, TWO, imp_id=OTHER_BUILDING)
        add_rows(HOME, TWO, year=2024)
        add_rows(GOOD_HOMES[1], TWO)
        self.assertEqual(self.points()[HOME], 4.0)


class ImportedStoreyTests(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    def test_an_imported_home_has_the_storeys_of_the_roll(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip")
        write_parcel_zip(self.downloads / "brazoria_parcels_w_owner.zip", [{"prop_id": int(PROP)}])
        call_command(
            "refresh_brazoria_annual", "--year", str(YEAR), "--skip-download", stdout=StringIO()
        )
        self._review_and_apply(ImportCandidate.objects.get().pk)

        account = PropertyAccount.objects.get(prop_id=PROP)
        self.assertEqual(load_scoring_facts([account], YEAR)[PROP].stories, 2.0)
