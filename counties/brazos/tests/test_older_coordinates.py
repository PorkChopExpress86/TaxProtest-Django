"""What a GIS recovery does with coordinates of an earlier year's parcel layer (#546).

``enrich_brazos_coordinates`` gives a Partial snapshot the coordinates of an earlier year's layer.
The recovery then publishes the layer of the snapshot's own year, which can lack some properties.
``enrich_brazos_address_points`` gives some of these a position of its own, which stays (#583).
"""

from __future__ import annotations

import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path

from django.core.management import call_command
from django.urls import reverse
from django.utils.html import escape

from counties.brazos.models import PropertyAccount, PropertyImprovement
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.fake_address_points import FakeAddressPoints, feature
from counties.brazos.tests.test_bcad_archives import NEWER_LONGITUDE, YEAR, BcadArchiveTestCase
from counties.brazos.tests.test_property_coverage import write_pacs
from counties.common.models import ImportCandidate, ImportOperation

OLDER_YEAR = YEAR - 1
KEPT, MISSING, ALSO_MISSING = 10013, 10055, 10077
#: West to east, in feet: where each layer draws its first parcel.
OLDER_EAST, NEWER_EAST = 3556000, 3576000

ONE_CLEARED = (
    "Cleared the older coordinates of 1 property that BCAD's 2026 parcel layer does not have."
)
TWO_CLEARED = (
    "Cleared the older coordinates of 2 properties that BCAD's 2026 parcel layer does not have."
)
SPLIT = (
    "BCAD's parcel layer has several parcels for 1 property, which gets no coordinates: "
    "000000010055."
)


class LayerTestCase(BcadArchiveTestCase):
    def stage_certified(self, prop_ids: list[int], *, acreage: bool = False) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.downloads / certified_archive_name(YEAR), "w") as archive,
        ):
            write_pacs(Path(tmp), [f"{prop_id:012d}" for prop_id in prop_ids], acreage=acreage)
            for source in (Path(tmp) / "extracted" / str(YEAR)).iterdir():
                archive.write(source, source.name)

    def stage_layer(self, year: int, prop_ids: list[int], **columns: float) -> None:
        """Put the parcel layer of ``year`` on disk, with one parcel for each of ``prop_ids``.

        Each parcel has the same value in each of the other ``columns``.
        """
        import geopandas as gpd
        from shapely.geometry import Point

        east = OLDER_EAST if year == OLDER_YEAR else NEWER_EAST
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.downloads / f"bcad_gis_{year}.zip", "w") as archive,
        ):
            gpd.GeoDataFrame(
                {"PROP_ID": prop_ids, **columns},
                geometry=[Point(east + i * 5000, 10120000) for i in range(len(prop_ids))],
                crs="EPSG:2277",
            ).to_file(Path(tmp) / "Parcels.shp")
            for source in Path(tmp).iterdir():
                archive.write(source, source.name)

    def enrich(self, prop_ids: list[int]) -> None:
        self.stage_layer(OLDER_YEAR, prop_ids)
        self.run_command(
            "enrich_brazos_coordinates",
            *("--year", str(YEAR), "--source-year", str(OLDER_YEAR)),
            *("--apply", "--minimum-match-rate", "0.1"),
        )
        self.assertEqual(
            PropertyAccount.objects.filter(
                tax_year=YEAR, coordinate_source_year=OLDER_YEAR
            ).count(),
            len(prop_ids),
        )

    def publish_enriched(
        self, enriched: list[int], *, others: tuple[int, ...] = (), acreage: bool = False
    ) -> None:
        """Publish a Partial snapshot, then give ``enriched`` the older layer's coordinates."""
        self.stage_certified([*enriched, *others], acreage=acreage)
        self.publish("load_brazos_cad")
        self.enrich(enriched)

    def location(self, prop_id: int, tax_year: int = YEAR) -> tuple[object, ...]:
        return PropertyAccount.objects.values_list(
            "latitude", "longitude", "coordinate_source", "coordinate_source_year"
        ).get(prop_id=f"{prop_id:012d}", tax_year=tax_year)

    def latest_operation(self) -> ImportOperation:
        return ImportOperation.objects.filter(county="brazos").latest("started_at")


