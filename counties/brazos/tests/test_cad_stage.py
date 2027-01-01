"""Contract tests pinning the Brazos CAD stage's inspect-then-persist interface."""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections import Counter
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.core.management.base import CommandError
from django.db import transaction
from django.http import HttpResponse
from django.test import TestCase
from django.urls import reverse

from counties.brazos.cad_refresh import CadRefreshStage
from counties.brazos.candidate import RetainedCadStage
from counties.brazos.models import (
    BrazosPropertySnapshot,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
    SnapshotOutcome,
)
from counties.brazos.parsers.pacs import iter_pacs_records, open_pacs_reader
from counties.brazos.stage_contract import RefreshOptions, StagePreparation, StageResult
from counties.brazos.tests.real_info_values import (
    CIRCUIT_BREAKER_CAPPED_2025,
    HOMESTEAD_CAPPED_2025,
    RealInfoValues,
)
from counties.brazos.tests.real_land_rows import (
    LAND_ROW_2025,
    LAND_ROWS_2026,
    REAL_LAND_PROP_ID,
)
from counties.common.import_recovery import ReplayRejected
from counties.common.import_writers import county_writer
from counties.common.models import ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption

PROP_ID = "000000010013"
IMP_ID = "000000000001"
YEAR = 2026


def _fixed_line(length: int, fields: dict[tuple[int, int], str]) -> str:
    chars = [" "] * length
    for (start, end), value in fields.items():
        sliced = value[: end - start]
        chars[start : start + len(sliced)] = list(sliced)
    return "".join(chars)


def _info_line(
    prop_id: str = PROP_ID,
    year: int = YEAR,
    owner: str = "DOE JANE",
    mailing_zip5: str = "77801",
    mailing_zip4: str = "1234",
    values: RealInfoValues = HOMESTEAD_CAPPED_2025,
) -> str:
    return _fixed_line(
        9082,
        {
            **values.slices(),
            (0, 12): prop_id,
            (17, 22): f"0{year}",
            (608, 678): owner,
            (753, 873): "123 OAK ST",
            (873, 923): "BRYAN",
            (923, 925): "TX",
            (978, 983): mailing_zip5,
            (983, 987): mailing_zip4,
        },
    )


def _land_detail_line(
    prop_id: str = PROP_ID,
    year: int = YEAR,
    land_value_raw: str = "00000000050000",
    acreage_raw: str = "00000000002500",
) -> str:
    return _fixed_line(
        184,
        {
            (0, 12): prop_id,
            (12, 16): str(year),
            (16, 28): "000000000001",
            (28, 32): "A1",
            (38, 63): "RESIDENTIAL LOT",
            (69, 83): acreage_raw,
            (140, 154): land_value_raw,
        },
    )


def _improvement_info_line(prop_id: str = PROP_ID, year: int = YEAR, imp_id: str = IMP_ID) -> str:
    return _fixed_line(
        49,
        {
            (0, 12): prop_id,
            (12, 16): str(year),
            (16, 28): imp_id,
            (28, 31): "R",
            (38, 49): "RESIDENTIAL",
        },
    )


def _improvement_detail_line(
    detail_seq: str,
    description: str,
    year_built: str,
    detail_value_raw: str,
    *,
    prop_id: str = PROP_ID,
    year: int = YEAR,
    imp_id: str = IMP_ID,
) -> str:
    return _fixed_line(
        622,
        {
            (0, 12): prop_id,
            (12, 16): str(year),
            (16, 28): imp_id,
            (28, 40): detail_seq,
            (50, 75): description,
            (85, 89): year_built,
            (93, 108): "00001800.000000",
            (108, 122): detail_value_raw,
            (122, 622): "R30,U60,L30,D60",
        },
    )


def _improvement_detail_attr_line(
    attribute_type: str,
    attribute_value: str,
    *,
    prop_id: str = PROP_ID,
    year: int = YEAR,
    imp_id: str = IMP_ID,
) -> str:
    return _fixed_line(
        87,
        {
            (0, 12): prop_id,
            (12, 16): str(year),
            (16, 28): imp_id,
            (28, 40): "000000000001",
            (52, 77): attribute_type,
            (77, 87): attribute_value,
        },
    )


