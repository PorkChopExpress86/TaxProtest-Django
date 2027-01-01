"""Which of BCAD's tax-rate workbooks the import reads, and which it refuses.

The refusals are from #612, #629, #639 and #665. Also how it reads rows that end early (#661).
"""

from __future__ import annotations

import struct
import zipfile
from collections.abc import Callable
from io import BytesIO, StringIO
from unittest.mock import patch

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazoria.portal import HOME_URL, RATES_HISTORICAL_URL
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import write_xlsx_bytes
from counties.brazoria.xlsx import _column_index, read_xlsx_rows
from counties.common.models import ImportOperation
from counties.common.tax_models import TaxUnitRate

URL = "https://example.test/rates.xlsx"
HEADER: list[object] = ["CODE", "TAX ENTITY", "2026 TAX RATE", "HS"]


def workbook(*headings: str) -> bytes:
    """A workbook with these rate columns: the first has the rate 0.1, the second 0.2."""
    rates = [(index + 1) / 10 for index in range(len(headings))]
    return write_xlsx_bytes([["CODE", "TAX ENTITY", *headings], ["GBC", "Brazoria County", *rates]])


SHEET, SHARED = "xl/worksheets/sheet1.xml", "xl/sharedStrings.xml"
WORKBOOK, RELATIONS = "xl/workbook.xml", "xl/_rels/workbook.xml.rels"
NAMES = {
    SHEET: "worksheet",
    SHARED: "shared strings",
    WORKBOOK: f"member {WORKBOOK}",
    RELATIONS: f"member {RELATIONS}",
}


def workbook_with(
    changed: dict[str, bytes | None] | None = None, *, method: int = zipfile.ZIP_DEFLATED
) -> bytes:
    """A good workbook whose code ``GBC`` is a shared string, with members changed or left out."""
    with zipfile.ZipFile(BytesIO(workbook("2026 TAX RATE"))) as source:
        members: dict[str, bytes | None] = {name: source.read(name) for name in source.namelist()}
    sheet = members[SHEET] or b""
    members[SHEET] = sheet.replace(b't="inlineStr"><is><t>GBC</t></is>', b't="s"><v>0</v>')
    assert members[SHEET] != sheet
    members[SHARED] = b"<sst><si><t>GBC</t></si></sst>"
    members.update(changed or {})
    out = BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        for name, data in members.items():
            if data is not None:
                archive.writestr(name, data)
    return out.getvalue()


def damaged(member: str, offset: int, value: bytes) -> bytes:
    """The workbook with ``value`` at this offset of the member's entry in the zip's directory."""
    content = bytearray(workbook_with())
    entry = content.rindex(member.encode()) - 46  # The name follows the 46 bytes of the entry.
    assert content[entry : entry + 4] == b"PK\x01\x02"
    content[entry + offset : entry + offset + len(value)] = value
    return bytes(content)


def with_damaged_data(member: str, method: int, offset: int) -> bytes:
    content = bytearray(workbook_with(method=method))
    data = content.index(member.encode()) + len(member) + offset
    content[data : data + 4] = b"\xff" * 4
    return bytes(content)


def with_unknown_method(member: str) -> bytes:
    """The method stands in the zip's directory and before the member's data."""
    content = bytearray(damaged(member, 10, b"\x63"))
    content[content.index(member.encode()) - 22] = 0x63
    return bytes(content)


def with_huge_offset(member: str) -> bytes:
    """The zip64 field of the member's directory entry says that its data starts at 2**63."""
    content = bytearray(damaged(member, 42, b"\xff" * 4))  # The offset is in the zip64 field.
    name = content.rindex(member.encode())
    field = struct.pack("<HHQ", 1, 8, 2**63)
    struct.pack_into("<H", content, name - 46 + 30, len(field))
    end = content.rindex(b"PK\x05\x06")
    [size] = struct.unpack_from("<L", content, end + 12)
    struct.pack_into("<L", content, end + 12, size + len(field))
    after_name = name + len(member)
    content[after_name:after_name] = field
    return bytes(content)


def with_rates_in(column: str) -> bytes:
    """The good workbook with its rate column, heading and all, moved to this one."""
    with zipfile.ZipFile(BytesIO(workbook_with())) as source:
        sheet = source.read(SHEET)
    return workbook_with({SHEET: sheet.replace(b'r="C', f'r="{column}'.encode())})


def in_encoding(encoding: str) -> bytes:
    return f'<?xml version="1.0" encoding="{encoding}"?><a/>'.encode()


