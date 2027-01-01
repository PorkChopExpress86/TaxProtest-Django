"""What an import stores from each file of a certified roll, and in which order (#722)."""

from __future__ import annotations

import zipfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.db import DataError, connection

from counties.brazos.cad_refresh import CadRefreshStage
from counties.brazos.models import (
    BrazosPropertySnapshot,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
)
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.test_bcad_archives import JULY, YEAR
from counties.brazos.tests.test_load_brazos_cad import _line
from counties.brazos.tests.test_older_coordinates import LayerTestCase
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption


def numbered(number: int) -> str:
    return f"{number:012d}"


PROP, SECOND, THIRD, FOURTH = map(numbered, (10013, 10021, 10022, 10023))
#: Not in the order of the numbers, so that a sorted result shows.
HOMES = (PROP, FOURTH, SECOND, THIRD)
IMPROVEMENT = numbered(700)

INFO = "APPRAISAL_INFO.TXT"
LAND = "APPRAISAL_LAND_DETAIL.TXT"
IMPROVEMENTS = "APPRAISAL_IMPROVEMENT_INFO.TXT"
DETAILS = "APPRAISAL_IMPROVEMENT_DETAIL.TXT"
ENTITIES = "APPRAISAL_ENTITY_INFO.TXT"
ATTRIBUTES = "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT"
#: The order in which the files are loaded.
LOAD_ORDER = (INFO, LAND, IMPROVEMENTS, DETAILS, ENTITIES, ATTRIBUTES)

UNEXPLAINED = "Source net value does not reconcile with verified exemptions"

YEAR_MODELS = (
    PropertyAccount,
    PropertyLand,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyJurisdictionExemption,
)

Roll = dict[str, list[str]]


def info_line(prop_id: str, *, owner: str = "OWNER") -> str:
    return _line(9247, {(0, 12): prop_id, (17, 22): f"0{YEAR}", (608, 678): owner})


def land_line(prop_id: str, *, seq: int = 1, description: str = "") -> str:
    return _line(
        199,
        {(0, 12): prop_id, (12, 16): str(YEAR), (16, 28): numbered(seq), (38, 63): description},
    )


def improvement_line(prop_id: str, *, imp_id: str = IMPROVEMENT) -> str:
    return _line(114, {(0, 12): prop_id, (12, 16): str(YEAR), (16, 28): imp_id})


def detail_line(
    prop_id: str, *, imp_id: str = IMPROVEMENT, seq: int = 1, value: str = "", year: str = ""
) -> str:
    return _line(
        622,
        {
            (0, 12): prop_id,
            (12, 16): str(YEAR),
            (16, 28): imp_id,
            (28, 40): numbered(seq),
            (85, 89): year,
            (108, 122): value,
        },
    )


def entity_line(
    prop_id: str,
    unit: str = "CAD",
    *,
    assessed: str = "250000",
    taxable: str = "250000",
    hs: str = "0",
    ov65: str = "0",
    dp: str = "0",
) -> str:
    return _line(
        2750,
        {
            (0, 12): prop_id,
            (12, 17): f"0{YEAR}",
            (53, 63): unit,
            (63, 113): f"Unit {unit}",
            (148, 163): assessed,
            (163, 178): taxable,
            (298, 313): hs,
            (313, 328): ov65,
            (328, 343): dp,
        },
    )


def attribute_line(
    prop_id: str, name: str, value: str, *, imp_id: str = IMPROVEMENT, seq: int = 1
) -> str:
    return _line(
        87,
        {
            (0, 12): prop_id,
            (12, 16): str(YEAR),
            (16, 28): imp_id,
            (28, 40): numbered(seq),
            (52, 77): name,
            (77, 87): value,
        },
    )


def roll(**values: str) -> Roll:
    """One row of each home in each file."""
    return {
        INFO: [info_line(prop_id) for prop_id in HOMES],
        LAND: [land_line(prop_id) for prop_id in HOMES],
        IMPROVEMENTS: [improvement_line(prop_id) for prop_id in HOMES],
        DETAILS: [detail_line(prop_id, year="1980") for prop_id in HOMES],
        ENTITIES: [entity_line(prop_id, **values) for prop_id in HOMES],
        ATTRIBUTES: [attribute_line(prop_id, "Foundation", "SLAB") for prop_id in HOMES],
    }


