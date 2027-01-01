"""How an import reads the fixed-width files of a certified roll, and which it refuses (#725).

Each test builds the files, runs the import and looks at the stored rows or at the refusal.
None calls the reader itself, so they hold for any reader. The positions are those of BCAD's
layout, written here a second time on purpose: 0-based, the end not included.
"""

from __future__ import annotations

import zipfile
from decimal import Decimal
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import DataError

from counties.brazoria.cad_refresh import CadRefreshStage
from counties.brazoria.models import (
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
)
from counties.brazoria.parsers.pacs import INFO_DESCRIPTION, LAND_DETAIL_DESCRIPTION
from counties.brazoria.tests.helpers import (
    PROP,
    YEAR,
    attr_line,
    entity_info_line,
    improvement_detail_line,
    improvement_info_line,
    info_line,
    land_line,
)
from counties.brazoria.tests.test_stored_roll import (
    ATTRIBUTES,
    DETAILS,
    ENTITIES,
    HOMES,
    IMPROVEMENTS,
    INFO,
    LAND,
    SECOND,
    THIRD,
    YEAR_MODELS,
    Edit,
    StoredRollTestCase,
    instead,
    numbered,
)
from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption

Span = tuple[int, int]

#: The columns of a stored row that each import writes anew.
OWN = ("id", "ingested_at", "created_at", "updated_at")

OWNER: Span = (608, 678)
MAILING_LINES: tuple[Span, ...] = ((693, 753), (753, 813), (813, 873))
MAILING_ZIP5: Span = (978, 983)
MAILING_ZIP4: Span = (983, 987)
SITUS_NUMBER: Span = (4459, 4474)
SITUS_PREFIX: Span = (1039, 1049)
SITUS_STREET: Span = (1049, 1099)
SITUS_SUFFIX: Span = (1099, 1109)
SITUS_UNIT: Span = (4474, 4479)
SITUS_ZIP: Span = (1139, 1149)
LAND_HOMESTEAD: Span = (1795, 1810)
LAND_OTHER: Span = (1810, 1825)
IMPROVEMENT_HOMESTEAD: Span = (1825, 1840)
IMPROVEMENT_OTHER: Span = (1840, 1855)
INFO_ASSESSED: Span = (1945, 1960)
TOTAL_VALUE: Span = (4213, 4227)
KEY: Span = (0, 12)
LAND_YEAR: Span = (12, 16)
LAND_SEQ: Span = (16, 28)
LAND_DESCRIPTION: Span = (38, 63)
ACREAGE: Span = (69, 83)
LAND_VALUE: Span = (140, 154)
#: A column of a land row that no field covers.
LAND_UNREAD: Span = (160, 161)
DETAIL_YEAR_BUILT: Span = (85, 89)

KEY_YEAR = "CAD preflight failed PACS key/year integrity for {}."


def put(line: str, values: dict[Span, str]) -> str:
    """The line with these texts in these columns, which they need not fill."""
    for (start, end), value in values.items():
        assert len(value) <= end - start, f"{value!r} does not fit {start}:{end}"
        line = line[:start] + value.ljust(end - start) + line[end:]
    return line


def filled(line: str, values: dict[Span, str]) -> str:
    """The line with these fields filled from edge to edge, and a ``~`` in each column beside
    them that is no field's own. A reader that is one column off shows it."""
    own = {column for start, end in values for column in range(start, end)}
    for (start, end), value in values.items():
        assert len(value) == end - start, f"{value!r} does not fill {start}:{end}"
        for column in (start - 1, end):
            if column not in own and 0 <= column < len(line):
                line = put(line, {(column, column + 1): "~"})
    return put(line, values)


def text(letter: str, span: Span) -> str:
    """A text as wide as the field, with other letters at its two ends."""
    return "<" + letter * (span[1] - span[0] - 2) + ">"


def row(number: int, values: dict[Span, str]) -> Edit:
    """Change one row, counted from 1."""
    return lambda lines: [
        put(line, values) if index == number else line for index, line in enumerate(lines, 1)
    ]


def malformed(field: str, filename: str, number: int = 1) -> str:
    return f"Malformed numeric {field} in {filename}, row {number}."


def wrong_length(filename: str, line: int, length: int, others: int) -> str:
    return (
        f"CAD preflight failed PACS record length for {filename}, line {line}: {length:,} "
        f"characters, but the file's records have {others:,}."
    )


class RollReadingTestCase(StoredRollTestCase):
    def dry_run(self) -> ImportOperation:
        flags = ("--year", str(YEAR), "--skip-download", "--dry-run")
        call_command("load_brazoria_cad", *flags, stdout=StringIO(), stderr=StringIO())
        return ImportOperation.objects.latest("started_at")

    def assert_refused(self, message: str) -> None:
        with self.assertRaises(CommandError) as refusal:
            self.dry_run()
        self.assertEqual(str(refusal.exception), message)

    def in_latin_1(self, filename: str) -> None:
        """BCAD writes one byte for each character, where ``stage`` writes UTF-8."""
        self.change_member(filename, lambda content: content.decode().encode("latin-1"))

    def remove_members(self, *filenames: str) -> None:
        with zipfile.ZipFile(self.roll) as source:
            members = {name: source.read(name) for name in source.namelist()}
        with zipfile.ZipFile(self.roll, "w") as target:
            for name, content in members.items():
                if not name.endswith(filenames):
                    target.writestr(name, content)