def _entity_info_line(prop_id: str = PROP_ID, year: int = YEAR) -> str:
    return _fixed_line(
        418,
        {
            (0, 12): prop_id,
            (12, 17): f"0{year}",
            (41, 53): "000000237993",
            (53, 63): "G1",
            (63, 113): "BRAZOS COUNTY",
            (148, 163): "000000000250000",
            (163, 178): "000000000200000",
            (298, 313): "000000000050000",
            (313, 328): "000000000000000",
            (328, 343): "000000000000000",
            (388, 403): "000000000260000",
            (403, 418): "000000000250000",
        },
    )


def _write_qualifying_six_file_source(root: Path, year: int = YEAR) -> dict[str, Path]:
    extract_dir = root / "extracted" / str(year)
    extract_dir.mkdir(parents=True, exist_ok=True)
    duplicate_attr = _improvement_detail_attr_line("Fireplace", "BRICK", year=year)
    files_contents = {
        "APPRAISAL_INFO.TXT": [_info_line(year=year)],
        "APPRAISAL_LAND_DETAIL.TXT": [_land_detail_line(year=year)],
        "APPRAISAL_IMPROVEMENT_INFO.TXT": [_improvement_info_line(year=year)],
        "APPRAISAL_IMPROVEMENT_DETAIL.TXT": [
            _improvement_detail_line(
                "000000000001", "MAIN AREA", "1998", "0000200000.00", year=year
            ),
            _improvement_detail_line("000000000002", "GARAGE", "2005", "0000020000.00", year=year),
        ],
        "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT": [
            _improvement_detail_attr_line("Number of Bedrooms", "3", year=year),
            _improvement_detail_attr_line("Plumbing", "2 1/2", year=year),
            duplicate_attr,
            duplicate_attr,
        ],
        "APPRAISAL_ENTITY_INFO.TXT": [_entity_info_line(year=year)],
    }
    paths: dict[str, Path] = {}
    for filename, lines in files_contents.items():
        path = extract_dir / filename
        path.write_text("\r\n".join(lines) + "\r\n", encoding="latin-1")
        paths[filename] = path
    return paths


