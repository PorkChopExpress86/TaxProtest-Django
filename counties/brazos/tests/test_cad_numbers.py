"""Which numbers of a certified export the Brazos property import refuses, and which it stores."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

from django.core.management.base import CommandError

from counties.brazos.models import PropertyImprovement, PropertyLand
from counties.brazos.tests.test_bcad_archives import BcadArchiveTestCase
from counties.brazos.tests.test_cad_stage import YEAR, _write_qualifying_six_file_source
from counties.brazos.tests.test_property_coverage import write_gis
from counties.common.models import ImportCandidate, ImportOperation

INFO = "APPRAISAL_INFO.TXT"
LAND = "APPRAISAL_LAND_DETAIL.TXT"
IMPROVEMENT = "APPRAISAL_IMPROVEMENT_INFO.TXT"
DETAIL = "APPRAISAL_IMPROVEMENT_DETAIL.TXT"
ATTRIBUTE = "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT"
ENTITY = "APPRAISAL_ENTITY_INFO.TXT"

DRY_RUN = "--dry-run"


class Field(NamedTuple):
    """Where BCAD's layout puts a field: 0-based, the end not included."""

    filename: str
    start: int
    end: int


KEY_YEAR_MESSAGE = "CAD preflight failed PACS key/year integrity for {}."
PROPERTY_KEY_MESSAGE = "Invalid canonical property key in {}, row 1."

INFO_YEAR = Field(INFO, 17, 22)
LAND_YEAR = Field(LAND, 12, 16)
ENTITY_YEAR = Field(ENTITY, 12, 17)

LAND_SEQ = Field(LAND, 16, 28)
DETAIL_SEQ = Field(DETAIL, 28, 40)
YEAR_BUILT = Field(DETAIL, 85, 89)
ATTRIBUTE_SEQ = Field(ATTRIBUTE, 28, 40)
INFO_KEY = Field(INFO, 0, 12)
LAND_COMPONENTS = (Field(INFO, 1795, 1810), Field(INFO, 1810, 1825))
IMPROVEMENT_COMPONENTS = (Field(INFO, 1825, 1840), Field(INFO, 1840, 1855))
#: Each pair of source fields, with the name of their sum.
COMPONENTS = {LAND_COMPONENTS: "land_value", IMPROVEMENT_COMPONENTS: "improvement_value"}
HOMESTEAD_CAP = Field(INFO, 1930, 1945)
TOTAL_VALUE = Field(INFO, 4213, 4227)
CIRCUIT_BREAKER_CAP = Field(INFO, 9067, 9082)
ACREAGE = Field(LAND, 69, 83)
LAND_VALUE = Field(LAND, 140, 154)
DETAIL_QUANTITY = Field(DETAIL, 93, 108)
DETAIL_VALUE = Field(DETAIL, 108, 122)
ATTRIBUTE_IMPROVEMENT = Field(ATTRIBUTE, 16, 28)
ATTRIBUTE_TYPE = Field(ATTRIBUTE, 52, 77)
ATTRIBUTE_VALUE = Field(ATTRIBUTE, 77, 87)
ASSESSED_VALUE = Field(ENTITY, 148, 163)
TAXABLE_VALUE = Field(ENTITY, 163, 178)
HOMESTEAD_EXEMPTION = Field(ENTITY, 298, 313)
OVER_65_EXEMPTION = Field(ENTITY, 313, 328)
DISABLED_EXEMPTION = Field(ENTITY, 328, 343)
MARKET_VALUE = Field(ENTITY, 388, 403)
APPRAISED_VALUE = Field(ENTITY, 403, 418)

WHOLE_NUMBERS = {
    LAND_SEQ: "land_seq",
    DETAIL_SEQ: "detail_seq",
    YEAR_BUILT: "year_built",
    ATTRIBUTE_SEQ: "detail_seq",
}


def _attribute(kind: str, value: str, **others: str) -> dict[Field, str]:
    """An attribute row, by default of the source's one improvement."""
    row = {ATTRIBUTE_TYPE: kind.ljust(25), ATTRIBUTE_VALUE: value}
    if "seq" in others:
        row[ATTRIBUTE_SEQ] = others["seq"]
    if "improvement" in others:
        row[ATTRIBUTE_IMPROVEMENT] = others["improvement"]
    return row


def _malformed(name: str, field: Field, row: int = 1) -> str:
    return f"Malformed numeric {name} in {field.filename}, row {row}."