class FieldPositionTests(RollReadingTestCase):
    """Every field that is read, filled from edge to edge, beside columns that are not read."""

    def test_the_fields_of_a_property(self):
        # Land, improvements, the homestead cap, the assessed value, the total and the other cap.
        money = {
            LAND_HOMESTEAD: "100000000000.25",
            LAND_OTHER: "200000000000.50",
            IMPROVEMENT_HOMESTEAD: "300000000000.25",
            IMPROVEMENT_OTHER: "400000000000.25",
            (1930, 1945): "500000000000.75",
            INFO_ASSESSED: "600000000000.75",
            TOTAL_VALUE: "70000000000.75",
            (9067, 9082): "800000000000.75",
        }
        situs_city, mailing_city, mailing_state = (1109, 1139), (873, 923), (923, 973)
        texts = {
            OWNER: text("O", OWNER),
            MAILING_LINES[0]: text("A", MAILING_LINES[0]),
            MAILING_LINES[1]: text("B", MAILING_LINES[1]),
            MAILING_LINES[2]: text("C", MAILING_LINES[2]),
            mailing_city: text("M", mailing_city),
            mailing_state: text("S", mailing_state),
            MAILING_ZIP5: "77515",
            MAILING_ZIP4: "1234",
            SITUS_NUMBER: text("1", SITUS_NUMBER),
            SITUS_PREFIX: text("P", SITUS_PREFIX),
            SITUS_STREET: text("R", SITUS_STREET),
            SITUS_SUFFIX: text("X", SITUS_SUFFIX),
            SITUS_UNIT: text("U", SITUS_UNIT),
            situs_city: text("T", situs_city),
            SITUS_ZIP: "77516-5678",
        }
        fixed = {KEY: PROP, (12, 17): "<KKK>", (17, 22): f"0{YEAR}"}
        self.publish({INFO: lambda lines: [filled(lines[0], fixed | texts | money), *lines[1:]]})

        stored = PropertyAccount.objects.get(prop_id=PROP)
        for field, value in {
            "property_type": "<KKK>",
            "owner_name": texts[OWNER],
            "mailing_address": " ".join(texts[span] for span in MAILING_LINES),
            "mailing_city": texts[mailing_city],
            "mailing_state": texts[mailing_state],
            "mailing_zip": "77515-1234",
            "situs_address": " ".join(
                texts[span]
                for span in (SITUS_NUMBER, SITUS_PREFIX, SITUS_STREET, SITUS_SUFFIX, SITUS_UNIT)
            ),
            "situs_city": texts[situs_city],
            "situs_zip": "77516-5678",
            "land_value": Decimal("300000000000.75"),
            "improvement_value": Decimal("700000000000.50"),
            "homestead_cap_amount": Decimal("500000000000.75"),
            "circuit_breaker_cap_amount": Decimal("800000000000.75"),
            "total_value": Decimal("70000000000.75"),
        }.items():
            with self.subTest(field):
                self.assertEqual(getattr(stored, field), value)

    def test_the_fields_of_a_land_row(self):
        code, description = (28, 38), LAND_DESCRIPTION
        values = {
            KEY: PROP,
            LAND_YEAR: str(YEAR),
            LAND_SEQ: "000000000007",
            code: text("C", code),
            description: text("D", description),
            ACREAGE: "123456789012.0",
            LAND_VALUE: "12345678901.25",
        }
        self.publish({LAND: instead(filled(land_line(), values))})

        self.assertEqual(
            PropertyLand.objects.values_list(
                "prop_id",
                "land_seq",
                "land_use_code",
                "land_use_description",
                "acreage",
                "land_value",
            ).get(),
            (
                PROP,
                7,
                values[code],
                values[description],
                Decimal("12345678.9012"),
                Decimal("12345678901.25"),
            ),
        )

    def test_the_fields_of_an_improvement(self):
        imp_id, kind, description = (16, 28), (28, 38), (38, 63)
        values = {
            KEY: PROP,
            (12, 16): str(YEAR),
            imp_id: text("I", imp_id),
            kind: text("K", kind),
            description: text("D", description),
        }
        self.publish({IMPROVEMENTS: instead(filled(improvement_info_line(), values))})

        self.assertEqual(
            PropertyImprovement.objects.values_list(
                "prop_id", "imp_id", "improvement_type", "improvement_description"
            ).get(),
            (PROP, values[imp_id], values[kind], values[description]),
        )

    def test_the_fields_of_an_improvement_detail(self):
        imp_id, description, class_code, unit = (16, 28), (50, 75), (75, 85), (122, 622)
        values = {
            KEY: PROP,
            (12, 16): str(YEAR),
            imp_id: text("I", imp_id),
            (28, 40): "000000000008",
            description: "MAIN AREA " + "D" * 14 + ">",
            class_code: text("C", class_code),
            DETAIL_YEAR_BUILT: "1987",
            (93, 108): "000012345678.25",
            (108, 122): "12345678901.50",
            unit: text("U", unit),
        }
        self.publish(
            {
                IMPROVEMENTS: instead(improvement_info_line(imp_id=values[imp_id])),
                DETAILS: instead(filled(improvement_detail_line(), values)),
            }
        )

        self.assertEqual(
            PropertyImprovementDetail.objects.values_list(
                "prop_id",
                "imp_id",
                "detail_seq",
                "detail_description",
                "detail_class_code",
                "detail_quantity",
                "detail_value",
                "detail_unit",
            ).get(),
            (
                PROP,
                values[imp_id],
                8,
                values[description],
                values[class_code],
                Decimal("12345678.25"),
                Decimal("12345678901.50"),
                values[unit],
            ),
        )
        # The year is stored with the improvement and, as the class and the area, with the home.
        self.assertEqual(PropertyImprovement.objects.get().year_built, 1987)
        home = PropertyAccount.objects.get(prop_id=PROP)
        self.assertEqual(
            (home.year_built, home.class_code, home.living_area),
            (1987, values[class_code], Decimal("12345678.25")),
        )

    def test_the_fields_of_an_attribute(self):
        imp_id, kind, value = (16, 28), (52, 77), (77, 87)
        values = {
            KEY: PROP,
            (12, 16): str(YEAR),
            imp_id: text("I", imp_id),
            (28, 40): "000000000009",
            kind: "Fireplace".ljust(25),
            value: text("V", value),
        }
        blank = attr_line(attribute_type="", attribute_value="")
        wall = values | {kind: "Exterior Wall".ljust(25)}
        unknown = values | {kind: text("K", kind)}
        self.publish({ATTRIBUTES: instead(*(filled(blank, each) for each in (values, wall)))})

        self.assertEqual(
            PropertyExtraFeature.objects.values_list(
                "prop_id", "imp_id", "detail_seq", "feature_type", "feature_value"
            ).get(),
            (PROP, values[imp_id], 9, "Fireplace", values[value]),
        )
        self.assertEqual(
            PropertyBuildingCharacteristic.objects.values_list(
                "prop_id", "imp_id", "exterior_wall"
            ).get(),
            (PROP, values[imp_id], values[value]),
        )

        self.stage({ATTRIBUTES: instead(filled(blank, unknown))})
        (warning,) = (each for each in self.load().warnings if "<" in each)
        self.assertIn(f"{unknown[kind]} (1)", warning)

    def test_the_fields_of_a_taxing_unit(self):
        code, name = (53, 63), (63, 113)
        values = {
            KEY: PROP,
            (12, 17): f"0{YEAR}",
            (41, 53): "000000000049",
            code: text("C", code),
            name: text("N", name),
            (148, 163): "460000000001.00",
            (163, 178): "100000000000.10",
            (298, 313): "110000000000.20",
            (313, 328): "120000000000.30",
            (328, 343): "130000000000.40",
            (388, 403): "460000000001.00",
            (403, 418): "460000000001.00",
        }
        self.publish({ENTITIES: instead(filled(entity_info_line(), values))})

        rows = PropertyJurisdictionExemption.objects.exclude(exemption_code="")
        whole, taxable = Decimal("460000000001.00"), Decimal("100000000000.10")
        self.assertEqual(
            set(
                rows.values_list(
                    "account_number",
                    "tax_unit_code",
                    "tax_unit_name",
                    "exemption_code",
                    "exemption_amount",
                    "taxable_value",
                    "assessed_value",
                )
            ),
            {
                (PROP, values[code], values[name], kind, Decimal(amount), taxable, whole)
                for kind, amount in (
                    ("HS", "110000000000.20"),
                    ("OV65", "120000000000.30"),
                    ("DP", "130000000000.40"),
                )
            },
        )
        self.assertEqual(PropertyAccount.objects.get(prop_id=PROP).assessed_value, whole)

    def test_a_letter_in_the_first_or_last_column_of_a_number_is_refused(self):
        """For the numbers that are checked but not stored too, such as the assessed value of the
        account file, which the one of the entity file replaces."""
        numbers: dict[str, dict[str, Span]] = {
            INFO: {
                "land_homestead_value": LAND_HOMESTEAD,
                "land_non_homestead_value": LAND_OTHER,
                "improvement_homestead_value": IMPROVEMENT_HOMESTEAD,
                "improvement_non_homestead_value": IMPROVEMENT_OTHER,
                "homestead_cap_amount": (1930, 1945),
                "assessed_value": INFO_ASSESSED,
                "total_value": TOTAL_VALUE,
                "circuit_breaker_cap_amount": (9067, 9082),
            },
            LAND: {"land_seq": LAND_SEQ, "acreage": ACREAGE, "land_value": LAND_VALUE},
            DETAILS: {
                "detail_seq": (28, 40),
                "year_built": DETAIL_YEAR_BUILT,
                "detail_quantity": (93, 108),
                "detail_value": (108, 122),
            },
            ATTRIBUTES: {"detail_seq": (28, 40)},
            ENTITIES: {
                "assessed_value": (148, 163),
                "taxable_value": (163, 178),
                "hs_amt": (298, 313),
                "ov65_amt": (313, 328),
                "dp_amt": (328, 343),
                "market_value": (388, 403),
                "appraised_value": (403, 418),
            },
        }
        for filename, fields in numbers.items():
            for field, (start, end) in fields.items():
                for column in (start, end - 1):
                    with self.subTest(filename=filename, field=field, column=column):
                        self.stage({filename: row(1, {(column, column + 1): "x"})})
                        self.assert_refused(malformed(field, filename))

    def test_a_tax_year_of_another_width_is_not_this_year(self):
        """Two of the files have five columns for it."""
        for filename, span in ((INFO, (17, 22)), (ENTITIES, (12, 17))):
            for year in (f"1{YEAR}", f"{YEAR}0"):
                with self.subTest(filename=filename, year=year):
                    self.stage({filename: row(1, {span: year})})
                    self.assert_refused(KEY_YEAR.format(filename))


