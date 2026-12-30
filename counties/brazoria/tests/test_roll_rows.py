"""Which rows of a certified roll stop its import, and which are only counted or stored (#618)."""

from __future__ import annotations

from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazoria.models import (
    BrazoriaPropertySnapshot,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyLand,
)
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import (
    COMP_PROPS,
    PROP,
    YEAR,
    attr_line,
    edit_member,
    land_line,
    write_cad_archive,
    write_parcel_zip,
)
from counties.common.models import ImportCandidate, ImportOperation

HOMES = (PROP, *COMP_PROPS)
LAND = "APPRAISAL_LAND_DETAIL.TXT"
ATTRIBUTES = "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT"
#: The columns of the acreage in a land row.
ACREAGE = slice(69, 83)


def with_letters(line: str) -> str:
    return line[: ACREAGE.start] + "1234567890ABCD" + line[ACREAGE.stop :]


class RollRowTests(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    def stage(self, filename: str = LAND, *rows: str, assessed: int = 300000) -> None:
        """A roll of four homes, each with one land row, and ``rows`` at the end of one file."""
        roll = self.downloads / f"brazoria_certified_{YEAR}.zip"
        write_cad_archive(roll, identities=HOMES, assessed=assessed)
        edit_member(roll, filename, lambda lines: [*lines, *rows])
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [
                {"prop_id": int(prop), "latitude": 29.17 + index / 10000}
                for index, prop in enumerate(HOMES)
            ],
        )

    def refresh(self, *flags: str) -> ImportOperation:
        out = StringIO()
        call_command(
            "refresh_brazoria_annual",
            *("--year", str(YEAR), "--skip-download", *flags),
            stdout=out,
            stderr=out,
        )
        return ImportOperation.objects.latest("started_at")

    def publish(self) -> ImportOperation:
        operation = self.refresh()
        candidate = ImportCandidate.objects.get(operation=operation)
        if candidate.state == "awaiting_review":
            self._review_and_apply(candidate.pk)
        self.assertEqual(ImportCandidate.objects.get(pk=candidate.pk).state, "published")
        return operation

    def published(self) -> tuple[object, list[object]]:
        values = PropertyAccount.objects.order_by("prop_id").values_list(
            "prop_id", "assessed_value"
        )
        return BrazoriaPropertySnapshot.objects.get(is_active=True).pk, list(values)

    def test_a_bad_row_stops_the_import_and_keeps_the_published_data(self):
        self.stage()
        self.publish()
        published = self.published()
        new_row = land_line(PROP, seq=9)
        for name, row, error in (
            (
                "the key of another row, with another value",
                land_line(PROP, seq=1, land_value=1),
                f"Conflicting canonical key in {LAND}, row 5.",
            ),
            (
                "cut off",
                new_row[:150],
                f"CAD preflight failed PACS record length for {LAND}, line 5: 150 characters, but "
                "the file's records have 199.",
            ),
            (
                "letters in a number",
                with_letters(new_row),
                f"Malformed numeric acreage in {LAND}, row 5.",
            ),
            (
                "another year",
                land_line(PROP, YEAR - 1, seq=9),
                f"CAD preflight failed PACS key/year integrity for {LAND}.",
            ),
        ):
            # Another assessed value shows whether anything of this roll is published.
            self.stage(LAND, row, assessed=310000)
            candidates = ImportCandidate.objects.count()
            for flags in ((), ("--dry-run",)):
                with self.subTest(name, flags=flags):
                    with self.assertRaisesMessage(CommandError, error):
                        self.refresh(*flags)
                    operation = ImportOperation.objects.latest("started_at")
                    self.assertEqual(operation.status, "failed")
                    self.assertEqual(self.published(), published)
            # Only the first of the two runs has a candidate, which can never be published.
            self.assertEqual(ImportCandidate.objects.count(), candidates + 1)
            newest = ImportCandidate.objects.latest("operation__started_at")
            self.assertEqual(newest.state, "blocked")

    def test_the_same_roll_without_a_bad_row_is_published(self):
        """So the test above fails for its rows, and not for the roll around them."""
        self.stage()
        self.publish()
        self.stage(LAND, land_line(PROP, seq=9), assessed=310000)
        self.publish()
        self.assertEqual(self.published()[1], [(prop, 310000) for prop in HOMES])

    def test_exact_copies_are_counted_and_stored_once(self):
        copy = land_line(PROP, seq=1)
        fireplace = attr_line(PROP, attribute_type="Fireplace", attribute_value="1")
        self.stage(LAND, copy, copy)
        edit_member(
            self.downloads / f"brazoria_certified_{YEAR}.zip",
            ATTRIBUTES,
            lambda lines: [*lines, fireplace, fireplace],
        )

        operation = self.publish()

        duplicates = operation.evidence["cad_inspection"]["duplicates_by_file"]
        self.assertEqual(
            {name: count for name, count in duplicates.items() if count}, {LAND: 2, ATTRIBUTES: 1}
        )
        self.assertEqual(PropertyLand.objects.filter(prop_id=PROP).count(), 1)
        self.assertEqual(PropertyExtraFeature.objects.filter(prop_id=PROP).count(), 1)

    def test_bedrooms_and_rooms_are_stored(self):
        self.stage(
            ATTRIBUTES,
            attr_line(PROP, attribute_type="Number of Bedrooms", attribute_value="3"),
            attr_line(PROP, attribute_type="Number of Rooms", attribute_value="7"),
        )

        self.publish()

        stored = PropertyBuildingCharacteristic.objects.get(prop_id=PROP)
        self.assertEqual((stored.bedrooms, stored.room_count), (3, 7))
        other = PropertyBuildingCharacteristic.objects.get(prop_id=COMP_PROPS[0])
        self.assertEqual((other.bedrooms, other.room_count), (None, None))
