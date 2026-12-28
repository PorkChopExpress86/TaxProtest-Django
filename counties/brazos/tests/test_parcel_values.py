"""Building values of BCAD's parcel layer that cannot be right or do not fit their column (#571)."""

from __future__ import annotations

import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils.html import escape

from counties.brazos.models import PropertyAccount
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.test_bcad_archives import PROP_ID, YEAR, BcadArchiveTestCase
from counties.brazos.tests.test_property_coverage import write_pacs
from counties.common.candidate_lifecycle import recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportOperation

OTHER_ID = "000000010055"
SUBJECT, OTHER = int(PROP_ID), int(OTHER_ID)
IGNORED = "Ignored a living area, year built, state code or class code that cannot be right for "
ONE_IGNORED = f"{IGNORED}1 property of BCAD's parcel layer: {PROP_ID}."
TWO_IGNORED = f"{IGNORED}2 properties of BCAD's parcel layer: {PROP_ID}, {OTHER_ID}."

#: The five columns of a parcel row that has nothing wrong.
GOOD = {
    "living_are": 1800.0,
    "yr_built": 1980,
    "yr_blt": 1998,
    "state_cd": "A1",
    "class_cd": "RV3",
}


class ParcelValueTests(BcadArchiveTestCase):
    def stage(self, *parcels: tuple[int, dict[str, object]], certified: int = 2) -> None:
        """Put archives on disk: the certified properties, and a layer of ``parcels``.

        A parcel is a ``PROP_ID`` and what its row has other than ``GOOD``. A column in which one
        row has text holds text in every row, as a shapefile column has one type.
        """
        import geopandas as gpd
        from shapely.geometry import Point

        rows = [GOOD | changes for _, changes in parcels]
        columns: dict[str, list[object]] = {name: [row[name] for row in rows] for name in GOOD}
        for name, values in columns.items():
            if any(isinstance(value, str) for value in values):
                columns[name] = [str(value) for value in values]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_pacs(root, [PROP_ID, OTHER_ID][:certified])
            with zipfile.ZipFile(self.downloads / certified_archive_name(YEAR), "w") as archive:
                for source in (root / "extracted" / str(YEAR)).iterdir():
                    archive.write(source, source.name)
            layer = root / "layer"
            layer.mkdir()
            gpd.GeoDataFrame(
                {"PROP_ID": [prop_id for prop_id, _ in parcels], **columns},
                geometry=[Point(3556000 + i * 5000, 10120000) for i in range(len(parcels))],
                crs="EPSG:2277",
            ).to_file(layer / "Parcels.shp")
            with zipfile.ZipFile(self.gis_archive, "w") as archive:
                for source in layer.iterdir():
                    archive.write(source, source.name)

    def latest_operation(self) -> ImportOperation:
        return ImportOperation.objects.filter(county="brazos").latest("started_at")

    def dry_run(self, command: str = "refresh_brazos_annual") -> list[str]:
        """The warnings that a dry run stores, each of which it also prints once."""
        self.run_command(command, "--year", str(YEAR), "--dry-run")
        warnings = self.latest_operation().warnings
        self.assert_printed_once(warnings)
        return warnings

    def assert_printed_once(self, warnings: list[str]) -> None:
        output = self.output.getvalue()
        self.assertEqual([output.count(warning) for warning in warnings], [1] * len(warnings))

    def values(self, prop_id: str = PROP_ID) -> dict[str, object]:
        return PropertyAccount.objects.values(
            "living_area", "year_built", "state_class", "class_code"
        ).get(prop_id=prop_id, tax_year=YEAR)

    def assert_loaded(self, warnings: list[str], **changed: object) -> None:
        """A dry run and an import give ``warnings``. Everything but ``changed`` is as in GOOD."""
        self.assertEqual(self.dry_run(), warnings)
        operation = self.publish("refresh_brazos_annual").operation
        self.assertEqual(operation.warnings, warnings)
        self.assert_printed_once(warnings)
        good = {
            "living_area": 1800,
            "year_built": 1980,
            "state_class": "A1",
            "class_code": "RV3",
        }
        self.assertEqual(self.values(), good | changed)
        self.assertEqual(self.values(OTHER_ID), good)
        self.assertFalse(PropertyAccount.objects.filter(latitude=None).exists())

    def assert_ignored(self, column: str, value: object, **stored: object) -> None:
        self.stage((SUBJECT, {column: value}), (OTHER, {}))
        self.assert_loaded([ONE_IGNORED], **stored)

    def assert_stored(self, column: str, value: object, **stored: object) -> None:
        self.stage((SUBJECT, {column: value}), (OTHER, {}))
        self.assert_loaded([], **stored)

    # ---------------------------------------------------------------- living area

    def test_a_living_area_that_is_too_large_is_ignored(self):
        self.assert_ignored("living_are", 1e9, living_area=None)

    def test_a_living_area_below_zero_is_ignored(self):
        self.assert_ignored("living_are", -50.0, living_area=None)

    def test_an_infinite_living_area_is_ignored(self):
        self.assert_ignored("living_are", float("inf"), living_area=None)

    def test_a_living_area_that_rounds_to_too_much_is_ignored(self):
        self.assert_ignored("living_are", "99999999.995", living_area=None)

    def test_a_living_area_of_minus_infinity_as_text_is_ignored(self):
        self.assert_ignored("living_are", "-inf", living_area=None)

    def test_a_living_area_that_is_a_word_is_ignored(self):
        self.assert_ignored("living_are", "many", living_area=None)

    def test_a_living_area_with_too_many_decimals_for_the_database_is_ignored(self):
        self.assert_ignored("living_are", "1E-16384", living_area=None)

    def test_a_living_area_of_null_is_blank(self):
        self.assert_stored("living_are", "NULL", living_area=None)

    def test_a_living_area_of_zero_is_stored(self):
        self.assert_stored("living_are", 0.0, living_area=0)

    def test_the_largest_living_area_is_stored(self):
        self.assert_stored("living_are", 99999999.99, living_area=Decimal("99999999.99"))

    def test_a_living_area_with_an_exponent_as_text_is_stored(self):
        self.assert_stored("living_are", "1E3", living_area=1000)

    # ---------------------------------------------------------------- year built

    def test_a_year_built_just_too_large_is_ignored(self):
        self.assert_ignored("yr_built", 2147483648, year_built=1998)

    def test_a_year_built_far_too_large_is_ignored(self):
        self.assert_ignored("yr_built", 3e9, year_built=1998)

    def test_a_year_built_below_zero_is_ignored(self):
        self.assert_ignored("yr_built", -998, year_built=1998)

    def test_an_infinite_year_built_is_ignored(self):
        self.assert_ignored("yr_built", float("inf"), year_built=1998)

    def test_an_infinite_year_built_as_text_is_ignored(self):
        self.assert_ignored("yr_built", "inf", year_built=1998)

    def test_a_year_built_with_an_exponent_as_text_is_ignored(self):
        self.assert_ignored("yr_built", "1E3", year_built=1998)

    def test_a_year_built_with_decimals_as_text_is_ignored(self):
        self.assert_ignored("yr_built", "1990.5", year_built=1998)

    def test_the_largest_year_built_is_stored(self):
        self.assert_stored("yr_built", 2147483647, year_built=2147483647)

    def test_a_year_built_of_null_is_blank(self):
        self.assert_stored("yr_built", "NULL", year_built=1998)

    def test_two_unusable_years_leave_the_year_built_empty(self):
        self.stage((SUBJECT, {"yr_built": -1, "yr_blt": 3e9}), (OTHER, {}))
        self.assert_loaded([ONE_IGNORED], year_built=None)

    def test_an_unusable_effective_year_does_not_stand_in_for_year_zero(self):
        self.stage((SUBJECT, {"yr_built": 0, "yr_blt": -1}), (OTHER, {}))
        self.assert_loaded([ONE_IGNORED], year_built=None)

    def test_an_unusable_effective_year_beside_a_good_year_built_is_not_named(self):
        self.assert_stored("yr_blt", -1)

    # ---------------------------------------------------------------- codes

    def test_codes_longer_than_their_columns_are_ignored(self):
        self.stage((SUBJECT, {"state_cd": "A" * 11, "class_cd": "R" * 17}), (OTHER, {}))
        self.assert_loaded([ONE_IGNORED], state_class="", class_code="")

    def test_one_code_longer_than_its_column_is_ignored(self):
        for column, length in (("state_cd", 11), ("class_cd", 17)):
            with self.subTest(column):
                self.stage((SUBJECT, {column: "A" * length}), (OTHER, {}))
                self.assertEqual(self.dry_run(), [ONE_IGNORED])

    def test_codes_as_long_as_their_columns_are_stored(self):
        self.stage((SUBJECT, {"state_cd": "A" * 10, "class_cd": "R" * 16}), (OTHER, {}))
        self.assert_loaded([], state_class="A" * 10, class_code="R" * 16)

    # ---------------------------------------------------------------- which rows, and the warning

    def test_the_warning_comes_after_the_other_two_about_the_layer(self):
        split = 10077
        self.stage(
            (OTHER, {"yr_built": -998}),
            (split, {}),
            (0, {"living_are": -50.0}),
            (SUBJECT, {"living_are": 1e9}),
            (split, {}),
        )
        expected = [
            "BCAD's parcel layer has several parcels for 1 property, which gets no coordinates: "
            "000000010077.",
            "Skipped 1 parcel of BCAD's parcel layer whose PROP_ID is 0.",
            TWO_IGNORED,
        ]

        self.assertEqual(self.dry_run(), expected)
        operation = self.publish("refresh_brazos_annual").operation

        self.assertEqual(operation.warnings, expected)
        self.assert_printed_once(expected)
        self.assertEqual(
            operation.evidence["inspection"]["gis"],
            {"source_records": 5, "usable_coordinate_records": 2, "invalid_coordinate_records": 0},
        )
        self.assertContains(
            self.client.get(reverse("admin:data_importoperation_change", args=[operation.pk])),
            escape(TWO_IGNORED),
        )

    def test_only_the_last_row_of_a_property_counts(self):
        split = (
            "BCAD's parcel layer has several parcels for 1 property, which gets no coordinates: "
            f"{PROP_ID}."
        )
        good, bad = (SUBJECT, {}), (SUBJECT, {"living_are": -50.0})
        for rows, warnings, living_area in (
            ((bad, good), [split], 1800),
            ((good, bad), [split, ONE_IGNORED], None),
        ):
            with self.subTest(warnings):
                self.stage(*rows, (OTHER, {}))
                self.assertEqual(self.dry_run(), warnings)
                operation = self.publish("refresh_brazos_annual").operation
                self.assertEqual(operation.warnings, warnings)
                self.assertEqual(self.values()["living_area"], living_area)

    def test_a_property_that_the_certified_export_lacks_is_named(self):
        self.stage((SUBJECT, {}), (OTHER, {"living_are": -50.0}), certified=1)
        expected = [f"{IGNORED}1 property of BCAD's parcel layer: {OTHER_ID}."]

        self.assertEqual(self.dry_run(), expected)
        candidate = self.publish("refresh_brazos_annual")

        self.assertEqual(candidate.operation.warnings, expected)
        self.assertEqual(candidate.evidence["gis"], {"matched": 1, "unmatched": 1})
        self.assertFalse(PropertyAccount.objects.filter(prop_id=OTHER_ID).exists())

    def test_a_long_list_names_the_first_hundred_and_counts_the_rest(self):
        self.stage(*((prop_id, {"living_are": -50.0}) for prop_id in range(102, 0, -1)))

        (warning,) = self.dry_run()

        self.assertTrue(
            warning.startswith(
                f"{IGNORED}102 properties of BCAD's parcel layer: 000000000001, 000000000002, "
            )
        )
        self.assertTrue(warning.endswith(", 000000000100 and 2 more."), warning)

    # ---------------------------------------------------------------- the other commands

    def test_a_gis_recovery_gives_the_warning_with_and_without_a_dry_run(self):
        self.stage((SUBJECT, {"living_are": 1e9}), (OTHER, {}))
        self.publish("load_brazos_cad")

        self.assertEqual(self.dry_run("load_brazos_gis"), [ONE_IGNORED])
        self.assertIsNone(self.values()["year_built"])
        operation = self.publish("load_brazos_gis").operation

        self.assertEqual(operation.warnings, [ONE_IGNORED])
        self.assert_printed_once([ONE_IGNORED])
        self.assertEqual(
            self.values(),
            {"living_area": None, "year_built": 1980, "state_class": "A1", "class_code": "RV3"},
        )

    def test_a_recovery_of_the_import_stores_the_warning_again(self):
        self.stage((SUBJECT, {"living_are": 1e9}), (OTHER, {}))
        candidate = self.publish("refresh_brazos_annual")
        user = get_user_model().objects.create_superuser("operator", password="test")

        recovery = recover(
            candidate, user=user, reason="Restore", binding=replay_binding(candidate)
        )

        self.assertNotEqual(recovery.pk, candidate.operation_id)
        self.assertEqual((recovery.errors, recovery.warnings), ([], [ONE_IGNORED]))

    def test_a_coordinate_enrichment_ignores_the_building_values(self):
        self.stage((SUBJECT, {"living_are": 1e9}), (OTHER, {}))
        self.publish("load_brazos_cad")
        self.gis_archive.rename(self.downloads / f"bcad_gis_{YEAR - 1}.zip")

        self.run_command(
            "enrich_brazos_coordinates",
            *("--year", str(YEAR), "--source-year", str(YEAR - 1)),
            *("--apply", "--minimum-match-rate", "1"),
        )

        self.assertEqual(self.latest_operation().warnings, [])
        self.assertNotIn("Ignored a living area", self.output.getvalue())
        self.assertEqual(PropertyAccount.objects.filter(coordinate_source_year=YEAR - 1).count(), 2)
