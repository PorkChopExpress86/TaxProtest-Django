"""Unit tests for the fixed-width BCAD parsers in counties/brazos/parsers/pacs.py.

Most fixtures are hand-built fixed-width strings using the verified byte offsets
(see the module docstring in parsers/pacs.py); the land rows are real ones. Each goes
through the reader of the property import, and entity rows also through the history's. No DB,
fast, and the durable regression protection against future BCAD layout drift.
"""

from __future__ import annotations

import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.test import SimpleTestCase

from counties.brazos.parsers.pacs import (
    ENTITY_INFO_DESCRIPTION,
    IMPROVEMENT_DETAIL_ATTR_DESCRIPTION,
    IMPROVEMENT_DETAIL_DESCRIPTION,
    IMPROVEMENT_INFO_DESCRIPTION,
    INFO_DESCRIPTION,
    LAND_DETAIL_DESCRIPTION,
    PACS_ENCODING,
    PacsFileDescription,
    account_fields,
    open_pacs_reader,
    parse_entity_info_line,
)
from counties.brazos.tests.real_info_values import (
    CIRCUIT_BREAKER_CAPPED_2025,
    HOMESTEAD_CAPPED_2025,
    UNCAPPED_2025,
    RealInfoValues,
)
from counties.brazos.tests.real_land_rows import LAND_ROW_2025, LAND_ROWS_2026


def _line(length: int, fields: dict[tuple[int, int], str]) -> str:
    chars = [" "] * length
    for (start, end), value in fields.items():
        value = value[: end - start]
        chars[start : start + len(value)] = list(value)
    return "".join(chars)


def _read(description: PacsFileDescription, line: str) -> dict[str, Any]:
    """The fields of one record, which has no number that the reader cannot read."""
    names = [spec.name for spec in description.layout]
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / description.filename
        path.write_bytes(f"{line}\r\n".encode(PACS_ENCODING))
        [batch] = open_pacs_reader(path, description.layout, rows=names)
    assert batch.problems == []
    [(_, *values)] = batch.rows
    return dict(zip(names, values, strict=True))


def _read_account(line: str) -> dict[str, Any]:
    return account_fields(_read(INFO_DESCRIPTION, line))


class ParseLandDetailLineTests(SimpleTestCase):
    def test_parses_prop_id_and_money_and_acreage(self):
        parsed = _read(LAND_DETAIL_DESCRIPTION, LAND_ROW_2025)
        self.assertEqual(parsed["prop_id"], "000000010002")
        self.assertEqual(parsed["tax_year"], 2025)
        self.assertEqual(parsed["land_seq"], 100000)
        self.assertEqual(parsed["land_use_code"], "A1")
        self.assertEqual(parsed["land_use_description"], "IMPROVED PASTURE")
        self.assertEqual(parsed["land_value"], Decimal("2833677"))
        self.assertEqual(parsed["acreage"], Decimal("573.9000"))

    def test_real_2026_rows_with_and_without_agricultural_value(self):
        parsed = [_read(LAND_DETAIL_DESCRIPTION, line) for line in LAND_ROWS_2026]
        self.assertEqual(
            [(row["land_use_code"], row["land_value"], row["acreage"]) for row in parsed],
            [
                ("1", Decimal("8362"), Decimal("1.0000")),
                ("A1", Decimal("4790645"), Decimal("572.9000")),
            ],
        )

    def test_blank_land_value_and_acreage_are_none(self):
        line = _line(199, {(0, 12): "000000010002", (12, 16): "2025", (16, 28): "000000100000"})
        parsed = _read(LAND_DETAIL_DESCRIPTION, line)
        self.assertIsNone(parsed["land_value"])
        self.assertIsNone(parsed["acreage"])


class ParseImprovementInfoLineTests(SimpleTestCase):
    def test_parses_core_fields(self):
        line = _line(
            114,
            {
                (0, 12): "000000010002",
                (12, 16): "2025",
                (16, 28): "000000100000",
                (28, 31): "R",
                (38, 49): "RESIDENTIAL",
            },
        )
        parsed = _read(IMPROVEMENT_INFO_DESCRIPTION, line)
        self.assertEqual(parsed["prop_id"], "000000010002")
        self.assertEqual(parsed["imp_id"], "000000100000")
        self.assertEqual(parsed["improvement_type"], "R")
        self.assertEqual(parsed["improvement_description"], "RESIDENTIAL")
        # The improvement value at positions 70-83 is not loaded yet, and this
        # file has no square-feet field (84-98 is the homesite percentage).
        self.assertNotIn("improvement_value", parsed)
        self.assertNotIn("square_feet", parsed)