class ValueTests(RollReadingTestCase):
    def test_ways_to_write_a_number(self):
        cases: dict[tuple[Span, str], Decimal | int | None] = {
            (ACREAGE, "00000000002500"): Decimal("0.25"),
            (ACREAGE, "1"): Decimal("0.0001"),
            (ACREAGE, "15000.5"): Decimal("1.5001"),
            (ACREAGE, "2E4"): Decimal(2),
            (ACREAGE, "-2500"): Decimal("-0.25"),
            (ACREAGE, "1_0000"): Decimal(1),
            (ACREAGE, "0"): Decimal(0),
            (ACREAGE, ""): None,
            (LAND_VALUE, "00000000050000"): Decimal(50000),
            (LAND_VALUE, "  50000"): Decimal(50000),
            (LAND_VALUE, "1_000.50"): Decimal("1000.50"),
            (LAND_VALUE, "5E4"): Decimal(50000),
            (LAND_VALUE, "1.5e+3"): Decimal(1500),
            (LAND_VALUE, "+7"): Decimal(7),
            (LAND_VALUE, "-7.25"): Decimal("-7.25"),
            (LAND_VALUE, ".5"): Decimal("0.5"),
            (LAND_VALUE, "5."): Decimal(5),
            (LAND_VALUE, "0000"): Decimal(0),
            (LAND_VALUE, ""): None,
            # A space of latin-1 and a tab are blanks too.
            (LAND_VALUE, "\xa0\t7\xa0"): Decimal(7),
        }
        rows = [put(land_line(seq=seq), {span: raw}) for seq, (span, raw) in enumerate(cases, 1)]
        self.stage({LAND: instead(*rows)})
        self.in_latin_1(LAND)
        self.publish_staged()

        stored = PropertyLand.objects.in_bulk(field_name="pk").values()
        by_seq = {land.land_seq: land for land in stored}
        self.assertEqual(len(by_seq), len(cases))
        for seq, ((span, raw), value) in enumerate(cases.items(), 1):
            with self.subTest(raw=raw, span=span):
                land = by_seq[seq]
                self.assertEqual(land.acreage if span == ACREAGE else land.land_value, value)

    def test_a_number_that_cannot_be_read_is_refused(self):
        whole = ("-7", "+7", "7.0", "2E3", "1_9", "x", "\xb2", "NaN")
        amount = ("x", "1,000", "$5", "1 000", "1-", "NaN", "sNaN", "Infinity", "-Infinity", "0x1")
        for filename, field, span, raws in (
            (LAND, "land_seq", LAND_SEQ, whole),
            (DETAILS, "year_built", DETAIL_YEAR_BUILT, whole),
            (LAND, "land_value", LAND_VALUE, amount),
            (LAND, "acreage", ACREAGE, (*amount, "9E9999999")),
            (INFO, "land_homestead_value", LAND_HOMESTEAD, ("x", "sNaN", "Infinity")),
        ):
            for raw in raws:
                with self.subTest(field=field, raw=raw):
                    self.stage({filename: row(2, {span: raw})})
                    self.in_latin_1(filename)
                    self.assert_refused(malformed(field, filename, 2))

    def test_a_number_that_does_not_fit_its_column_is_refused(self):
        for filename, field, span, largest, too_large in (
            (LAND, "land_seq", LAND_SEQ, "2147483647", "2147483648"),
            (LAND, "acreage", ACREAGE, "999999999999.4", "999999999999.5"),
            (LAND, "land_value", LAND_VALUE, "999999999999.9", "1000000000000"),
            (INFO, "assessed_value", INFO_ASSESSED, "999999999999.99", "1000000000000"),
        ):
            with self.subTest(field=field):
                self.stage({filename: row(1, {span: largest})})
                self.assertEqual(self.dry_run().status, "completed")
                self.stage({filename: row(1, {span: too_large})})
                self.assert_refused(malformed(field, filename))

        with self.subTest("only the sum is too large"):
            half = {LAND_HOMESTEAD: "500000000000", LAND_OTHER: "500000000000"}
            self.stage({INFO: row(1, half)})
            self.assert_refused(malformed("land_value", INFO))

    def test_a_blank_or_zero_row_number_or_year(self):
        self.publish(
            {
                LAND: instead(
                    put(land_line(PROP), {LAND_SEQ: ""}),
                    put(land_line(SECOND), {LAND_SEQ: "000000000000"}),
                    put(land_line(THIRD), {LAND_SEQ: "  7"}),
                ),
                DETAILS: instead(
                    put(improvement_detail_line(PROP), {DETAIL_YEAR_BUILT: ""}),
                    put(improvement_detail_line(SECOND), {DETAIL_YEAR_BUILT: "0000"}),
                    put(improvement_detail_line(THIRD), {DETAIL_YEAR_BUILT: " 980"}),
                ),
            }
        )

        self.assertEqual(
            dict(PropertyLand.objects.values_list("prop_id", "land_seq")),
            {PROP: 0, SECOND: 0, THIRD: 7},
        )
        years = PropertyAccount.objects.filter(prop_id__in=(PROP, SECOND, THIRD))
        self.assertEqual(
            dict(years.values_list("prop_id", "year_built")), {PROP: None, SECOND: None, THIRD: 980}
        )

    def test_land_and_improvements_add_two_amounts_or_are_unknown(self):
        cases: dict[tuple[str, str], Decimal | None] = {
            ("10.25", "20.50"): Decimal("30.75"),
            ("10", "0"): Decimal(10),
            ("", "20"): None,
            ("10", ""): None,
        }
        pairs = {
            "land_value": (LAND_HOMESTEAD, LAND_OTHER),
            "improvement_value": (IMPROVEMENT_HOMESTEAD, IMPROVEMENT_OTHER),
        }
        for field, spans in pairs.items():
            with self.subTest(field):
                self.publish(
                    {
                        INFO: instead(
                            *(
                                put(info_line(prop), dict(zip(spans, raws, strict=True)))
                                for prop, raws in zip(HOMES, cases, strict=True)
                            )
                        )
                    }
                )
                self.assertEqual(
                    dict(PropertyAccount.objects.values_list("prop_id", field)),
                    dict(zip(HOMES, cases.values(), strict=True)),
                )

    def test_runs_of_blanks_in_a_text_become_one_space(self):
        self.stage(
            {LAND: instead(put(land_line(), {LAND_DESCRIPTION: " \tA  B\t\xa0 C\x0bD\x85E\xa0"}))}
        )
        self.in_latin_1(LAND)
        self.publish_staged()
        self.assertEqual(PropertyLand.objects.get().land_use_description, "A B C D E")

    def test_the_address_of_a_property_is_its_parts_without_the_empty_ones(self):
        parts = (SITUS_NUMBER, SITUS_PREFIX, SITUS_STREET, SITUS_SUFFIX, SITUS_UNIT)
        addresses = (
            ("100-A", "N", "COUNTY  ROAD 4", "RD", "B2"),
            ("", "", "MAIN", "ST", ""),
            ("100 1/2", "", "MAIN", "", "7"),
            ("", "", "", "", ""),
        )
        self.publish(
            {
                INFO: instead(
                    *(
                        put(info_line(prop), dict(zip(parts, address, strict=True)))
                        for prop, address in zip(HOMES, addresses, strict=True)
                    )
                )
            }
        )
        self.assertEqual(
            dict(PropertyAccount.objects.values_list("prop_id", "situs_address")),
            dict(
                zip(
                    HOMES,
                    ("100-A N COUNTY ROAD 4 RD B2", "MAIN ST", "100 1/2 MAIN 7", ""),
                    strict=True,
                )
            ),
        )

    def test_the_mailing_address_is_its_lines_without_the_empty_ones(self):
        addresses = (
            ("C/O SOMEONE", "", "PO BOX 1"),
            ("", "1  MAIN ST", ""),
            ("A", "B", "C"),
            ("", "", ""),
        )
        self.publish(
            {
                INFO: instead(
                    *(
                        put(info_line(prop), dict(zip(MAILING_LINES, address, strict=True)))
                        for prop, address in zip(HOMES, addresses, strict=True)
                    )
                )
            }
        )
        self.assertEqual(
            dict(PropertyAccount.objects.values_list("prop_id", "mailing_address")),
            dict(zip(HOMES, ("C/O SOMEONE PO BOX 1", "1 MAIN ST", "A B C", ""), strict=True)),
        )

    def test_a_zip_of_the_property_is_kept_only_when_it_is_known(self):
        zips = {
            "77515": "77515",
            "77515-1234": "77515-1234",
            " 77515": "77515",
            "00000": "",
            "00000-1234": "",
            "0": "",
            "7751": "",
            "775151234": "",
            "77515-": "",
            "77515-123": "",
            "77515 1234": "",
            "7751A": "",
            "": "",
        }
        props = [numbered(40001 + index) for index in range(len(zips))]
        rows = (
            put(info_line(prop), {SITUS_ZIP: raw}) for prop, raw in zip(props, zips, strict=True)
        )
        self.publish({INFO: instead(*rows)}, identities=tuple(props))
        self.assertEqual(
            dict(PropertyAccount.objects.values_list("prop_id", "situs_zip")),
            dict(zip(props, zips.values(), strict=True)),
        )

    def test_a_mailing_zip_has_its_last_four_digits_only_after_the_first_five(self):
        zips = {("77515", "1234"): "77515-1234", ("77515", ""): "77515", ("", "1234"): ""}
        # It is not checked as the other one is.
        zips["0000", "0"] = "0000-0"
        rows = (
            put(info_line(prop), {MAILING_ZIP5: zip5, MAILING_ZIP4: zip4})
            for prop, (zip5, zip4) in zip(HOMES, zips, strict=True)
        )
        self.publish({INFO: instead(*rows)})
        self.assertEqual(
            dict(PropertyAccount.objects.values_list("prop_id", "mailing_zip")),
            dict(zip(HOMES, zips.values(), strict=True)),
        )

    def test_which_plumbing_values_are_bath_counts(self):
        cases: dict[str, tuple[int, int] | None] = {
            "2/1": (2, 1),
            "2\\1": (2, 1),
            "10/12": (10, 12),
            "1/2": (1, 2),
            "2.5": (2, 1),
            "2 1/2": (2, 1),
            "2   1/2": (2, 1),
            "2-1/2": (2, 1),
            "2,1/2": (2, 1),
            "2, 1/2": (2, 1),
            "2 1/2 EA": (2, 1),
            "2 1/2ea": (2, 1),
            # Brazoria's own values are mostly plain numbers, whose meaning is not known.
            "10": None,
            "2": None,
            "2.0": None,
            "2.50": None,
            ".5": None,
            "2 1/4": None,
            "2 / 1": None,
            "2/": None,
            "2/1/1": None,
            "-2/1": None,
            "TWO": None,
            "\xb2/1": None,
            "": None,
        }
        imp_ids = {raw: numbered(number) for number, raw in enumerate(cases, 1)}
        self.stage(
            {
                ATTRIBUTES: instead(
                    *(
                        attr_line(imp_id=imp_id, attribute_type="Plumbing", attribute_value=raw)
                        for raw, imp_id in imp_ids.items()
                    )
                )
            }
        )
        self.in_latin_1(ATTRIBUTES)
        candidate = self.publish_staged()

        stored = {
            imp_id: (bathrooms, half_baths)
            for imp_id, bathrooms, half_baths in PropertyBuildingCharacteristic.objects.values_list(
                "imp_id", "bathrooms", "half_baths"
            )
        }
        for raw, baths in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(stored.get(imp_ids[raw]), baths)
        unread = list(cases.values()).count(None)
        self.assertEqual(candidate.evidence["cad"]["unparseable_bathrooms"], unread)
        self.assertEqual(
            candidate.operation.warnings,
            [
                f"{unread} 'Plumbing' values in {ATTRIBUTES} were PACS codes or unparseable and "
                "were left null."
            ],
        )