class StoredRollTestCase(LayerTestCase):
    def stage(self, files: Roll | None = None, *, prefix: str = JULY) -> None:
        with zipfile.ZipFile(self.downloads / certified_archive_name(YEAR), "w") as archive:
            for filename, lines in {**roll(), **(files or {})}.items():
                # As BCAD writes them: one byte for each character.
                archive.writestr(prefix + filename, "\r\n".join([*lines, ""]).encode("latin-1"))

    def load(self) -> ImportOperation:
        self.run_command("load_brazos_cad", "--year", str(YEAR))
        return self.latest_operation()

    def publish_roll(self, files: Roll | None = None) -> ImportCandidate:
        self.stage(files)
        return self.publish("load_brazos_cad")

    def assert_nothing_stored(self, *errors: str) -> None:
        self.assertEqual(self.latest_operation().errors, list(errors))
        self.assertEqual(ImportCandidate.objects.latest("created_at").state, "blocked")
        self.assertFalse(PropertyAccount.objects.exists())


class RollUpTests(StoredRollTestCase):
    """The facts of a home that come from several rows of a file."""

    def test_an_improvement_takes_the_year_of_its_most_valuable_row_that_has_one(self):
        cases: dict[str, tuple[list[tuple[str, str]], int | None]] = {
            "the largest": ([("100.00", "1990"), ("300.00", "1991"), ("200.00", "1992")], 1991),
            # Both are stored as 100.00.
            "larger by less than a cent": ([("100.001", "1990"), ("100.004", "1991")], 1991),
            "the first of equals": ([("100.00", "1980"), ("100.00", "1981")], 1980),
            "equal, written differently": ([("100.0", "1980"), ("100.00", "1981")], 1980),
            "no year in the largest": ([("500.00", "0000"), ("10.00", "1975")], 1975),
            "no value counts as zero": ([("", "1960"), ("0.00", "1961")], 1960),
            "no value is more than a negative one": ([("-5.00", "1950"), ("", "1951")], 1951),
            "no year": ([("500.00", "")], None),
            "no rows": ([], None),
        }
        imp_ids = {name: numbered(number) for number, name in enumerate(cases, 1)}
        unknown = numbered(99)
        self.publish_roll(
            {
                IMPROVEMENTS: [
                    *(improvement_line(PROP, imp_id=imp_id) for imp_id in imp_ids.values()),
                    # The same number as the first case, for another home.
                    improvement_line(SECOND, imp_id=numbered(1)),
                ],
                DETAILS: [
                    *(
                        detail_line(PROP, imp_id=imp_ids[name], seq=seq, value=value, year=year)
                        for name, (rows, _) in cases.items()
                        for seq, (value, year) in enumerate(rows, 1)
                    ),
                    detail_line(SECOND, imp_id=numbered(1), year="1933"),
                    detail_line(PROP, imp_id=unknown, year="1944"),
                ],
            }
        )

        for name, (_, expected) in cases.items():
            with self.subTest(name):
                stored = PropertyImprovement.objects.get(prop_id=PROP, imp_id=imp_ids[name])
                self.assertEqual(stored.year_built, expected)
        self.assertEqual(PropertyImprovement.objects.get(prop_id=SECOND).year_built, 1933)
        # A row of an improvement that the other file lacks is stored, and nothing else.
        self.assertTrue(PropertyImprovementDetail.objects.filter(imp_id=unknown).exists())
        self.assertFalse(PropertyImprovement.objects.filter(imp_id=unknown).exists())

    def test_a_roll_without_a_year_or_a_value_rolls_nothing_up(self):
        self.publish_roll(
            {
                DETAILS: [detail_line(PROP, value="5.00")],
                ENTITIES: [entity_line(PROP, assessed="")],
            }
        )

        for model, column in (
            (PropertyImprovement, "year_built"),
            (PropertyAccount, "assessed_value"),
        ):
            with self.subTest(column):
                self.assertEqual(set(model.objects.values_list(column, flat=True)), {None})

    def test_a_home_takes_the_value_of_the_unit_that_covers_all_of_it(self):
        self.publish_roll(
            {
                ENTITIES: [
                    entity_line(PROP, "G1", assessed="300"),
                    entity_line(PROP, "CAD", assessed="200"),
                    entity_line(PROP, "C1", assessed="900"),
                    entity_line(SECOND, "C1", assessed="100.001"),
                    entity_line(SECOND, "C2", assessed="100.006"),
                    entity_line(SECOND, "CAD", assessed=""),
                    entity_line(FOURTH, "CAD", assessed="0"),
                    # A property that the other file lacks.
                    entity_line(numbered(99)),
                ]
            }
        )

        self.assertEqual(
            dict(PropertyAccount.objects.values_list("prop_id", "assessed_value")),
            {PROP: Decimal(200), SECOND: Decimal("100.01"), THIRD: None, FOURTH: Decimal(0)},
        )


