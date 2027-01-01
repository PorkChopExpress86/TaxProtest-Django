from __future__ import annotations

import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.test import SimpleTestCase

from counties.brazoria.parsers.pacs import (
    ENTITY_INFO_DESCRIPTION,
    IMPROVEMENT_DETAIL_DESCRIPTION,
    IMPROVEMENT_INFO_DESCRIPTION,
    INFO_DESCRIPTION,
    LAND_DETAIL_DESCRIPTION,
    PACS_ENCODING,
    PACS_FILE_DESCRIPTIONS,
    PacsFileDescription,
    account_fields,
    open_pacs_reader,
    parse_entity_info_line,
)
from counties.brazoria.tests.helpers import (
    PROP,
    YEAR,
    entity_info_line,
    improvement_detail_line,
    improvement_info_line,
    info_line,
    land_line,
)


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


class BrazoriaPacsLayoutTests(SimpleTestCase):
    def test_expected_files_are_declared(self):
        self.assertEqual(
            {d.filename for d in PACS_FILE_DESCRIPTIONS},
            {
                INFO_DESCRIPTION.filename,
                LAND_DETAIL_DESCRIPTION.filename,
                IMPROVEMENT_DETAIL_DESCRIPTION.filename,
                ENTITY_INFO_DESCRIPTION.filename,
                "APPRAISAL_IMPROVEMENT_INFO.TXT",
                "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT",
            },
        )

    def test_2026_shaped_records_parse_their_fields(self):
        info = info_line(PROP, YEAR, owner="OWNER ONE", assessed_value=275000, total_value=300000)
        self.assertEqual(len(info), 9714)
        parsed = account_fields(_read(INFO_DESCRIPTION, info))
        self.assertEqual(parsed["prop_id"], PROP)
        self.assertEqual(parsed["tax_year"], YEAR)
        self.assertEqual(parsed["owner_name"], "OWNER ONE")
        self.assertEqual(parsed["assessed_value"], 275000)
        self.assertEqual(parsed["total_value"], 300000)
        self.assertEqual(parsed["situs_zip"], "77515")
        self.assertEqual(parsed["mailing_address"], "PO BOX 1")
        self.assertEqual(parsed["mailing_state"], "TX")
        self.assertEqual(parsed["mailing_zip"], "77515")

        entity = entity_info_line(PROP, YEAR, entity_code="CAD", assessed=300000)
        self.assertEqual(len(entity), 3005)
        parsed_entity = _read(ENTITY_INFO_DESCRIPTION, entity)
        # The assessment history reads the same file with its own parser.
        self.assertEqual(parse_entity_info_line(entity), parsed_entity)
        self.assertEqual(parsed_entity["tax_unit_code"], "CAD")
        self.assertEqual(parsed_entity["assessed_value"], 300000)

        detail = improvement_detail_line(PROP, YEAR, description="MAIN AREA", class_code="5+")
        parsed_detail = _read(IMPROVEMENT_DETAIL_DESCRIPTION, detail)
        self.assertEqual(parsed_detail["detail_description"], "MAIN AREA")
        self.assertEqual(parsed_detail["detail_class_code"], "5+")
        self.assertEqual(parsed_detail["year_built"], 1980)

        land = land_line(PROP, YEAR, acreage="0.2500", land_value=50000)
        parsed_land = _read(LAND_DETAIL_DESCRIPTION, land)
        self.assertEqual(parsed_land["land_use_code"], "S1")
        self.assertEqual(parsed_land["land_use_description"], "PRIMARY SITE")
        self.assertEqual(parsed_land["acreage"], Decimal("0.25"))
        self.assertEqual(parsed_land["land_value"], 50000)

        info_source = improvement_info_line(prop_id=PROP, year=YEAR)
        parsed_improvement = _read(IMPROVEMENT_INFO_DESCRIPTION, info_source)
        self.assertEqual(parsed_improvement["improvement_type"], "R")

    def test_a_blank_or_zero_year_of_an_entity_record_is_none_for_the_history_too(self):
        for year in ("     ", "00000"):
            with self.subTest(year=year):
                line = entity_info_line()
                line = line[:12] + year + line[17:]
                self.assertIsNone(_read(ENTITY_INFO_DESCRIPTION, line)["tax_year"])
                self.assertIsNone(parse_entity_info_line(line)["tax_year"])