class RecordTests(RollReadingTestCase):
    """Where a record starts and ends."""

    def test_each_line_ending_is_read(self):
        for ending in (b"\r\n", b"\n", b"\r"):
            with self.subTest(ending=ending):
                self.stage()
                for filename in (INFO, LAND, IMPROVEMENTS, DETAILS, ATTRIBUTES, ENTITIES):
                    # The last record has no line ending.
                    self.change_member(
                        filename,
                        lambda content, ending=ending: content.rstrip(b"\n").replace(b"\n", ending),
                    )
                counts = self.dry_run().evidence["cad_inspection"]["records_by_file"]
                self.assertEqual(
                    counts,
                    {INFO: 4, LAND: 4, IMPROVEMENTS: 4, DETAILS: 8, ATTRIBUTES: 12, ENTITIES: 8},
                )

        self.stage()
        self.change_member(LAND, lambda content: content.replace(b"\n", b"\r\n"))
        self.publish_staged()
        self.assertEqual(PropertyLand.objects.filter(land_value=50000).count(), 4)

    def test_a_record_split_by_a_line_break_in_a_field_is_read_whole(self):
        for name, number, pieces, address in (
            ("the first", 1, "1 MAIN\r\nST", "PO BOX 1 1 MAIN ST"),
            ("over three lines", 2, "A\r\nB\nC", "PO BOX 1 A B C"),
            ("a blank line inside", 3, "A\r\n\r\nB", "PO BOX 1 A B"),
            ("the last", 4, "A\rB", "PO BOX 1 A B"),
        ):
            with self.subTest(name):
                split = row(number, {MAILING_LINES[1]: pieces})
                # The fields after the break are still in their place.
                owned = row(number, {SITUS_STREET: "AFTER"})
                self.publish({INFO: lambda lines, split=split, owned=owned: owned(split(lines))})
                stored = PropertyAccount.objects.get(prop_id=HOMES[number - 1])
                self.assertEqual(stored.mailing_address, address)
                self.assertEqual(stored.situs_address, f"{99 + number} AFTER ST")
                self.assertEqual(stored.total_value, 300000)
                self.assertEqual(PropertyAccount.objects.count(), 4)

    def test_a_record_of_another_length_is_refused_with_its_line(self):
        spare = land_line(seq=9)
        cases: dict[str, tuple[Edit, int, int]] = {
            "the last is cut off": (lambda lines: [*lines, spare[:150]], 5, 150),
            "one is cut off": (lambda lines: [lines[0], lines[1][:150], *lines[2:]], 2, 150),
            "one is too long": (lambda lines: [lines[0], lines[1] + " ", *lines[2:]], 2, 200),
            # 198 characters and a line break of one, where the record has 199.
            "the pieces are one short": (
                lambda lines: [lines[0], lines[1][:100], lines[1][102:], *lines[2:]],
                2,
                100,
            ),
            "the pieces are one too long": (
                lambda lines: [lines[0], lines[1][:100], lines[1][100:], *lines[2:]],
                2,
                100,
            ),
        }
        for name, (edit, line, length) in cases.items():
            with self.subTest(name):
                self.stage({LAND: edit})
                self.assert_refused(wrong_length(LAND, line, length, 199))

    def test_the_length_of_the_records_is_the_commonest_of_the_first_thousand_lines(self):
        def lands(count: int, length: int, first: int) -> list[str]:
            return [land_line(seq=first + index)[:length] for index in range(count)]

        for name, rows, message in (
            (
                "the longer of two that are as common",
                [*lands(2, 160, 1), *lands(2, 199, 3)],
                wrong_length(LAND, 1, 160, 199),
            ),
            (
                "the commonest, though shorter",
                [*lands(1, 199, 1), *lands(2, 160, 2)],
                wrong_length(LAND, 1, 199, 160),
            ),
            (
                "what follows the thousandth line does not count",
                [*lands(501, 160, 1), *lands(600, 199, 1001)],
                wrong_length(LAND, 502, 199, 160),
            ),
        ):
            with self.subTest(name):
                self.stage({LAND: instead(*rows)})
                self.assert_refused(message)

    def test_records_that_end_before_the_last_field_are_refused(self):
        older = (
            "This certified export predates the circuit-breaker cap field: the records in "
            f"{INFO} have {{:,}} characters and end before it. Property data can be loaded only "
            "from the 2024 export or a later one."
        )
        for filename, length, message in (
            (INFO, 4478, KEY_YEAR.format(INFO)),
            (INFO, 4479, older.format(4479)),
            (INFO, 9067, older.format(9067)),
            (INFO, 9068, KEY_YEAR.format(INFO)),
            (INFO, 9081, KEY_YEAR.format(INFO)),
            (LAND, 153, KEY_YEAR.format(LAND)),
            (IMPROVEMENTS, 62, KEY_YEAR.format(IMPROVEMENTS)),
            (DETAILS, 621, KEY_YEAR.format(DETAILS)),
            (ATTRIBUTES, 86, KEY_YEAR.format(ATTRIBUTES)),
            (ENTITIES, 417, KEY_YEAR.format(ENTITIES)),
        ):
            with self.subTest(filename=filename, length=length):
                self.stage({filename: lambda lines, length=length: [x[:length] for x in lines]})
                self.assert_refused(message)

    def test_records_that_end_with_the_last_field_are_read(self):
        lengths = {INFO: 9082, LAND: 154, IMPROVEMENTS: 63, ENTITIES: 418}
        self.stage(
            {
                filename: lambda lines, length=length: [line[:length] for line in lines]
                for filename, length in lengths.items()
            }
        )
        self.assertEqual(self.dry_run().status, "completed")

    def test_blank_lines_count_as_lines_and_not_as_rows(self):
        letter = {ACREAGE: "x"}

        def blanks_before(number: int) -> Edit:
            return lambda lines: [*lines[: number - 1], "", "   ", *lines[number - 1 :]]

        self.stage({LAND: blanks_before(2)})
        self.assertEqual(
            self.dry_run().evidence["cad_inspection"]["records_by_file"][LAND], len(HOMES)
        )
        self.stage({LAND: lambda lines: blanks_before(2)(row(3, letter)(lines))})
        self.assert_refused(malformed("acreage", LAND, 3))
        self.stage({LAND: lambda lines: blanks_before(2)(row(3, {KEY: "x"})(lines))})
        self.assert_refused(f"Invalid canonical property key in {LAND}, row 3.")
        self.stage({LAND: lambda lines: blanks_before(2)([*lines[:2], lines[2][:150], lines[3]])})
        self.assert_refused(wrong_length(LAND, 5, 150, 199))

    def test_a_split_record_counts_as_one_row(self):
        broken = row(1, {LAND_DESCRIPTION: "A\nB"})
        self.stage({LAND: lambda lines: broken(row(3, {ACREAGE: "x"})(lines))})
        self.assert_refused(malformed("acreage", LAND, 3))
        self.stage({LAND: lambda lines: broken([*lines[:2], lines[2][:150], lines[3]])})
        self.assert_refused(wrong_length(LAND, 4, 150, 199))