class CadNumberTestCase(BcadArchiveTestCase):
    """Runs an import command on six small files in which a test has changed some fields."""

    def _write_source(
        self,
        changes: dict[Field, str],
        *,
        row: int = 1,
        rows: dict[str, list[dict[Field, str]]] | None = None,
    ) -> None:
        """Write the six files with ``changes`` in ``row`` of their files. ``rows`` replaces a
        file's rows, each a copy of its first one with changes of its own."""
        paths = _write_qualifying_six_file_source(self.root)
        for filename, row_changes in (rows or {}).items():
            first = self._lines(paths[filename])[0]
            self._write(paths[filename], [self._changed(first, each) for each in row_changes])
        for field, raw in changes.items():
            path = paths[field.filename]
            lines = self._lines(path)
            lines[row - 1] = self._changed(lines[row - 1], {field: raw})
            self._write(path, lines)

    def _import(
        self, changes: dict[Field, str], *flags: str, command: str = "load_brazos_cad", **how
    ) -> ImportOperation:
        self._write_source(changes, **how)
        self.run_command(command, "--year", str(YEAR), "--skip-extract", *flags)
        return ImportOperation.objects.latest("started_at")

    @staticmethod
    def _lines(path: Path) -> list[str]:
        return path.read_bytes().decode("latin-1").rstrip("\r\n").split("\r\n")

    @staticmethod
    def _write(path: Path, lines: list[str]) -> None:
        path.write_bytes("".join(f"{line}\r\n" for line in lines).encode("latin-1"))

    def _changed(self, line: str, changes: dict[Field, str]) -> str:
        for field, raw in changes.items():
            width = field.end - field.start
            self.assertLessEqual(len(raw), width, "the value does not fit the field")
            line = line[: field.start] + raw.rjust(width) + line[field.end :]
        return line

    def assert_refused(self, message: str, changes: dict[Field, str], *flags: str, **how) -> None:
        known = ImportOperation.objects.count()
        with self.assertRaises(CommandError) as refusal:
            self._import(changes, *flags, **how)
        self.assertEqual(str(refusal.exception), message)
        self.assertEqual(ImportOperation.objects.count(), known + 1)
        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual(operation.status, "failed")
        self.assertNotIn("cad_inspection", operation.evidence)
        self.assertFalse(ImportCandidate.objects.filter(state="awaiting_review").exists())

    def assert_dry_run_passes(self, changes: dict[Field, str], **how) -> None:
        operation = self._import(changes, DRY_RUN, **how)
        self.assertEqual(operation.status, "completed")
        self.assertIn("cad_inspection", operation.evidence)

    def assert_import_prepares_a_candidate(self, changes: dict[Field, str], **how) -> None:
        operation = self._import(changes, **how)
        self.assertEqual(operation.candidate.state, "awaiting_review")


class WholeNumberTests(CadNumberTestCase):
    """A whole-number field holds only digits, or is blank."""

    def test_a_dry_run_refuses_anything_but_digits(self):
        for field, name in WHOLE_NUMBERS.items():
            for raw in ("-998", "2E3", "1E3", "7.0", "-7", "+7", "1_99", "-0", "\xb2"):
                with self.subTest(field=field, raw=raw):
                    self.assert_refused(_malformed(name, field), {field: raw}, DRY_RUN)

    def test_a_real_import_refuses_them_with_the_same_message(self):
        for field, raw in (*((field, "7.0") for field in WHOLE_NUMBERS), (YEAR_BUILT, "-998")):
            with self.subTest(field=field, raw=raw):
                self.assert_refused(_malformed(WHOLE_NUMBERS[field], field), {field: raw})

    def test_the_annual_refresh_refuses_them_too(self):
        write_gis(self.root, ["000000010013"])
        for flags in ((DRY_RUN,), ()):
            with self.subTest(flags=flags):
                self.assert_refused(
                    _malformed("year_built", YEAR_BUILT),
                    {YEAR_BUILT: "2E3"},
                    *flags,
                    command="refresh_brazos_annual",
                )

    def test_a_tax_year_that_reads_as_the_right_year_must_be_digits_too(self):
        for field in (INFO_YEAR, ENTITY_YEAR):
            for raw in ("+2026", "2_026"):
                with self.subTest(field=field, raw=raw):
                    self.assert_refused(_malformed("tax_year", field), {field: raw}, DRY_RUN)

    def test_a_tax_year_that_does_not_read_as_the_right_year_keeps_its_message(self):
        for raw in ("2E3", "7.0", "-7", "", "0000"):
            with self.subTest(raw=raw):
                self.assert_refused(KEY_YEAR_MESSAGE.format(LAND), {LAND_YEAR: raw}, DRY_RUN)

    def test_the_row_of_the_value_is_named(self):
        self.assert_refused(
            _malformed("year_built", YEAR_BUILT, row=2), {YEAR_BUILT: "2E3"}, DRY_RUN, row=2
        )

    def test_blanks_zeros_and_padded_digits_are_stored_as_before(self):
        for raw, stored in (("", 0), ("000000000000", 0), ("7", 7)):
            with self.subTest(land_seq=raw):
                self._write_source({LAND_SEQ: raw})
                self.publish("load_brazos_cad", "--skip-extract")
                self.assertEqual(PropertyLand.objects.get().land_seq, stored)

    def test_a_blank_or_zero_year_built_is_unknown(self):
        for raw in ("", "0000"):
            with self.subTest(year_built=raw):
                self._write_source({}, rows={DETAIL: [{YEAR_BUILT: raw}]})
                self.publish("load_brazos_cad", "--skip-extract")
                self.assertIsNone(PropertyImprovement.objects.get().year_built)

    def test_an_amount_may_have_an_exponent(self):
        self._write_source({LAND_VALUE: "5E4"})
        self.publish("load_brazos_cad", "--skip-extract")
        self.assertEqual(PropertyLand.objects.get().land_value, Decimal(50000))


