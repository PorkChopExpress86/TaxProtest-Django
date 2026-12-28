"""Every value of a file row reaches its own model field, by the column names Rust reports."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import skipUnless

import hcad_fast
from django.db import connection
from django.db.models import Model
from django.test import TestCase

from counties.harris.etl_pipeline.persistence import (
    CopyStreamSource,
    PersistenceDataset,
    PersistenceRequest,
    PersistenceResult,
    PersistenceWriteMode,
    persistence_for_connection,
)
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord

_PROPERTY_FILE = (
    "acct\tmailto\tstr_num\tstr\tstr_sfx\tsite_addr_1\tsite_addr_2\tsite_addr_3\t"
    "state_class\ttot_appr_val\tassessed_val\tbld_ar\tland_ar\n"
    "P1\tOWNER NAME\t100\tOAK\tST\t102 SITE ADDR\tHOUSTON\t77002\tA1\t201\t202\t203\t204\n"
)


class _SwappedAddressAndCity:
    """A stream that reports the names of ``address`` and ``city`` in each other's place."""

    def __init__(self, stream: hcad_fast.DatasetCopyReader) -> None:
        self._stream = stream

    @property
    def column_names(self) -> tuple[str, ...]:
        swapped = {"address": "city", "city": "address"}
        return tuple(swapped.get(name, name) for name in self._stream.column_names)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


