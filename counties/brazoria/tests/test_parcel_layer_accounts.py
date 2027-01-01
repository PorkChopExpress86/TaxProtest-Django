"""What an import takes from BCAD's parcel layer into the stored accounts (#718)."""

from __future__ import annotations

import os
import random
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from io import StringIO

import geopandas as gpd
from django.core.management import call_command
from shapely.geometry import Point

from counties.brazoria.gis_coordinates import interpret_gis_coordinates
from counties.brazoria.models import PropertyAccount
from counties.brazoria.tests import test_state_codes as layers
from counties.brazoria.tests.helpers import PROP, YEAR
from counties.common.models import ImportCandidate

OTHER = layers.OTHER
FROM_LAYER, FROM_ELSEWHERE, UNTOUCHED = "000000010021", "000000010022", "000000010023"
NOT_IN_ROLL, SPLIT_NOT_IN_ROLL = "000000010031", "000000010032"
LAYER = "brazoria-cad-parcel"
ELSEWHERE = "another-source"
NO_POSITION = (None, None, "", None)

parcel = layers.parcel


def split(prop_id: str, **values: object) -> list[dict[str, object]]:
    """Two parcels of one property, more than 500 metres apart."""
    return [parcel(prop_id, **values), parcel(prop_id, latitude=29.19, **values)]