class ParseImprovementDetailLineTests(SimpleTestCase):
    def test_parses_literal_decimal_fields_and_long_tail(self):
        unit_text = "R30,U60,L30,D60"
        line = _line(
            622,
            {
                (0, 12): "000000010002",
                (12, 16): "2025",
                (16, 28): "000000100000",
                (28, 40): "000000937432",
                (50, 75): "METAL BUILDING",
                (85, 89): "1980",
                (93, 108): "00001800.000000",
                (108, 122): "0005630.000000",
                (122, 622): unit_text,
            },
        )
        parsed = _read(IMPROVEMENT_DETAIL_DESCRIPTION, line)
        self.assertEqual(parsed["prop_id"], "000000010002")
        self.assertEqual(parsed["imp_id"], "000000100000")
        self.assertEqual(parsed["detail_seq"], 937432)
        self.assertEqual(parsed["detail_description"], "METAL BUILDING")
        self.assertEqual(parsed["year_built"], 1980)
        self.assertEqual(parsed["detail_quantity"], Decimal("1800.000000"))
        self.assertEqual(parsed["detail_value"], Decimal("5630.000000"))
        self.assertEqual(parsed["detail_unit"], unit_text)

    def test_zero_year_built_is_none(self):
        line = _line(622, {(85, 89): "0000"})
        parsed = _read(IMPROVEMENT_DETAIL_DESCRIPTION, line)
        self.assertIsNone(parsed["year_built"])

    def test_long_detail_unit_up_to_500_chars_survives(self):
        long_text = "X" * 500
        line = _line(622, {(122, 622): long_text})
        parsed = _read(IMPROVEMENT_DETAIL_DESCRIPTION, line)
        self.assertEqual(parsed["detail_unit"], long_text)


class ParseImprovementDetailAttrLineTests(SimpleTestCase):
    def test_parses_attribute_type_and_value(self):
        line = _line(
            87,
            {
                (0, 12): "000000010008",
                (12, 16): "2025",
                (16, 28): "000000100002",
                (28, 40): "000000100001",
                (52, 77): "Fireplace",
                (77, 87): "G",
            },
        )
        parsed = _read(IMPROVEMENT_DETAIL_ATTR_DESCRIPTION, line)
        self.assertEqual(parsed["prop_id"], "000000010008")
        self.assertEqual(parsed["tax_year"], 2025)
        self.assertEqual(parsed["imp_id"], "000000100002")
        self.assertEqual(parsed["detail_seq"], 100001)
        self.assertEqual(parsed["attribute_type"], "Fireplace")
        self.assertEqual(parsed["attribute_value"], "G")