class OlderCoordinatesTests(LayerTestCase):
    def test_recovery_clears_only_the_property_that_the_new_layer_lacks(self):
        self.publish_enriched([KEPT, MISSING])
        self.stage_layer(YEAR, [KEPT])

        operation = self.publish("load_brazos_gis").operation

        self.assertEqual(self.location(MISSING), (None, None, "", None))
        latitude, longitude, source, source_year = self.location(KEPT)
        self.assertIsNotNone(latitude)
        self.assertEqual(round(float(longitude), 5), NEWER_LONGITUDE)
        self.assertEqual((source, source_year), ("bcad-certified-gis", YEAR))
        self.assertEqual(operation.warnings, [ONE_CLEARED])
        self.assertEqual(self.output.getvalue().count(ONE_CLEARED), 1)
        self.assertContains(
            self.client.get(reverse("admin:data_importoperation_change", args=[operation.pk])),
            escape(ONE_CLEARED),
        )

    def test_the_count_leaves_out_unplaced_properties_and_other_tax_years(self):
        never_placed = 10099
        self.publish_enriched([KEPT, MISSING, ALSO_MISSING], others=(never_placed,))
        PropertyAccount.objects.create(
            prop_id=f"{MISSING:012d}",
            tax_year=OLDER_YEAR,
            latitude=30,
            longitude=-96,
            coordinate_source="bcad-certified-gis",
            coordinate_source_year=OLDER_YEAR - 1,
        )
        other_year = self.location(MISSING, OLDER_YEAR)
        self.stage_layer(YEAR, [KEPT])

        operation = self.publish("load_brazos_gis").operation

        self.assertEqual(operation.warnings, [TWO_CLEARED])
        self.assertEqual(self.location(MISSING, OLDER_YEAR), other_year)

    def test_coordinates_without_a_year_or_already_of_the_layers_year_stay(self):
        # No import leaves either in a Partial snapshot, so the rows are written here.
        without_year, of_the_year = ALSO_MISSING, 10099
        self.publish_enriched([KEPT, MISSING], others=(without_year, of_the_year))
        for prop_id, source_year in ((without_year, None), (of_the_year, YEAR)):
            PropertyAccount.objects.filter(prop_id=f"{prop_id:012d}").update(
                latitude=30, longitude=-96, coordinate_source_year=source_year
            )
        before = [self.location(without_year), self.location(of_the_year)]
        self.stage_layer(YEAR, [KEPT])

        operation = self.publish("load_brazos_gis").operation

        self.assertEqual([self.location(without_year), self.location(of_the_year)], before)
        self.assertEqual(operation.warnings, [ONE_CLEARED])

    def test_a_layer_that_matches_no_enriched_property_is_blocked(self):
        enriched = list(range(10001, 10011))
        self.publish_enriched(enriched, acreage=True)
        self.stage_layer(YEAR, [99999])

        self.run_command("load_brazos_gis", "--year", str(YEAR))

        candidate = ImportCandidate.objects.filter(county="brazos").latest("created_at")
        self.assertEqual(candidate.state, "blocked")
        self.assertIn(
            "comparable: zero eligible records for a supported outcome",
            candidate.evidence["coverage"]["hard_failures"],
        )
        self.assertEqual(self.location(enriched[0])[3], OLDER_YEAR)

    def test_published_rows_keep_their_coordinates_while_the_candidate_waits(self):
        self.publish_enriched([KEPT, MISSING], acreage=True)
        before = [self.location(KEPT), self.location(MISSING)]
        self.stage_layer(YEAR, [KEPT])

        self.run_command("load_brazos_gis", "--year", str(YEAR))

        candidate = ImportCandidate.objects.filter(county="brazos").latest("created_at")
        self.assertEqual(candidate.state, "awaiting_review")
        self.assertEqual([self.location(KEPT), self.location(MISSING)], before)
        self.assertEqual(candidate.evidence["gis"], {"matched": 1, "unmatched": 0})

    def test_a_layer_with_every_enriched_property_gives_no_warning(self):
        self.publish_enriched([KEPT, MISSING])
        self.stage_layer(YEAR, [KEPT, MISSING])

        self.assertEqual(self.publish("load_brazos_gis").operation.warnings, [])

    def test_a_property_with_several_parcels_is_named_but_not_counted(self):
        self.publish_enriched([KEPT, MISSING])
        self.stage_layer(YEAR, [KEPT, MISSING, MISSING])

        self.assertEqual(self.publish("load_brazos_gis").operation.warnings, [SPLIT])

    def test_the_count_comes_after_the_warnings_about_the_layer(self):
        self.publish_enriched([KEPT, MISSING, ALSO_MISSING])
        self.stage_layer(YEAR, [KEPT, MISSING, MISSING])

        self.assertEqual(self.publish("load_brazos_gis").operation.warnings, [SPLIT, ONE_CLEARED])

    def test_a_refresh_after_an_enrichment_has_nothing_to_clear(self):
        self.publish_enriched([KEPT, MISSING])
        self.stage_layer(YEAR, [KEPT])

        operation = self.publish("refresh_brazos_annual").operation

        self.assertEqual(operation.warnings, [])
        self.assertEqual(self.location(MISSING), (None, None, "", None))

    def test_a_dry_run_clears_nothing_and_gives_no_warning(self):
        self.publish_enriched([KEPT, MISSING])
        before = [self.location(KEPT), self.location(MISSING)]
        self.stage_layer(YEAR, [KEPT])

        self.run_command("load_brazos_gis", "--year", str(YEAR), "--dry-run")

        self.assertEqual([self.location(KEPT), self.location(MISSING)], before)
        self.assertEqual(self.latest_operation().warnings, [])
        self.assertNotIn("Cleared the older", self.output.getvalue())