class ExemptionRowTests(StoredRollTestCase):
    def test_the_rows_of_each_unit(self):
        self.publish_roll(
            {
                ENTITIES: [
                    entity_line(PROP, "MUD", assessed="100", taxable="60", hs="40"),
                    entity_line(PROP, "SAL", assessed="310", taxable="300"),
                    entity_line(PROP, "CAD", assessed="280", taxable="280"),
                    entity_line(
                        PROP, "GBC", assessed="310", taxable="0", hs="200", ov65="90", dp="80"
                    ),
                    entity_line(PROP, "M1", assessed="", taxable="5", dp="10"),
                    entity_line(SECOND, "CAD", assessed="", taxable=""),
                    # Rounded, the two would be equal.
                    entity_line(SECOND, "G1", assessed="100.001", taxable="100.004"),
                ]
            }
        )

        rows = PropertyJurisdictionExemption.objects.order_by("pk")
        self.assertEqual(
            list(
                rows.values_list(
                    "tax_unit_code",
                    "exemption_code",
                    "exemption_description",
                    "exemption_amount",
                    "taxable_value",
                    "assessed_value",
                )
            ),
            [
                # A base row has the gross value of its own unit.
                ("MUD", "", "", None, 100, 100),
                ("MUD", "HS", "", 40, 60, 100),
                ("SAL", "", "", None, 310, 310),
                ("SAL", "UNVERIFIED", UNEXPLAINED, None, None, None),
                ("CAD", "", "", None, 280, 280),
                ("GBC", "", "", None, 310, 310),
                ("GBC", "HS", "", 200, 0, 310),
                ("GBC", "OV65", "", 90, 0, 310),
                ("GBC", "DP", "", 80, 0, 310),
                ("M1", "", "", None, None, None),
                ("M1", "UNVERIFIED", UNEXPLAINED, None, None, None),
                ("M1", "DP", "", 10, 5, None),
                ("CAD", "", "", None, None, None),
                ("CAD", "UNVERIFIED", UNEXPLAINED, None, None, None),
                ("G1", "", "", None, 100, 100),
                ("G1", "UNVERIFIED", UNEXPLAINED, None, None, None),
            ],
        )
        for row in rows:
            with self.subTest(row.tax_unit_code, code=row.exemption_code):
                self.assertEqual(
                    (row.county, row.tax_year, row.source), ("brazos", YEAR, JULY + ENTITIES)
                )
                self.assertEqual(row.tax_unit_name, f"Unit {row.tax_unit_code}")
                self.assertIsNone(row.exemption_percent)
                self.assertIsNotNone(row.created_at)
                self.assertIsNotNone(row.updated_at)

    def test_a_load_into_the_shared_table_keeps_the_rows_of_other_counties(self):
        """A staged table holds the rows of this county only, so an import cannot show it."""
        rows = PropertyJurisdictionExemption.objects
        other = rows.create(
            county="harris", account_number=PROP, tax_year=YEAR, tax_unit_code="CAD"
        )
        earlier = rows.create(
            county="brazos", account_number=PROP, tax_year=YEAR - 1, tax_unit_code="CAD"
        )
        path = self.root / ENTITIES
        path.write_text(entity_line(PROP) + "\n", encoding="utf-8")

        for _ in range(2):
            CadRefreshStage()._load_entity_info(path, YEAR)

        self.assertEqual(rows.filter(pk__in=(other.pk, earlier.pk)).count(), 2)
        self.assertEqual(rows.filter(county="brazos", tax_year=YEAR).count(), 1)

    def test_a_file_name_that_does_not_fit_the_source_of_its_rows_stops_the_import(self):
        longest = JULY + "x" * (64 - len(JULY + ENTITIES))

        self.stage(prefix=longest + "x")
        with self.assertRaises(DataError):
            self.load()
        self.assert_nothing_stored("value too long for type character varying(64)\n")

        self.stage(prefix=longest)
        self.publish("load_brazos_cad")
        self.assertEqual(
            set(PropertyJurisdictionExemption.objects.values_list("source", flat=True)),
            {longest + ENTITIES},
        )
        self.assertEqual(
            set(PropertyAccount.objects.values_list("source_file", flat=True)), {longest + INFO}
        )