class RefusalTests(RollReadingTestCase):
    """A roll with several problems is refused for the first one only."""

    def test_the_key_and_the_year_of_a_row(self):
        imp_id, unit_code = (16, 28), (53, 63)
        bad_key = "Invalid canonical property key in {}, row 2."
        for filename, values, message in (
            (LAND, {KEY: ""}, KEY_YEAR),
            (LAND, {KEY: "10013"}, bad_key),
            (LAND, {KEY: "R00000010013"}, bad_key),
            (LAND, {KEY: "0000 0010013"}, bad_key),
            (LAND, {LAND_YEAR: ""}, KEY_YEAR),
            (LAND, {LAND_YEAR: "0000"}, KEY_YEAR),
            (LAND, {LAND_YEAR: str(YEAR - 1)}, KEY_YEAR),
            (LAND, {LAND_YEAR: "2E3"}, KEY_YEAR),
            (IMPROVEMENTS, {imp_id: ""}, KEY_YEAR),
            (DETAILS, {imp_id: ""}, KEY_YEAR),
            (ATTRIBUTES, {imp_id: ""}, KEY_YEAR),
            (ENTITIES, {unit_code: ""}, KEY_YEAR),
            # These read as the right year, but are not digits only.
            (INFO, {(17, 22): f"+{YEAR}"}, malformed("tax_year", INFO, 2)),
            (ENTITIES, {(12, 17): "2_026"}, malformed("tax_year", ENTITIES, 2)),
        ):
            with self.subTest(filename=filename, values=values):
                self.stage({filename: row(2, values)})
                self.assert_refused(message.format(filename))

    def test_the_first_bad_row_is_named_and_the_first_check_it_fails(self):
        amount, year, key = {LAND_VALUE: "x"}, {LAND_YEAR: "1999"}, {KEY: "R00000010013"}
        sequence = {LAND_SEQ: "7.0"}
        # Each names what is wrong with the rows of the file, by their number.
        for name, rows, message in (
            (
                "an earlier row comes before a graver problem",
                {2: amount, 3: year},
                malformed("land_value", LAND, 2),
            ),
            ("the other way round", {2: year, 3: amount}, KEY_YEAR.format(LAND)),
            ("the year before the key", {2: year | key | amount}, KEY_YEAR.format(LAND)),
            (
                "the key before the numbers",
                {2: key | amount},
                f"Invalid canonical property key in {LAND}, row 2.",
            ),
            (
                "the numbers in the order of their columns",
                {2: {ACREAGE: "x"} | amount},
                malformed("acreage", LAND, 2),
            ),
            (
                "what is no number before a whole number that is not digits only",
                {2: {LAND_SEQ: "+7"} | amount},
                malformed("land_value", LAND, 2),
            ),
            (
                "a whole number with a fraction in the order of the columns",
                {2: {LAND_SEQ: "7.5"} | amount},
                malformed("land_seq", LAND, 2),
            ),
            (
                "digits only before what is too large",
                {2: {ACREAGE: "9E12"} | sequence},
                malformed("land_seq", LAND, 2),
            ),
            (
                "what is too large before a key that conflicts",
                # Row 1 has this key with another value.
                {2: {KEY: HOMES[0], LAND_SEQ: numbered(1), LAND_VALUE: "9E12"}},
                malformed("land_value", LAND, 2),
            ),
        ):
            with self.subTest(name):

                def edit(lines: list[str], rows=rows) -> list[str]:
                    for number, values in rows.items():
                        lines = row(number, values)(lines)
                    return lines

                self.stage({LAND: edit})
                self.assert_refused(message)

        with self.subTest("the length before everything else of its row"):
            self.stage({LAND: lambda lines: [lines[0], put(lines[1], year)[:150], *lines[2:]]})
            self.assert_refused(wrong_length(LAND, 2, 150, 199))
        with self.subTest("but not before an earlier row"):
            self.stage({LAND: lambda lines: [put(lines[0], amount), lines[1][:150], *lines[2:]]})
            self.assert_refused(malformed("land_value", LAND, 1))

    def test_the_files_are_checked_in_one_order(self):
        """Not that in which they are loaded, where the attributes come last."""
        order = (INFO, LAND, IMPROVEMENTS, DETAILS, ATTRIBUTES, ENTITIES)
        letter = {(0, 1): "x"}
        for index, first in enumerate(order):
            with self.subTest(first=first):
                # The last row of the first file, and the first row of every later one.
                edits = {filename: row(1, letter) for filename in order[index + 1 :]}
                edits[first] = lambda lines: [*lines[:-1], put(lines[-1], letter)]
                self.stage(edits)
                last = {DETAILS: 8, ATTRIBUTES: 12, ENTITIES: 8}.get(first, 4)
                self.assert_refused(f"Invalid canonical property key in {first}, row {last}.")

    def test_missing_files_come_first_and_are_all_named(self):
        self.stage({INFO: row(1, {KEY: "x"})})
        self.remove_members(LAND, ENTITIES)
        self.assert_refused(
            f"CAD preflight missing required PACS files: {ENTITIES}, {LAND}",
        )

    def test_a_file_without_records_is_refused(self):
        for name, rows in (("empty", ()), ("only blank lines", ("", "   ", ""))):
            with self.subTest(name):
                self.stage({LAND: instead(*rows)})
                self.assert_refused(KEY_YEAR.format(LAND))

    def test_which_rows_with_one_key_are_copies(self):
        first = put(land_line(), {LAND_SEQ: "000000000001", LAND_VALUE: "1.0"})
        for name, values, conflicts in (
            ("the key is written differently", {LAND_SEQ: "1"}, False),
            ("the spaces differ", {LAND_DESCRIPTION: " PRIMARY  SITE"}, False),
            ("a column that is not read", {LAND_UNREAD: "x"}, False),
            ("another value", {LAND_VALUE: "2.0"}, True),
            ("the same value with another number of decimals", {LAND_VALUE: "1.00"}, True),
            ("another text", {LAND_DESCRIPTION: "PRIMARY SITF"}, True),
        ):
            with self.subTest(name):
                self.stage({LAND: instead(first, put(first, values))})
                if conflicts:
                    self.assert_refused(f"Conflicting canonical key in {LAND}, row 2.")
                else:
                    inspection = self.dry_run().evidence["cad_inspection"]
                    self.assertEqual(inspection["duplicates_by_file"][LAND], 1)
                    self.assertEqual(inspection["records_by_file"][LAND], 2)


