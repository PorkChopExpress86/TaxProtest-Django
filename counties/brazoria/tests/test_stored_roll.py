"""What an import stores from each file of a certified roll, and in which order (#721)."""

from __future__ import annotations

import zipfile
from collections.abc import Callable
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.db import DataError, connection
from django.test import TestCase

from counties.brazoria.cad_refresh import CadRefreshStage
from counties.brazoria.models import (
    BrazoriaPropertySnapshot,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
)
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import (
    COMP_PROPS,
    PROP,
    YEAR,
    attr_line,
    edit_member,
    entity_info_line,
    improvement_detail_line,
    improvement_info_line,
    land_line,
    write_cad_archive,
    write_parcel_zip,
)
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption

# Not in the order of the numbers, so that a sorted result shows.
SECOND, THIRD, FOURTH = COMP_PROPS
HOMES = (PROP, FOURTH, SECOND, THIRD)

INFO = "APPRAISAL_INFO.TXT"
LAND = "APPRAISAL_LAND_DETAIL.TXT"
IMPROVEMENTS = "APPRAISAL_IMPROVEMENT_INFO.TXT"
DETAILS = "APPRAISAL_IMPROVEMENT_DETAIL.TXT"
ATTRIBUTES = "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT"
ENTITIES = "APPRAISAL_ENTITY_INFO.TXT"
#: The order in which the files are loaded.
LOAD_ORDER = (INFO, LAND, IMPROVEMENTS, DETAILS, ENTITIES, ATTRIBUTES)

YEAR_MODELS = (
    PropertyAccount,
    PropertyLand,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyJurisdictionExemption,
)

Edit = Callable[[list[str]], list[str]]


def instead(*rows: str) -> Edit:
    """These rows are the whole file."""
    return lambda lines: list(rows)


def without_assessed_value(line: str) -> str:
    return line[:148] + " " * 15 + line[163:]


def numbered(number: int) -> str:
    return f"{number:012d}"


