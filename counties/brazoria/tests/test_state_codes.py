"""State codes of BCAD's parcel layer that do not fit their column (#602)."""

from __future__ import annotations

from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from counties.brazoria.models import PropertyAccount
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import PROP, YEAR, write_cad_archive, write_parcel_zip
from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate, ImportOperation

OTHER = "000000010014"
SPLIT = "000000010077"
IGNORED = "Ignored a state code that does not fit its column for "
ONE_IGNORED = f"{IGNORED}1 property of BCAD's parcel layer: {PROP}."
LONGEST = "ABCDEFGHIJ"
TOO_LONG = LONGEST + "K"


def parcel(prop_id: str, code: str | None = "A1", **values: object) -> dict[str, object]:
    return {"prop_id": int(prop_id), "state_cd": code, **values}


class ParcelLayerTestCase(TestCase):
    """Imports a made-up parcel layer, and reads what the import stored and printed about it."""

    setUp = cad.BrazoriaCadImportTests.setUp
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    def stage(self, *parcels: dict[str, object], certified: tuple[str, ...] = (PROP, OTHER)):
        roll = self.downloads / f"brazoria_certified_{YEAR}.zip"
        write_cad_archive(roll, identities=certified)
        write_parcel_zip(self.downloads / "brazoria_parcels_w_owner.zip", list(parcels))

    def run_import(self, *flags: str, command: str = "refresh_brazoria_annual") -> ImportOperation:
        """Run the command, check that it prints each warning once, and give its operation."""
        out = StringIO()
        call_command(
            command, "--year", str(YEAR), "--skip-download", *flags, stdout=out, stderr=out
        )
        operation = ImportOperation.objects.filter(county="brazoria").latest("started_at")
        about_the_layer = self.layer_warnings(operation)
        self.assertEqual(
            [out.getvalue().count(warning) for warning in about_the_layer],
            [1] * len(about_the_layer),
        )
        return operation

    def layer_warnings(self, operation: ImportOperation) -> list[str]:
        return [warning for warning in operation.warnings if "parcel layer" in warning]

    def publish(self, *, command: str = "refresh_brazoria_annual") -> ImportCandidate:
        """Import, then review and apply when the import is held."""
        candidate = ImportCandidate.objects.get(operation=self.run_import(command=command))
        if candidate.state == "awaiting_review":
            self._review_and_apply(candidate.pk)
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        return candidate

    def account(self, prop_id: str = PROP) -> PropertyAccount:
        return PropertyAccount.objects.get(prop_id=prop_id, tax_year=YEAR)


class StateCodeTests(ParcelLayerTestCase):
    def test_a_code_that_is_too_long_is_ignored_and_the_rest_of_the_row_loads(self):
        self.stage(parcel(PROP, TOO_LONG), parcel(OTHER))

        self.assertEqual(self.layer_warnings(self.run_import("--dry-run")), [ONE_IGNORED])
        candidate = self.publish()

        self.assertEqual(self.layer_warnings(candidate.operation), [ONE_IGNORED])
        self.assertEqual(
            set(candidate.operation.evidence["inspection"]["gis"]),
            {
                "source_records",
                "usable_coordinate_records",
                "invalid_coordinate_records",
                "unusable_id_records",
            },
        )
        account = self.account()
        self.assertEqual(account.state_class, "")
        self.assertEqual(account.situs_state, "TX")
        self.assertIn("MAIN", account.situs_address)
        self.assertIsNotNone(account.latitude)
        self.assertEqual(self.account(OTHER).state_class, "A1")

    def test_a_parcel_layer_recovery_gives_the_same_warning(self):
        self.stage(parcel(PROP, TOO_LONG), parcel(OTHER))
        self.publish(command="load_brazoria_cad")

        preview = self.run_import("--dry-run", command="load_brazoria_gis")
        self.assertEqual(self.layer_warnings(preview), [ONE_IGNORED])
        candidate = self.publish(command="load_brazoria_gis")

        self.assertEqual(self.layer_warnings(candidate.operation), [ONE_IGNORED])
        self.assertEqual(self.account().state_class, "")

    def test_the_longest_code_that_fits_and_blank_codes_give_no_warning(self):
        for code, stored in ((LONGEST, LONGEST), (None, ""), ("", ""), ("NULL", ""), ("NONE", "")):
            with self.subTest(code):
                self.stage(parcel(PROP, code), parcel(OTHER))

                self.assertEqual(self.layer_warnings(self.run_import("--dry-run")), [])
                candidate = self.publish()

                self.assertEqual(self.layer_warnings(candidate.operation), [])
                self.assertEqual(self.account().state_class, stored)

    def test_the_warning_comes_last_and_names_only_rows_that_are_loaded(self):
        self.stage(
            parcel(OTHER, TOO_LONG),
            parcel(SPLIT, TOO_LONG),
            parcel("0", TOO_LONG),
            parcel(PROP, TOO_LONG),
            parcel(SPLIT, TOO_LONG, latitude=29.19),
            certified=(PROP, OTHER, SPLIT),
        )

        warnings = self.layer_warnings(self.run_import("--dry-run"))

        self.assertEqual(
            warnings,
            [
                "BCAD's parcel layer has several parcels for 1 property, which gets no "
                f"coordinates: {SPLIT}.",
                "Skipped 1 parcel of BCAD's parcel layer whose prop_id is empty or 0.",
                f"{IGNORED}2 properties of BCAD's parcel layer: {PROP}, {OTHER}.",
            ],
        )

    def test_a_property_that_is_not_in_the_certified_roll_is_named(self):
        self.stage(parcel(PROP), parcel(OTHER, TOO_LONG), certified=(PROP,))

        candidate = self.publish()

        self.assertEqual(
            self.layer_warnings(candidate.operation),
            [f"{IGNORED}1 property of BCAD's parcel layer: {OTHER}."],
        )
        self.assertFalse(PropertyAccount.objects.filter(prop_id=OTHER).exists())

    def test_a_long_list_names_the_first_hundred_and_counts_the_rest(self):
        self.stage(*(parcel(str(number), TOO_LONG) for number in range(102, 0, -1)))

        (warning,) = self.layer_warnings(self.run_import("--dry-run"))

        start = f"{IGNORED}102 properties of BCAD's parcel layer: 000000000001, 000000000002, "
        self.assertTrue(warning.startswith(start), warning)
        self.assertTrue(warning.endswith(", 000000000100 and 2 more."), warning)

    def test_a_recovery_of_the_import_stores_the_warning_again(self):
        self.stage(parcel(PROP, TOO_LONG), parcel(OTHER))
        published = self.publish()
        user = get_user_model().objects.get(username="brazoria-reviewer")

        operation = recover(
            published, user=user, reason="Restore", binding=replay_binding(published)
        )

        self.assertNotEqual(operation.pk, published.operation_id)
        self.assertEqual(self.layer_warnings(operation), [ONE_IGNORED])
        candidate = ImportCandidate.objects.get(operation=operation)
        if candidate.state == "awaiting_review":
            self._review_and_apply(candidate.pk)
        else:
            apply(candidate, user=user, reason="Publish recovery")
        self.assertEqual(self.account().state_class, "")