class StoredTextTests(StoredRollTestCase):
    def test_texts_are_stored_as_they_are(self):
        marks = {
            PROP: ("A\\B \\N\\tC", "A\\B \\N\\tC"),
            SECOND: ("\\N", "\\N"),
            THIRD: ("\\.", "\\."),
            FOURTH: ("TWO  WORDS\tTAB", "TWO WORDS TAB"),
        }
        self.publish_roll(
            {
                INFO: [info_line(prop_id, owner=text) for prop_id, (text, _) in marks.items()],
                LAND: [land_line(PROP, description="CA\xd1ON\xa0\xa0SITE")],
            }
        )

        self.assertEqual(
            dict(PropertyAccount.objects.values_list("prop_id", "owner_name")),
            {prop_id: stored for prop_id, (_, stored) in marks.items()},
        )
        self.assertEqual(PropertyLand.objects.get().land_use_description, "CA\xd1ON SITE")

    def test_a_nul_character_in_a_text_stops_the_import(self):
        for files in (
            {INFO: [info_line(PROP, owner="A\0B")]},
            {ENTITIES: [entity_line(PROP, "A\0B")]},
            {ATTRIBUTES: [attribute_line(PROP, "Foundation", "A\0B")]},
        ):
            with self.subTest(files=list(files)):
                self.stage(files)
                with self.assertRaises(ValueError):
                    self.load()
                self.assert_nothing_stored("A string literal cannot contain NUL (0x00) characters.")

    def test_a_blank_text_is_empty_and_a_blank_number_is_null(self):
        self.publish_roll(
            {
                DETAILS: [detail_line(PROP)],
                ATTRIBUTES: [attribute_line(PROP, "Foundation", "")],
            }
        )

        account = PropertyAccount.objects.get(prop_id=PROP)
        for name in (
            *("property_type", "situs_address", "situs_city", "situs_state", "situs_zip"),
            *("mailing_address", "mailing_city", "mailing_state", "mailing_zip"),
            *("state_class", "coordinate_source", "class_code"),
        ):
            with self.subTest(name):
                self.assertEqual(getattr(account, name), "")
        for name in (
            *("total_value", "land_value", "improvement_value", "homestead_cap_amount"),
            *("circuit_breaker_cap_amount", "latitude", "longitude", "coordinate_source_year"),
            *("living_area", "year_built"),
        ):
            with self.subTest(name):
                self.assertIsNone(getattr(account, name))
        self.assertIs(account.is_residential, False)
        land = PropertyLand.objects.get(prop_id=PROP)
        self.assertEqual((land.land_use_code, land.land_use_description), ("", ""))
        self.assertEqual((land.acreage, land.land_value), (None, None))
        improvement = PropertyImprovement.objects.get(prop_id=PROP)
        self.assertEqual(
            (improvement.improvement_type, improvement.improvement_description), ("", "")
        )
        self.assertEqual((improvement.improvement_value, improvement.square_feet), (None, None))
        detail = PropertyImprovementDetail.objects.get()
        self.assertEqual((detail.detail_description, detail.detail_unit), ("", ""))
        self.assertEqual((detail.detail_value, detail.detail_quantity), (None, None))
        characteristic = PropertyBuildingCharacteristic.objects.get()
        self.assertEqual((characteristic.foundation, characteristic.flooring), ("", ""))
        self.assertEqual((characteristic.bedrooms, characteristic.half_baths), (None, None))
        for row in (account, land, improvement, detail, characteristic):
            self.assertIsNotNone(row.ingested_at)

    def test_amounts_are_rounded_to_cents_half_away_from_zero(self):
        cases = {"1.005": "1.01", "-1.005": "-1.01", "1.00499": "1.00", "1E2": "100.00"}
        self.publish_roll(
            {DETAILS: [detail_line(PROP, seq=seq, value=text) for seq, text in enumerate(cases)]}
        )

        stored = PropertyImprovementDetail.objects.order_by("detail_seq")
        self.assertEqual(
            [str(value) for value in stored.values_list("detail_value", flat=True)],
            list(cases.values()),
        )