class CadStageTests(TestCase):
    def _options(self, year: int = YEAR) -> RefreshOptions:
        return RefreshOptions(tax_year=year, skip_download=True, skip_extract=True)

    def _operation(self) -> ImportOperation:
        return ImportOperation.objects.create(county="brazos", intent="cad_stage_test")

    def test_prepare_inspect_and_persist_qualifying_six_file_source(self):
        stage = CadRefreshStage()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _write_qualifying_six_file_source(root)
            operation = self._operation()

            with (
                county_writer(operation),
                self.settings(
                    BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                    BCAD_EXTRACT_DIR=str(root / "extracted"),
                ),
            ):
                preparation = stage.prepare(self._options())
                inspection = stage.inspect(preparation, operation)

                self.assertFalse(PropertyAccount.objects.exists())
                self.assertFalse(PropertyJurisdictionExemption.objects.exists())

                persisted = stage.persist(preparation)

                expected_digests = {
                    name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for name, path in paths.items()
                }
                expected_working_paths = {
                    name: str(path) for name, path in preparation.payload.text_files.items()
                }

        expected_cad_inspection = (
            '{"records_by_file": {'
            '"APPRAISAL_INFO.TXT": 1, '
            '"APPRAISAL_LAND_DETAIL.TXT": 1, '
            '"APPRAISAL_IMPROVEMENT_INFO.TXT": 1, '
            '"APPRAISAL_IMPROVEMENT_DETAIL.TXT": 2, '
            '"APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT": 4, '
            '"APPRAISAL_ENTITY_INFO.TXT": 1'
            '}, "duplicates_by_file": {'
            '"APPRAISAL_INFO.TXT": 0, '
            '"APPRAISAL_LAND_DETAIL.TXT": 0, '
            '"APPRAISAL_IMPROVEMENT_INFO.TXT": 0, '
            '"APPRAISAL_IMPROVEMENT_DETAIL.TXT": 0, '
            '"APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT": 1, '
            '"APPRAISAL_ENTITY_INFO.TXT": 0'
            "}}"
        )
        self.assertEqual(json.dumps(operation.evidence["cad_inspection"]), expected_cad_inspection)
        self.assertEqual(
            json.dumps(dict(inspection.metrics)),
            '{"APPRAISAL_INFO.TXT": 1, '
            '"APPRAISAL_LAND_DETAIL.TXT": 1, '
            '"APPRAISAL_IMPROVEMENT_INFO.TXT": 1, '
            '"APPRAISAL_IMPROVEMENT_DETAIL.TXT": 2, '
            '"APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT": 4, '
            '"APPRAISAL_ENTITY_INFO.TXT": 1}',
        )

        expected_persist_metrics = (
            '{"APPRAISAL_INFO.TXT": 1, '
            '"APPRAISAL_LAND_DETAIL.TXT": 1, '
            '"APPRAISAL_IMPROVEMENT_INFO.TXT": 1, '
            '"APPRAISAL_IMPROVEMENT_DETAIL.TXT": 2, '
            '"APPRAISAL_ENTITY_INFO.TXT": 2, '
            '"APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT": 2}'
        )
        self.assertEqual(json.dumps(dict(persisted.metrics)), expected_persist_metrics)

        expected_source_order = [
            "APPRAISAL_INFO.TXT",
            "APPRAISAL_LAND_DETAIL.TXT",
            "APPRAISAL_IMPROVEMENT_INFO.TXT",
            "APPRAISAL_IMPROVEMENT_DETAIL.TXT",
            "APPRAISAL_ENTITY_INFO.TXT",
            "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT",
        ]
        sources = operation.evidence["sources"]
        self.assertEqual([Path(item["path"]).name for item in sources], expected_source_order)
        for item in sources:
            filename = Path(item["path"]).name
            self.assertEqual(item["path"], expected_working_paths[filename])
            self.assertEqual(item["sha256"], expected_digests[filename])
            self.assertEqual(item["stage"], "cad")
            self.assertEqual(item["source_year"], YEAR)
            self.assertEqual(item["target_year"], YEAR)
            self.assertIsNone(item["source_url"])

        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        self.assertEqual(account.owner_name, "DOE JANE")
        self.assertEqual(account.mailing_zip, "77801-1234")
        self.assertEqual(account.assessed_value, Decimal("250000"))

        land = PropertyLand.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        self.assertEqual(land.land_value, Decimal("50000.00"))
        self.assertEqual(land.acreage, Decimal("0.2500"))

        improvement = PropertyImprovement.objects.get(prop_id=PROP_ID, tax_year=YEAR, imp_id=IMP_ID)
        self.assertEqual(improvement.year_built, 1998)
        self.assertEqual(PropertyImprovementDetail.objects.filter(tax_year=YEAR).count(), 2)

        characteristic = PropertyBuildingCharacteristic.objects.get(
            prop_id=PROP_ID, tax_year=YEAR, imp_id=IMP_ID
        )
        self.assertEqual(characteristic.bedrooms, 3)
        self.assertEqual(characteristic.bathrooms, Decimal("2"))
        self.assertEqual(characteristic.half_baths, 1)

        feature = PropertyExtraFeature.objects.get(prop_id=PROP_ID, tax_year=YEAR, imp_id=IMP_ID)
        self.assertEqual(feature.feature_type, "Fireplace")
        self.assertEqual(feature.feature_value, "BRICK")

        exemptions = PropertyJurisdictionExemption.objects.filter(
            county="brazos", account_number=PROP_ID, tax_year=YEAR
        ).order_by("exemption_code")
        self.assertEqual(
            [(row.exemption_code, row.taxable_value, row.exemption_amount) for row in exemptions],
            [
                ("", Decimal("250000"), None),
                ("HS", Decimal("200000"), Decimal("50000")),
            ],
        )

    def test_preflight_and_inspection_rejection_messages(self):
        cases = (
            (
                "missing file",
                "CAD preflight missing required PACS files: APPRAISAL_ENTITY_INFO.TXT",
            ),
            (
                "short line",
                "CAD preflight failed PACS key/year integrity for APPRAISAL_INFO.TXT.",
            ),
            (
                "missing required field",
                "CAD preflight failed PACS key/year integrity for APPRAISAL_IMPROVEMENT_INFO.TXT.",
            ),
            (
                "wrong year",
                "CAD preflight failed PACS key/year integrity for APPRAISAL_INFO.TXT.",
            ),
            (
                "invalid property key",
                "Invalid canonical property key in APPRAISAL_INFO.TXT, row 1.",
            ),
            (
                "malformed numeric",
                "Malformed numeric land_value in APPRAISAL_LAND_DETAIL.TXT, row 1.",
            ),
            (
                "malformed acreage",
                "Malformed numeric acreage in APPRAISAL_LAND_DETAIL.TXT, row 1.",
            ),
            (
                "conflicting key",
                "Conflicting canonical key in APPRAISAL_INFO.TXT, row 2.",
            ),
        )
        stage = CadRefreshStage()

        for kind, expected_message in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = _write_qualifying_six_file_source(root)
                if kind == "missing file":
                    paths["APPRAISAL_ENTITY_INFO.TXT"].unlink()
                elif kind == "short line":
                    paths["APPRAISAL_INFO.TXT"].write_text(
                        _info_line()[:50] + "\r\n", encoding="latin-1"
                    )
                elif kind == "missing required field":
                    paths["APPRAISAL_IMPROVEMENT_INFO.TXT"].write_text(
                        _improvement_info_line(imp_id="") + "\r\n", encoding="latin-1"
                    )
                elif kind == "wrong year":
                    paths["APPRAISAL_INFO.TXT"].write_text(
                        _info_line(year=YEAR - 1) + "\r\n", encoding="latin-1"
                    )
                elif kind == "invalid property key":
                    paths["APPRAISAL_INFO.TXT"].write_text(
                        _info_line(prop_id="ABC") + "\r\n", encoding="latin-1"
                    )
                elif kind == "malformed numeric":
                    paths["APPRAISAL_LAND_DETAIL.TXT"].write_text(
                        _land_detail_line(land_value_raw="BAD") + "\r\n", encoding="latin-1"
                    )
                elif kind == "malformed acreage":
                    paths["APPRAISAL_LAND_DETAIL.TXT"].write_text(
                        _land_detail_line(acreage_raw="BAD") + "\r\n", encoding="latin-1"
                    )
                elif kind == "conflicting key":
                    paths["APPRAISAL_INFO.TXT"].write_text(
                        _info_line(owner="DOE JANE")
                        + "\r\n"
                        + _info_line(owner="DOE JOHN")
                        + "\r\n",
                        encoding="latin-1",
                    )

                operation = self._operation()
                with (
                    county_writer(operation),
                    self.settings(
                        BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                        BCAD_EXTRACT_DIR=str(root / "extracted"),
                    ),
                    self.assertRaises(CommandError) as exc_info,
                ):
                    preparation = stage.prepare(self._options())
                    stage.inspect(preparation, operation)

                self.assertEqual(str(exc_info.exception), expected_message)
                self.assertNotIn("cad_inspection", operation.evidence)
                self.assertFalse(PropertyAccount.objects.exists())

    def test_preflight_rejects_a_land_row_cut_off_before_the_end_of_its_land_value(self):
        """The minimum length must reach the land value, not stop at the acreage."""
        stage = CadRefreshStage()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _write_qualifying_six_file_source(root, year=2025)
            paths["APPRAISAL_LAND_DETAIL.TXT"].write_text(
                LAND_ROW_2025[:153] + "\r\n", encoding="latin-1"
            )
            operation = self._operation()
            with (
                county_writer(operation),
                self.settings(
                    BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                    BCAD_EXTRACT_DIR=str(root / "extracted"),
                ),
                self.assertRaises(CommandError) as exc_info,
            ):
                preparation = stage.prepare(self._options(2025))
                stage.inspect(preparation, operation)

        self.assertEqual(
            str(exc_info.exception),
            "CAD preflight failed PACS key/year integrity for APPRAISAL_LAND_DETAIL.TXT.",
        )

    def test_preflight_rejects_an_info_row_without_readable_certified_values(self):
        """A row that stops before the last cap amount, or holds text in one, blocks the import."""
        whole = _info_line(year=2025)
        cases = {
            "cut off": (
                whole[:9081],
                "CAD preflight failed PACS key/year integrity for APPRAISAL_INFO.TXT.",
            ),
            "not a number": (
                whole[:9067] + "BAD".ljust(15),
                "Malformed numeric circuit_breaker_cap_amount in APPRAISAL_INFO.TXT, row 1.",
            ),
        }
        for name, (row, message) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = _write_qualifying_six_file_source(root, year=2025)
                paths["APPRAISAL_INFO.TXT"].write_text(row + "\r\n", encoding="latin-1")
                operation = self._operation()
                stage = CadRefreshStage()
                with (
                    county_writer(operation),
                    self.settings(
                        BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                        BCAD_EXTRACT_DIR=str(root / "extracted"),
                    ),
                    self.assertRaises(CommandError) as exc_info,
                ):
                    stage.inspect(stage.prepare(self._options(2025)), operation)

                self.assertEqual(str(exc_info.exception), message)

    def _inspect_info(
        self, root: Path, year: int, info: str
    ) -> tuple[CadRefreshStage, StagePreparation, StageResult]:
        """Inspect a qualifying source whose APPRAISAL_INFO.TXT holds ``info``."""
        stage = CadRefreshStage()
        paths = _write_qualifying_six_file_source(root, year=year)
        paths["APPRAISAL_INFO.TXT"].write_bytes(info.encode("latin-1"))
        operation = self._operation()
        with (
            county_writer(operation),
            self.settings(
                BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                BCAD_EXTRACT_DIR=str(root / "extracted"),
            ),
        ):
            preparation = stage.prepare(self._options(year))
            return stage, preparation, stage.inspect(preparation, operation)

    def _split_info_record(self) -> str:
        """A 2024-width row broken where the real 2024 export's one split row is."""
        row = _info_line(year=2024).ljust(9247)
        return row[:717] + "\n" + row[718:4585] + "\n" + row[4586:]

    def test_loads_a_record_that_line_breaks_split_over_three_lines(self):
        other = _info_line(prop_id="000000010014", year=2024).ljust(9247)
        content = f"{other}\r\n{self._split_info_record()}\r\n"
        with tempfile.TemporaryDirectory() as tmp:
            stage, preparation, inspection = self._inspect_info(Path(tmp), 2024, content)
            stage.persist(preparation)

        self.assertEqual(inspection.metrics["APPRAISAL_INFO.TXT"], 2)
        account = PropertyAccount.objects.get(prop_id=PROP_ID)
        self.assertEqual((account.owner_name, account.mailing_city), ("DOE JANE", "BRYAN"))
        self.assertEqual((account.total_value, account.circuit_breaker_cap_amount), (676378, 0))

    def test_preflight_names_the_line_of_a_record_that_cannot_be_joined(self):
        whole = _info_line(prop_id="000000010014", year=2024).ljust(9247)
        last = _info_line(prop_id="000000010015", year=2024).ljust(9247)
        split = self._split_info_record()
        cases = {
            "a piece is one character short": (split[:4500] + split[4501:], "717"),
            "the last piece is missing": (split[:4585], "717"),
            "one short line, long enough for every field": (whole[:9100], "9,100"),
            "a line is too long": (whole + " ", "9,248"),
        }
        for name, (broken, length) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                content = "".join(f"{row}\r\n" for row in (whole, "", broken, last))
                with self.assertRaises(CommandError) as exc_info:
                    self._inspect_info(Path(tmp), 2024, content)

                self.assertEqual(
                    str(exc_info.exception),
                    f"CAD preflight failed PACS record length for APPRAISAL_INFO.TXT, line 3: "
                    f"{length} characters, but the file's records have 9,247.",
                )

    def test_preflight_says_when_an_export_predates_the_circuit_breaker_field(self):
        # The records of the 2016 and 2017 exports, and of the 2021 to 2023 ones.
        for length in (8602, 9067):
            with self.subTest(length=length), tempfile.TemporaryDirectory() as tmp:
                row = _info_line(year=2022)[:length]
                with self.assertRaises(CommandError) as exc_info:
                    self._inspect_info(Path(tmp), 2022, f"{row}\r\n")

                self.assertEqual(
                    str(exc_info.exception),
                    f"This certified export predates the circuit-breaker cap field: the records "
                    f"in APPRAISAL_INFO.TXT have {length:,} characters and end before it. "
                    "Property data can be loaded only from the 2024 export or a later one.",
                )

    def test_loads_real_certified_values_and_cap_amounts_onto_each_account(self):
        stage = CadRefreshStage()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _write_qualifying_six_file_source(root, year=2025)
            paths["APPRAISAL_INFO.TXT"].write_text(
                "".join(
                    _info_line(prop_id=values.prop_id, year=2025, values=values) + "\r\n"
                    for values in (HOMESTEAD_CAPPED_2025, CIRCUIT_BREAKER_CAPPED_2025)
                ),
                encoding="latin-1",
            )
            operation = self._operation()
            with (
                county_writer(operation),
                self.settings(
                    BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                    BCAD_EXTRACT_DIR=str(root / "extracted"),
                ),
            ):
                preparation = stage.prepare(self._options(2025))
                stage.inspect(preparation, operation)
                stage.persist(preparation)

        self.assertEqual(
            list(
                PropertyAccount.objects.order_by("prop_id").values_list(
                    "total_value",
                    "land_value",
                    "improvement_value",
                    "homestead_cap_amount",
                    "circuit_breaker_cap_amount",
                    # Still the entity file's figure, not the 675,693 or 1,008,331 of this file.
                    "assessed_value",
                )
            ),
            [
                (676378, 32376, 206926, 685, 0, 250000),
                (1625000, 1625000, 0, 0, 616669, None),
            ],
        )

    def _search_page_after_loading(self, year: int, land_rows: Sequence[str]) -> HttpResponse:
        """Load an account with real land rows as ``year``'s active data, then search for it."""
        stage = CadRefreshStage()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _write_qualifying_six_file_source(root, year=year)
            paths["APPRAISAL_INFO.TXT"].write_text(
                _info_line(prop_id=REAL_LAND_PROP_ID, year=year) + "\r\n", encoding="latin-1"
            )
            paths["APPRAISAL_LAND_DETAIL.TXT"].write_text(
                "".join(f"{row}\r\n" for row in land_rows), encoding="latin-1"
            )
            operation = self._operation()
            with (
                county_writer(operation),
                self.settings(
                    BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                    BCAD_EXTRACT_DIR=str(root / "extracted"),
                ),
            ):
                preparation = stage.prepare(self._options(year))
                stage.inspect(preparation, operation)
                stage.persist(preparation)
        BrazosPropertySnapshot.objects.create(
            tax_year=year, outcome=SnapshotOutcome.PARTIAL, cad_source_year=year
        )
        response = self.client.get(reverse("brazos_index"), {"owner_name": "DOE"})
        self.assertEqual(
            [row["prop_id"] for row in response.context["results"]], [REAL_LAND_PROP_ID]
        )
        return response

    def test_search_page_shows_the_real_2025_land_value_and_acreage(self):
        response = self._search_page_after_loading(2025, [LAND_ROW_2025])

        result = response.context["results"][0]
        self.assertEqual(result["land_value"], Decimal("2833677"))
        self.assertEqual(result["acreage"], Decimal("573.9000"))
        self.assertContains(response, "$2,833,677")
        self.assertContains(response, "573.90")

    def test_search_page_sums_the_real_2026_land_rows(self):
        response = self._search_page_after_loading(2026, LAND_ROWS_2026)

        result = response.context["results"][0]
        self.assertEqual(result["land_value"], Decimal("4799007"))
        self.assertEqual(result["acreage"], Decimal("573.9000"))
        self.assertContains(response, "$4,799,007")
        self.assertContains(response, "573.90")

    def test_persist_rejects_wrong_year_row_without_preflight(self):
        wrong_year_lines = {
            "APPRAISAL_INFO.TXT": _info_line(year=YEAR - 1),
            "APPRAISAL_LAND_DETAIL.TXT": _land_detail_line(year=YEAR - 1),
            "APPRAISAL_IMPROVEMENT_INFO.TXT": _improvement_info_line(year=YEAR - 1),
            "APPRAISAL_IMPROVEMENT_DETAIL.TXT": _improvement_detail_line(
                "000000000001", "MAIN AREA", "1998", "0000200000.00", year=YEAR - 1
            ),
            "APPRAISAL_ENTITY_INFO.TXT": _entity_info_line(year=YEAR - 1),
            "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT": _improvement_detail_attr_line(
                "Fireplace", "BRICK", year=YEAR - 1
            ),
        }
        stage = CadRefreshStage()

        for filename, wrong_line in wrong_year_lines.items():
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = _write_qualifying_six_file_source(root)
                paths[filename].write_text(wrong_line + "\r\n", encoding="latin-1")

                operation = self._operation()
                with (
                    county_writer(operation),
                    self.settings(
                        BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                        BCAD_EXTRACT_DIR=str(root / "extracted"),
                    ),
                ):
                    preparation = stage.prepare(self._options())
                    with self.assertRaises(CommandError) as exc_info, transaction.atomic():
                        stage.persist(preparation)

                self.assertIn(filename, str(exc_info.exception))
                self.assertFalse(PropertyAccount.objects.exists())

    def test_inspect_reads_each_pacs_file_once(self):
        stage = CadRefreshStage()
        reads: list[str] = []
        rust_reads: list[str] = []

        def recording_iter_pacs_records(path: Path):
            reads.append(path.name)
            return iter_pacs_records(path)

        def recording_open_pacs_reader(path: Path, *args, **rules):
            rust_reads.append(path.name)
            return open_pacs_reader(path, *args, **rules)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_qualifying_six_file_source(root)
            operation = self._operation()

            with (
                county_writer(operation),
                self.settings(
                    BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                    BCAD_EXTRACT_DIR=str(root / "extracted"),
                ),
                patch(
                    "counties.brazos.cad_refresh.iter_pacs_records",
                    side_effect=recording_iter_pacs_records,
                ),
                patch(
                    "counties.brazos.cad_refresh.open_pacs_reader",
                    side_effect=recording_open_pacs_reader,
                ),
            ):
                preparation = stage.prepare(self._options())
                inspection = stage.inspect(preparation, operation)

        expected_counts = {
            "APPRAISAL_INFO.TXT": 1,
            "APPRAISAL_LAND_DETAIL.TXT": 1,
            "APPRAISAL_IMPROVEMENT_INFO.TXT": 1,
            "APPRAISAL_IMPROVEMENT_DETAIL.TXT": 2,
            "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT": 4,
            "APPRAISAL_ENTITY_INFO.TXT": 1,
        }
        self.assertEqual(rust_reads, ["APPRAISAL_LAND_DETAIL.TXT"])
        self.assertEqual(Counter(reads + rust_reads), dict.fromkeys(expected_counts, 1))
        self.assertEqual(dict(inspection.metrics), expected_counts)
        self.assertEqual(
            operation.evidence["cad_inspection"],
            {
                "records_by_file": expected_counts,
                "duplicates_by_file": {
                    "APPRAISAL_INFO.TXT": 0,
                    "APPRAISAL_LAND_DETAIL.TXT": 0,
                    "APPRAISAL_IMPROVEMENT_INFO.TXT": 0,
                    "APPRAISAL_IMPROVEMENT_DETAIL.TXT": 0,
                    "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT": 1,
                    "APPRAISAL_ENTITY_INFO.TXT": 0,
                },
            },
        )

    def test_inspect_rejects_empty_and_whitespace_only_pacs_file(self):
        stage = CadRefreshStage()

        for kind, contents in (("empty", ""), ("blank only", "   \r\n\r\n")):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = _write_qualifying_six_file_source(root)
                paths["APPRAISAL_INFO.TXT"].write_text(contents, encoding="latin-1")
                operation = self._operation()

                with (
                    county_writer(operation),
                    self.settings(
                        BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                        BCAD_EXTRACT_DIR=str(root / "extracted"),
                    ),
                    self.assertRaises(CommandError) as exc_info,
                ):
                    preparation = stage.prepare(self._options())
                    stage.inspect(preparation, operation)

                self.assertEqual(
                    str(exc_info.exception),
                    "CAD preflight failed PACS key/year integrity for APPRAISAL_INFO.TXT.",
                )
                self.assertNotIn("cad_inspection", operation.evidence)

    def test_inspect_multi_error_precedence(self):
        stage = CadRefreshStage()
        cases = (
            (
                "earlier file inspection beats later file preflight",
                "Invalid canonical property key in APPRAISAL_INFO.TXT, row 1.",
            ),
            (
                "earlier row inspection beats later row preflight",
                "Malformed numeric land_value in APPRAISAL_LAND_DETAIL.TXT, row 1.",
            ),
            (
                "same row short line beats invalid property key",
                "CAD preflight failed PACS key/year integrity for APPRAISAL_INFO.TXT.",
            ),
            (
                "same row wrong year beats malformed numeric",
                "CAD preflight failed PACS key/year integrity for APPRAISAL_LAND_DETAIL.TXT.",
            ),
            (
                "same row blank required field beats invalid property key",
                "CAD preflight failed PACS key/year integrity for APPRAISAL_INFO.TXT.",
            ),
        )

        for kind, expected_message in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = _write_qualifying_six_file_source(root)
                if kind == "earlier file inspection beats later file preflight":
                    paths["APPRAISAL_INFO.TXT"].write_text(
                        _info_line(prop_id="ABC") + "\r\n", encoding="latin-1"
                    )
                    paths["APPRAISAL_LAND_DETAIL.TXT"].write_text(
                        _land_detail_line(year=YEAR - 1) + "\r\n", encoding="latin-1"
                    )
                elif kind == "earlier row inspection beats later row preflight":
                    paths["APPRAISAL_LAND_DETAIL.TXT"].write_text(
                        _land_detail_line(land_value_raw="BAD")
                        + "\r\n"
                        + _land_detail_line(year=YEAR - 1)
                        + "\r\n",
                        encoding="latin-1",
                    )
                elif kind == "same row short line beats invalid property key":
                    paths["APPRAISAL_INFO.TXT"].write_text(
                        _info_line(prop_id="ABC")[:50] + "\r\n", encoding="latin-1"
                    )
                elif kind == "same row wrong year beats malformed numeric":
                    paths["APPRAISAL_LAND_DETAIL.TXT"].write_text(
                        _land_detail_line(year=YEAR - 1, land_value_raw="BAD") + "\r\n",
                        encoding="latin-1",
                    )
                elif kind == "same row blank required field beats invalid property key":
                    paths["APPRAISAL_INFO.TXT"].write_text(
                        _info_line(prop_id="") + "\r\n", encoding="latin-1"
                    )

                operation = self._operation()
                with (
                    county_writer(operation),
                    self.settings(
                        BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                        BCAD_EXTRACT_DIR=str(root / "extracted"),
                    ),
                    self.assertRaises(CommandError) as exc_info,
                ):
                    preparation = stage.prepare(self._options())
                    stage.inspect(preparation, operation)

                self.assertEqual(str(exc_info.exception), expected_message)
                self.assertNotIn("cad_inspection", operation.evidence)

    def test_inspect_fingerprints_using_parse_fn_matching_persist(self):
        stage = CadRefreshStage()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _write_qualifying_six_file_source(root)
            paths["APPRAISAL_INFO.TXT"].write_text(
                _info_line(mailing_zip5="", mailing_zip4="")
                + "\r\n"
                + _info_line(mailing_zip5="", mailing_zip4="1234")
                + "\r\n",
                encoding="latin-1",
            )
            operation = self._operation()

            with (
                county_writer(operation),
                self.settings(
                    BCAD_DOWNLOAD_DIR=str(root / "downloads"),
                    BCAD_EXTRACT_DIR=str(root / "extracted"),
                ),
            ):
                preparation = stage.prepare(self._options())
                stage.inspect(preparation, operation)
                persisted = stage.persist(preparation)

        self.assertEqual(
            operation.evidence["cad_inspection"]["records_by_file"]["APPRAISAL_INFO.TXT"], 2
        )
        self.assertEqual(
            operation.evidence["cad_inspection"]["duplicates_by_file"]["APPRAISAL_INFO.TXT"], 1
        )
        self.assertEqual(persisted.metrics["APPRAISAL_INFO.TXT"], 1)
        self.assertEqual(PropertyAccount.objects.filter(tax_year=YEAR).count(), 1)


