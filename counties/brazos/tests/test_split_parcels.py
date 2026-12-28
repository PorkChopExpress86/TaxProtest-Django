"""BCAD's parcel layer when a property has several parcels, or a parcel has no property (#500).

The 2026 layer has 29 properties with more than one parcel row, and 98 rows with ``PROP_ID`` 0.
"""

from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path

from django.core.management import CommandError
from django.urls import reverse

from counties.brazos.models import PropertyAccount
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.test_bcad_archives import PROP_ID, YEAR, BcadArchiveTestCase
from counties.brazos.tests.test_property_coverage import write_pacs
from counties.common.models import ImportOperation

OTHER_ID = "000000010055"
SPLIT_WARNING = (
    "BCAD's parcel layer has several parcels for 1 property, which gets no coordinates: "
    f"{PROP_ID}."
)
UNOWNED_WARNING = "Skipped 2 parcels of BCAD's parcel layer whose PROP_ID is 0."
ONE_UNOWNED_WARNING = "Skipped 1 parcel of BCAD's parcel layer whose PROP_ID is 0."
UNUSABLE_ID = "Invalid canonical GIS property key."


class SplitParcelTests(BcadArchiveTestCase):
    def stage(self, prop_ids: list[object]) -> None:
        """Put archives on disk: two certified properties, and one parcel row per ``prop_ids``."""
        import geopandas as gpd
        from shapely.geometry import Point

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_pacs(root, [PROP_ID, OTHER_ID])
            with zipfile.ZipFile(self.downloads / certified_archive_name(YEAR), "w") as archive:
                for source in (root / "extracted" / str(YEAR)).iterdir():
                    archive.write(source, source.name)
            layer = root / "layer"
            layer.mkdir()
            gpd.GeoDataFrame(
                {
                    "PROP_ID": prop_ids,
                    "living_are": [1800.0] * len(prop_ids),
                    "class_cd": ["RV3"] * len(prop_ids),
                },
                geometry=[Point(3556000 + i * 5000, 10120000) for i in range(len(prop_ids))],
                crs="EPSG:2277",
            ).to_file(layer / "Parcels.shp")
            with zipfile.ZipFile(self.gis_archive, "w") as archive:
                for source in layer.iterdir():
                    archive.write(source, source.name)

    def latest_operation(self) -> ImportOperation:
        return ImportOperation.objects.filter(county="brazos").latest("started_at")

    def dry_run(self) -> ImportOperation:
        self.run_command("refresh_brazos_annual", "--year", str(YEAR), "--dry-run")
        return self.latest_operation()

    def assert_refused_after_a_good_layer(self, *prop_ids: str) -> None:
        """A dry run and an import refuse the text ids, and what a good layer published stays."""
        self.stage([10055, 10013])
        self.publish("refresh_brazos_annual")
        published = list(PropertyAccount.objects.order_by("pk").values())
        self.stage(list(prop_ids))

        for flags in (("--dry-run",), ()):
            with self.subTest(flags=flags):
                with self.assertRaisesMessage(CommandError, UNUSABLE_ID):
                    self.run_command("refresh_brazos_annual", "--year", str(YEAR), *flags)
                operation = self.latest_operation()
                self.assertEqual(operation.status, "failed")
                self.assertIn(UNUSABLE_ID, str(operation.errors))
                self.assertEqual(operation.warnings, [])
        self.assertEqual(list(PropertyAccount.objects.order_by("pk").values()), published)

    def assert_only_the_split_property_lacks_coordinates(self) -> None:
        split = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        self.assertEqual((split.latitude, split.longitude), (None, None))
        self.assertEqual((split.coordinate_source, split.coordinate_source_year), ("", None))
        # Its parcels differ only in place, so its other facts still load.
        self.assertEqual((split.living_area, split.class_code), (1800, "RV3"))
        other = PropertyAccount.objects.get(prop_id=OTHER_ID, tax_year=YEAR)
        self.assertIsNotNone(other.latitude)
        self.assertEqual(other.coordinate_source_year, YEAR)

    def test_a_refresh_publishes_a_split_property_without_coordinates_and_names_it(self):
        self.stage([10013, 10055, 10013, 0, 0])

        operation = self.publish("refresh_brazos_annual").operation

        self.assert_only_the_split_property_lacks_coordinates()
        self.assertEqual(operation.warnings, [SPLIT_WARNING, UNOWNED_WARNING])
        self.assertEqual(
            operation.evidence["inspection"]["gis"],
            {"source_records": 5, "usable_coordinate_records": 1, "invalid_coordinate_records": 0},
        )
        self.assertContains(
            self.client.get(reverse("admin:data_importoperation_change", args=[operation.pk])),
            PROP_ID,
        )

    def test_a_dry_run_stores_and_prints_the_same_warnings(self):
        self.stage([10013, 10055, 10013, 0, 0])

        self.run_command("refresh_brazos_annual", "--year", str(YEAR), "--dry-run")

        self.assertEqual(self.latest_operation().warnings, [SPLIT_WARNING, UNOWNED_WARNING])
        for warning in (SPLIT_WARNING, UNOWNED_WARNING):
            self.assertEqual(self.output.getvalue().count(warning), 1)

    def test_gis_recovery_clears_the_coordinates_an_earlier_layer_gave_a_split_property(self):
        self.stage([10013, 10055, 10013])
        self.publish("load_brazos_cad")
        # As enrich_brazos_coordinates leaves them after it applied an earlier year's layer.
        PropertyAccount.objects.update(
            latitude=30,
            longitude=-96,
            coordinate_source="bcad-certified-gis",
            coordinate_source_year=YEAR - 1,
        )

        self.publish("load_brazos_gis")

        self.assert_only_the_split_property_lacks_coordinates()

    def test_a_long_list_names_the_first_hundred_and_counts_the_rest(self):
        repeated = list(range(1, 103))
        self.stage([10055, *repeated, *repeated])

        self.run_command("refresh_brazos_annual", "--year", str(YEAR), "--dry-run")

        (warning,) = self.latest_operation().warnings
        self.assertIn("several parcels for 102 properties, which get no coordinates: ", warning)
        self.assertIn("000000000100 and 2 more.", warning)
        self.assertNotIn("000000000101", warning)

    def test_a_layer_without_one_placed_property_is_refused(self):
        self.stage([10013, 10013, 0])

        with self.assertRaisesMessage(CommandError, "no usable parcel coordinates"):
            self.run_command("refresh_brazos_annual", "--year", str(YEAR), "--dry-run")

    def test_any_other_unusable_id_still_refuses_the_layer(self):
        for bad in (-5, 10013.5, 10**12, None):
            with self.subTest(bad):
                self.stage([10055, bad])
                with self.assertRaisesMessage(CommandError, "Invalid canonical GIS property key."):
                    self.run_command("refresh_brazos_annual", "--year", str(YEAR), "--dry-run")

    def test_a_layer_whose_only_id_is_unusable_is_refused_for_its_coordinates(self):
        self.stage([-5])

        with self.assertRaisesMessage(CommandError, "no usable parcel coordinates"):
            self.dry_run()

    def test_an_id_with_a_decimal_point_in_text_is_refused(self):
        self.assert_refused_after_a_good_layer("10055", "10013.0")

    def test_an_id_with_an_exponent_in_text_is_refused(self):
        self.assert_refused_after_a_good_layer("10055", "1.0013E4")

    def test_zero_with_a_decimal_point_in_text_is_refused(self):
        self.assert_refused_after_a_good_layer("10055", "0.0")

    def test_a_property_written_in_two_forms_is_refused(self):
        self.assert_refused_after_a_good_layer("10055", "10013", "10013.0")

    def test_ids_as_text_digits_or_decimal_numbers_are_accepted(self):
        # (ids, usable coordinates, warnings); BCAD's own column holds whole numbers.
        for prop_ids, usable, warnings in (
            (["10055", "10013"], 2, []),
            (["10055", "0"], 1, [ONE_UNOWNED_WARNING]),
            ([10055.0, 10013.0, 0.0], 2, [ONE_UNOWNED_WARNING]),
        ):
            with self.subTest(prop_ids):
                self.stage(prop_ids)
                operation = self.dry_run()
                self.assertEqual(operation.status, "completed")
                self.assertEqual(operation.warnings, warnings)
                self.assertEqual(
                    operation.evidence["gis"],
                    {
                        "source_records": len(prop_ids),
                        "usable_coordinate_records": usable,
                        "invalid_coordinate_records": 0,
                    },
                )
