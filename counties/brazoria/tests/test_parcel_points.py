"""Where an import puts a property: a point inside its parcel's shape."""

from __future__ import annotations

from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from shapely.geometry import box

from counties.brazoria.models import BrazoriaPropertySnapshot, PropertyAccount
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import (
    COMP_PROPS,
    PROP,
    YEAR,
    write_cad_archive,
    write_parcel_zip,
)
from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate, ImportOperation

UNAVAILABLE = "Coordinates with source provenance are unavailable."


class ParcelPointImportTests(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    def _refresh(self, parcels, *flags, **layer):
        """Run the annual refresh on a roll of the parcels' properties."""
        identities = tuple(dict.fromkeys(str(row["prop_id"]).zfill(12) for row in parcels))
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=identities)
        write_parcel_zip(self.downloads / "brazoria_parcels_w_owner.zip", parcels, **layer)
        out = StringIO()
        call_command(
            "refresh_brazoria_annual",
            "--year",
            str(YEAR),
            "--skip-download",
            *flags,
            stdout=out,
            stderr=out,
        )
        return out.getvalue()

    def _publish(self, parcels):
        self._refresh(parcels)
        return self._review_and_apply(ImportCandidate.objects.get(county="brazoria").pk)

    def _place(self, prop_id=PROP):
        account = PropertyAccount.objects.get(prop_id=prop_id, tax_year=YEAR)
        return str(account.latitude), str(account.longitude)

    def test_a_parcel_with_zero_coordinate_columns_is_placed_by_its_shape(self):
        neighbours = [
            {"prop_id": int(prop), "latitude": 29.17 + index / 10000}
            for index, prop in enumerate(COMP_PROPS, start=1)
        ]
        self._publish([{"prop_id": int(PROP), "x_coord": 0.0, "y_coord": 0.0}, *neighbours])
        self.assertEqual(self._place(), ("29.1700000", "-95.4300000"))
        page = self.client.get(reverse("brazoria_similar_properties", args=[PROP]))
        for index in range(len(COMP_PROPS)):
            self.assertContains(page, f"OWNER {index + 1}")

    def test_the_shape_wins_over_the_coordinate_columns(self):
        self._publish([{"prop_id": int(PROP), "latitude": 29.2, "x_coord": -95.5, "y_coord": 29.4}])
        self.assertEqual(self._place(), ("29.2000000", "-95.4300000"))

    def test_a_shape_outside_the_county_gives_no_coordinates(self):
        parcels = [
            {"prop_id": int(PROP), "shape": box(0.0, 0.0, 0.001, 0.001)},
            {"prop_id": int(COMP_PROPS[0])},
        ]
        self._publish(parcels)
        self.assertEqual(self._place(), ("None", "None"))
        operation = ImportOperation.objects.get(evidence__has_key="inspection")
        inspected = operation.evidence["inspection"]["gis"]
        self.assertEqual(inspected["invalid_coordinate_records"], 1)
        page = self.client.get(reverse("brazoria_similar_properties", args=[PROP]))
        self.assertContains(page, UNAVAILABLE)

    def test_a_dry_run_counts_the_shapes_it_cannot_use(self):
        out = self._refresh(
            [
                {"prop_id": int(PROP), "shape": box(0.0, 0.0, 0.001, 0.001)},
                {"prop_id": int(COMP_PROPS[0])},
                {"prop_id": int(COMP_PROPS[1]), "shape": None},
            ],
            "--dry-run",
        )
        self.assertIn("dry-run", out)
        operation = ImportOperation.objects.get(county="brazoria")
        self.assertEqual(operation.evidence["gis"]["invalid_coordinate_records"], 2)
        self.assertFalse(BrazoriaPropertySnapshot.objects.exists())

    def test_a_layer_without_a_coordinate_reference_system_publishes_nothing(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip")
        call_command("load_brazoria_cad", "--year", str(YEAR), "--skip-download", stdout=StringIO())
        self._review_and_apply(ImportCandidate.objects.get(county="brazoria").pk)
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip", [{"prop_id": int(PROP)}], crs=False
        )
        with self.assertRaisesMessage(
            Exception,
            "Unusable requested parcel layer: BCAD parcel layer has no coordinate reference "
            "system.",
        ):
            call_command(
                "load_brazoria_gis", "--year", str(YEAR), "--skip-download", stdout=StringIO()
            )
        states = ImportCandidate.objects.filter(county="brazoria").values_list("state", flat=True)
        self.assertEqual(sorted(states), ["blocked", "published"])
        self.assertEqual(BrazoriaPropertySnapshot.objects.get(is_active=True).outcome, "partial")
        self.assertEqual(self._place(), ("None", "None"))

    def test_a_property_with_two_parcel_rows_has_no_coordinates(self):
        self._publish(
            [
                {"prop_id": int(PROP)},
                {"prop_id": int(PROP), "latitude": 29.18},
                {"prop_id": int(COMP_PROPS[0])},
            ]
        )
        self.assertEqual(self._place(), ("None", "None"))

    def test_a_recovery_gives_the_same_positions(self):
        first = self._publish([{"prop_id": int(PROP), "x_coord": 0.0, "y_coord": 0.0}])
        published = self._place()
        PropertyAccount.objects.update(latitude=29.5, longitude=-95.5)
        user = get_user_model().objects.get(username="brazoria-reviewer")
        operation = recover(
            first, user=user, reason="Restore fixture snapshot", binding=replay_binding(first)
        )
        candidate = ImportCandidate.objects.get(operation=operation)
        if candidate.state == "awaiting_review":
            self._review_and_apply(candidate.pk)
        else:
            apply(candidate, user=user, reason="Publish recovery fixture")
        self.assertEqual(self._place(), published)
        self.assertEqual(published, ("29.1700000", "-95.4300000"))