@skipUnless(connection.vendor == "postgresql", "CopyStreamSource requires PostgreSQL")
class CopyStreamColumnTests(TestCase):
    def _path(self, name: str, text: str) -> str:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / name
        path.write_text(text, encoding="latin-1")
        return str(path)

    def _persist(
        self,
        dataset: PersistenceDataset,
        open_stream: Callable[[tuple[str, ...]], hcad_fast.DatasetCopyReader],
    ) -> PersistenceResult:
        result = persistence_for_connection().persist(
            PersistenceRequest(
                dataset=dataset,
                rows=CopyStreamSource(open_stream=open_stream),
                write_mode=PersistenceWriteMode.REPLACE,
            )
        )
        self.assertEqual((result.loaded, result.invalid, result.skipped), (1, 0, 0))
        return result

    def _assert_fields(self, record: Model, expected: dict[str, object]) -> None:
        """``expected`` has every field of the model but its key and import times.

        No two of its filled values are equal, so no two columns can change places unseen, except
        two that are both empty: ``source_url`` and ``parcel_id``.
        """
        actual = {
            field.attname: getattr(record, field.attname)
            for field in record._meta.concrete_fields
            if field.attname not in {"id", "created_at", "updated_at", "import_date"}
        }
        self.assertEqual(actual, expected)
        filled = [str(value) for value in expected.values() if value not in ("", None)]
        self.assertEqual(len(set(filled)), len(filled), "two fields expect the same value")

    def test_each_property_column_reaches_its_own_field(self) -> None:
        path = self._path("real_acct.txt", _PROPERTY_FILE)

        self._persist(
            PersistenceDataset.PROPERTY,
            lambda meta: hcad_fast.open_property_copy_stream([path], metadata=list(meta)),
        )

        self._assert_fields(
            PropertyRecord.objects.get(),
            {
                "account_number": "P1",
                "address": "102 SITE ADDR",
                "city": "HOUSTON",
                "zipcode": "77002",
                "owner_name": "OWNER NAME",
                "value": Decimal("201.00"),
                "assessed_value": Decimal("202.00"),
                "building_area": Decimal("203.00"),
                "land_area": Decimal("204.00"),
                "state_class": "A1",
                "is_residential": True,
                "is_data_ready": False,
                "street_number": "100",
                "street_name": "OAK ST",
                # No HCAD column feeds these: the first two are always empty text, and the
                # stream leaves the coordinates to the parcel load.
                "source_url": "",
                "parcel_id": "",
                "latitude": None,
                "longitude": None,
            },
        )

    def test_each_building_column_reaches_its_own_field(self) -> None:
        PropertyRecord.objects.create(id=901, account_number="P1", address="1 OAK")
        path = self._path(
            "building_res.txt",
            "acct\tbld_num\timpr_tp\tbuilding_style_code\tbldg_class\tqa_cd\tdate_erected\t"
            "yr_remodel\teff_yr\theat_ar\tbase_ar\tgross_ar\tfoundation\texterior_wall\t"
            "roof_cover\troof_typ\tfireplace\n"
            "P1\t2\t1001\tSTYLE\tCLASS\tQUAL\t1981\t1982\t1983\t301\t302\t303\tFOUND\tWALL\t"
            "COVER\tROOF\t7\n",
        )
        fixtures = hcad_fast.load_fixtures_file(
            self._path(
                "fixtures.txt",
                "acct\tbld_num\ttype\tunits\n"
                "P1\t2\tRMB\t4\nP1\t2\tRMF\t5\nP1\t2\tRMH\t3\nP1\t2\tSTY\t1.5\n",
            ),
            self._path(
                "structural_elem1.txt",
                "acct\tbld_num\tcode\tadj\ttype\ttype_dscr\tcategory_dscr\tdor_cd\n"
                "P1\t2\t4\t0\tPCR\tPhysical Condition\tVery Good\tA1\n",
            ),
        )

        result = self._persist(
            PersistenceDataset.BUILDING,
            lambda meta: hcad_fast.open_building_copy_stream(
                [path], {"P1": 901}, fixtures, metadata=list(meta)
            ),
        )

        self._assert_fields(
            BuildingDetail.objects.get(),
            {
                "property_id": 901,
                "account_number": "P1",
                "building_number": 2,
                "building_type": "1001",
                "building_style": "STYLE",
                "building_class": "CLASS",
                "quality_code": "QUAL",
                "condition_code": "Very Good",
                "year_built": 1981,
                "year_remodeled": 1982,
                "effective_year": 1983,
                "heat_area": Decimal("301.00"),
                "base_area": Decimal("302.00"),
                "gross_area": Decimal("303.00"),
                "stories": Decimal("1.50"),
                "foundation_type": "FOUND",
                "exterior_wall": "WALL",
                "roof_cover": "COVER",
                "roof_type": "ROOF",
                "bedrooms": 4,
                "bathrooms": Decimal("6.50"),
                "half_baths": 3,
                "fireplaces": 7,
                "is_active": True,
                "import_batch_id": result.batch_id,
            },
        )

    def test_each_extra_feature_column_reaches_its_own_field(self) -> None:
        PropertyRecord.objects.create(id=901, account_number="P1", address="1 OAK")
        path = self._path(
            "extra_features_detail1.txt",
            "acct\tbld_num\tcd\tl_dscr\tcount\tlength\twidth\tgrade\tcond_cd\tact_yr\tuts\tarea\n"
            "P1\t3\tCODE\tDESCRIPTION\t401\t402\t403\tGRADE\tCOND\t1984\t404\t405\n",
        )

        result = self._persist(
            PersistenceDataset.EXTRA_FEATURE,
            lambda meta: hcad_fast.open_extra_feature_copy_stream(
                [path], {"P1": 901}, metadata=list(meta)
            ),
        )

        self._assert_fields(
            ExtraFeature.objects.get(),
            {
                "property_id": 901,
                "account_number": "P1",
                "feature_number": 3,
                "feature_code": "CODE",
                "source_ordinal": 1,
                "feature_description": "DESCRIPTION",
                "quantity": Decimal("401.00"),
                "area": Decimal("405.00"),
                "length": Decimal("402.00"),
                "width": Decimal("403.00"),
                "quality_code": "GRADE",
                "condition_code": "COND",
                "year_built": 1984,
                "value": Decimal("404.00"),
                "is_active": True,
                "import_batch_id": result.batch_id,
            },
        )

    def test_the_columns_are_the_ones_that_the_stream_reports(self) -> None:
        path = self._path("real_acct.txt", _PROPERTY_FILE)

        self._persist(
            PersistenceDataset.PROPERTY,
            lambda meta: _SwappedAddressAndCity(  # type: ignore[arg-type, return-value]
                hcad_fast.open_property_copy_stream([path], metadata=list(meta))
            ),
        )

        record = PropertyRecord.objects.get()
        self.assertEqual((record.address, record.city), ("HOUSTON", "102 SITE ADDR"))