class CountyRuleTests(RollReadingTestCase):
    """The rules of this county take their turn among the checks that every PACS file has."""

    def test_a_rule_of_the_county_takes_its_turn(self):
        """Of two faults in rows 2 and 3, that of row 2, whichever rule it breaks."""
        sum_too_large = {LAND_HOMESTEAD: "999999999999", LAND_OTHER: "1"}
        hs, taxable = (298, 313), (163, 178)
        first_count = attr_line(attribute_type="Number of Rooms", attribute_value="9999999999")
        fireplace = attr_line(attribute_type="Fireplace", attribute_value="1")
        faults: dict[str, list[tuple[str, str]]] = {
            INFO: [
                (put(info_line(PROP), sum_too_large), "Malformed numeric land_value in {}, row 2."),
                (put(info_line(SECOND), {(17, 22): "02025"}), KEY_YEAR),
                (
                    put(info_line(SECOND), {TOTAL_VALUE: "x"}),
                    "Malformed numeric total_value in {}, row 2.",
                ),
                (info_line(THIRD, owner="ANOTHER"), "Conflicting canonical key in {}, row 2."),
            ],
            ENTITIES: [
                (
                    put(entity_info_line(PROP), {hs: "1", taxable: "1000000000000"}),
                    "Malformed numeric taxable_value in {}, row 2.",
                ),
                (entity_info_line(""), KEY_YEAR),
                (
                    put(entity_info_line(SECOND), {hs: "x"}),
                    "Malformed numeric hs_amt in {}, row 2.",
                ),
                (
                    entity_info_line(THIRD, entity_name="ANOTHER"),
                    "Conflicting canonical key in {}, row 2.",
                ),
            ],
            ATTRIBUTES: [
                (first_count, "Malformed numeric attribute_value in {}, row 2."),
                (put(fireplace, {(16, 28): ""}), KEY_YEAR),
                (put(fireplace, {(28, 40): "7.0"}), "Malformed numeric detail_seq in {}, row 2."),
                (
                    put(fireplace, {(28, 40): "2147483648"}),
                    "Malformed numeric detail_seq in {}, row 2.",
                ),
            ],
        }
        good = {
            INFO: info_line(THIRD),
            ENTITIES: entity_info_line(THIRD),
            ATTRIBUTES: attr_line(THIRD, attribute_type="Fireplace", attribute_value="1"),
        }
        for filename, (own, *others) in faults.items():
            for other in others:
                for first, second in ((own, other), (other, own)):
                    with self.subTest(filename=filename, first=first[1], second=second[1]):
                        self.stage({filename: instead(good[filename], first[0], second[0])})
                        self.assert_refused(first[1].format(filename))

    def test_of_two_faults_of_one_row_the_first_check_is_named(self):
        sum_too_large = {LAND_HOMESTEAD: "999999999999", LAND_OTHER: "1"}
        large, cap = "1000000000000", (9067, 9082)
        assessed, taxable, hs, dp = (148, 163), (163, 178), (298, 313), (328, 343)
        good_info, good_entity = info_line(), entity_info_line()
        for name, filename, rows, field in (
            (
                "no number",
                INFO,
                [put(good_info, sum_too_large | {cap: "x"})],
                "circuit_breaker_cap",
            ),
            (
                "a column",
                INFO,
                [put(good_info, sum_too_large | {cap: large})],
                "circuit_breaker_cap",
            ),
            ("the key", INFO, [good_info, put(good_info, sum_too_large)], "land_value"),
            ("an amount", ENTITIES, [put(good_entity, {dp: large, taxable: large})], "dp_amt"),
            (
                "the assessed value",
                ENTITIES,
                [put(good_entity, {assessed: large, hs: large})],
                "assessed_value",
            ),
            (
                "the key of a unit",
                ENTITIES,
                [good_entity, put(good_entity, {hs: "1", taxable: large})],
                "taxable_value",
            ),
        ):
            with self.subTest(name):
                field = f"{field}_amount" if field.startswith("circuit") else field
                self.stage({filename: instead(*rows)})
                self.assert_refused(malformed(field, filename, len(rows)))

    def test_a_number_that_is_not_stored_may_be_too_large(self):
        large = "1000000000000"
        rooms = (
            attr_line(attribute_type="Number of Rooms", attribute_value=x) for x in ("5", "9" * 10)
        )
        unknown = attr_line(attribute_type="Solar Panels", attribute_value="1")
        self.stage(
            {
                # No exemption, so the taxable value is not stored; the market value never is.
                ENTITIES: instead(put(entity_info_line(), {(163, 178): large, (388, 403): large})),
                ATTRIBUTES: instead(*rooms, put(unknown, {(28, 40): "2147483648"})),
            }
        )
        self.assertEqual(self.dry_run().status, "completed")

    def test_a_count_after_one_that_cannot_be_read_is_checked(self):
        """The first readable count is the one that is stored."""
        self.stage(
            {
                ATTRIBUTES: instead(
                    attr_line(attribute_type="Number of Rooms", attribute_value="many"),
                    attr_line(attribute_type="Number of Rooms", attribute_value="9999999999"),
                )
            }
        )
        self.assert_refused(malformed("attribute_value", ATTRIBUTES, 2))

    def test_a_main_area_of_zero_is_a_living_area(self):
        self.publish({DETAILS: instead(improvement_detail_line(area="0.00"))})
        self.assertEqual(PropertyAccount.objects.get(prop_id=PROP).living_area, 0)

    def test_exemptions_above_the_assessed_value_leave_nothing_taxable(self):
        self.publish({ENTITIES: instead(entity_info_line(assessed=5, hs=10, taxable=0))})
        codes = PropertyJurisdictionExemption.objects.values_list("exemption_code", flat=True)
        self.assertEqual(sorted(codes), ["", "HS"])

    def test_a_loader_refuses_the_rows_of_another_year_by_itself(self):
        self.stage()
        for filename, load in (
            (LAND, lambda stage, path: stage._load_file(LAND_DETAIL_DESCRIPTION, path, YEAR - 1)),
            (INFO, lambda stage, path: stage._load_file(INFO_DESCRIPTION, path, YEAR - 1)),
            (ENTITIES, lambda stage, path: stage._load_entity_info(path, YEAR - 1)),
        ):
            with self.subTest(filename), zipfile.ZipFile(self.roll) as roll:
                (member,) = (name for name in roll.namelist() if name.endswith(filename))
                path = Path(roll.extract(member, self.root))
                message = f"{filename}: record tax_year {YEAR} does not match requested {YEAR - 1}."
                with self.assertRaisesMessage(CommandError, message):
                    load(CadRefreshStage(), path)

    def test_accounts_are_compared_after_the_rules_of_their_fields(self):
        line, parts = info_line(owner="ONE"), (SITUS_NUMBER, SITUS_STREET, SITUS_SUFFIX)
        plain = put(line, {SITUS_ZIP: "", MAILING_ZIP5: ""} | dict.fromkeys(parts, ""))
        address, mailing = {SITUS_STREET: "7 ELM ST"}, dict.fromkeys(MAILING_LINES, "")
        written = (
            {SITUS_ZIP: "00000", MAILING_LINES[0]: "A B"},
            {SITUS_ZIP: "0", MAILING_LINES[1]: "A  B"},
            {MAILING_ZIP4: "1234", MAILING_LINES[0]: "A", MAILING_LINES[2]: "B"},
            {SITUS_ZIP: "00000", MAILING_LINES[0]: "A B"},
        )
        rows = [put(plain, address | mailing | each) for each in written]
        split_address = {SITUS_NUMBER: "7", SITUS_STREET: "ELM", SITUS_SUFFIX: "ST"}
        rows.append(put(plain, mailing | split_address | {MAILING_LINES[0]: "A B"}))
        rows.append(put(plain, mailing | address | {MAILING_LINES[0]: "A B"}))
        rows[-1] = put(rows[-1], {LAND_HOMESTEAD: "0", LAND_OTHER: "50000"})
        candidate = self.publish({INFO: instead(*rows, info_line(SECOND))})

        stored = PropertyAccount.objects.get(prop_id=PROP)
        self.assertEqual(
            (stored.situs_address, stored.situs_zip, stored.mailing_zip, stored.mailing_address),
            ("7 ELM ST", "", "", "A B"),
        )
        inspection = candidate.operation.evidence["cad_inspection"]
        self.assertEqual(inspection["records_by_file"][INFO], 7)
        self.assertEqual(inspection["duplicates_by_file"][INFO], 5)
        self.assertEqual(candidate.evidence["cad"][INFO], 2)
        dropped = f"2026-07-23_003457_{INFO}: dropped 5 exact duplicate source rows"
        self.assertIn(dropped, candidate.operation.warnings)

        with self.subTest("the sum is the same number, written differently"):
            other = put(rows[0], {LAND_HOMESTEAD: "50000.0", LAND_OTHER: "0"})
            self.stage({INFO: instead(rows[0], other)})
            self.assert_refused(f"Conflicting canonical key in {INFO}, row 2.")

    def test_a_field_that_is_read_and_not_stored_still_makes_two_rows(self):
        for filename, line, span in (
            (DETAILS, improvement_detail_line(), DETAIL_YEAR_BUILT),
            (ENTITIES, entity_info_line(), (41, 53)),
            (ENTITIES, entity_info_line(), (388, 403)),
            (INFO, info_line(), INFO_ASSESSED),
        ):
            with self.subTest(filename=filename, span=span):
                self.stage({filename: instead(line, put(line, {span: "5"}))})
                self.assert_refused(f"Conflicting canonical key in {filename}, row 2.")

    def test_a_nul_character_stops_the_import_only_in_a_text_that_is_stored(self):
        wall = attr_line(attribute_type="Exterior Wall", attribute_value="R1")
        fireplace = attr_line(attribute_type="Fireplace", attribute_value="1")
        plumbing = attr_line(attribute_type="Plumbing", attribute_value="\0")
        unknown = attr_line(attribute_type="Solar\0", attribute_value="1")
        in_value = {(77, 87): "\0"}
        for name, filename, rows, stored in (
            ("an address", INFO, [put(info_line(), {SITUS_STREET: "A\0B"})], True),
            ("a ZIP that is not known", INFO, [put(info_line(), {SITUS_ZIP: "7751\0"})], False),
            ("a unit's name", ENTITIES, [put(entity_info_line(), {(63, 113): "\0"})], True),
            ("a unit's number", ENTITIES, [put(entity_info_line(), {(41, 53): "\0"})], False),
            ("a detail", DETAILS, [put(improvement_detail_line(), {(122, 622): "\0"})], True),
            ("a wall", ATTRIBUTES, [put(wall, in_value)], True),
            ("a second wall", ATTRIBUTES, [wall, put(wall, in_value)], False),
            ("a fireplace", ATTRIBUTES, [put(fireplace, in_value)], True),
            ("a bath count", ATTRIBUTES, [plumbing], False),
            ("a type that is not known", ATTRIBUTES, [unknown], None),
        ):
            with self.subTest(name):
                self.stage({filename: instead(*rows)})
                if stored:
                    with self.assertRaisesMessage(ValueError, "cannot contain NUL"):
                        self.load()
                elif stored is None:
                    # Nothing stores it, but the warning that names it cannot be stored either.
                    with self.assertRaises(DataError):
                        self.load()
                else:
                    self.load()