class ParseInfoLineTests(SimpleTestCase):
    def test_owner_name_internal_double_space_is_collapsed(self):
        """Regression guard: confirmed via live BCAD cross-check
        (validate_brazos_against_source) that the raw export genuinely
        contains double spaces mid-name (e.g. "MILLER NORMAN B  & LESLIE B")
        and BCAD's own live property search collapses them for display --
        matching that avoids a false-positive mismatch."""
        line = _line(9247, {(608, 678): "MILLER NORMAN B  & LESLIE B"})
        parsed = _read_account(line)
        self.assertEqual(parsed["owner_name"], "MILLER NORMAN B & LESLIE B")

    def test_parses_owner_and_address_and_combines_zip(self):
        line = _line(
            9247,
            {
                (0, 12): "000000010002",
                (17, 22): "02025",
                (608, 678): "STASNY FAMILY RANCH LLC",
                (753, 873): "7932 DRUMMER CIR",
                (873, 923): "COLLEGE STATION",
                (923, 925): "TX",
                (978, 983): "77845",
                (983, 987): "8087",
            },
        )
        parsed = _read_account(line)
        self.assertEqual(parsed["prop_id"], "000000010002")
        self.assertEqual(parsed["tax_year"], 2025)
        self.assertEqual(parsed["owner_name"], "STASNY FAMILY RANCH LLC")
        self.assertEqual(parsed["mailing_address"], "7932 DRUMMER CIR")
        self.assertEqual(parsed["mailing_city"], "COLLEGE STATION")
        self.assertEqual(parsed["mailing_state"], "TX")
        self.assertEqual(parsed["mailing_zip"], "77845-8087")

    def test_zip5_without_zip4_is_not_hyphenated(self):
        line = _line(9247, {(978, 983): "77845"})
        parsed = _read_account(line)
        self.assertEqual(parsed["mailing_zip"], "77845")

    def test_the_property_and_the_owner_s_mailing_city_and_zip_are_kept_apart(self):
        parsed = _read_account(
            _line(
                9714,
                {
                    (873, 923): "HOUSTON",
                    (978, 983): "77002",
                    (983, 987): "1234",
                    (1109, 1139): "COLLEGE  STATATION",
                    (1139, 1149): "77845",
                },
            )
        )
        self.assertEqual(
            (parsed["situs_city"], parsed["situs_zip"]), ("COLLEGE STATATION", "77845")
        )
        self.assertEqual((parsed["mailing_city"], parsed["mailing_zip"]), ("HOUSTON", "77002-1234"))

    def test_a_property_city_and_zip_that_fill_their_fields_are_read_whole_and_alone(self):
        city = "NORTH AND SOUTH OF MILLICAN TX"
        parsed = _read_account(
            _line(
                9714,
                {
                    (1099, 1109): "BOULEVARDS",
                    (1109, 1139): city,
                    (1139, 1149): "77806-0663",
                    (1149, 1159): "0123456789",
                },
            )
        )
        self.assertEqual((parsed["situs_city"], parsed["situs_zip"]), (city, "77806-0663"))

    def test_a_property_zip_is_kept_only_when_it_is_a_known_zip(self):
        for written, stored in {
            "77845": "77845",
            "77806-0663": "77806-0663",
            # BCAD writes zeros for a ZIP it does not know.
            "00000": "",
            "0": "",
            "00000-1234": "",
            "": "",
            "TX": "",
            "777840": "",
            "778450663": "",
            "77845-": "",
            "77845-06": "",
            "77845 0663": "",
            "7784\u00b2": "",
        }.items():
            with self.subTest(written=written):
                parsed = _read_account(
                    _line(9714, {(0, 12): "000000010002", (1139, 1149): written})
                )
                self.assertEqual(parsed["situs_zip"], stored)

    def _address_line(self, number="", prefix="", street="", suffix="", unit="") -> str:
        """A 2026 record with this street address, whose owner's mail goes to another one."""
        return _line(
            9714,
            {
                (753, 873): "7932 DRUMMER CIR",
                (1039, 1049): prefix,
                (1049, 1099): street,
                (1099, 1109): suffix,
                (4459, 4474): number,
                (4474, 4479): unit,
            },
        )

    def test_the_property_s_street_address_is_its_parts_in_order_without_the_empty_ones(self):
        for parts, address in (
            (("206", "W", "21ST", "ST", ""), "206 W 21ST ST"),
            (("206", "W", "21ST", "ST", "A-101"), "206 W 21ST ST A-101"),
            (("", "", "ROSIER", "RD", ""), "ROSIER RD"),
            (("100 1/2", "", "ROSIER", "RD", ""), "100 1/2 ROSIER RD"),
            (("100-A", "", "ROSIER", "RD", ""), "100-A ROSIER RD"),
            ((" 100", "", "SILVER  HILL", "RD", "0"), "100 SILVER HILL RD 0"),
            (("", "", "STEEP HOLLOW RD", "RD", ""), "STEEP HOLLOW RD RD"),
            (("", "", "", "", ""), ""),
        ):
            with self.subTest(parts=parts):
                line = self._address_line(*parts)
                parsed = _read_account(line)
                self.assertEqual(parsed["situs_address"], address)
                self.assertEqual(parsed["mailing_address"], "7932 DRUMMER CIR")

    def test_street_address_parts_that_fill_their_fields_are_read_whole_and_alone(self):
        street = "FARM TO MARKET ROAD TWO THOUSAND EIGHT HUNDRED TWO"
        parsed = _read_account(
            _line(
                9714,
                {
                    (1038, 1039): "#",
                    (1039, 1049): "SOUTHWEST-",
                    (1049, 1099): street,
                    (1099, 1109): "BOULEVARDS",
                    (1109, 1110): "#",
                    (4458, 4459): "#",
                    (4459, 4474): "123456789012-1/",
                    (4474, 4479): "A-101",
                    (4479, 4480): "#",
                },
            )
        )
        self.assertEqual(
            parsed["situs_address"], f"123456789012-1/ SOUTHWEST- {street} BOULEVARDS A-101"
        )

    def _certified_values(self, real: RealInfoValues) -> dict[str, Decimal | None]:
        parsed = _read_account(_line(9247, real.slices()))
        return {
            name: parsed[name]
            for name in (
                "total_value",
                "land_value",
                "improvement_value",
                "homestead_cap_amount",
                "circuit_breaker_cap_amount",
            )
        }

    def test_real_certified_values_are_whole_dollars_with_components_added_together(self):
        self.assertEqual(
            self._certified_values(HOMESTEAD_CAPPED_2025),
            {
                "total_value": Decimal("676378"),
                "land_value": Decimal("32376"),
                "improvement_value": Decimal("206926"),
                "homestead_cap_amount": Decimal("685"),
                "circuit_breaker_cap_amount": Decimal("0"),
            },
        )
        self.assertEqual(
            self._certified_values(UNCAPPED_2025),
            {
                "total_value": Decimal("2237952"),
                "land_value": Decimal("7542"),
                "improvement_value": Decimal("1769730"),
                "homestead_cap_amount": Decimal("0"),
                "circuit_breaker_cap_amount": Decimal("0"),
            },
        )

    def test_real_circuit_breaker_cap_and_non_homestead_land(self):
        self.assertEqual(
            self._certified_values(CIRCUIT_BREAKER_CAPPED_2025),
            {
                "total_value": Decimal("1625000"),
                "land_value": Decimal("1625000"),
                "improvement_value": Decimal("0"),
                "homestead_cap_amount": Decimal("0"),
                "circuit_breaker_cap_amount": Decimal("616669"),
            },
        )

    def test_a_blank_component_leaves_its_total_unknown_rather_than_understated(self):
        parsed = _read_account(
            _line(9247, {(1810, 1825): "000000001625000", (1825, 1840): "000000000071255"})
        )
        self.assertIsNone(parsed["land_value"])
        self.assertIsNone(parsed["improvement_value"])
        self.assertIsNone(parsed["total_value"])
        self.assertIsNone(parsed["homestead_cap_amount"])
        self.assertIsNone(parsed["circuit_breaker_cap_amount"])


