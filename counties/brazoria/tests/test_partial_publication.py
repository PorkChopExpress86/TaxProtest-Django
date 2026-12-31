"""What ``load_brazoria_cad`` says after it publishes without the parcel layer (#630)."""

from __future__ import annotations

from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from counties.brazoria.models import BrazoriaPropertySnapshot, PropertyAccount
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import (
    COMP_PROPS,
    PROP,
    YEAR,
    write_cad_archive,
    write_parcel_zip,
)
from counties.common.models import ImportCandidate

HOMES = (PROP, *COMP_PROPS)


class PartialPublicationTests(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    def run_import(self, command: str) -> str:
        out = StringIO()
        call_command(command, "--year", str(YEAR), "--skip-download", stdout=out)
        return out.getvalue().splitlines()[-1]

    def apply_newest(self) -> None:
        candidate = ImportCandidate.objects.latest("operation__started_at")
        self.assertEqual(candidate.state, "awaiting_review")
        self._review_and_apply(candidate.pk)

    def published(self) -> tuple[str, bool, str, bool]:
        """The outcome, and what the home has: a position, its state code and comparables."""
        home = PropertyAccount.objects.get(prop_id=PROP, tax_year=YEAR)
        page = self.client.get(reverse("brazoria_similar_properties", args=[PROP]))
        return (
            BrazoriaPropertySnapshot.objects.get(is_active=True).outcome,
            home.latitude is not None,
            home.state_class,
            "OWNER 1" in page.content.decode(),
        )

    def test_the_line_says_what_is_lost_and_its_advice_brings_it_back(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=HOMES)
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [
                {"prop_id": int(prop), "state_cd": "A1", "latitude": 29.17 + index / 10000}
                for index, prop in enumerate(HOMES)
            ],
        )
        self.run_import("refresh_brazoria_annual")
        get_user_model().objects.create_superuser("brazoria-reviewer")
        self.assertEqual(self.published(), ("completed", True, "A1", True))

        line = self.run_import("load_brazoria_cad")

        self.assertEqual(
            line,
            f"Brazoria CAD recovery published a Partial property snapshot for tax_year={YEAR} "
            "without the parcel layer. It has no coordinates and no state codes, so no "
            "comparables, protest reports or tax estimates. To get them back once BCAD offers the "
            f"parcel layer, run load_brazoria_gis --year {YEAR}, then approve and apply in Django "
            "admin the candidate that it prepares.",
        )
        self.assertEqual(self.published(), ("partial", False, "", False))

        self.run_import("load_brazoria_gis")
        self.apply_newest()
        self.assertEqual(self.published(), ("completed", True, "A1", True))
