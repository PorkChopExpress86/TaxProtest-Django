"""What an import takes from BCAD's parcel layer into the stored accounts (#719)."""

from __future__ import annotations

import random
import tempfile
import zipfile
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import geopandas as gpd
from shapely.geometry import Point

from counties.brazos.gis_coordinates import interpret_gis_coordinates
from counties.brazos.models import PropertyAccount
from counties.brazos.tests.test_older_coordinates import NEWER_EAST, YEAR, LayerTestCase
from counties.common.models import ImportCandidate

#: A property that the layer always has, with nothing wrong, so that the import can be published.
GOOD = 10013
FROM_LAYER, FROM_ELSEWHERE, UNTOUCHED, SPLIT = 10021, 10022, 10023, 10024
NOT_IN_ROLL = 10031
LAYER, ELSEWHERE = "bcad-certified-gis", "brazos-911-address-point"
NO_POSITION = (None, None, "", None)

ADDRESS_COLUMNS = ("situs_num", "situs_stre", "situs_st_1", "situs_st_2", "situs_unit")
BUILDING = {
    "living_are": "1800",
    "yr_built": "1980",
    "yr_blt": "1998",
    "state_cd": "A1",
    "class_cd": "RV3",
}
NO_BUILDING = dict.fromkeys(BUILDING, "")
#: What is stored of ``BUILDING``, and then of ``NO_BUILDING``.
BUILDING_STORED = (1800, 1980, "A1", "RV3")
NO_BUILDING_STORED = (None, None, "", "")

Parcel = dict[str, object]


def parcel(
    prop_id: int, *address: str, east: float = NEWER_EAST, shaped: bool = True, **columns: str
) -> Parcel:
    """One row of the layer. Its columns are text, so that a test can give any value."""
    parts = (*address, *[""] * (len(ADDRESS_COLUMNS) - len(address)))
    return {
        "PROP_ID": prop_id,
        **dict(zip(ADDRESS_COLUMNS, parts, strict=True)),
        **BUILDING,
        **columns,
        "geometry": Point(east, 10120000) if shaped else None,
    }


