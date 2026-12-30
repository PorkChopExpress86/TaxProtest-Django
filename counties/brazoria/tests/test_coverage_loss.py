"""An import that loses homes of the published snapshot waits for the coverage exception (#618)."""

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


class CoverageLossTests(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    def prepare(self, *, roll: tuple[str, ...], layer: tuple[str, ...]) -> ImportCandidate:
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=roll)
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [
                {"prop_id": int(prop), "latitude": 29.17 + HOMES.index(prop) / 10000}
                for prop in layer
            ],
        )
        out = StringIO()
        call_command(
            "refresh_brazoria_annual",
            *("--year", str(YEAR), "--skip-download"),
            stdout=out,
            stderr=out,
        )
        return ImportCandidate.objects.latest("operation__started_at")

    def snapshot(self) -> tuple[object, int, int]:
        """The published snapshot, its homes and those with a position."""
        homes = PropertyAccount.objects.filter(tax_year=YEAR)
        return (
            BrazoriaPropertySnapshot.objects.get(is_active=True).pk,
            homes.count(),
            homes.filter(latitude__isnull=False).count(),
        )

    def apply(self, candidate: ImportCandidate) -> None:
        self.client.force_login(get_user_model().objects.get(username="brazoria-reviewer"))
        self.client.post(
            reverse("admin:data_importcandidate_apply", args=[candidate.pk]),
            {"reason": "No review"},
        )

    def assert_held(self, reasons: list[str], *, roll, layer, then: tuple[int, int]) -> None:
        self._review_and_apply(self.prepare(roll=HOMES, layer=HOMES).pk)
        published = self.snapshot()
        self.assertEqual(published[1:], (4, 4))

        candidate = self.prepare(roll=roll, layer=layer)

        self.assertEqual(candidate.state, "awaiting_review")
        self.assertEqual(candidate.evidence["coverage"]["review_reasons"], reasons)
        self.assertEqual(self.snapshot(), published)
        self.apply(candidate)
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "awaiting_review")
        self.assertEqual(self.snapshot(), published)

        self._review_and_apply(candidate.pk)
        self.assertNotEqual(self.snapshot()[0], published[0])
        self.assertEqual(self.snapshot()[1:], then)

    def test_a_roll_with_half_of_the_homes_is_held(self):
        loss = "unexplained loss exceeds 1%"
        self.assert_held(
            [f"search: {loss}", f"comparable: {loss}", f"report: {loss}"],
            roll=HOMES[:2],
            layer=HOMES[:2],
            then=(2, 2),
        )

    def test_a_layer_with_one_of_the_homes_is_held(self):
        loss = "unexplained loss exceeds 1%"
        self.assert_held(
            [f"comparable: {loss}", f"report: {loss}"], roll=HOMES, layer=HOMES[:1], then=(4, 1)
        )

    def test_the_same_homes_are_published_at_once(self):
        self._review_and_apply(self.prepare(roll=HOMES, layer=HOMES).pk)

        self.assertEqual(self.prepare(roll=HOMES, layer=HOMES).state, "published")