class StoredRollTestCase(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    @property
    def roll(self) -> Path:
        return self.downloads / f"brazoria_certified_{YEAR}.zip"

    def stage(self, edits: dict[str, Edit] | None = None, **roll) -> None:
        write_cad_archive(self.roll, **{"identities": HOMES, **roll})
        for filename, edit in (edits or {}).items():
            edit_member(self.roll, filename, edit)

    def change_member(self, filename: str, change: Callable[[bytes], bytes]) -> None:
        with zipfile.ZipFile(self.roll) as source:
            members = {name: source.read(name) for name in source.namelist()}
        (member,) = (name for name in members if name.endswith(filename))
        members[member] = change(members[member])
        with zipfile.ZipFile(self.roll, "w") as target:
            for name, content in members.items():
                target.writestr(name, content)

    def replace_bytes(self, filename: str, old: bytes, new: bytes) -> None:
        """Change one text of a file, as BCAD writes it: one byte for each character."""

        def change(content: bytes) -> bytes:
            self.assertEqual(content.count(old), 1)
            return content.replace(old, new)

        self.assertEqual(len(old), len(new))
        self.change_member(filename, change)

    def load(self, command: str = "load_brazoria_cad") -> ImportOperation:
        out = StringIO()
        call_command(command, "--year", str(YEAR), "--skip-download", stdout=out, stderr=out)
        return ImportOperation.objects.latest("started_at")

    def publish(self, edits: dict[str, Edit] | None = None, **roll) -> ImportCandidate:
        self.stage(edits, **roll)
        return self.publish_staged()

    def publish_staged(self) -> ImportCandidate:
        candidate = ImportCandidate.objects.get(operation=self.load())
        self._review_and_apply(candidate.pk)
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        return candidate


class RollUpTests(StoredRollTestCase):
    """The facts of a home that come from several rows of a file."""

    def test_an_improvement_takes_the_year_of_its_most_valuable_row_that_has_one(self):
        cases: dict[str, tuple[list[tuple[str, int]], int | None]] = {
            "the largest value": ([("100.00", 1990), ("300.00", 1991), ("200.00", 1992)], 1991),
            # Both are stored as 100.00.
            "a value larger by less than a cent": ([("100.001", 1990), ("100.004", 1991)], 1991),
            "the first of equal values": ([("100.00", 1980), ("100.00", 1981)], 1980),
            "equal, written differently": ([("100.0", 1980), ("100.00", 1981)], 1980),
            "no year in the largest": ([("500.00", 0), ("10.00", 1975)], 1975),
            "no value counts as zero": ([("", 1960), ("0.00", 1961)], 1960),
            "no value is more than a negative one": ([("-5.00", 1950), ("", 1951)], 1951),
            "no year": ([("500.00", 0)], None),
            "no rows": ([], None),
        }
        imp_ids = {name: numbered(number) for number, name in enumerate(cases, 1)}
        unknown = numbered(99)
        self.publish(
            {
                IMPROVEMENTS: instead(
                    *(improvement_info_line(PROP, imp_id=imp_id) for imp_id in imp_ids.values()),
                    # The same number as the first case, for another home.
                    improvement_info_line(SECOND, imp_id=numbered(1)),
                ),
                DETAILS: instead(
                    *(
                        improvement_detail_line(
                            PROP,
                            imp_id=imp_ids[name],
                            seq=seq,
                            description="GARAGE",
                            value=value,
                            year_built=year,
                        )
                        for name, (rows, _) in cases.items()
                        for seq, (value, year) in enumerate(rows, 1)
                    ),
                    improvement_detail_line(SECOND, imp_id=numbered(1), year_built=1933),
                    improvement_detail_line(PROP, imp_id=unknown, year_built=1944),
                ),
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

    def test_a_home_takes_its_area_year_and_class_from_its_main_area(self):
        def rows(prop_id: str, *values: dict[str, object]) -> list[str]:
            return [
                improvement_detail_line(prop_id, seq=seq, **row)
                for seq, row in enumerate(values, 1)
            ]

        self.publish(
            {
                DETAILS: instead(
                    *rows(
                        PROP,
                        {"area": "100.005", "value": "9.00", "year_built": 1970, "class_code": "3"},
                        {
                            "description": "Main  Area 2 STORY",
                            "area": "100.005",
                            "value": "9.00",
                            "year_built": 1999,
                            "class_code": "9",
                        },
                        {"description": "GARAGE", "area": "400.00", "value": "99.00"},
                    ),
                    # Another improvement of the same home counts too.
                    improvement_detail_line(
                        PROP, imp_id=numbered(2), area="50.00", value="1.00", year_built=2001
                    ),
                    # The most valuable row has no year and no class, and no other row gives them.
                    *rows(
                        SECOND,
                        {"area": "10.00", "value": "5.00", "year_built": 1985, "class_code": "4"},
                        {"area": "10.00", "value": "8.00", "year_built": 0, "class_code": ""},
                    ),
                    *rows(THIRD, {"description": "GARAGE", "area": "400.00"}),
                    *rows(FOURTH, {"area": "", "value": "", "year_built": 1960, "class_code": "5"}),
                )
            }
        )

        stored = {
            prop_id: facts
            for prop_id, *facts in PropertyAccount.objects.values_list(
                "prop_id", "living_area", "year_built", "class_code"
            )
        }
        self.assertEqual(
            stored,
            {
                # The rows themselves are stored rounded, as 100.01 each.
                PROP: [Decimal("250.01"), 1970, "3"],
                SECOND: [Decimal("20.00"), None, ""],
                THIRD: [None, None, ""],
                FOURTH: [None, 1960, "5"],
            },
        )
        areas = PropertyImprovementDetail.objects.filter(
            prop_id=PROP, imp_id=numbered(1), detail_seq__lte=2
        )
        self.assertEqual(
            list(areas.values_list("detail_quantity", flat=True)), [Decimal("100.01")] * 2
        )

    def test_a_home_without_a_value_in_the_entity_file_has_none(self):
        """The other file gives each of them 300,000."""
        self.publish(
            {
                ENTITIES: instead(
                    entity_info_line(PROP, assessed=280000, taxable=280000),
                    without_assessed_value(entity_info_line(SECOND)),
                    entity_info_line(FOURTH, assessed=0, taxable=0),
                )
            }
        )

        self.assertEqual(
            dict(PropertyAccount.objects.values_list("prop_id", "assessed_value")),
            {PROP: Decimal("280000.00"), SECOND: None, THIRD: None, FOURTH: Decimal("0.00")},
        )

    def test_a_living_area_that_does_not_fit_stops_the_import(self):
        """Each of the two rows fits its own column."""
        self.stage(
            {
                DETAILS: instead(
                    improvement_detail_line(seq=1, area="60000000.00"),
                    improvement_detail_line(seq=2, area="60000000.00"),
                )
            }
        )

        with self.assertRaisesRegex(DataError, "^numeric field overflow"):
            self.load()

        self.assertEqual(
            ImportOperation.objects.get().errors,
            [
                "numeric field overflow\nDETAIL:  A field with precision 10, scale 2 must round to "
                "an absolute value less than 10^8.\n"
            ],
        )
        self.assertEqual(ImportCandidate.objects.get().state, "blocked")
        self.assertFalse(PropertyAccount.objects.exists())


class ExemptionRowTests(StoredRollTestCase):
    def test_the_rows_of_each_unit_and_the_value_of_the_whole_property_on_them(self):
        def unit(code: str, **values: int) -> str:
            return entity_info_line(PROP, entity_code=code, entity_name=f"Unit {code}", **values)

        name = f"2026-07-23_003457_{ENTITIES}"
        self.publish(
            {
                ENTITIES: instead(
                    unit("MUD", assessed=100000, taxable=60000, hs=40000),
                    unit("SAL", assessed=310000, taxable=300000),
                    unit("CAD", assessed=280000, taxable=280000),
                    unit("GBC", assessed=310000, taxable=290000, ov65=20000),
                    unit("JRC", assessed=310000, taxable=280000, hs=30000),
                    without_assessed_value(unit("M1", taxable=5, dp=10)),
                    without_assessed_value(entity_info_line(SECOND, entity_code="CAD")),
                )
            }
        )

        whole = Decimal(280000)
        unexplained = "Source net value does not reconcile with verified exemptions"
        rows = PropertyJurisdictionExemption.objects.order_by("pk")
        self.assertEqual(
            list(
                rows.filter(account_number=PROP).values_list(
                    "tax_unit_code",
                    "exemption_code",
                    "exemption_description",
                    "exemption_amount",
                    "taxable_value",
                    "assessed_value",
                )
            ),
            [
                ("MUD", "", "", None, 100000, whole),
                ("MUD", "HS", "", 40000, 60000, whole),
                # This unit has more than the whole property, and keeps its own value.
                ("SAL", "", "", None, 310000, 310000),
                ("SAL", "UNVERIFIED", unexplained, None, None, whole),
                ("CAD", "", "", None, whole, whole),
                ("GBC", "", "", None, 310000, 310000),
                ("GBC", "OV65", "", 20000, 290000, 310000),
                ("JRC", "", "", None, 310000, 310000),
                # As much as the whole property is enough.
                ("JRC", "HS", "", 30000, whole, whole),
                ("M1", "", "", None, None, whole),
                ("M1", "UNVERIFIED", unexplained, None, None, whole),
                ("M1", "DP", "", 10, 5, whole),
            ],
        )
        self.assertEqual(
            list(
                rows.filter(account_number=SECOND).values_list(
                    "exemption_code", "taxable_value", "assessed_value"
                )
            ),
            [("", None, None), ("UNVERIFIED", None, None)],
        )
        for row in rows:
            with self.subTest(row.tax_unit_code, code=row.exemption_code):
                self.assertEqual((row.county, row.tax_year, row.source), ("brazoria", YEAR, name))
                self.assertIsNone(row.exemption_percent)
                self.assertIsNotNone(row.created_at)
                self.assertIsNotNone(row.updated_at)
        self.assertEqual(rows[0].tax_unit_name, "Unit MUD")

    def test_values_are_compared_before_they_are_rounded(self):
        """Rounded, the whole property would have as much as the taxable value of the county."""
        county = entity_info_line(PROP, entity_code="GBC", assessed=150, hs=5)
        district = entity_info_line(PROP, entity_code="CAD")
        self.publish(
            {
                ENTITIES: instead(
                    county[:163] + "00000000100.004" + county[178:],
                    district[:148] + "00000000100.001" + district[163:],
                )
            }
        )

        row = PropertyJurisdictionExemption.objects.get(exemption_code="HS")
        self.assertEqual(
            (row.taxable_value, row.assessed_value), (Decimal("100.00"), Decimal("150.00"))
        )

    def test_a_load_into_the_shared_table_keeps_the_rows_of_other_counties(self):
        """A staged table holds the rows of this county only, so an import cannot show it."""
        other = PropertyJurisdictionExemption.objects.create(
            county="harris", account_number=PROP, tax_year=YEAR, tax_unit_code="CAD"
        )
        path = self.root / ENTITIES
        path.write_text(entity_info_line(PROP, entity_code="CAD") + "\n", encoding="utf-8")

        CadRefreshStage()._load_entity_info(path, YEAR)

        rows = PropertyJurisdictionExemption.objects
        self.assertTrue(rows.filter(pk=other.pk).exists())
        self.assertEqual(rows.filter(county="brazoria").count(), 1)

    def test_a_file_name_that_does_not_fit_the_source_of_its_rows_stops_the_import(self):
        timestamp = "2026-07-23_003457_"
        longest = timestamp + "x" * (64 - len(timestamp + ENTITIES))

        self.stage(prefix=longest + "x")
        with self.assertRaisesRegex(DataError, r"^value too long for type character varying\(64\)"):
            self.load()
        self.assertEqual(ImportCandidate.objects.get().state, "blocked")
        self.assertEqual(
            ImportOperation.objects.get().errors,
            ["value too long for type character varying(64)\n"],
        )
        self.assertFalse(PropertyAccount.objects.exists())

        self.publish(prefix=longest)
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

        def with_owner(line: str) -> str:
            return line[:608] + marks[line[:12]][0].ljust(70) + line[678:]

        self.stage({INFO: lambda lines: [with_owner(line) for line in lines]})
        land = land_line(PROP, seq=1).encode()
        self.replace_bytes(LAND, land[:63], land[:38] + b"CA\xd1ON\xa0\xa0SITE".ljust(25))
        self._review_and_apply(ImportCandidate.objects.get(operation=self.load()).pk)

        self.assertEqual(
            dict(PropertyAccount.objects.values_list("prop_id", "owner_name")),
            {prop_id: stored for prop_id, (_, stored) in marks.items()},
        )
        self.assertEqual(
            PropertyLand.objects.get(prop_id=PROP).land_use_description, "CA\xd1ON SITE"
        )

    def test_a_nul_character_in_a_text_stops_the_import(self):
        message = "A string literal cannot contain NUL (0x00) characters."
        for filename, text in (
            (INFO, b"TARGET OWNER"),
            (ENTITIES, entity_info_line(PROP, entity_code="CAD").encode()[:113]),
        ):
            with self.subTest(filename):
                self.stage({ENTITIES: lambda lines: [entity_info_line(PROP, entity_code="CAD")]})
                self.replace_bytes(filename, text, text[:-1] + b"\0")

                with self.assertRaisesMessage(ValueError, message):
                    self.load()

                operation = ImportOperation.objects.latest("started_at")
                self.assertEqual(operation.errors, [message])
                self.assertFalse(PropertyAccount.objects.exists())

    def test_a_blank_text_is_empty_and_a_blank_number_is_null(self):
        blank = " " * 199
        self.publish(
            {
                INFO: lambda lines: [
                    line[:12] + " " * 5 + line[17:22] + " " * 586 + line[608:678] + " " * 9036
                    for line in lines
                ],
                LAND: lambda lines: [line[:28] + blank[28:] for line in lines],
                IMPROVEMENTS: lambda lines: [line[:28] + blank[28:114] for line in lines],
                DETAILS: lambda lines: [line[:40] + " " * 582 for line in lines],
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
        self.assertIsNotNone(account.ingested_at)
        land = PropertyLand.objects.get(prop_id=PROP)
        self.assertEqual((land.land_use_code, land.land_use_description), ("", ""))
        self.assertEqual((land.acreage, land.land_value), (None, None))
        improvement = PropertyImprovement.objects.get(prop_id=PROP)
        self.assertEqual(
            (improvement.improvement_type, improvement.improvement_description), ("", "")
        )
        detail = PropertyImprovementDetail.objects.get(prop_id=PROP, detail_seq=1)
        self.assertEqual(
            (detail.detail_description, detail.detail_class_code, detail.detail_unit), ("", "", "")
        )
        self.assertEqual((detail.detail_value, detail.detail_quantity), (None, None))

    def test_amounts_are_rounded_to_cents_half_away_from_zero(self):
        cases = {"1.005": "1.01", "-1.005": "-1.01", "1.00499": "1.00", "1E2": "100.00"}
        self.publish(
            {
                DETAILS: instead(
                    *(
                        improvement_detail_line(seq=seq, description="GARAGE", value=value)
                        for seq, value in enumerate(cases, 1)
                    )
                )
            }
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
                attr_line(prop_id, seq=seq, attribute_type=name, attribute_value=value)
                for seq, (name, value) in enumerate(pairs, 1)
            ]

        candidate = self.publish(
            {
                ATTRIBUTES: instead(
                    *rows(FOURTH, ("Plumbing", "10"), ("Factor 1", "A")),
                    *rows(THIRD, ("Fireplace", "1P1"), ("Fireplace", "1P1"), ("Plumbing", "8")),
                    *rows(
                        SECOND,
                        ("Foundation", ""),
                        ("Number of Rooms", ""),
                    ),
                    *rows(
                        PROP,
                        ("Exterior Wall", ""),
                        ("Exterior Wall", "B2"),
                        ("Exterior Wall", "C3"),
                        ("Roof Style", "H"),
                        ("Roof Covering", "C"),
                        ("Number of Bedrooms", "many"),
                        ("Number of Bedrooms", "3"),
                        ("Number of Bedrooms", "none"),
                        ("Plumbing", "2/1"),
                        ("Plumbing", "3.5"),
                        ("Fireplace", ""),
                    ),
                )
            }
        )

        names = (
            *("prop_id", "exterior_wall", "roof_covering", "foundation", "flooring"),
            *("bedrooms", "room_count", "bathrooms", "half_baths"),
        )
        self.assertEqual(
            # A home whose only rows are unreadable or of another type has no row here.
            list(PropertyBuildingCharacteristic.objects.order_by("pk").values_list(*names)),
            [
                (SECOND, "", "", "", "", None, None, None, None),
                (PROP, "B2", "H", "", "", 3, None, Decimal("2.00"), 1),
            ],
        )
        self.assertEqual(
            list(
                PropertyExtraFeature.objects.order_by("pk").values_list(
                    "prop_id", "detail_seq", "feature_type", "feature_value"
                )
            ),
            [
                (THIRD, 1, "Fireplace", "1P1"),
                (THIRD, 2, "Fireplace", "1P1"),
                (PROP, 11, "Fireplace", ""),
            ],
        )
        metrics = candidate.evidence["cad"]
        self.assertEqual(metrics[ATTRIBUTES], 5)
        self.assertEqual(metrics["unparseable_bathrooms"], 2)
        self.assertEqual(metrics["unparseable_numeric_attributes"], 1)


class StoredRowsTests(StoredRollTestCase):
    def test_the_rows_get_their_numbers_in_the_order_of_the_file(self):
        def shuffled(lines: list[str]) -> list[str]:
            """With a copy of the first row in the middle, which is stored once."""
            mixed = lines[1::2] + lines[::2]
            return [*mixed[:2], mixed[0], *mixed[2:]]

        fireplaces = [
            attr_line(prop_id, seq=seq, attribute_type="Fireplace", attribute_value="1")
            for prop_id in HOMES
            for seq in (2, 1)
        ]
        files: dict[str, Edit] = dict.fromkeys(LOAD_ORDER, shuffled)
        files[ATTRIBUTES] = lambda lines: shuffled([*lines, *fireplaces])
        self.publish(files)

        def in_file(filename: str, *fields: slice) -> list[tuple[str, ...]]:
            with zipfile.ZipFile(self.roll) as archive:
                (member,) = (name for name in archive.namelist() if name.endswith(filename))
                lines = archive.read(member).decode().splitlines()
            rows = (tuple(line[part].strip() for part in fields) for line in lines)
            return list(dict.fromkeys(rows))

        def stored(model, *columns: str) -> list[tuple[str, ...]]:
            return [
                tuple(numbered(value) if isinstance(value, int) else value for value in row)
                for row in model.objects.order_by("pk").values_list(*columns)
            ]

        prop, imp, seq = slice(0, 12), slice(16, 28), slice(28, 40)
        for model, columns, expected in (
            (PropertyAccount, ("prop_id",), in_file(INFO, prop)),
            (PropertyLand, ("prop_id", "land_seq"), in_file(LAND, prop, slice(16, 28))),
            (PropertyImprovement, ("prop_id", "imp_id"), in_file(IMPROVEMENTS, prop, imp)),
            (
                PropertyImprovementDetail,
                ("prop_id", "imp_id", "detail_seq"),
                in_file(DETAILS, prop, imp, seq),
            ),
            (
                PropertyJurisdictionExemption,
                ("account_number", "tax_unit_code"),
                in_file(ENTITIES, prop, slice(53, 63)),
            ),
            (PropertyBuildingCharacteristic, ("prop_id", "imp_id"), in_file(ATTRIBUTES, prop, imp)),
            (
                PropertyExtraFeature,
                ("feature_type", "prop_id", "detail_seq"),
                [
                    row
                    for row in in_file(ATTRIBUTES, slice(52, 77), prop, seq)
                    if row[0] == "Fireplace"
                ],
            ),
        ):
            with self.subTest(model.__name__):
                self.assertNotEqual(expected, sorted(expected))
                self.assertEqual(stored(model, *columns), expected)

    def test_the_counts_the_order_of_the_files_and_the_warnings_about_copies(self):
        self.stage(
            {
                filename: lambda lines: [*lines, lines[0]]
                for filename in (ATTRIBUTES, ENTITIES, LAND, INFO)
            }
        )

        operation = self.load()

        candidate = ImportCandidate.objects.get(operation=operation)
        self.assertEqual(
            candidate.evidence["cad"],
            {
                INFO: 4,
                LAND: 4,
                IMPROVEMENTS: 4,
                DETAILS: 8,
                ENTITIES: 8,
                ATTRIBUTES: 4,
                "unparseable_bathrooms": 4,
            },
        )
        self.assertEqual(
            candidate.evidence["population"],
            {
                "propertyaccount": 4,
                "propertyland": 4,
                "propertyimprovement": 4,
                "propertyimprovementdetail": 8,
                "propertybuildingcharacteristic": 4,
                "propertyextrafeature": 0,
            },
        )
        prefix = "2026-07-23_003457_"
        self.assertEqual(
            [text for text in operation.warnings if "dropped" in text],
            [
                f"{prefix}{filename}: dropped 1 exact duplicate source rows"
                for filename in (INFO, LAND, ENTITIES, ATTRIBUTES)
            ],
        )
        self.assertEqual(
            [
                Path(source["path"]).name
                for source in candidate.sources
                if source["path"].endswith(".TXT")
            ],
            [prefix + filename for filename in LOAD_ORDER],
        )

    def test_a_load_replaces_only_the_rows_of_its_year_and_county(self):
        fireplace = attr_line(PROP, attribute_type="Fireplace", attribute_value="1")
        with_feature: dict[str, Edit] = {ATTRIBUTES: lambda lines: [*lines, fireplace]}
        self.publish(with_feature)
        for model in YEAR_MODELS:
            for row in list(model.objects.all()):
                row.pk = None
                row.tax_year = YEAR - 1
                row.save()
        earlier_facts = {"year_built": 1901}
        PropertyImprovement.objects.filter(tax_year=YEAR - 1).update(**earlier_facts)
        PropertyAccount.objects.filter(tax_year=YEAR - 1).update(
            living_area=1, assessed_value=1, class_code="1", **earlier_facts
        )
        for tax_year in (YEAR, YEAR - 1):
            PropertyJurisdictionExemption.objects.create(
                county="harris", account_number=PROP, tax_year=tax_year, tax_unit_code="CAD"
            )
        first = BrazoriaPropertySnapshot.objects.get()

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

        self.publish(with_feature, assessed=310000)

        for model in YEAR_MODELS:
            with self.subTest(model.__name__):
                self.assertCountEqual(rows(model, tax_year=YEAR - 1), earlier[model])
                self.assertEqual(len(rows(model, tax_year=YEAR)), counts[model])
        self.assertEqual(
            PropertyJurisdictionExemption.objects.get(county="harris", tax_year=YEAR).tax_unit_code,
            "CAD",
        )
        self.assertEqual(
            set(
                PropertyAccount.objects.filter(tax_year=YEAR).values_list(
                    "assessed_value", flat=True
                )
            ),
            {Decimal("310000.00")},
        )
        snapshots = BrazoriaPropertySnapshot.objects.order_by("pk")
        self.assertEqual(list(snapshots.values_list("is_active", flat=True)), [False, True])
        self.assertEqual(snapshots[0].pk, first.pk)

    def test_an_interruption_of_the_load_is_recorded_as_one(self):
        self.stage()

        with (
            patch(
                "counties.brazoria.cad_refresh.whole_property_rank", side_effect=KeyboardInterrupt
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.load()

        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.errors, ["Interrupted (KeyboardInterrupt)"])
        self.assertEqual(ImportCandidate.objects.get().state, "blocked")
        self.assertFalse(PropertyAccount.objects.exists())


class StagedIndexTests(StoredRollTestCase):
    MOMENTS = {
        "first write": f'DELETE FROM "{PropertyAccount._meta.db_table}"',
        "updates": "UPDATE brazoria_cad_propertyaccount",
        "counts": f'SELECT COUNT(*) AS "__count" FROM "{PropertyAccount._meta.db_table}"',
    }

    def is_staged(self) -> bool:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_schema() <> 'public'")
            return cursor.fetchone()[0]

    def staged_indexes(self) -> frozenset[str]:
        """The secondary indexes of every staged table."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relnamespace = current_schema()::regnamespace AND NOT i.indisunique"
            )
            return frozenset(name for (name,) in cursor.fetchall())

    def indexes_during(self, command: str) -> dict[str, set[frozenset[str]]]:
        """The indexes that the staged tables have each time that an import does these things."""
        found: dict[str, set[frozenset[str]]] = {}

        def watch(execute, sql, params, many, context):
            for moment, start in self.MOMENTS.items():
                if str(sql).strip().startswith(start) and self.is_staged():
                    found.setdefault(moment, set()).add(self.staged_indexes())
            return execute(sql, params, many, context)

        with connection.execute_wrapper(watch):
            candidate = ImportCandidate.objects.get(operation=self.load(command))
        # Publication refuses staged indexes that are not those of the published tables.
        self._review_and_apply(candidate.pk)
        return found

    def test_a_load_of_the_roll_builds_the_indexes_after_its_last_write(self):
        self.stage()
        parcels = [{"prop_id": int(prop_id)} for prop_id in HOMES]
        write_parcel_zip(self.downloads / "brazoria_parcels_w_owner.zip", parcels)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_class t ON t.oid = i.indrelid WHERE NOT i.indisunique AND t.relname IN "
                "('data_propertyjurisdictionexemption', 'brazoria_cad_brazoriapropertysnapshot', "
                "'brazoria_cad_propertyaccount', 'brazoria_cad_propertyland', "
                "'brazoria_cad_propertyimprovement', 'brazoria_cad_propertyimprovementdetail', "
                "'brazoria_cad_propertybuildingcharacteristic', "
                "'brazoria_cad_propertyextrafeature') AND c.relnamespace = 'public'::regnamespace"
            )
            every = frozenset(name for (name,) in cursor.fetchall())
        self.assertGreater(len(every), 30)

        for command in ("refresh_brazoria_annual", "load_brazoria_cad"):
            with self.subTest(command):
                self.assertEqual(
                    self.indexes_during(command),
                    {"first write": {frozenset()}, "updates": {frozenset()}, "counts": {every}},
                )
        with self.subTest("load_brazoria_gis"):
            self.assertEqual(
                self.indexes_during("load_brazoria_gis"), {"updates": {every}, "counts": {every}}
            )