class AttributeRowTests(StoredRollTestCase):
    def test_the_first_readable_value_of_each_characteristic_is_kept(self):
        def rows(prop_id: str, *pairs: tuple[str, str]) -> list[str]:
            return [
                attribute_line(prop_id, name, value, seq=seq)
                for seq, (name, value) in enumerate(pairs, 1)
            ]

        candidate = self.publish_roll(
            {
                ATTRIBUTES: [
                    *rows(FOURTH, ("Plumbing", "1 3/4")),
                    *rows(THIRD, ("Fireplace", "1P1"), ("Fireplace", "1P1"), ("Plumbing", "?")),
                    *rows(SECOND, ("Foundation", ""), ("Number of Rooms", "")),
                    *rows(
                        PROP,
                        ("Exterior Wall", ""),
                        ("Exterior Wall", "B2"),
                        ("Exterior Wall", "C3"),
                        ("Number of Bedrooms", "many"),
                        ("Number of Bedrooms", "3"),
                        ("Number of Bedrooms", "4"),
                        ("Plumbing", "2/1"),
                        ("Plumbing", "3.5"),
                        ("Anything Else", ""),
                    ),
                    attribute_line(PROP, "Plumbing", "3", imp_id=numbered(701)),
                ]
            }
        )

        self.assertEqual(
            # A home whose only rows are unreadable or features has no row here.
            list(
                PropertyBuildingCharacteristic.objects.order_by("pk").values_list(
                    *("prop_id", "imp_id", "exterior_wall", "foundation"),
                    *("bedrooms", "room_count", "bathrooms", "half_baths"),
                )
            ),
            [
                (SECOND, IMPROVEMENT, "", "", None, None, None, None),
                (PROP, IMPROVEMENT, "B2", "", 3, None, Decimal(2), 1),
                (PROP, numbered(701), "", "", None, None, Decimal(3), 0),
            ],
        )
        self.assertEqual(
            list(
                PropertyExtraFeature.objects.order_by("pk").values_list(
                    "prop_id", "imp_id", "detail_seq", "feature_type", "feature_value"
                )
            ),
            [
                (THIRD, IMPROVEMENT, 1, "Fireplace", "1P1"),
                (THIRD, IMPROVEMENT, 2, "Fireplace", "1P1"),
                (PROP, IMPROVEMENT, 9, "Anything Else", ""),
            ],
        )
        self.assertEqual(candidate.evidence["cad"][ATTRIBUTES], 6)
        self.assertEqual(
            [text for text in candidate.operation.warnings if "Plumbing" in text],
            [
                f"{ATTRIBUTES}: 2 'Plumbing' values didn't match any known format and were left "
                "null"
            ],
        )