class ParseEntityInfoLineTests(SimpleTestCase):
    def read(self, line: str) -> dict[str, Any]:
        """What the property import reads, which is what the history reads."""
        fields = _read(ENTITY_INFO_DESCRIPTION, line)
        self.assertEqual(parse_entity_info_line(line), fields)
        return fields

    def test_parses_prop_id_and_unscaled_amounts(self):
        line = _line(
            2750,
            {
                (0, 12): "000000010013",
                (12, 17): "02025",
                (41, 53): "000000237993",
                (53, 63): "G1",
                (63, 113): "BRAZOS COUNTY",
                (148, 163): "000000000242613",
                (163, 178): "000000000167613",
                (298, 313): "000000000000000",
                (313, 328): "000000000075000",
                (328, 343): "000000000000000",
                (388, 403): "000000000676378",
                (403, 418): "000000000243298",
            },
        )
        parsed = self.read(line)
        self.assertEqual(parsed["prop_id"], "000000010013")
        self.assertEqual(parsed["tax_year"], 2025)
        self.assertEqual(parsed["entity_id"], "000000237993")
        self.assertEqual(parsed["tax_unit_code"], "G1")
        self.assertEqual(parsed["tax_unit_name"], "BRAZOS COUNTY")
        self.assertEqual(parsed["assessed_value"], Decimal("242613"))
        self.assertEqual(parsed["taxable_value"], Decimal("167613"))
        self.assertEqual(parsed["hs_amt"], Decimal("0"))
        self.assertEqual(parsed["ov65_amt"], Decimal("75000"))
        self.assertEqual(parsed["dp_amt"], Decimal("0"))
        # market/appraised, real 2025 values for this property (issue #13):
        # market >= appraised >= assessed, with a $685 cap-loss between
        # appraised and assessed (243298 - 242613).
        self.assertEqual(parsed["market_value"], Decimal("676378"))
        self.assertEqual(parsed["appraised_value"], Decimal("243298"))

    def test_blank_amounts_are_none_not_zero(self):
        line = _line(2750, {(0, 12): "000000010055"})
        parsed = self.read(line)
        self.assertIsNone(parsed["hs_amt"])
        self.assertIsNone(parsed["ov65_amt"])
        self.assertIsNone(parsed["dp_amt"])
        self.assertIsNone(parsed["assessed_value"])
        self.assertIsNone(parsed["market_value"])
        self.assertIsNone(parsed["appraised_value"])