class ParcelLayerAccountTests(layers.ParcelLayerTestCase):
    """A recovery of the parcel layer starts from the published accounts, with what they hold."""

    def publish_roll(self, *prop_ids: str, layer: Iterable[dict[str, object]]) -> None:
        self.stage(*layer, certified=prop_ids)
        self.publish(command="load_brazoria_cad")

    def store(self, prop_id: str, **values: object) -> None:
        self.assertEqual(PropertyAccount.objects.filter(prop_id=prop_id).update(**values), 1)

    def store_position(self, prop_id: str, source: str) -> tuple:
        position = (Decimal("29.5000000"), Decimal("-95.5000000"), source, 2020)
        self.store(
            prop_id,
            latitude=position[0],
            longitude=position[1],
            coordinate_source=source,
            coordinate_source_year=position[3],
        )
        return position

    def position(self, prop_id: str) -> tuple:
        account = self.account(prop_id)
        return (
            account.latitude,
            account.longitude,
            account.coordinate_source,
            account.coordinate_source_year,
        )

    def load_layer(self) -> ImportCandidate:
        return self.publish(command="load_brazoria_gis")

    def test_a_property_that_the_layer_lacks_loses_only_a_position_of_a_parcel_layer(self):
        self.publish_roll(PROP, FROM_LAYER, FROM_ELSEWHERE, UNTOUCHED, layer=[parcel(PROP)])
        self.store_position(FROM_LAYER, LAYER)
        kept = self.store_position(FROM_ELSEWHERE, ELSEWHERE)
        self.store(FROM_LAYER, state_class="B2")

        self.load_layer()

        self.assertEqual(self.position(FROM_LAYER), NO_POSITION)
        self.assertEqual(self.position(FROM_ELSEWHERE), kept)
        self.assertEqual(self.position(UNTOUCHED), NO_POSITION)
        self.assertEqual(self.account(FROM_LAYER).state_class, "B2")
        self.assertEqual(self.account(FROM_LAYER).situs_state, "")
        self.assertEqual(self.position(PROP)[2], LAYER)

    def test_one_parcel_without_a_usable_point_takes_any_position_away(self):
        absent = [
            parcel(prop_id, "C3", shape=None, situs="7 LAYER RD")
            for prop_id in (FROM_LAYER, FROM_ELSEWHERE)
        ]
        self.publish_roll(PROP, FROM_LAYER, FROM_ELSEWHERE, layer=[parcel(PROP), *absent])
        for prop_id, source in ((FROM_LAYER, LAYER), (FROM_ELSEWHERE, ELSEWHERE)):
            self.store_position(prop_id, source)
            self.store(prop_id, situs_address="")

        self.load_layer()

        for prop_id in (FROM_LAYER, FROM_ELSEWHERE):
            with self.subTest(prop_id):
                self.assertEqual(self.position(prop_id), NO_POSITION)
                account = self.account(prop_id)
                self.assertEqual(
                    (account.situs_address, account.situs_state, account.state_class),
                    ("7 LAYER RD", "TX", "C3"),
                )

    def test_several_parcels_without_a_position_count_as_not_in_the_layer(self):
        self.publish_roll(
            PROP,
            FROM_LAYER,
            FROM_ELSEWHERE,
            layer=[parcel(PROP), *split(FROM_LAYER), *split(FROM_ELSEWHERE)],
        )
        self.store_position(FROM_LAYER, LAYER)
        kept = self.store_position(FROM_ELSEWHERE, ELSEWHERE)
        PropertyAccount.objects.update(situs_address="")

        self.load_layer()

        self.assertEqual(self.position(FROM_LAYER), NO_POSITION)
        self.assertEqual(self.position(FROM_ELSEWHERE), kept)
        for prop_id in (FROM_LAYER, FROM_ELSEWHERE):
            with self.subTest(prop_id):
                account = self.account(prop_id)
                self.assertEqual(
                    (account.situs_address, account.situs_state, account.state_class), ("", "", "")
                )

    def test_a_stored_address_stays_and_an_empty_one_takes_the_text_of_the_layer(self):
        cases = {
            "000000010041": ("5 STORED RD", "9 LAYER RD", "5 STORED RD"),
            "000000010042": ("", "9 LAYER RD", "9 LAYER RD"),
            "000000010043": ("", "  9 LAYER RD", "9 LAYER RD"),
            "000000010044": ("", "NULL", ""),
            "000000010045": ("", None, ""),
            "000000010046": (" ", "9 LAYER RD", " "),
            "000000010047": ("", "9\tA\\B \\N RD", "9\tA\\B \\N RD"),
            "000000010048": ("", "\\N", "\\N"),
            "000000010049": ("", "9 CAÑÓN RD", "9 CAÑÓN RD"),
        }
        self.publish_roll(
            *cases, layer=[parcel(prop_id, situs=case[1]) for prop_id, case in cases.items()]
        )
        for prop_id, (stored, _, _) in cases.items():
            self.store(prop_id, situs_address=stored)

        self.load_layer()

        for prop_id, (stored, offered, expected) in cases.items():
            with self.subTest(stored=stored, offered=offered):
                self.assertEqual(self.account(prop_id).situs_address, expected)

    def test_only_a_state_class_of_the_layer_replaces_a_stored_one(self):
        cases = {
            PROP: ("B2", "A1", "A1"),
            OTHER: ("B2", None, "B2"),
            UNTOUCHED: ("B2", layers.TOO_LONG, "B2"),
        }
        self.publish_roll(*cases, layer=[parcel(key, case[1]) for key, case in cases.items()])
        PropertyAccount.objects.update(state_class="B2")

        self.load_layer()

        for prop_id, (stored, offered, expected) in cases.items():
            with self.subTest(stored=stored, offered=offered):
                self.assertEqual(self.account(prop_id).state_class, expected)

    def test_a_placed_property_with_several_parcels_takes_only_its_position(self):
        near = [
            parcel(PROP, "A1", situs="9 LAYER RD"),
            parcel(PROP, "A1", situs="9 LAYER RD", latitude=29.171),
        ]
        self.publish_roll(PROP, OTHER, layer=[*near, parcel(OTHER)])
        self.store_position(PROP, ELSEWHERE)
        self.store(PROP, situs_address="", state_class="B2")

        self.load_layer()

        account = self.account()
        self.assertEqual(self.position(PROP)[2], LAYER)
        self.assertNotEqual(account.latitude, Decimal("29.5000000"))
        self.assertEqual(
            (account.situs_address, account.situs_state, account.state_class), ("", "TX", "B2")
        )

    def test_accounts_of_another_tax_year_and_other_columns_are_not_touched(self):
        self.publish_roll(PROP, OTHER, layer=[parcel(PROP)])
        for prop_id in (PROP, OTHER):
            earlier = self.account(prop_id)
            earlier.pk = None
            earlier.tax_year = YEAR - 1
            earlier.latitude, earlier.longitude = Decimal("29.5"), Decimal("-95.5")
            earlier.coordinate_source, earlier.coordinate_source_year = LAYER, YEAR - 1
            earlier.save()
        taken = {
            "situs_state",
            "state_class",
            "latitude",
            "longitude",
            "coordinate_source",
            "coordinate_source_year",
        }

        def stored() -> tuple[list[dict], list[dict]]:
            rows = list(PropertyAccount.objects.order_by("pk").values())
            this_year = [
                {name: value for name, value in row.items() if name not in taken}
                for row in rows
                if row["tax_year"] == YEAR
            ]
            return [row for row in rows if row["tax_year"] != YEAR], this_year

        before = stored()
        self.assertEqual([len(rows) for rows in before], [2, 2])

        self.load_layer()

        self.assertEqual(stored(), before)
        self.assertEqual(self.account().state_class, "A1")

    def test_a_position_is_stored_to_seven_decimals_rounded_half_up(self):
        shift = random.Random(718)
        places = {
            f"{number:012d}": (29.17 + shift.random() / 1000, -95.43 + shift.random() / 1000)
            for number in range(10051, 10063)
        }
        self.publish_roll(
            *places,
            layer=[
                parcel(prop_id, latitude=latitude, longitude=longitude)
                for prop_id, (latitude, longitude) in places.items()
            ],
        )
        candidate = self.load_layer()

        (shape,) = (
            item["path"] for item in candidate.sources if str(item["path"]).endswith(".shp")
        )
        exact = interpret_gis_coordinates(gpd.read_file(shape)).coordinates
        self.assertEqual(set(exact), set(places))
        unit = Decimal("0.0000001")
        rounded_away = 0
        for prop_id, position in exact.items():
            expected = tuple(value.quantize(unit, ROUND_HALF_UP) for value in position)
            rounded_away += sum(
                abs(value) > abs(given) for value, given in zip(expected, position, strict=True)
            )
            self.assertEqual(self.position(prop_id)[:2], expected)
        self.assertGreater(rounded_away, 0)

    def test_the_source_year_of_a_position_is_the_one_of_the_layer(self):
        self.stage(parcel(PROP), certified=(PROP,))
        dated = datetime(2024, 5, 6, 12, tzinfo=UTC).timestamp()
        os.utime(self.downloads / "brazoria_parcels_w_owner.zip", (dated, dated))

        candidate = self.publish()

        self.assertEqual(self.account().coordinate_source_year, 2024)
        self.assertEqual(candidate.evidence["gis"]["parcel_source_as_of"], "2024-05-06")

    def test_the_counts_and_the_printed_text(self):
        self.stage(
            *split(FROM_LAYER),
            *split(SPLIT_NOT_IN_ROLL),
            parcel(OTHER, shape=Point(0, 0).buffer(0.001)),
            parcel(NOT_IN_ROLL),
            parcel("0"),
            parcel(PROP),
            parcel(PROP, latitude=29.171),
            certified=(PROP, OTHER, FROM_LAYER, UNTOUCHED),
        )
        out = StringIO()

        call_command("refresh_brazoria_annual", "--year", str(YEAR), "--skip-download", stdout=out)

        gis = ImportCandidate.objects.get(county="brazoria").evidence["gis"]
        counts = {
            "matched": 2,
            "unmatched": 1,
            "source_records": 9,
            "usable_coordinate_records": 2,
            "invalid_coordinate_records": 1,
        }
        self.assertEqual(set(gis), {*counts, "parcel_source_as_of", "parcel_source_identity"})
        self.assertEqual({name: gis[name] for name in counts}, counts)
        self.assertIn(
            f"Parcel layer load complete for tax_year={YEAR}: 2 PropertyAccount rows updated, "
            "1 parcel features had no match.",
            out.getvalue(),
        )

    def test_the_evidence_lists_positions_in_the_order_of_the_accounts(self):
        """The order of the roll: not that of the layer, the numbers or the table's updates."""
        in_order = (FROM_ELSEWHERE, PROP, OTHER, FROM_LAYER)
        self.publish_roll(*in_order, layer=[parcel(prop_id) for prop_id in reversed(in_order)])
        self.store(PROP, state_class="B2")

        candidate = self.load_layer()

        layer_year = self.account().coordinate_source_year
        self.assertEqual(
            candidate.evidence["coordinate_provenance"],
            [
                {
                    "prop_id": prop_id,
                    "coordinate_source": LAYER,
                    "coordinate_source_year": layer_year,
                }
                for prop_id in in_order
            ],
        )