class StoredRowsTests(StoredRollTestCase):
    def test_the_rows_get_their_numbers_in_the_order_of_the_file(self):
        # Two rows of each home in each file, the second one first, and no home in order.
        pairs = [(prop_id, seq) for seq in (2, 1) for prop_id in HOMES]

        def with_a_copy(lines: list[str]) -> list[str]:
            """With a copy of the first row in the middle, which is stored once."""
            return [*lines[:2], lines[0], *lines[2:]]

        self.publish_roll(
            {
                INFO: with_a_copy([info_line(prop_id) for prop_id in HOMES]),
                LAND: with_a_copy([land_line(prop_id, seq=seq) for prop_id, seq in pairs]),
                IMPROVEMENTS: with_a_copy(
                    [improvement_line(prop_id, imp_id=numbered(seq)) for prop_id, seq in pairs]
                ),
                DETAILS: with_a_copy(
                    [
                        detail_line(prop_id, imp_id=numbered(1), seq=seq, year="1990")
                        for prop_id, seq in pairs
                    ]
                ),
                ENTITIES: with_a_copy([entity_line(prop_id, f"U{seq}") for prop_id, seq in pairs]),
                ATTRIBUTES: with_a_copy(
                    [
                        attribute_line(prop_id, name, "1", imp_id=numbered(seq), seq=seq)
                        for prop_id, seq in pairs
                        for name in ("Foundation", "Fireplace")
                    ]
                ),
            }
        )

        by_number = [(prop_id, numbered(seq)) for prop_id, seq in pairs]
        for model, columns, expected in (
            (PropertyAccount, ("prop_id",), [(prop_id,) for prop_id in HOMES]),
            (PropertyLand, ("prop_id", "land_seq"), pairs),
            (PropertyImprovement, ("prop_id", "imp_id"), by_number),
            (PropertyImprovementDetail, ("prop_id", "detail_seq"), pairs),
            (
                PropertyJurisdictionExemption,
                ("account_number", "tax_unit_code"),
                [(prop_id, f"U{seq}") for prop_id, seq in pairs],
            ),
            (PropertyBuildingCharacteristic, ("prop_id", "imp_id"), by_number),
            (PropertyExtraFeature, ("prop_id", "detail_seq"), pairs),
        ):
            with self.subTest(model.__name__):
                self.assertNotEqual(expected, sorted(expected))
                self.assertEqual(list(model.objects.order_by("pk").values_list(*columns)), expected)

    def test_the_counts_the_order_of_the_files_and_the_warnings_about_copies(self):
        fireplace = attribute_line(PROP, "Fireplace", "1")
        files = roll(hs="5")
        files[ATTRIBUTES].append(fireplace)
        copied = (ATTRIBUTES, ENTITIES, LAND, INFO)
        for filename in copied:
            files[filename].append(files[filename][0])
        self.stage(files)

        operation = self.load()

        candidate = ImportCandidate.objects.get(operation=operation)
        self.assertEqual(
            candidate.evidence["cad"],
            {INFO: 4, LAND: 4, IMPROVEMENTS: 4, DETAILS: 4, ENTITIES: 12, ATTRIBUTES: 5},
        )
        self.assertEqual(
            candidate.evidence["population"],
            {
                "propertyaccount": 4,
                "propertyland": 4,
                "propertyimprovement": 4,
                "propertyimprovementdetail": 4,
                "propertybuildingcharacteristic": 4,
                "propertyextrafeature": 1,
            },
        )
        self.assertEqual(
            operation.warnings,
            [
                f"{JULY}{filename}: dropped 1 exact duplicate source rows"
                for filename in LOAD_ORDER
                if filename in copied
            ],
        )
        self.assertEqual(
            [
                Path(source["path"]).name
                for source in candidate.sources
                if source["path"].endswith(".TXT")
            ],
            [JULY + filename for filename in LOAD_ORDER],
        )

    def test_a_load_replaces_only_the_rows_of_its_year_and_county(self):
        with_feature = {
            ATTRIBUTES: [*roll()[ATTRIBUTES], attribute_line(PROP, "Fireplace", "1")],
        }
        self.publish_roll(with_feature)
        for model in YEAR_MODELS:
            for row in list(model.objects.all()):
                row.pk = None
                row.tax_year = YEAR - 1
                row.save()
        PropertyImprovement.objects.filter(tax_year=YEAR - 1).update(year_built=1901)
        PropertyAccount.objects.filter(tax_year=YEAR - 1).update(assessed_value=1)
        for tax_year in (YEAR, YEAR - 1):
            PropertyJurisdictionExemption.objects.create(
                county="harris", account_number=PROP, tax_year=tax_year, tax_unit_code="CAD"
            )
        first = BrazosPropertySnapshot.objects.get()

        def rows(model, **values: object) -> list[dict[str, object]]:
            # Publication numbers the exemption rows again.
            numberless = model is PropertyJurisdictionExemption
            found = model.objects.filter(**values).order_by("pk").values()
            return [
                {name: value for name, value in row.items() if not (numberless and name == "id")}
                for row in found
            ]

        earlier = {model: rows(model, tax_year=YEAR - 1) for model in YEAR_MODELS}
        counts = {model: len(rows(model, tax_year=YEAR)) for model in YEAR_MODELS}
        for model, kept in earlier.items():
            self.assertTrue(kept, model.__name__)

        self.publish_roll({**roll(assessed="310000", taxable="310000"), **with_feature})

        for model in YEAR_MODELS:
            with self.subTest(model.__name__):
                self.assertCountEqual(rows(model, tax_year=YEAR - 1), earlier[model])
                self.assertEqual(len(rows(model, tax_year=YEAR)), counts[model])
        self.assertTrue(
            PropertyJurisdictionExemption.objects.filter(county="harris", tax_year=YEAR).exists()
        )
        stored = PropertyAccount.objects.filter(tax_year=YEAR)
        self.assertEqual(
            set(stored.values_list("assessed_value", flat=True)), {Decimal("310000.00")}
        )
        snapshots = BrazosPropertySnapshot.objects.order_by("pk")
        self.assertEqual(list(snapshots.values_list("is_active", flat=True)), [False, True])
        self.assertEqual(snapshots[0].pk, first.pk)

    def test_an_interruption_of_the_load_is_recorded_as_one(self):
        self.stage()

        with (
            patch("counties.brazos.cad_refresh.whole_property_rank", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.load()

        self.assertEqual(self.latest_operation().status, "failed")
        self.assert_nothing_stored("Interrupted (KeyboardInterrupt)")


class StagedIndexTests(StoredRollTestCase):
    MOMENTS = {
        "first write": f'DELETE FROM "{PropertyAccount._meta.db_table}"',
        "updates": "UPDATE brazos_cad_propertyaccount",
        "positions carried": f'UPDATE "{PropertyAccount._meta.db_table}"',
        "counts": f'SELECT COUNT(*) AS "__count" FROM "{PropertyAccount._meta.db_table}"',
    }

    def secondary_indexes(self, schema: str) -> frozenset[str]:
        """The names of the secondary indexes of every table that an import stages."""
        tables = [model._meta.db_table for model in (*YEAR_MODELS, BrazosPropertySnapshot)]
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_class t ON t.oid = i.indrelid WHERE NOT i.indisunique "
                "AND c.relnamespace = %s::regnamespace AND t.relname = ANY(%s)",
                [schema, tables],
            )
            return frozenset(name for (name,) in cursor.fetchall())

    def indexes_during(self, command: str) -> dict[str, set[frozenset[str]]]:
        """The indexes that the staged tables have each time that an import does these things."""
        found: dict[str, set[frozenset[str]]] = {}

        def watch(execute, sql, params, many, context):
            for moment, start in self.MOMENTS.items():
                if str(sql).strip().startswith(start):
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT current_schema()")
                        (schema,) = cursor.fetchone()
                    if schema != "public":
                        found.setdefault(moment, set()).add(self.secondary_indexes(schema))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(watch):
            # Publication refuses staged indexes that are not those of the published tables.
            self.publish(command)
        return found

    def test_a_load_of_the_roll_builds_the_indexes_after_its_last_write(self):
        placed, *in_layer = HOMES
        self.stage()
        self.stage_layer(YEAR, [int(prop_id) for prop_id in in_layer])
        self.publish("refresh_brazos_annual")
        files = roll()
        files[IMPROVEMENTS] = [f"{line[:28]}R{line[29:]}" for line in files[IMPROVEMENTS]]
        self.stage(files)
        PropertyAccount.objects.filter(prop_id=placed).update(
            latitude=30, longitude=-96, coordinate_source="us-census-geocoder"
        )
        none, every = frozenset[str](), self.secondary_indexes("public")
        self.assertGreater(len(every), 30)

        with self.subTest("refresh_brazos_annual"):
            self.assertEqual(
                self.indexes_during("refresh_brazos_annual"),
                {
                    "first write": {none},
                    "updates": {none},
                    "positions carried": {none},
                    "counts": {every},
                },
            )
        with self.subTest("load_brazos_cad"):
            self.assertEqual(
                self.indexes_during("load_brazos_cad"),
                {"first write": {none}, "updates": {none}, "counts": {every}},
            )
        with self.subTest("load_brazos_gis"):
            found = self.indexes_during("load_brazos_gis")
            self.assertEqual(found.pop("counts"), {every})
            self.assertEqual(set().union(*found.values()), {every})
