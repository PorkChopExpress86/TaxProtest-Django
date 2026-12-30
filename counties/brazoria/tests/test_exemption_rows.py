"""The exemption rows and the value that an import takes from the entity file (#618)."""

from __future__ import annotations

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from counties.brazoria.models import PropertyAccount
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import (
    COMP_PROPS,
    PROP,
    YEAR,
    edit_member,
    entity_info_line,
    write_cad_archive,
    write_parcel_zip,
)
from counties.common.models import ImportCandidate
from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate

HOMES = (PROP, *COMP_PROPS)


def unit(code: str, name: str = "", **values: int) -> str:
    return entity_info_line(PROP, entity_code=code, entity_name=name or code, **values)


class EntityRowTests(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    def publish(self, *units: str) -> None:
        """Four homes that can be compared, of which ``PROP`` has only these taxing units."""
        roll = self.downloads / f"brazoria_certified_{YEAR}.zip"
        write_cad_archive(roll, identities=HOMES)
        edit_member(
            roll,
            "APPRAISAL_ENTITY_INFO.TXT",
            lambda lines: [*(line for line in lines if not line.startswith(PROP)), *units],
        )
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [
                {"prop_id": int(prop), "latitude": 29.17 + index / 10000}
                for index, prop in enumerate(HOMES)
            ],
        )
        call_command(
            "refresh_brazoria_annual",
            *("--year", str(YEAR), "--skip-download"),
            stdout=StringIO(),
            stderr=StringIO(),
        )
        candidate = ImportCandidate.objects.latest("operation__started_at")
        if candidate.state == "awaiting_review":
            self._review_and_apply(candidate.pk)

    def exemptions(self, code: str) -> dict[str, Decimal | None]:
        rows = PropertyJurisdictionExemption.objects.filter(
            county="brazoria", account_number=PROP, tax_unit_code=code
        ).exclude(exemption_code="")
        return dict(rows.values_list("exemption_code", "exemption_amount"))

    def test_amounts_that_explain_the_taxable_value_are_stored(self):
        self.publish(
            unit("CAD"),
            unit("GBC", taxable=150000, hs=100000, ov65=40000, dp=10000),
            unit("SAL", taxable=260000, ov65=40000),
        )

        self.assertEqual(self.exemptions("CAD"), {})
        self.assertEqual(
            self.exemptions("GBC"),
            {"HS": Decimal("100000"), "OV65": Decimal("40000"), "DP": Decimal("10000")},
        )
        self.assertEqual(self.exemptions("SAL"), {"OV65": Decimal("40000")})

    def test_an_unexplained_taxable_value_is_marked_and_the_page_names_the_unit(self):
        for code in ("GBC", "SAL"):
            TaxUnitRate.objects.create(
                county="brazoria", tax_year=YEAR, tax_unit_code=code, adopted_rate=Decimal("0.003")
            )
        marked = f"{YEAR} exemption amounts are unverified for"
        report = reverse("brazoria_protest_analysis", args=[PROP])

        self.publish(unit("CAD"), unit("GBC", "Brazoria County"), unit("SAL", "Alvin ISD"))
        self.assertNotContains(self.client.get(report), marked)

        self.publish(
            unit("CAD"),
            unit("GBC", "Brazoria County"),
            unit("SAL", "Alvin ISD", taxable=200000, hs=40000),
        )

        self.assertEqual(self.exemptions("GBC"), {})
        self.assertEqual(self.exemptions("SAL"), {"HS": Decimal("40000"), "UNVERIFIED": None})
        self.assertContains(self.client.get(report), f"{marked} taxing unit SAL (Alvin ISD)")

    def test_the_value_of_the_property_is_that_of_the_district_then_the_county(self):
        district = unit("CAD", assessed=280000, taxable=280000)
        county = unit("GBC", assessed=290000, taxable=290000)
        larger = unit("SAL", assessed=310000, taxable=310000)
        smaller = unit("MUD", assessed=100000, taxable=100000)
        for name, units, value in (
            ("district", (larger, county, smaller, district), 280000),
            ("no row of the district", (larger, county, smaller), 290000),
            ("neither", (smaller, larger), 310000),
        ):
            with self.subTest(name):
                self.publish(*units)

                account = PropertyAccount.objects.get(prop_id=PROP, tax_year=YEAR)
                self.assertEqual(account.assessed_value, value)