class TaxRateWorkbookTests(TestCase):
    def setUp(self):
        cad.BrazoriaCadImportTests.setUp(self)
        self.link = "2026 rates"
        self.content = b""
        patcher = patch("counties.brazoria.portal.requests.get", side_effect=self.get)
        patcher.start()
        self.addCleanup(patcher.stop)
        TaxUnitRate.objects.create(
            county="brazoria", tax_year=2026, tax_unit_code="OLD", adopted_rate="0.01"
        )

    def get(self, url: str, **options: object) -> requests.Response:
        response = requests.Response()
        response.status_code, response.url = 200, url
        response._content = self.content
        if url != URL:
            menu = '<a href="/2026-tax-rates/">2026 Tax Rates</a>'
            links = {
                HOME_URL: "",
                RATES_HISTORICAL_URL: '<a href="/files/2024-rates.xlsx">2024 rates</a>',
            }
            link = links.get(url, f'<a href="{URL}">{self.link}</a>')
            response._content = (menu + link).encode()
        return response

    def run_import(self, *flags: str) -> ImportOperation:
        self.printed = StringIO()
        call_command("import_brazoria_tax_rates", *flags, stdout=self.printed)
        return ImportOperation.objects.latest("started_at")

    def rates(self) -> dict[str, str]:
        rows = TaxUnitRate.objects.filter(county="brazoria", tax_year=2026)
        return {row.tax_unit_code: str(row.adopted_rate.normalize()) for row in rows}

    def assert_refused(self, message: str, *flags: str) -> None:
        """The import fails with ``message``, and so does its dry run. The stored rates stay."""
        for run in ((*flags, "--dry-run"), flags):
            with self.subTest(run):
                with self.assertRaises(CommandError) as raised:
                    self.run_import(*run)
                self.assertEqual(str(raised.exception), message)
                operation = ImportOperation.objects.latest("started_at")
                self.assertEqual((operation.status, operation.errors), ("failed", [message]))
                self.assertNotIn("committed", operation.evidence)
                self.assertEqual("sources" in operation.evidence, "--dry-run" not in run)
                self.assertEqual(self.rates(), {"OLD": "0.01"})

    def no_column(self, *headings: str) -> str:
        named = ", ".join(f"'{heading}'" for heading in headings)
        return (
            f"BCAD's tax-rate workbook {URL} does not have one rate column for 2026. Its rate "
            f"headings: {named}. The rates stored for 2026 are unchanged."
        )

    def test_a_workbook_without_one_column_for_the_year_is_refused(self):
        for headings in (
            ("2024 TAX RATE",),
            ("TAX RATE",),
            ("26 TAX RATE",),
            ("12026 TAX RATE",),
            ("20260 TAX RATE",),
            ("2025-2026 TAX RATE",),
            ("2024 TAX RATE", "2025 TAX RATE"),
            ("2026 TAX RATE", "2026 TAX RATE"),
        ):
            self.content = workbook(*headings)
            self.assert_refused(self.no_column(*headings), "--year", "2026", "--url", URL)

    def test_a_link_with_the_wrong_year_is_refused(self):
        self.content = workbook("2025 TAX RATE")
        for flags in ((), ("--year", "2026")):
            self.assert_refused(self.no_column("2025 TAX RATE"), *flags)

    def test_the_column_of_the_year_is_read(self):
        for headings, rate in (
            (("2026 TAX RATE",), "0.001"),
            (("2026 Tax Rate ",), "0.001"),
            (("2025 TAX RATE", "2026 TAX RATE"), "0.002"),
            (("2026 TAX RATE", "2025 TAX RATE"), "0.001"),
        ):
            with self.subTest(headings):
                TaxUnitRate.objects.all().delete()
                self.content = workbook(*headings)
                operation = self.run_import("--year", "2026", "--url", URL)
                self.assertTrue(operation.evidence["committed"])
                self.assertEqual(self.rates(), {"GBC": rate})

    def test_a_workbook_without_a_rate_heading_keeps_its_message(self):
        self.content = workbook("2026 RATE")
        self.assert_refused(
            "BCAD tax-rate workbook has no TAX RATE header.", "--year", "2026", "--url", URL
        )

    def test_an_old_xls_file_is_named_as_the_reason(self):
        self.content = bytes.fromhex("D0CF11E0A1B11AE1") + b"the rest of the file"
        message = (
            f"BCAD's tax-rate workbook {URL} is in the old .xls format, which the import cannot "
            "read. The rates stored for 2026 are unchanged."
        )
        for flags in (("--year", "2026"), ("--year", "2026", "--url", URL)):
            self.assert_refused(message, *flags)

    def test_another_file_that_is_no_workbook_keeps_its_message(self):
        self.content = b"<html>Not found</html>"
        self.assert_refused(
            "Could not read BCAD tax-rate workbook: Workbook is not a valid xlsx file: File is "
            "not a zip file",
            "--year",
            "2026",
            "--url",
            URL,
        )

    def assert_unreadable(self, content: bytes, reason: str) -> None:
        self.content = content
        self.assert_refused(
            f"Could not read BCAD tax-rate workbook: {reason}", "--year", "2026", "--url", URL
        )

    def test_a_member_that_cannot_be_read_is_named(self):
        damages: tuple[tuple[Callable[[str], bytes], str], ...] = (
            (
                lambda member: with_damaged_data(member, zipfile.ZIP_DEFLATED, 0),
                "Error -3 while decompressing data: invalid block type",
            ),
            (
                lambda member: with_damaged_data(member, zipfile.ZIP_BZIP2, 4),
                "Invalid data stream",
            ),
            (
                lambda member: with_damaged_data(member, zipfile.ZIP_LZMA, 9),
                "Corrupt input data",
            ),
            (
                lambda member: with_damaged_data(member, zipfile.ZIP_ZSTANDARD, 0),
                "Unable to decompress Zstandard data: Unknown frame descriptor",
            ),
            (with_huge_offset, "Python int too large to convert to C ssize_t"),
            (lambda member: damaged(member, 16, b"\0" * 4), "Bad CRC-32 for file '{member}'"),
            (
                lambda member: damaged(member, 8, b"\1"),
                "File '{member}' is encrypted, password required for extraction",
            ),
            (with_unknown_method, "That compression method is not supported"),
            (
                lambda member: workbook_with({member: in_encoding("no-such")}),
                "unknown encoding: no-such",
            ),
            (
                lambda member: workbook_with({member: in_encoding("big5")}),
                "multi-byte encodings are not supported",
            ),
        )
        for damage, error in damages:
            for member, name in NAMES.items():
                with self.subTest(member, error=error):
                    self.assert_unreadable(
                        damage(member),
                        f"Workbook {name} cannot be read: {error.format(member=member)}",
                    )

    def test_a_damaged_version_number_is_refused(self):
        self.assert_unreadable(
            damaged(SHARED, 6, b"\xff"), "Workbook is not a valid xlsx file: zip file version 25.5"
        )

    def test_a_damaged_directory_is_refused(self):
        misplaced = bytearray(workbook_with(method=zipfile.ZIP_STORED))
        misplaced[misplaced.rindex(b"PK\x05\x06") + 17] = 0xFF
        # The data starts after the end of the file, and zipfile's own check of that is misled.
        past_the_end = bytearray(damaged(RELATIONS, 44, b"\x27"))
        past_the_end[past_the_end.index(SHARED.encode()) - 1] = 0xA4
        name = bytearray(damaged(SHARED, 9, b"\x08"))  # The name is said to be UTF-8.
        name[name.rindex(SHARED.encode())] = 0xFF
        for content, reason in (
            (misplaced, "Workbook shared strings cannot be read: negative seek value -63100"),
            (past_the_end, "Workbook shared strings cannot be read: EOFError"),
            (
                name,
                "Workbook is not a valid xlsx file: 'utf-8' codec can't decode byte 0xff in "
                "position 0: invalid start byte",
            ),
        ):
            with self.subTest(reason):
                self.assert_unreadable(bytes(content), reason)

    def test_shared_strings_and_a_worksheet_that_are_not_xml_are_refused(self):
        for member, data, error in (
            (SHARED, b"<sst>", "no element found: line 1, column 5"),
            (SHARED, b"", "no element found: line 1, column 0"),
            (SHEET, b"<worksheet>", "no element found: line 1, column 11"),
        ):
            with self.subTest(member, data=data):
                self.assert_unreadable(
                    workbook_with({member: data}),
                    f"Workbook {NAMES[member]} cannot be read: {error}",
                )

    # ------------------------------------------------------------------ the last column (#738)

    def test_a_cell_after_the_last_column_is_refused(self):
        for column in ("XFE", "xfe", "ZZZ", "AAAA", "ZZZZ"):
            with self.subTest(column):
                self.assert_unreadable(
                    with_rates_in(column),
                    f"Workbook worksheet has an unsupported column reference: '{column}1'",
                )

    def test_a_very_long_column_name_is_refused(self):
        """Without the limit, reading the last one uses up the memory. So its name goes first."""
        for column in ("ABCDEFGHIJ", "A" * 100_000):
            reason = f"unsupported column reference: '{f'{column}1'[:20]}'$"
            with self.subTest(length=len(column)):
                with self.assertRaisesRegex(ValueError, reason):
                    _column_index(f"{column}1")
                with self.assertRaisesRegex(ValueError, reason):
                    read_xlsx_rows(with_rates_in(column))

    def test_the_last_column_is_read(self):
        self.content = with_rates_in("XFD")
        self.assertEqual([len(row) for row in read_xlsx_rows(self.content)], [16_384, 16_384])
        self.run_import("--year", "2026", "--url", URL)
        self.assertEqual(self.rates(), {"GBC": "0.001"})

    def test_a_workbook_that_can_be_read_is_imported(self):
        for changed in ({}, {WORKBOOK: None}, {RELATIONS: b"<"}):
            with self.subTest(changed):
                TaxUnitRate.objects.all().delete()
                self.content = workbook_with(changed)
                self.run_import("--year", "2026", "--url", URL)
                self.assertEqual(self.rates(), {"GBC": "0.001"})

    def import_rows(
        self, *rows: list[object], header: list[object], dry_run: bool = False
    ) -> ImportOperation:
        """Import a workbook with these rows. A row has only the cells that are given."""
        self.content = write_xlsx_bytes([header, *rows])
        flags = ("--dry-run",) if dry_run else ()
        return self.run_import("--year", "2026", "--url", URL, *flags)

    def assert_no_rate(self, operation: ImportOperation, *codes: str) -> None:
        """The import names these units, and only these, as units without a rate."""
        warning = "No adopted rate published for: " + ", ".join(codes)
        self.assertEqual(operation.warnings, [warning])
        self.assertEqual(self.printed.getvalue().count(warning + "\n"), 1)
        self.assertEqual(operation.evidence["no_rate_units"], list(codes))
        self.assertEqual(operation.status, "completed_with_warnings")

    def test_a_row_that_ends_before_its_rate_has_no_rate(self):
        operation = self.import_rows(
            ["OLD", "Old District"], ["GBC", "Brazoria County", 0.1], ["CAL"], header=HEADER
        )
        self.assert_no_rate(operation, "CAL", "OLD")
        self.assertEqual(operation.evidence["rows_parsed"], 3)
        self.assertEqual(self.rates(), {"GBC": "0.001"})

    def test_a_row_that_ends_before_its_name_keeps_its_rate(self):
        operation = self.import_rows(["GBC", 0.1], header=["CODE", "2026 TAX RATE", "TAX ENTITY"])
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(self.rates(), {"GBC": "0.001"})
        self.assertEqual(TaxUnitRate.objects.get(tax_unit_code="GBC").tax_unit_name, "")

    def test_a_row_without_a_code_is_passed_over(self):
        header = ["TAX ENTITY", "2026 TAX RATE", "CODE"]
        operation = self.import_rows(
            [], ["A heading"], ["Brazoria County", 0.1, "GBC"], header=header
        )
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(operation.evidence["rows_parsed"], 1)
        self.assertEqual(self.rates(), {"GBC": "0.001"})

    def test_a_workbook_with_only_blank_rows_is_refused(self):
        self.content = write_xlsx_bytes([HEADER, [], []])
        self.assert_refused(
            "No jurisdiction rows parsed; the workbook layout may have changed.",
            "--year",
            "2026",
            "--url",
            URL,
        )

    def test_a_workbook_without_any_rate_is_refused(self):
        """Otherwise a workbook that BCAD posts too early would delete the year's rates (#710)."""
        for rows in (
            [["OLD", "Old District"], ["CAL"]],
            [["OLD", "Old District", "Will not Collect"]],
            [["OLD", "Old District", 0]],
            [["OLD", "Old District", " "], ["CAL", "Caldwell", 0]],
        ):
            with self.subTest(rows):
                self.content = write_xlsx_bytes([HEADER, *rows])
                self.assert_refused(
                    f"BCAD's tax-rate workbook {URL} has no adopted tax rates for 2026. The rates "
                    "stored for 2026 are unchanged. Run the import again when BCAD has posted a "
                    "workbook with adopted rates.",
                    "--year",
                    "2026",
                    "--url",
                    URL,
                )

    def test_a_refused_workbook_with_a_skipped_row_is_to_be_looked_at(self):
        """The skipped row can hold a rate that BCAD has posted, so waiting alone may not help."""
        for row in (
            ["GBC", "County", "$0.32 / $100"],
            ["", "County", 0.32],
            ["GBC", "County", "n/a"],
        ):
            with self.subTest(row):
                self.content = write_xlsx_bytes([HEADER, ["OLD", "Old District"], row])
                self.assert_refused(
                    f"BCAD's tax-rate workbook {URL} has no adopted tax rates for 2026. The rates "
                    "stored for 2026 are unchanged. If a skipped row has a rate, the workbook "
                    "layout may have changed. Otherwise run the import again when BCAD has posted "
                    "a workbook with adopted rates.",
                    "--year",
                    "2026",
                    "--url",
                    URL,
                )

    def test_a_unit_without_a_rate_loses_only_its_own_stored_rate(self):
        for value in (None, "", "Will not Collect", 0):
            with self.subTest(value):
                TaxUnitRate.objects.all().delete()
                for code, year in (("OLD", 2026), ("GBC", 2026), ("OLD", 2025)):
                    TaxUnitRate.objects.create(
                        county="brazoria", tax_year=year, tax_unit_code=code, adopted_rate="0.01"
                    )
                operation = self.import_rows(
                    ["OLD", "Old District", value], ["GBC", "Brazoria County", 0.1], header=HEADER
                )
                self.assert_no_rate(operation, "OLD")
                self.assertEqual(self.rates(), {"GBC": "0.001"})
                self.assertTrue(TaxUnitRate.objects.filter(tax_year=2025).exists())

    def test_a_row_with_a_rate_and_no_code_is_named(self):
        warning = (
            "Skipped 3 source rows with a rate but no code: Old District: '0.2', no name: '0.3', "
            "Port Freeport: 'Will not Collect'"
        )
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                operation = self.import_rows(
                    [None, "Old District", 0.2],
                    [" ", None, 0.3],
                    ["GBC", "Brazoria County", 0.1],
                    ["", "Port Freeport", "Will not Collect"],
                    ["", "A heading", " "],
                    header=HEADER,
                    dry_run=dry_run,
                )
                self.assertEqual(operation.warnings, [warning])
                self.assertEqual(self.printed.getvalue().count(warning + "\n"), 1)
                self.assertEqual(
                    operation.evidence["rate_rows_without_code"],
                    ["Old District: '0.2'", "no name: '0.3'", "Port Freeport: 'Will not Collect'"],
                )
                self.assertEqual(operation.evidence["rows_parsed"], 1)
                self.assertEqual(operation.evidence["rows_skipped"], 0)
                self.assertEqual(operation.status, "completed_with_warnings")
                self.assertEqual(self.rates(), {"OLD": "0.01"} if dry_run else {"GBC": "0.001"})

    def test_only_the_first_ten_rows_without_a_code_are_printed(self):
        rows: list[list[object]] = [["", f"Unit {number}", 0.2] for number in range(12)]
        operation = self.import_rows(*rows, ["GBC", "Brazoria County", 0.1], header=HEADER)
        self.assertEqual(len(operation.evidence["rate_rows_without_code"]), 12)
        [warning] = operation.warnings
        self.assertIn("Skipped 12 source rows", warning)
        self.assertTrue(warning.endswith("Unit 9: '0.2'"), warning)

    def test_a_workbook_without_any_code_keeps_its_message_and_names_the_rows(self):
        self.content = write_xlsx_bytes([HEADER, ["", "Old District", 0.2]])
        self.assert_refused(
            "No jurisdiction rows parsed; the workbook layout may have changed.",
            "--year",
            "2026",
            "--url",
            URL,
        )
        self.assertEqual(
            ImportOperation.objects.latest("started_at").warnings,
            ["Skipped 1 source rows with a rate but no code: Old District: '0.2'"],
        )

    def test_a_unit_with_a_rate_in_one_of_its_rows_has_a_rate(self):
        rated = ["GBC", "Brazoria County", 0.1]
        for other in (
            ["GBC", "Brazoria County", None, "a cell after the rate"],
            ["GBC", "Brazoria County", 0],
            ["GBC", "Brazoria County", "Will not Collect"],
            ["GBC", "Brazoria County"],
            ["GBC"],
        ):
            for rows in ((rated, other), (other, rated)):
                with self.subTest(rows):
                    operation = self.import_rows(*rows, header=HEADER)
                    self.assertEqual((operation.status, operation.warnings), ("completed", []))
                    self.assertEqual(operation.evidence["no_rate_units"], [])
                    self.assertEqual(operation.evidence["rows_parsed"], 1)
                    self.assertEqual(self.rates(), {"GBC": "0.001"})

    def test_a_dry_run_names_a_short_row_and_changes_no_rate(self):
        operation = self.import_rows(
            ["CAL", "Caldwell"], ["GBC", "Brazoria County", 0.1], header=HEADER, dry_run=True
        )
        self.assert_no_rate(operation, "CAL")
        self.assertEqual(operation.evidence["rows_parsed"], 2)
        self.assertEqual(self.rates(), {"OLD": "0.01"})