class UnaddableNumberTests(CadNumberTestCase):
    """Text that Python cannot add or divide gets the message of any other malformed number."""

    def test_a_component_that_is_not_a_finite_number_is_named_itself(self):
        for pair, name in COMPONENTS.items():
            first = name.replace("_value", "_homestead_value")
            for raws in (("Infinity", "-Infinity"), ("sNaN", "1")):
                for flags in ((DRY_RUN,), ()):
                    with self.subTest(name=name, raws=raws, flags=flags):
                        self.assert_refused(
                            _malformed(first, pair[0]), dict(zip(pair, raws, strict=True)), *flags
                        )

    def test_the_sum_of_finite_components_is_named_when_it_is_not_finite(self):
        for pair, name in COMPONENTS.items():
            for raws in (("9E999999",) * 2, ("-9E999999",) * 2, ("9E9999999", "0")):
                for flags in ((DRY_RUN,), ()):
                    with self.subTest(name=name, raws=raws, flags=flags):
                        self.assert_refused(
                            _malformed(name, pair[0]), dict(zip(pair, raws, strict=True)), *flags
                        )

    def test_an_acreage_that_cannot_be_divided_is_named(self):
        self.assert_refused(_malformed("acreage", ACREAGE), {ACREAGE: "9E9999999"}, DRY_RUN)

    def test_the_key_and_the_year_are_checked_first(self):
        unaddable = dict(zip(LAND_COMPONENTS, ("Infinity", "-Infinity"), strict=True))
        for field, raw, message in (
            (INFO_YEAR, "02025", KEY_YEAR_MESSAGE),
            (INFO_KEY, "", KEY_YEAR_MESSAGE),
            (INFO_KEY, "ABC", PROPERTY_KEY_MESSAGE),
        ):
            with self.subTest(field=field, raw=raw):
                self.assert_refused(message.format(INFO), {**unaddable, field: raw}, DRY_RUN)