class AddressPointPositionTests(LayerTestCase):
    """What a parcel layer does with a position that came from the county's address points."""

    PLACED = 10088

    def publish_placed(self, *, point_year: int = YEAR) -> None:
        """Publish a Partial snapshot, and give one property the address point's position."""
        self.publish_enriched([KEPT, MISSING], others=(self.PLACED,))
        prop_id = f"{self.PLACED:012d}"
        PropertyAccount.objects.filter(prop_id=prop_id).update(situs_address="12 HERON ST")
        PropertyImprovement.objects.filter(prop_id=prop_id).delete()
        PropertyImprovement.objects.create(
            prop_id=prop_id, imp_id="1", tax_year=YEAR, improvement_type="R"
        )
        point = feature("12", "HERON", "ST", y=30.7, x=-96.4, date_acq=f"{point_year}-04-08")
        with FakeAddressPoints(point).online():
            call_command(
                "enrich_brazos_address_points",
                *("--year", str(YEAR), "--apply", "--minimum-match-rate", "1"),
                stdout=self.output,
            )
        self.point_position = (
            Decimal("30.7"),
            Decimal("-96.4"),
            "brazos-911-address-point",
            point_year,
        )
        self.assertEqual(self.location(self.PLACED), self.point_position)

    def test_position_of_a_property_that_the_layer_lacks_stays(self):
        for point_year in (YEAR, YEAR - 1):
            with self.subTest(point_year):
                self.publish_placed(point_year=point_year)
                self.stage_layer(YEAR, [KEPT])

                candidate = self.publish("load_brazos_gis")

                self.assertEqual(self.location(self.PLACED), self.point_position)
                self.assertEqual(self.location(MISSING), (None, None, "", None))
                self.assertEqual(candidate.operation.warnings, [ONE_CLEARED])
                self.assertCountEqual(
                    candidate.evidence["coordinate_provenance"],
                    [
                        {
                            "prop_id": f"{prop_id:012d}",
                            "coordinate_source": source,
                            "coordinate_source_year": year,
                        }
                        for prop_id, source, year in (
                            (KEPT, "bcad-certified-gis", YEAR),
                            (self.PLACED, "brazos-911-address-point", point_year),
                        )
                    ],
                )

    def test_position_that_the_geocoder_gave_stays_too(self):
        for source_year in (YEAR, YEAR - 1):
            with self.subTest(source_year):
                self.publish_placed(point_year=source_year)
                PropertyAccount.objects.filter(prop_id=f"{self.PLACED:012d}").update(
                    coordinate_source="us-census-geocoder"
                )
                geocoded = (*self.point_position[:2], "us-census-geocoder", source_year)
                self.stage_layer(YEAR, [KEPT])

                candidate = self.publish("load_brazos_gis")

                self.assertEqual(self.location(self.PLACED), geocoded)
                self.assertEqual(candidate.operation.warnings, [ONE_CLEARED])

    def test_position_of_a_property_with_several_parcels_stays(self):
        for point_year in (YEAR, YEAR - 1):
            with self.subTest(point_year):
                self.publish_placed(point_year=point_year)
                self.stage_layer(YEAR, [KEPT, MISSING, self.PLACED, self.PLACED])

                self.publish("load_brazos_gis")

                self.assertEqual(self.location(self.PLACED), self.point_position)

    def test_one_parcel_of_the_layer_replaces_the_position(self):
        self.publish_placed()
        self.stage_layer(YEAR, [KEPT, MISSING, self.PLACED])

        operation = self.publish("load_brazos_gis").operation

        latitude, _, *source = self.location(self.PLACED)
        self.assertNotEqual(latitude, self.point_position[0])
        self.assertEqual(source, ["bcad-certified-gis", YEAR])
        self.assertEqual(operation.warnings, [])
