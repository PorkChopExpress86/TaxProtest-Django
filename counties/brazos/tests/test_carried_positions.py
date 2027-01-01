"""An import with parcel data keeps the homes that were placed by their address (#636).

The certified roll of these tests has each home's address, residential building and living area, so
an import has them again. BCAD's parcel layer leaves out the homes that are placed.
"""

from __future__ import annotations

import re
import tempfile
import zipfile
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.brazos.benchmark import write_complete_pacs_export
from counties.brazos.models import PropertyAccount
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.fake_address_points import FakeAddressPoints, feature
from counties.brazos.tests.test_older_coordinates import OLDER_YEAR, YEAR, LayerTestCase
from counties.common.candidate_lifecycle import recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate

NEXT_YEAR = YEAR + 1
REFRESH = "refresh_brazos_annual"
IN_LAYER = list(range(20001, 20011))
PRINTED = "Positions kept from the published data: "


@dataclass(frozen=True)
class Home:
    prop_id: int = 10088
    number: str = "12"
    street: str = "HERON"
    city: str = "BRYAN"
    postal_code: str = "77801"
    #: The type of its improvement, and the living area in the certified export.
    improvement_type: str = "R"
    area: str = "1500"

    @property
    def key(self) -> str:
        return f"{self.prop_id:012d}"

    def columns(self, filename: str) -> dict[int, str]:
        """What the home's row of one file of the roll holds, by its first character."""
        return {
            "APPRAISAL_INFO.TXT": {
                608: "Candidate owner",
                1049: self.street,
                1099: "ST",
                1109: self.city,
                1139: self.postal_code,
                4459: self.number,
            },
            "APPRAISAL_LAND_DETAIL.TXT": {69: "00000000002500"},
            "APPRAISAL_IMPROVEMENT_INFO.TXT": {28: self.improvement_type},
            "APPRAISAL_IMPROVEMENT_DETAIL.TXT": {50: "MAIN AREA", 93: self.area},
        }.get(filename, {})


HOME = Home()
OTHERS = tuple(Home(prop_id, number=str(prop_id)) for prop_id in IN_LAYER)


class CarriedPositionTestCase(LayerTestCase):
    def stage_roll(self, *homes: Home, year: int = YEAR) -> None:
        """Put the certified roll of ``year`` on disk, with ``homes`` and those in the layer."""
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.downloads / certified_archive_name(year), "w") as archive,
        ):
            write_complete_pacs_export(Path(tmp), year)
            for source in (Path(tmp) / "extracted" / str(year)).iterdir():
                blank = source.read_text().rstrip("\n")
                rows = []
                for home in (*OTHERS, *homes):
                    row = home.key + blank[12:]
                    for start, text in home.columns(source.name).items():
                        row = row[:start] + text + row[start + len(text) :]
                    rows.append(row)
                archive.writestr(source.name, "\n".join(rows) + "\n")

    def import_candidate(self, year: int = YEAR, command: str = REFRESH) -> ImportCandidate:
        """Run an import, which can publish by itself. One held for review stays held."""
        self.run_command(command, "--year", str(year))
        return ImportCandidate.objects.filter(county="brazos").latest("created_at")

    def place(self, *homes: Home) -> None:
        points = [
            feature(home.number, home.street, "ST", y=30.7, x=-96.4, date_acq=f"{OLDER_YEAR}-04-08")
            for home in homes
        ]
        with FakeAddressPoints(*points).online():
            call_command(
                "enrich_brazos_address_points",
                *("--year", str(YEAR), "--apply", "--minimum-match-rate", "1"),
                stdout=self.output,
            )

    def publish_placed(self, *homes: Home) -> None:
        """Publish a full dataset of 2026, and place ``homes``, which its parcel layer lacks."""
        self.stage_roll(*homes)
        self.stage_layer(YEAR, IN_LAYER)
        self.publish(REFRESH)
        self.place(*homes)
        for home in homes:
            self.assertEqual(self.location(home.prop_id), self.PLACED)

    #: The position, its source and its source year, which is not the year of the roll.
    PLACED = (Decimal("30.7"), Decimal("-96.4"), "brazos-911-address-point", OLDER_YEAR)
    NOT_PLACED = (None, None, "", None)

    def area(self, home: Home, tax_year: int = YEAR) -> Decimal | None:
        return PropertyAccount.objects.get(prop_id=home.key, tax_year=tax_year).living_area

    def assert_counts(self, candidate: ImportCandidate, **counts: int) -> None:
        """The candidate has these counts, and 0 for every other."""
        carried = candidate.evidence["carried_positions"]
        self.assertEqual({name: n for name, n in carried.items() if n}, counts)
        self.assertEqual(sum(carried.values()), 2 * carried["placed"])