class ParcelLayerAccountTests(LayerTestCase):
    """A recovery of the parcel layer starts from the published accounts, with what they hold."""

    def publish_roll(self, *prop_ids: int) -> None:
        self.stage_certified(list(prop_ids))
        self.publish("load_brazos_cad")

    def load_layer(self, *parcels: Parcel) -> ImportCandidate:
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.gis_archive, "w") as archive,
        ):
            gpd.GeoDataFrame(list(parcels), geometry="geometry", crs="EPSG:2277").to_file(
                Path(tmp) / "Parcels.shp"
            )
            for source in Path(tmp).iterdir():
                archive.write(source, source.name)
        return self.publish("load_brazos_gis")

    def account(self, prop_id: int) -> PropertyAccount:
        return PropertyAccount.objects.get(prop_id=f"{prop_id:012d}", tax_year=YEAR)

    def store(self, prop_id: int, **values: object) -> None:
        accounts = PropertyAccount.objects.filter(prop_id=f"{prop_id:012d}", tax_year=YEAR)
        self.assertEqual(accounts.update(**values), 1)

    def store_position(self, prop_id: int, source: str) -> tuple[object, ...]:
        """Give the account a position of ``source`` that has the year of the layer."""
        self.store(
            prop_id,
            latitude=Decimal("30.5"),
            longitude=Decimal("-96.5"),
            coordinate_source=source,
            coordinate_source_year=YEAR,
        )
        return self.location(prop_id)

    def building(self, prop_id: int) -> tuple[object, ...]:
        account = self.account(prop_id)
        return (account.living_area, account.year_built, account.state_class, account.class_code)

    def test_a_property_without_a_usable_point_loses_only_a_position_of_a_parcel_layer(self):
        absent = (FROM_LAYER, FROM_ELSEWHERE, UNTOUCHED)
        self.publish_roll(GOOD, *absent, SPLIT)
        for prop_id in (FROM_LAYER, SPLIT):
            self.store_position(prop_id, LAYER)
        kept = self.store_position(FROM_ELSEWHERE, ELSEWHERE)
        PropertyAccount.objects.update(situs_address="")

        operation = self.load_layer(
            parcel(GOOD),
            *(parcel(prop_id, "7", "LAYER", "RD", shaped=False) for prop_id in absent),
            parcel(SPLIT, "7", "LAYER", "RD"),
            parcel(SPLIT, "7", "LAYER", "RD", east=NEWER_EAST + 5000),
        ).operation

        self.assertEqual(self.location(GOOD)[2:], (LAYER, YEAR))
        self.assertEqual(self.location(FROM_ELSEWHERE), kept)
        for prop_id in (FROM_LAYER, UNTOUCHED, SPLIT):
            with self.subTest(prop_id):
                self.assertEqual(self.location(prop_id), NO_POSITION)
        # The rest of the row is taken, whatever became of the position.
        for prop_id in (*absent, SPLIT):
            with self.subTest(prop_id):
                account = self.account(prop_id)
                self.assertEqual((account.situs_address, account.situs_state), ("7 LAYER RD", "TX"))
                self.assertEqual(self.building(prop_id), BUILDING_STORED)
        # None of them counts as cleared: the layer has them.
        self.assertEqual(
            operation.warnings,
            [
                "BCAD's parcel layer has several parcels for 1 property, which gets no "
                f"coordinates: {SPLIT:012d}."
            ],
        )

    def test_a_stored_address_stays_and_an_empty_one_takes_the_text_of_the_layer(self):
        street = "X" * 200
        # The cut is at 255 characters, which ends on a space here.
        uncut = ("1", street, "Y" * 51, "Z")
        cases = {
            10041: ("5 STORED RD", ("9", "LAYER", "RD"), "5 STORED RD"),
            10042: ("", ("9", "LAYER", "RD"), "9 LAYER RD"),
            10043: ("", ("9", "NULL", "LAYER", "RD", "B"), "9 LAYER RD B"),
            10044: ("", ("", "", "", "", "B"), "B"),
            10045: ("", ("NULL", "", "NULL"), ""),
            10046: (" ", ("9", "LAYER", "RD"), " "),
            10047: ("", ("9\tA\\B", "\\N", "RD"), "9\tA\\B \\N RD"),
            10048: ("", ("\\N",), "\\N"),
            10049: ("", ("9", "CAÑÓN", "RD"), "9 CAÑÓN RD"),
            10050: ("", uncut, f"1 {street} {'Y' * 51} "),
        }
        self.publish_roll(GOOD, *cases)
        for prop_id, (stored, _, _) in cases.items():
            self.store(prop_id, situs_address=stored)

        self.load_layer(
            parcel(GOOD), *(parcel(prop_id, *case[1]) for prop_id, case in cases.items())
        )

        for prop_id, (stored, offered, expected) in cases.items():
            with self.subTest(stored=stored, offered=offered):
                self.assertEqual(self.account(prop_id).situs_address, expected)

    def test_the_building_values_are_the_layers_also_where_it_has_none(self):
        self.publish_roll(GOOD, FROM_LAYER, FROM_ELSEWHERE, UNTOUCHED)
        stored = {
            "living_area": Decimal("1500"),
            "year_built": 1990,
            "state_class": "B2",
            "class_code": "RF4",
        }
        for prop_id in (FROM_LAYER, FROM_ELSEWHERE, UNTOUCHED):
            self.store(prop_id, **stored)

        self.load_layer(
            parcel(GOOD),
            parcel(FROM_LAYER, living_are="1234.565"),
            parcel(FROM_ELSEWHERE, **NO_BUILDING),
        )

        self.assertEqual(self.building(FROM_LAYER), (Decimal("1234.57"), 1980, "A1", "RV3"))
        self.assertEqual(self.building(FROM_ELSEWHERE), NO_BUILDING_STORED)
        self.assertEqual(self.building(UNTOUCHED), tuple(stored.values()))

    def test_the_last_of_several_rows_gives_the_values_also_its_blanks(self):
        self.publish_roll(GOOD, FROM_LAYER, FROM_ELSEWHERE)
        kept = self.store_position(FROM_ELSEWHERE, ELSEWHERE)
        PropertyAccount.objects.update(situs_address="")

        self.load_layer(
            parcel(FROM_LAYER, "1", "FIRST", "RD"),
            parcel(FROM_ELSEWHERE, "2", "FIRST", "RD", **NO_BUILDING),
            parcel(GOOD),
            parcel(FROM_ELSEWHERE, "2", "LAST", "RD"),
            parcel(FROM_LAYER, **NO_BUILDING),
        )

        self.assertEqual(self.account(FROM_LAYER).situs_address, "")
        self.assertEqual(self.building(FROM_LAYER), NO_BUILDING_STORED)
        self.assertEqual(self.account(FROM_ELSEWHERE).situs_address, "2 LAST RD")
        self.assertEqual(self.building(FROM_ELSEWHERE), BUILDING_STORED)
        self.assertEqual(self.location(FROM_ELSEWHERE), kept)

    def test_accounts_that_the_layer_lacks_and_other_columns_are_not_touched(self):
        self.publish_roll(GOOD, FROM_LAYER, FROM_ELSEWHERE, UNTOUCHED)
        self.store_position(FROM_LAYER, LAYER)
        self.store_position(FROM_ELSEWHERE, ELSEWHERE)
        self.store(FROM_ELSEWHERE, living_area=Decimal("1500"))
        earlier = self.account(GOOD)
        earlier.pk = None
        earlier.tax_year = YEAR - 1
        earlier.coordinate_source, earlier.coordinate_source_year = LAYER, YEAR - 2
        earlier.save()
        taken = {
            "situs_address",
            "situs_state",
            "state_class",
            "latitude",
            "longitude",
            "living_area",
            "year_built",
            "class_code",
            "coordinate_source",
            "coordinate_source_year",
        }

        def stored() -> tuple[list[dict[str, object]], dict[str, object]]:
            """The accounts that must stay as they are, and the rest of the one in the layer."""
            in_layer, *others = PropertyAccount.objects.order_by("pk").values()
            return others, {name: in_layer[name] for name in in_layer.keys() - taken}

        before = stored()
        self.assertEqual(len(before[0]), 4)

        candidate = self.load_layer(parcel(GOOD, "9", "LAYER", "RD"))

        self.assertEqual(stored(), before)
        self.assertEqual(self.building(GOOD), BUILDING_STORED)
        self.assertEqual(candidate.operation.warnings, [])

    def test_a_position_is_stored_to_seven_decimals_rounded_half_up(self):
        shift = random.Random(719)
        prop_ids = range(10051, 10063)
        self.publish_roll(*prop_ids)

        candidate = self.load_layer(
            *(parcel(prop_id, east=NEWER_EAST + shift.random() * 5000) for prop_id in prop_ids)
        )

        (shape,) = (
            item["path"] for item in candidate.sources if str(item["path"]).endswith(".shp")
        )
        exact = interpret_gis_coordinates(gpd.read_file(shape)).coordinates
        self.assertEqual(set(exact), {f"{prop_id:012d}" for prop_id in prop_ids})
        unit = Decimal("0.0000001")
        rounded_away = 0
        for prop_id, position in exact.items():
            expected = tuple(value.quantize(unit, ROUND_HALF_UP) for value in position)
            rounded_away += sum(
                abs(value) > abs(given) for value, given in zip(expected, position, strict=True)
            )
            self.assertEqual(self.location(int(prop_id))[:2], expected)
        self.assertGreater(rounded_away, 0)

    def test_the_counts_and_the_printed_text(self):
        self.publish_roll(GOOD, FROM_LAYER, SPLIT, UNTOUCHED)

        candidate = self.load_layer(
            parcel(SPLIT),
            parcel(NOT_IN_ROLL),
            parcel(0),
            parcel(FROM_LAYER, shaped=False),
            parcel(SPLIT, east=NEWER_EAST + 5000),
            parcel(GOOD),
        )

        self.assertEqual(candidate.evidence["gis"], {"matched": 3, "unmatched": 1})
        self.assertIn(
            f"GIS load complete for tax_year={YEAR}: 3 PropertyAccount rows updated, "
            "1 shapefile parcels had no match.",
            self.output.getvalue(),
        )

    def test_the_evidence_lists_positions_in_the_order_of_the_accounts(self):
        """The order of the roll: not that of the layer, the numbers or the table's updates."""
        in_order = (UNTOUCHED, GOOD, SPLIT, FROM_LAYER)
        self.publish_roll(*in_order)
        self.store(GOOD, state_class="B2")

        candidate = self.load_layer(*(parcel(prop_id) for prop_id in reversed(in_order)))

        self.assertEqual(
            candidate.evidence["coordinate_provenance"],
            [
                {
                    "prop_id": f"{prop_id:012d}",
                    "coordinate_source": LAYER,
                    "coordinate_source_year": YEAR,
                }
                for prop_id in in_order
            ],
        )
