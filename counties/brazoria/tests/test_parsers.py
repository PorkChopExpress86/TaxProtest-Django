from __future__ import annotations

from decimal import Decimal

from django.test import SimpleTestCase

from counties.brazoria.parsers.pacs import (
    ENTITY_INFO_DESCRIPTION,
    IMPROVEMENT_DETAIL_DESCRIPTION,
    INFO_DESCRIPTION,
    LAND_DETAIL_DESCRIPTION,
    PACS_FILE_DESCRIPTIONS,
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

PACS_DESCRIPTIONS_BY_NAME = {d.filename: d for d in PACS_FILE_DESCRIPTIONS}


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
        parsed = INFO_DESCRIPTION.parse_fn(info)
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
        parsed_entity = ENTITY_INFO_DESCRIPTION.parse_fn(entity)
        self.assertEqual(parsed_entity["tax_unit_code"], "CAD")
        self.assertEqual(parsed_entity["assessed_value"], 300000)

        detail = improvement_detail_line(PROP, YEAR, description="MAIN AREA", class_code="5+")
        parsed_detail = IMPROVEMENT_DETAIL_DESCRIPTION.parse_fn(detail)
        self.assertEqual(parsed_detail["detail_description"], "MAIN AREA")
        self.assertEqual(parsed_detail["detail_class_code"], "5+")
        self.assertEqual(parsed_detail["year_built"], 1980)

        land = land_line(PROP, YEAR, acreage="0.2500", land_value=50000)
        parsed_land = LAND_DETAIL_DESCRIPTION.parse_fn(land)
        self.assertEqual(parsed_land["land_use_code"], "S1")
        self.assertEqual(parsed_land["land_use_description"], "PRIMARY SITE")
        self.assertEqual(parsed_land["acreage"], Decimal("0.25"))
        self.assertEqual(parsed_land["land_value"], 50000)

        info_source = improvement_info_line(prop_id=PROP, year=YEAR)
        self.assertEqual(
            PACS_DESCRIPTIONS_BY_NAME["APPRAISAL_IMPROVEMENT_INFO.TXT"].parse_fn(info_source)[
                "improvement_type"
            ],
            "R",
        )