class CarriedPositionTests(CarriedPositionTestCase):
    def test_the_next_import_keeps_the_home_and_publishes_without_a_review(self):
        self.publish_placed(HOME)
        for source in ("brazos-911-address-point", "us-census-geocoder"):
            with self.subTest(source):
                PropertyAccount.objects.filter(prop_id=HOME.key).update(coordinate_source=source)

                candidate = self.import_candidate()

                self.assertEqual(candidate.state, "published")
                self.assertEqual(
                    self.location(HOME.prop_id), (*self.PLACED[:2], source, OLDER_YEAR)
                )
                self.assertEqual(self.area(HOME), 1500)
                comparable = candidate.evidence["coverage"]["outcomes"]["comparable"]
                self.assertEqual(comparable["lost_identities"], [])
                self.assert_counts(candidate, placed=1, carried=1)

    def test_the_next_tax_year_keeps_the_source_year_and_takes_the_new_area(self):
        self.publish_placed(HOME)
        self.stage_roll(replace(HOME, area="1720"), year=NEXT_YEAR)
        self.stage_layer(NEXT_YEAR, IN_LAYER)

        candidate = self.import_candidate(NEXT_YEAR)

        self.assertEqual(candidate.state, "published")
        self.assertEqual(self.location(HOME.prop_id, NEXT_YEAR), self.PLACED)
        self.assertEqual(self.area(HOME, NEXT_YEAR), 1720)
        self.assert_counts(candidate, placed=1, carried=1)

    def test_a_home_without_an_area_in_the_new_export_does_not_keep_the_old_one(self):
        self.publish_placed(HOME)
        self.stage_roll(replace(HOME, area=""))

        self.publish(REFRESH)

        self.assertEqual(self.location(HOME.prop_id), self.PLACED)
        self.assertIsNone(self.area(HOME))

    def test_a_changed_address_is_not_carried(self):
        for change in ({"number": "14"}, {"city": "KURTEN"}, {"postal_code": "77802"}):
            with self.subTest(change):
                self.publish_placed(HOME)
                self.stage_roll(replace(HOME, **change))

                candidate = self.publish(REFRESH)

                self.assertEqual(self.location(HOME.prop_id), self.NOT_PLACED)
                self.assert_counts(candidate, placed=1, address_changed=1)

    def test_a_parcel_of_the_new_layer_wins(self):
        self.publish_placed(HOME)
        self.stage_layer(YEAR, [*IN_LAYER, HOME.prop_id], living_are=1800.0)

        candidate = self.import_candidate()

        self.assertEqual(self.location(HOME.prop_id)[2:], ("bcad-certified-gis", YEAR))
        self.assertNotEqual(self.location(HOME.prop_id)[0], self.PLACED[0])
        self.assertEqual(self.area(HOME), 1800)
        self.assert_counts(candidate, placed=1, in_parcel_layer=1)

    def test_a_home_with_several_parcels_keeps_its_position(self):
        self.publish_placed(HOME)
        self.stage_layer(YEAR, [*IN_LAYER, HOME.prop_id, HOME.prop_id], living_are=1800.0)

        candidate = self.import_candidate()

        self.assertEqual(self.location(HOME.prop_id), self.PLACED)
        self.assertEqual(self.area(HOME), 1800)
        self.assert_counts(candidate, placed=1, carried=1)

    def test_each_home_counts_under_the_first_reason_that_applies(self):
        kept, moved, shop, gone, parcel, large = homes = tuple(
            Home(10101 + i, number=str(i + 1)) for i in range(6)
        )
        self.publish_placed(*homes)
        self.stage_roll(
            kept,
            replace(moved, street="EGRET", area="999999999"),
            replace(shop, street="EGRET", improvement_type="C"),
            replace(parcel, street="EGRET"),
            replace(large, area="999999999"),
        )
        self.stage_layer(YEAR, [*IN_LAYER, parcel.prop_id, shop.prop_id])

        candidate = self.publish(REFRESH)

        self.assert_counts(
            candidate,
            placed=6,
            carried=1,
            not_in_roll=1,
            no_residential_improvement=1,
            in_parcel_layer=1,
            address_changed=1,
            living_area_too_large=1,
        )
        for home in (moved, large):
            self.assertEqual(self.location(home.prop_id), self.NOT_PLACED)
        self.assertFalse(PropertyAccount.objects.filter(prop_id=gone.key).exists())
        page = self.client.get(
            reverse("admin:data_importcandidate_review", args=[candidate.pk])
        ).content.decode()
        self.assertIn("carried_positions", page)
        self.assertIn("no_residential_improvement", page)

    def test_a_home_that_is_no_longer_residential_is_not_carried(self):
        self.publish_placed(HOME)
        self.stage_roll(replace(HOME, improvement_type="C"))

        candidate = self.publish(REFRESH)

        self.assertEqual(self.location(HOME.prop_id), self.NOT_PLACED)
        self.assert_counts(candidate, placed=1, no_residential_improvement=1)

    def test_a_residential_improvement_of_an_earlier_tax_year_does_not_count(self):
        self.publish_placed(HOME)
        self.stage_roll(replace(HOME, improvement_type="C"), year=NEXT_YEAR)
        self.stage_layer(NEXT_YEAR, IN_LAYER)

        candidate = self.import_candidate(NEXT_YEAR)

        self.assert_counts(candidate, placed=1, no_residential_improvement=1)

    def test_the_loaded_rows_are_counted_before_they_are_searched(self):
        """Without this the first import of a tax year takes minutes longer."""
        self.publish_placed(HOME)
        with CaptureQueriesContext(connection) as captured:
            self.import_candidate()

        statements = [query["sql"] for query in captured]
        # The first query that looks for the improvements of each placed home.
        search = next(
            i
            for i, sql in enumerate(statements)
            if sql.startswith("SELECT") and "EXISTS" in sql and "\"improvement_type\" = 'R'" in sql
        )
        for table in ("propertyaccount", "propertyimprovement", "propertyimprovementdetail"):
            with self.subTest(table):
                counted = statements.index(f'ANALYZE "brazos_cad_{table}"')
                self.assertLess(counted, search)
                # The captured statements lack a COPY, which follows the DELETE of the year's rows.
                loaded = max(
                    i
                    for i, sql in enumerate(statements[:search])
                    if sql.strip().startswith(("DELETE", "UPDATE"))
                    and re.search(rf"\bbrazos_cad_{table}\b", sql)
                )
                self.assertLess(loaded, counted)

    def test_a_row_of_an_earlier_tax_year_is_no_source(self):
        self.publish_placed(HOME)
        self.stage_roll(replace(HOME, street="EGRET"), year=NEXT_YEAR)
        self.stage_layer(NEXT_YEAR, IN_LAYER)
        self.publish_year(NEXT_YEAR)
        self.assertEqual(self.location(HOME.prop_id), self.PLACED)
        self.stage_roll(HOME, year=NEXT_YEAR)

        candidate = self.import_candidate(NEXT_YEAR)

        self.assertEqual(self.location(HOME.prop_id, NEXT_YEAR), self.NOT_PLACED)
        self.assert_counts(candidate)

    def publish_year(self, year: int) -> None:
        candidate = self.import_candidate(year)
        if candidate.state == "awaiting_review":
            self._approve_and_apply(candidate)
            candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")

    def test_an_import_without_parcel_data_carries_nothing(self):
        self.publish_placed(HOME)

        candidate = self.publish("load_brazos_cad")

        self.assertFalse(PropertyAccount.objects.exclude(latitude=None).exists())
        self.assertNotIn("carried_positions", candidate.evidence)

    def test_an_import_of_the_parcel_layer_alone_stores_no_counts(self):
        self.publish_enriched([10013])
        self.stage_layer(YEAR, [10013])

        candidate = self.publish("load_brazos_gis")

        self.assertNotIn("carried_positions", candidate.evidence)

    def test_the_position_of_an_older_parcel_layer_is_not_carried(self):
        self.stage_roll(HOME)
        self.publish("load_brazos_cad")
        self.enrich([HOME.prop_id, IN_LAYER[0]])
        self.stage_layer(YEAR, IN_LAYER)

        candidate = self.publish(REFRESH)

        self.assertEqual(self.location(HOME.prop_id), self.NOT_PLACED)
        self.assert_counts(candidate)

    def test_a_recovery_keeps_the_positions_that_are_published_then(self):
        self.stage_roll(HOME)
        self.stage_layer(YEAR, IN_LAYER)
        first = self.publish(REFRESH)
        self.stage_roll(replace(HOME, area="1720"))
        self.publish(REFRESH)
        self.place(HOME)
        first.refresh_from_db()
        user = get_user_model().objects.get(username="reviewer")

        recovery = recover(first, user=user, reason="Restore", binding=replay_binding(first))

        candidate = ImportCandidate.objects.get(operation=recovery)
        self.assert_counts(candidate, placed=1, carried=1)
        self._approve_and_apply(candidate)
        self.assertEqual(self.location(HOME.prop_id), self.PLACED)
        self.assertEqual(self.area(HOME), 1500)

    def test_the_refresh_prints_the_counts(self):
        self.stage_roll(HOME)
        self.stage_layer(YEAR, IN_LAYER)
        self.publish(REFRESH)
        self.assertNotIn(PRINTED, self.output.getvalue())
        self.place(HOME)

        self.assertEqual(self.import_candidate().state, "published")
        self.assertIn(
            f"{PRINTED}placed=1; carried=1; not_in_roll=0; no_residential_improvement=0; "
            "in_parcel_layer=0; address_changed=0; living_area_too_large=0\n",
            self.output.getvalue(),
        )

        self.stage_roll(replace(HOME, street="EGRET"))
        self.assertEqual(self.import_candidate().state, "awaiting_review")
        self.assertIn(f"{PRINTED}placed=1; carried=0; ", self.output.getvalue())

    def test_a_dry_run_counts_nothing(self):
        self.publish_placed(HOME)

        self.run_command(REFRESH, "--year", str(YEAR), "--dry-run")

        self.assertNotIn(PRINTED, self.output.getvalue())
        self.assertNotIn("carried_positions", self.latest_operation().evidence)

    def test_more_homes_need_no_more_queries(self):
        queries = []
        for count in (2, 40):
            homes = tuple(Home(30001 + i, number=str(i + 1)) for i in range(count))
            self.publish_placed(*homes)
            with CaptureQueriesContext(
                connection,
            ) as captured:
                candidate = self.import_candidate()
            self.assert_counts(candidate, placed=count, carried=count)
            queries.append(len(captured))
        self.assertEqual(*queries)