class RecoveryTests(RollReadingTestCase):
    def test_an_older_roll_with_shorter_records_and_odd_rows_is_restored(self):
        lengths = {INFO: 9082, LAND: 154, IMPROVEMENTS: 63, ENTITIES: 418}
        edits: dict[str, Edit] = {
            filename: lambda lines, length=length: [line[:length] for line in lines]
            for filename, length in lengths.items()
        }
        fireplace = attr_line(attribute_type="Fireplace", attribute_value="1", seq=5)
        edits[ATTRIBUTES] = lambda lines: [
            *lines,
            fireplace,
            fireplace,
            attr_line(attribute_type="Plumbing", attribute_value="2 1/2"),
            attr_line(attribute_type="Solar Panels", attribute_value="1"),
        ]
        cut = edits[INFO]
        edits[INFO] = lambda lines: row(1, {MAILING_LINES[1]: "A\r\nB"})(cut(lines))
        first = self.publish(edits)
        before = self.rows()
        self.publish(assessed=310000)
        self.assertNotEqual(self.rows(), before)

        first.refresh_from_db()
        operator = get_user_model().objects.create_superuser("recovers", password="test")
        operation = recover(first, user=operator, reason="Restore", binding=replay_binding(first))
        restored = ImportCandidate.objects.get(operation=operation)
        if restored.state == "awaiting_review":
            self._review_and_apply(restored.pk)
        else:
            apply(restored, user=operator, reason="Restore")

        self.assertEqual(self.rows(), before)
        self.assertEqual(operation.warnings, first.operation.warnings)
        self.assertEqual(
            operation.evidence["cad_inspection"], first.operation.evidence["cad_inspection"]
        )

    def rows(self) -> list[object]:
        """Every table that a roll fills, without the rows' own numbers and times."""
        return [
            [
                {name: value for name, value in row.items() if name not in OWN}
                for row in model.objects.order_by("pk").values()
            ]
            for model in YEAR_MODELS
        ]