class TooLargeNumberTests(CadNumberTestCase):
    """A number that the import would store is refused when PostgreSQL refuses it."""

    #: For each stored number, its name, the largest value that fits and the first that does not.
    LIMITS = {
        TOTAL_VALUE: ("total_value", "999999999999.9", "1000000000000"),
        HOMESTEAD_CAP: ("homestead_cap_amount", "999999999999.99", "1000000000000"),
        CIRCUIT_BREAKER_CAP: ("circuit_breaker_cap_amount", "999999999999.99", "1000000000000"),
        LAND_SEQ: ("land_seq", "2147483647", "2147483648"),
        # Divided by 10,000, and then rounded to four decimals.
        ACREAGE: ("acreage", "999999999999.4", "999999999999.5"),
        LAND_VALUE: ("land_value", "999999999999.9", "1000000000000"),
        DETAIL_SEQ: ("detail_seq", "2147483647", "2147483648"),
        DETAIL_QUANTITY: ("detail_quantity", "9999999999.9949", "9999999999.9950"),
        DETAIL_VALUE: ("detail_value", "999999999999.9", "1000000000000"),
        ASSESSED_VALUE: ("assessed_value", "999999999999.99", "1000000000000"),
        HOMESTEAD_EXEMPTION: ("hs_amt", "999999999999.99", "1000000000000"),
        OVER_65_EXEMPTION: ("ov65_amt", "999999999999.99", "1000000000000"),
        DISABLED_EXEMPTION: ("dp_amt", "999999999999.99", "1000000000000"),
        TAXABLE_VALUE: ("taxable_value", "999999999999.99", "1000000000000"),
    }

    def test_a_dry_run_refuses_the_first_value_that_does_not_fit(self):
        for field, (name, _, too_large) in self.LIMITS.items():
            with self.subTest(name=name, filename=field.filename):
                self.assert_refused(_malformed(name, field), {field: too_large}, DRY_RUN)

    def test_the_largest_values_that_fit_are_accepted_together(self):
        largest = {field: value for field, (_, value, _) in self.LIMITS.items()}
        rows = {
            ATTRIBUTE: [
                _attribute("Number of Bedrooms", "2147483647"),
                _attribute("Number of Rooms", "2147483647"),
                _attribute("Plumbing", "9/99999999"),
                _attribute("Plumbing", "99 1/2", improvement="000000000002"),
                _attribute("Fireplace", "BRICK", seq="2147483647"),
            ]
        }
        self.assert_dry_run_passes(largest, rows=rows)
        self.assert_import_prepares_a_candidate(largest, rows=rows)

    def test_a_real_import_refuses_one_field_of_each_file_with_the_same_message(self):
        for field in (TOTAL_VALUE, ACREAGE, DETAIL_VALUE, ASSESSED_VALUE):
            name, _, too_large = self.LIMITS[field]
            with self.subTest(name=name):
                self.assert_refused(_malformed(name, field), {field: too_large})
        with self.subTest(name="attribute_value"):
            self.assert_refused(
                _malformed("attribute_value", ATTRIBUTE_VALUE),
                _attribute("Number of Bedrooms", "2147483648"),
            )

    def test_the_annual_refresh_refuses_them_too(self):
        write_gis(self.root, ["000000010013"])
        for flags in ((DRY_RUN,), ()):
            with self.subTest(flags=flags):
                self.assert_refused(
                    _malformed("total_value", TOTAL_VALUE),
                    {TOTAL_VALUE: "1000000000000"},
                    *flags,
                    command="refresh_brazos_annual",
                )

    def test_only_the_sum_of_two_components_counts(self):
        for pair, name in COMPONENTS.items():
            for raws in (
                ("500000000000", "500000000000"),
                ("-500000000000", "-500000000000"),
                ("999999999999.99", "0.005"),
            ):
                with self.subTest(name=name, raws=raws):
                    self.assert_refused(
                        _malformed(name, pair[0]), dict(zip(pair, raws, strict=True)), DRY_RUN
                    )
            for raws in (("1000000000000", "-1"), ("999999999999.99", "0.0049")):
                with self.subTest(name=name, raws=raws):
                    self.assert_dry_run_passes(dict(zip(pair, raws, strict=True)))
        self.assert_import_prepares_a_candidate(
            {LAND_COMPONENTS[0]: "1000000000000", LAND_COMPONENTS[1]: "-1"}
        )

    def test_other_ways_to_write_a_number_that_does_not_fit(self):
        for field, name, raw in (
            (TOTAL_VALUE, "total_value", "-1000000000000"),
            (TOTAL_VALUE, "total_value", "1E999"),
            (TOTAL_VALUE, "total_value", "-9E9999999"),
            (ACREAGE, "acreage", "999999999999.9"),
            (DETAIL_QUANTITY, "detail_quantity", "-9999999999.995"),
            (LAND_SEQ, "land_seq", "002147483648"),
        ):
            with self.subTest(name=name, raw=raw):
                self.assert_refused(_malformed(name, field), {field: raw}, DRY_RUN)
        for field, raw in ((TOTAL_VALUE, "-999999999999"), (DETAIL_QUANTITY, "-9999999999.994")):
            with self.subTest(field=field, raw=raw):
                self.assert_dry_run_passes({field: raw})

    def test_a_number_with_more_decimals_than_postgresql_can_read_is_refused(self):
        for raw in ("1E-16384", "55E-16384", "0E-16384", "1E-9999999", "0E1073741823"):
            with self.subTest(raw=raw):
                self.assert_refused(
                    _malformed("detail_value", DETAIL_VALUE), {DETAIL_VALUE: raw}, DRY_RUN
                )
        for raw in ("1E-16383", "55E-16383", "0E-16383", "0E1073741822"):
            with self.subTest(raw=raw):
                self.assert_dry_run_passes({DETAIL_VALUE: raw})
        self.assert_import_prepares_a_candidate(
            {DETAIL_VALUE: "55E-16383", DETAIL_QUANTITY: "0E1073741822"}
        )

    def test_a_count_of_rooms_that_does_not_fit_is_refused(self):
        for kind, raw in (
            ("Number of Bedrooms", "2147483648"),
            ("Number of Rooms", "2147483648"),
            ("Plumbing", "100"),
            ("Plumbing", "100/1"),
            ("Plumbing", "100.5"),
            ("Plumbing", "100 1/2"),
        ):
            with self.subTest(kind=kind, raw=raw):
                self.assert_refused(
                    _malformed("attribute_value", ATTRIBUTE_VALUE), _attribute(kind, raw), DRY_RUN
                )

    def test_only_the_first_readable_count_of_an_improvement_is_stored(self):
        for kind, first, unreadable, too_large in (
            ("Number of Bedrooms", "3", "THREE", "2147483648"),
            ("Number of Rooms", "7", "SEVEN", "2147483648"),
            ("Plumbing", "2", "1 3/4", "100"),
        ):
            ignored = [_attribute(kind, first), _attribute(kind, too_large)]
            with self.subTest(kind=kind, case="a second value"):
                self.assert_dry_run_passes({}, rows={ATTRIBUTE: ignored})
            for case, rows in {
                "the first readable value": [
                    _attribute(kind, unreadable),
                    _attribute(kind, too_large),
                ],
                "another improvement": [
                    _attribute(kind, first),
                    _attribute(kind, too_large, improvement="000000000002"),
                ],
            }.items():
                with self.subTest(kind=kind, case=case):
                    self.assert_refused(
                        _malformed("attribute_value", ATTRIBUTE_VALUE, row=2),
                        {},
                        DRY_RUN,
                        rows={ATTRIBUTE: rows},
                    )

    def test_the_detail_sequence_of_an_attribute_counts_only_for_an_extra_feature(self):
        self.assert_refused(
            _malformed("detail_seq", ATTRIBUTE_SEQ),
            _attribute("Fireplace", "BRICK", seq="2147483648"),
            DRY_RUN,
        )
        for kind, value in (
            ("Number of Bedrooms", "3"),
            ("Exterior Wall", "BRICK"),
            ("Plumbing", "2"),
            ("Plumbing", "1 3/4"),
        ):
            with self.subTest(kind=kind, value=value):
                self.assert_dry_run_passes(_attribute(kind, value, seq="2147483648"))

    def test_the_taxable_value_counts_only_with_an_exemption_amount(self):
        too_large = {TAXABLE_VALUE: "1000000000000"}
        amounts = (HOMESTEAD_EXEMPTION, OVER_65_EXEMPTION, DISABLED_EXEMPTION)
        for nothing in ("", "0", "0E-20000"):
            with self.subTest(nothing=nothing):
                self.assert_dry_run_passes({**dict.fromkeys(amounts, nothing), **too_large})
        for amount in amounts:
            with self.subTest(amount=amount):
                self.assert_refused(
                    _malformed("taxable_value", TAXABLE_VALUE),
                    {**dict.fromkeys(amounts, "0"), amount: "1", **too_large},
                    DRY_RUN,
                )

    def test_a_real_import_accepts_large_numbers_that_it_does_not_store(self):
        self.assert_import_prepares_a_candidate(
            {
                HOMESTEAD_EXEMPTION: "0",
                TAXABLE_VALUE: "999999999999999",
                MARKET_VALUE: "999999999999999",
                APPRAISED_VALUE: "999999999999999",
            },
            rows={
                ATTRIBUTE: [
                    _attribute("Number of Bedrooms", "3", seq="999999999999"),
                    _attribute("Number of Bedrooms", "9999999999"),
                    _attribute("Number of Rooms", "7"),
                    _attribute("Number of Rooms", "9999999999"),
                    _attribute("Plumbing", "2"),
                    _attribute("Plumbing", "100"),
                    _attribute("Plumbing", "1 3/4", seq="999999999999"),
                ]
            },
        )

    def test_the_first_of_two_rows_is_named(self):
        rows = {
            LAND: [
                {LAND_SEQ: "1"},
                {LAND_SEQ: "2", LAND_VALUE: "1000000000000"},
                {LAND_SEQ: "2147483648"},
            ]
        }
        self.assert_refused(_malformed("land_value", LAND_VALUE, row=2), {}, DRY_RUN, rows=rows)