class CadFileOrderTests(TestCase):
    """Missing-file warnings and replay messages follow the CAD load order (ADR-0024)."""

    PRESENT = (
        "APPRAISAL_INFO.TXT",
        "APPRAISAL_LAND_DETAIL.TXT",
        "APPRAISAL_IMPROVEMENT_INFO.TXT",
        "APPRAISAL_IMPROVEMENT_DETAIL.TXT",
    )

    def _write_present_files(self, directory: Path) -> list[Path]:
        directory.mkdir(parents=True, exist_ok=True)
        paths = []
        for filename in self.PRESENT:
            path = directory / filename
            path.write_text(f"{filename}\r\n", encoding="latin-1")
            paths.append(path)
        return paths

    def test_missing_file_warnings_name_entity_info_before_detail_attr(self):
        with tempfile.TemporaryDirectory() as tmp:
            extract_dir = Path(tmp)
            self._write_present_files(extract_dir)

            with self.assertLogs("brazos_cad", "WARNING") as logs:
                CadRefreshStage._resolve_text_files(extract_dir)

        self.assertEqual(
            logs.output,
            [
                "WARNING:brazos_cad:Missing expected file: APPRAISAL_ENTITY_INFO.TXT",
                "WARNING:brazos_cad:Missing expected file: APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT",
            ],
        )

    def test_replay_without_entity_info_or_detail_attr_names_entity_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sources = [
                {
                    "path": str(path),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "stage": "cad",
                    "source_year": YEAR,
                }
                for path in self._write_present_files(root / "retained")
            ]
            operation = ImportOperation.objects.create(county="brazos", intent="cad_replay_test")

            with (
                county_writer(operation),
                self.settings(BCAD_EXTRACT_DIR=str(root / "extracted")),
                self.assertRaises(ReplayRejected) as rejected,
            ):
                RetainedCadStage(sources).prepare(
                    RefreshOptions(tax_year=YEAR, skip_download=True, skip_extract=True)
                )

        self.assertEqual(
            str(rejected.exception), "Retained CAD input unavailable: APPRAISAL_ENTITY_INFO.TXT"
        )
