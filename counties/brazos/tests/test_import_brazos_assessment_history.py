"""Tests for import_brazos_assessment_history (issue #13).

Fixtures use the same hand-built fixed-width line convention as
test_load_brazos_cad.py, plus the real values verified against the 2025 and
2022 BCAD exports for market_value/appraised_value/assessed_value (see
parsers/pacs.py's ENTITY_INFO_LAYOUT docstring).
"""

from __future__ import annotations

import gc
import hashlib
import shutil
import tempfile
import zipfile
from collections import Counter
from collections.abc import Iterator
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase

from counties.brazos.history_year import GoodYear, RefusedYear, YearRollup, examine
from counties.brazos.management.commands.import_brazos_assessment_history import Command
from counties.brazos.models import (
    BrazosHistoricalCoverage,
    BrazosPropertySnapshot,
    HistoricalCoverageFailure,
    HistoricalCoverageStatus,
    PropertyAccount,
    SnapshotOutcome,
)
from counties.brazos.parsers.pacs import ENTITY_INFO_DESCRIPTION, PacsRecord, iter_pacs_records
from counties.brazos.portal import BCAD_PORTAL_URL, certified_archive_name
from counties.brazos.readiness import BrazosActiveSnapshotReadiness
from counties.brazos.tests.damaged_archives import (
    add_member_without_a_name,
    repack_as_deflate64,
    write_corrupt_compressed_archive,
    write_encrypted_archive,
    write_undecodable_name_archive,
)
from counties.brazos.tests.fake_bcad import FakeBcad
from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory

ENTITY_INFO_FILENAME = ENTITY_INFO_DESCRIPTION.filename


def _stage_year(download_dir: Path, extract_root: Path, year: int, lines: list[str]) -> None:
    """Retain an archive for ``year`` and the entity file already extracted from it."""
    year_dir = extract_root / str(year)
    year_dir.mkdir(parents=True)
    with zipfile.ZipFile(download_dir / certified_archive_name(year), "w") as archive:
        archive.writestr(ENTITY_INFO_FILENAME, "\r\n".join(lines) + "\r\n")
        archive.extractall(year_dir)


def _line(length: int, fields: dict[tuple[int, int], str]) -> str:
    chars = [" "] * length
    for (start, end), value in fields.items():
        value = value[: end - start]
        chars[start : start + len(value)] = list(value)
    return "".join(chars)


def _entity_info_line(
    prop_id: str,
    tax_year: str,
    tax_unit_code: str,
    *,
    assessed_raw: str = "000000000000000",
    market_raw: str = "000000000000000",
    appraised_raw: str = "000000000000000",
) -> str:
    return _line(
        2750,
        {
            (0, 12): prop_id,
            (12, 17): tax_year,
            (41, 53): "000000237993",
            (53, 63): tax_unit_code,
            (63, 113): "BRAZOS COUNTY",
            (148, 163): assessed_raw,
            (388, 403): market_raw,
            (403, 418): appraised_raw,
        },
    )


# Real 2025 values for the property used throughout this project's tests:
# market $676,378 / appraised $243,298 / assessed $242,613 (a $685 cap loss).
REAL_2025_ROW = _entity_info_line(
    "000000010013",
    "02025",
    "G1",
    assessed_raw="000000000242613",
    market_raw="000000000676378",
    appraised_raw="000000000243298",
)


REAL_CAD_ROW = _entity_info_line(
    "000000010040",
    "02025",
    "CAD",
    assessed_raw="000000000030269",
    market_raw="000000001614971",
    appraised_raw="000000000030269",
)


class YearRollupTests(SimpleTestCase):
    def test_cap_account_is_y_when_appraised_exceeds_assessed(self):
        rollup = YearRollup("X", Decimal("242613"), Decimal("243298"), Decimal("676378"))
        self.assertEqual(rollup.cap_account, "Y")

    def test_cap_account_is_blank_when_equal(self):
        rollup = YearRollup("X", Decimal("100000"), Decimal("100000"), Decimal("500000"))
        self.assertEqual(rollup.cap_account, "")

    def test_cap_account_is_blank_when_either_value_missing(self):
        self.assertEqual(YearRollup("X", None, Decimal("1"), None).cap_account, "")
        self.assertEqual(YearRollup("X", Decimal("1"), None, None).cap_account, "")

    def test_sanely_ordered_true_for_market_ge_appraised_ge_assessed(self):
        rollup = YearRollup("X", Decimal("1"), Decimal("2"), Decimal("3"))
        self.assertTrue(rollup.is_sanely_ordered)

    def test_sanely_ordered_false_when_order_violated(self):
        rollup = YearRollup("X", Decimal("3"), Decimal("2"), Decimal("1"))
        self.assertFalse(rollup.is_sanely_ordered)

    def test_sanely_ordered_vacuously_true_when_a_value_is_missing(self):
        self.assertTrue(YearRollup("X", None, None, None).is_sanely_ordered)


class ListArchivesTests(SimpleTestCase):
    # Three certified exports with the real page's plain "Download <year>
    # Certified Data" link text, confirmed live 2026-08-09. The real page also
    # lists a file layout for 2026 (see real_certified_links.py).
    PORTAL_FIXTURE_HTML = """
    <html><body>
    <a href="/wp-content/uploads/2025/08/2025-CERTIFIED-EXPORT.zip">Download 2025 Certified Data</a>
    <a href="/wp-content/uploads/2024/08/2024-CERTIFICATION-EXPORT.zip">Download 2024 Certified Data</a>
    <a href="/wp-content/uploads/2023/08/2022-CERTIFIED-DATA-DOWNLOAD.zip">Download 2022 Certified Data</a>
    </body></html>
    """  # noqa: E501

    def _mock_response(self, html: str) -> MagicMock:
        resp = MagicMock()
        resp.text = html
        resp.raise_for_status = MagicMock()
        return resp

    def test_lists_every_year_found(self):
        with patch(
            "counties.brazos.management.commands.import_brazos_assessment_history.requests.get",
            return_value=self._mock_response(self.PORTAL_FIXTURE_HTML),
        ):
            archives = Command()._list_archives(BCAD_PORTAL_URL)

        self.assertEqual(set(archives), {2025, 2024, 2022})
        self.assertTrue(archives[2025].endswith("2025-CERTIFIED-EXPORT.zip"))

    def test_raises_when_no_zip_links_found(self):
        with patch(
            "counties.brazos.management.commands.import_brazos_assessment_history.requests.get",
            return_value=self._mock_response("<html><body>nothing here</body></html>"),
        ):
            with self.assertRaises(CommandError):
                Command()._list_archives(BCAD_PORTAL_URL)


class ExamineTestCase(SimpleTestCase):
    """Judges the files of a folder as those of 2025, without a command or a database."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _examine(
        self, lines: list[str] | None = None, *, accounts: set[str] | None = None
    ) -> GoodYear | RefusedYear:
        """Examine the folder, with ``lines`` as its entity file unless they are ``None``."""
        if lines is not None:
            text = "".join(f"{line}\r\n" for line in lines)
            (self.root / ENTITY_INFO_FILENAME).write_text(text, encoding="utf-8", newline="")
        self.operation = ImportOperation()
        return examine(
            self.operation,
            2025,
            self.root / "no-archive.zip",
            self.root,
            extracted_earlier=False,
            source_url=None,
            accounts=accounts,
            dry_run=False,
        )

    def _rollups(
        self, lines: list[str] | None = None, *, accounts: set[str] | None = None
    ) -> list[YearRollup]:
        answer = self._examine(lines, accounts=accounts)
        assert isinstance(answer, GoodYear), answer
        return answer.rollups


class RollUpYearTests(ExamineTestCase):
    def test_rolls_up_the_real_2025_row_correctly(self):
        [rollup] = self._rollups([REAL_2025_ROW])

        self.assertEqual(rollup.account_number, "000000010013")
        self.assertEqual(rollup.assessed_value, Decimal("242613"))
        self.assertEqual(rollup.appraised_value, Decimal("243298"))
        self.assertEqual(rollup.market_value, Decimal("676378"))
        self.assertEqual(rollup.cap_account, "Y")

    def _roll_up_units(self, *units: tuple[str, int, int, int]) -> YearRollup:
        """Roll up one property's rows: a unit each, with assessed, appraised and market value."""
        lines = [
            _entity_info_line(
                "000000010040",
                "02025",
                unit,
                assessed_raw=f"{assessed:015d}",
                appraised_raw=f"{appraised:015d}",
                market_raw=f"{market:015d}",
            )
            for unit, assessed, appraised, market in units
        ]
        [rollup] = self._rollups(lines)
        return rollup

    def test_all_three_values_come_from_the_row_that_covers_the_whole_property(self):
        """Real 2025 rows, in file order: the city's row covers 22% of the property."""
        rollup = self._roll_up_units(
            ("C1", 6659, 6659, 355294),
            ("CAD", 30269, 30269, 1614971),
            ("F4", 23610, 23610, 1259677),
            ("G1", 30269, 30269, 1614971),
        )

        self.assertEqual(
            (rollup.assessed_value, rollup.appraised_value, rollup.market_value),
            (Decimal("30269"), Decimal("30269"), Decimal("1614971")),
        )

    def test_without_an_appraisal_district_row_the_county_row_is_used_else_the_largest(self):
        county = self._roll_up_units(("C1", 900, 901, 902), ("G1", 200, 201, 202))
        largest = self._roll_up_units(("C1", 10, 11, 12), ("S1", 30, 31, 32), ("F4", 20, 21, 22))

        self.assertEqual((county.assessed_value, county.market_value), (200, 202))
        self.assertEqual((largest.assessed_value, largest.market_value), (30, 32))

    def test_a_row_without_an_assessed_value_is_used_only_if_no_row_has_one(self):
        values = {"appraised_raw": f"{300:015d}", "market_raw": f"{400:015d}"}
        county = _entity_info_line("000000010040", "02025", "G1", assessed_raw="200", **values)
        # The last two rows are of one unit, so only the values are left to rank them by.
        for text, unit in ((" " * 15, "CAD"), ("NaN", "CAD"), ("sNaN", "CAD"), ("NaN", "G1")):
            empty = _entity_info_line("000000010040", "02025", unit, assessed_raw=text, **values)
            for lines in ([empty, county], [county, empty]):
                with self.subTest(text=text, unit=unit, first=lines[0] is empty):
                    [rollup] = self._rollups(lines)

                    self.assertEqual(rollup.assessed_value, 200)
                    self.assertEqual(rollup.malformed_values, 0)
        blank = _entity_info_line("000000010040", "02025", "CAD", assessed_raw=" " * 15, **values)
        [rollup] = self._rollups([blank])
        self.assertIsNone(rollup.assessed_value)

    def test_malformed_values_are_counted_only_in_the_row_kept(self):
        partial = _entity_info_line("000000010040", "02025", "C1", market_raw="NOT A NUMBER")
        whole = _entity_info_line("000000010040", "02025", "CAD", appraised_raw="NOT A NUMBER")
        for lines, expected in (([partial], 1), ([partial, REAL_CAD_ROW], 0), ([whole], 1)):
            with self.subTest(expected=expected, rows=len(lines)):
                self._examine(lines)

                self.assertEqual(
                    self.operation.evidence["malformed_values_by_year"], {"2025": expected}
                )

    def test_a_record_split_over_two_lines_is_read_as_one(self):
        split = REAL_CAD_ROW[:80] + "\n" + REAL_CAD_ROW[81:]

        rollups = self._rollups([REAL_2025_ROW, split])

        self.assertEqual(
            [(r.account_number, r.assessed_value) for r in rollups],
            [("000000010013", Decimal("242613")), ("000000010040", Decimal("30269"))],
        )

    def test_scoped_accounts_excludes_unlisted_properties(self):
        rollups = self._rollups(
            [
                _entity_info_line("000000010013", "02025", "G1"),
                _entity_info_line("000000099999", "02025", "G1"),
            ],
            accounts={"000000010013"},
        )

        self.assertEqual([r.account_number for r in rollups], ["000000010013"])


class VerifySaneOrderTests(ExamineTestCase):
    @staticmethod
    def _row(prop_id: str, assessed: str, appraised: str, market: str) -> str:
        return _entity_info_line(
            prop_id,
            "02025",
            "G1",
            assessed_raw=assessed,
            appraised_raw=appraised,
            market_raw=market,
        )

    def _assert_refused(self, answer: GoodYear | RefusedYear, reason: str) -> None:
        assert isinstance(answer, RefusedYear), answer
        self.assertEqual(answer.failure, HistoricalCoverageFailure.ENTITY_INFO_PREFLIGHT_FAILED)
        self.assertIn(reason, answer.message)

    def test_passes_when_order_holds(self):
        rollups = self._rollups([self._row("A", "1", "2", "3"), self._row("B", "1", "1", "1")])

        self.assertEqual([r.account_number for r in rollups], ["A", "B"])

    def test_refuses_when_most_rows_violate_order(self):
        answer = self._examine([self._row(str(i), "3", "2", "1") for i in range(10)])

        self._assert_refused(answer, "market >= appraised >= assessed")

    def test_refuses_when_nothing_is_checkable(self):
        answer = self._examine([self._row("A", " ", " ", " ")])

        self._assert_refused(answer, "had a market_value")


class ResolveEntityInfoFileTests(ExamineTestCase):
    def _write(self, path: Path, row: str = REAL_2025_ROW) -> None:
        path.parent.mkdir(exist_ok=True)
        path.write_text(row + "\r\n")

    def _file_read(self) -> str:
        """The name of the file whose rows the year got."""
        self._rollups()
        [source] = self.operation.evidence["sources"]
        return Path(source["path"]).name

    def test_finds_a_timestamp_prefixed_flat_file(self):
        self._write(self.root / f"2025-07-23_002022_{ENTITY_INFO_FILENAME}")

        self.assertEqual(self._file_read(), f"2025-07-23_002022_{ENTITY_INFO_FILENAME}")

    def test_finds_a_file_nested_under_a_nonstandard_subdirectory(self):
        """2022's real zip nests every file under "2022 CERTIFICATION EXPORT/",
        unlike 2025's flat layout -- confirmed by downloading and extracting
        the real 2022 archive during this ticket's research."""
        nested = self.root / "2022 CERTIFICATION EXPORT"
        self._write(nested / f"2022-08-23_001488_{ENTITY_INFO_FILENAME}")

        self.assertEqual(self._file_read(), f"2022-08-23_001488_{ENTITY_INFO_FILENAME}")

    def test_refuses_the_year_when_nothing_matches(self):
        answer = self._examine()

        assert isinstance(answer, RefusedYear), answer
        self.assertEqual(answer.failure, HistoricalCoverageFailure.ENTITY_INFO_MISSING)
        self.assertEqual(self.operation.evidence, {})

    def test_picks_newest_and_warns_when_duplicate_timestamped_copies_exist(self):
        # resolve_timestamped_file's "multiple candidates" warning applies
        # here too now that both callers share it (see counties/brazos/portal.py).
        self._write(self.root / f"2022-08-23_001488_{ENTITY_INFO_FILENAME}", REAL_CAD_ROW)
        self._write(self.root / f"2025-07-23_002022_{ENTITY_INFO_FILENAME}")

        with self.assertLogs("brazos_cad", level="WARNING") as logs:
            found = self._file_read()

        self.assertEqual(found, f"2025-07-23_002022_{ENTITY_INFO_FILENAME}")
        self.assertTrue(any("Multiple candidates" in message for message in logs.output))


class ExamineEvidenceTests(ExamineTestCase):
    """What the Import operation holds after a year was judged, whatever the answer."""

    SHORT = "000000099999SHORT"

    def _judge(self, *, dry_run: bool = False, extracted_earlier: bool = False) -> None:
        self.operation = ImportOperation()
        self.answer = examine(
            self.operation,
            2025,
            self.root / "2025.zip",
            self.root / "2025",
            extracted_earlier=extracted_earlier,
            source_url="https://brazoscad.org/2025.zip",
            accounts=None,
            dry_run=dry_run,
        )

    def _stage(self, *lines: str) -> None:
        shutil.rmtree(self.root / "2025", ignore_errors=True)
        with zipfile.ZipFile(self.root / "2025.zip", "w") as archive:
            archive.writestr(ENTITY_INFO_FILENAME, "\r\n".join(lines) + "\r\n")
            archive.extractall(self.root / "2025")

    def _assert_sources_recorded(self) -> None:
        self.assertEqual(
            [
                (Path(source["path"]).name, source["source_url"], source["source_year"])
                for source in self.operation.evidence["sources"]
            ],
            [
                (name, "https://brazoscad.org/2025.zip", 2025)
                for name in ("2025.zip", ENTITY_INFO_FILENAME)
            ],
        )

    def test_a_refused_year_has_its_sources_and_both_counts(self):
        self._stage(REAL_2025_ROW, self.SHORT)

        self._judge()

        assert isinstance(self.answer, RefusedYear)
        self._assert_sources_recorded()
        self.assertEqual(
            list(self.operation.evidence.items())[1:],
            [
                ("entity_info_rejections_by_year", {"2025": {"year_mismatch": 0, "truncated": 1}}),
                ("malformed_values_by_year", {"2025": 0}),
            ],
        )

    def test_the_sources_are_recorded_before_the_rows_are_read(self):
        self._stage(REAL_2025_ROW)
        for error, refused in ((OSError("disk"), True), (RuntimeError("unexpected"), False)):
            with (
                self.subTest(error=error),
                patch("counties.brazos.history_year.iter_pacs_records", side_effect=error),
            ):
                if refused:
                    self._judge()
                    assert isinstance(self.answer, RefusedYear)
                    self.assertEqual(
                        self.answer.failure, HistoricalCoverageFailure.ENTITY_INFO_READ_FAILED
                    )
                else:
                    with self.assertRaisesMessage(RuntimeError, "unexpected"):
                        self._judge()
                self._assert_sources_recorded()
                self.assertEqual(list(self.operation.evidence), ["sources"])

    def test_nothing_is_recorded_in_a_dry_run_or_without_a_file_of_the_zip(self):
        self._stage(REAL_2025_ROW)
        self._judge(dry_run=True)
        assert isinstance(self.answer, GoodYear)
        self.assertEqual(self.operation.evidence, {})

        (self.root / "2025" / ENTITY_INFO_FILENAME).write_text(REAL_CAD_ROW)
        self._judge(extracted_earlier=True)
        assert isinstance(self.answer, RefusedYear)
        self.assertEqual(self.answer.failure, HistoricalCoverageFailure.SOURCE_UNAVAILABLE)
        self.assertEqual(self.operation.evidence, {})


class ImportCommandTests(TestCase):
    """Full command flow with --skip-download --skip-extract against staged files."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.download_dir = root / "downloads"
        self.extract_root = root / "extracted"
        self.download_dir.mkdir(parents=True)
        self.extract_root.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2025)

    def _settings(self):
        return self.settings(
            BCAD_DOWNLOAD_DIR=str(self.download_dir), BCAD_EXTRACT_DIR=str(self.extract_root)
        )

    def _stage_year(self, year: int, lines: list[str]) -> None:
        _stage_year(self.download_dir, self.extract_root, year, lines)

    def test_loads_a_single_staged_year(self):
        self._stage_year(2025, [REAL_2025_ROW])

        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
            )

        row = AssessmentHistory.objects.get(
            account_number="000000010013", tax_year=2025, county="brazos"
        )
        self.assertEqual(row.assessed_value, Decimal("242613"))
        self.assertEqual(row.appraised_value, Decimal("243298"))
        self.assertEqual(row.market_value, Decimal("676378"))
        self.assertEqual(row.cap_account, "Y")

    def test_loads_multiple_staged_years(self):
        self._stage_year(
            2024,
            [
                _entity_info_line(
                    "000000010013",
                    "02024",
                    "G1",
                    assessed_raw="000000000220000",
                    market_raw="000000000650000",
                    appraised_raw="000000000220000",
                )
            ],
        )
        self._stage_year(2025, [REAL_2025_ROW])

        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2024",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
            )

        years = set(
            AssessmentHistory.objects.filter(
                account_number="000000010013", county="brazos"
            ).values_list("tax_year", flat=True)
        )
        self.assertEqual(years, {2024, 2025})

    def test_scoped_to_property_account_by_default(self):
        self._stage_year(
            2025,
            [
                REAL_2025_ROW,
                _entity_info_line(
                    "000000099999",
                    "02025",
                    "G1",
                    assessed_raw="000000000050000",
                    market_raw="000000000060000",
                    appraised_raw="000000000050000",
                ),
            ],
        )

        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
            )

        accounts = set(
            AssessmentHistory.objects.filter(county="brazos").values_list(
                "account_number", flat=True
            )
        )
        self.assertEqual(accounts, {"000000010013"})

    def test_all_accounts_flag_keeps_unmatched_properties(self):
        self._stage_year(
            2025,
            [
                REAL_2025_ROW,
                _entity_info_line(
                    "000000099999",
                    "02025",
                    "G1",
                    assessed_raw="000000000050000",
                    market_raw="000000000060000",
                    appraised_raw="000000000050000",
                ),
            ],
        )

        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
                "--all-accounts",
            )

        accounts = set(
            AssessmentHistory.objects.filter(county="brazos").values_list(
                "account_number", flat=True
            )
        )
        self.assertEqual(accounts, {"000000010013", "000000099999"})

    def test_rerun_replaces_rather_than_duplicates(self):
        self._stage_year(2025, [REAL_2025_ROW])
        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
            )
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
            )

        self.assertEqual(
            AssessmentHistory.objects.filter(county="brazos", tax_year=2025).count(), 1
        )

    def test_other_countys_rows_and_other_years_survive_a_reload(self):
        AssessmentHistory.objects.create(
            account_number="0000000000001", tax_year=2025, county="harris"
        )
        self._stage_year(2025, [REAL_2025_ROW])
        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
            )

        self.assertTrue(AssessmentHistory.objects.filter(county="harris", tax_year=2025).exists())

    def test_dry_run_writes_nothing(self):
        self._stage_year(2025, [REAL_2025_ROW])
        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
                "--dry-run",
            )

        self.assertFalse(AssessmentHistory.objects.filter(county="brazos").exists())

    def _dry_run(self, *extra: str) -> tuple[ImportOperation, str]:
        out = StringIO()
        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--all-accounts",
                "--dry-run",
                *extra,
                stdout=out,
            )
        operation = ImportOperation.objects.get(county="brazos", intent="assessment_history")
        return operation, out.getvalue()

    def _assert_wrote_nothing(self, operation: ImportOperation) -> None:
        self.assertFalse(AssessmentHistory.objects.filter(county="brazos").exists())
        self.assertFalse(BrazosHistoricalCoverage.objects.exists())
        for key in (
            "sources",
            "malformed_values_by_year",
            "unavailable_years",
            "rows_by_year",
            "records_loaded",
            "committed",
        ):
            self.assertNotIn(key, operation.evidence)

    def test_dry_run_reports_a_wrong_layout_year_as_a_preflight_failure(self):
        self._stage_year(
            2025,
            [
                _entity_info_line(
                    f"{i:012d}",
                    "02025",
                    "G1",
                    assessed_raw="000000000300000",
                    appraised_raw="000000000200000",
                    market_raw="000000000100000",  # market < appraised < assessed: backwards
                )
                for i in range(20)
            ],
        )

        operation, output = self._dry_run("--skip-extract")

        self.assertIn("sanity check: 0/20 properties satisfy", output)
        self.assertIn("entity preflight failed for 2025", output)
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn("History 2025: entity_info_preflight_failed (dry run)", operation.warnings)
        self._assert_wrote_nothing(operation)

    def test_dry_run_reports_a_missing_entity_file(self):
        (self.download_dir / "bcad_certified_2025.zip").write_bytes(b"placeholder")
        (self.extract_root / "2025").mkdir()

        operation, output = self._dry_run("--skip-extract")

        self.assertIn("entity information unavailable for 2025", output)
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn("History 2025: entity_info_missing (dry run)", operation.warnings)
        self._assert_wrote_nothing(operation)

    def test_dry_run_over_a_valid_year_verifies_it_and_completes(self):
        self._stage_year(2025, [REAL_2025_ROW])

        operation, output = self._dry_run("--skip-extract")

        self.assertIn("sanity check: 1/1 properties satisfy", output)
        self.assertEqual(operation.status, "completed")
        self.assertEqual(operation.warnings, [])
        self.assertEqual(operation.evidence["dry_run"], True)
        self.assertEqual(operation.evidence["target_years"], [2025])
        self._assert_wrote_nothing(operation)

    def test_dry_run_verifies_a_real_zip_without_extracting_into_the_base_root(self):
        with zipfile.ZipFile(self.download_dir / "bcad_certified_2025.zip", "w") as zf:
            zf.writestr(ENTITY_INFO_FILENAME, REAL_2025_ROW + "\r\n")

        operation, output = self._dry_run()

        self.assertIn("Extracted into", output)
        self.assertIn("sanity check: 1/1 properties satisfy", output)
        self.assertEqual(operation.status, "completed")
        self.assertFalse((self.extract_root / "2025").exists())
        self._assert_wrote_nothing(operation)

    def test_dry_run_cannot_keep_extracted_files(self):
        with self.assertRaisesMessage(CommandError, "--keep-extracted") as caught:
            self._dry_run("--keep-extracted")

        self.assertIn("--dry-run", str(caught.exception))
        self.assertFalse(ImportOperation.objects.exists())

    def test_dry_run_cleans_up_its_extraction_like_a_real_run(self):
        with zipfile.ZipFile(self.download_dir / "bcad_certified_2025.zip", "w") as zf:
            zf.writestr(ENTITY_INFO_FILENAME, REAL_2025_ROW + "\r\n")

        operation, output = self._dry_run()

        self.assertIn("sanity check: 1/1 properties satisfy", output)
        self.assertFalse((self.extract_root / ".imports" / str(operation.pk) / "2025").exists())

    def test_dry_run_without_an_archive_on_disk_cannot_verify_the_year(self):
        operation, output = self._dry_run()

        self.assertIn("cannot verify 2025: archive not downloaded", output)
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn("cannot verify 2025: archive not downloaded", operation.warnings)
        self._assert_wrote_nothing(operation)

    def test_dry_run_lists_the_portal_but_downloads_nothing(self):
        portal = MagicMock(
            text='<a href="/x/2025-CERTIFIED-EXPORT.zip">Download 2025 Certified Data</a>'
        )
        out = StringIO()
        with (
            self._settings(),
            patch(
                "counties.brazos.management.commands.import_brazos_assessment_history.requests.get",
                return_value=portal,
            ) as get,
        ):
            call_command(
                "import_brazos_assessment_history",
                "--end-year",
                "2025",
                "--years",
                "1",
                "--all-accounts",
                "--dry-run",
                stdout=out,
            )

        get.assert_called_once()  # the portal listing only
        operation = ImportOperation.objects.get(county="brazos", intent="assessment_history")
        self.assertIn("cannot verify 2025: archive not downloaded", out.getvalue())
        self.assertIn("cannot verify 2025: archive not downloaded", operation.warnings)
        self._assert_wrote_nothing(operation)

    def test_dry_run_reports_an_extraction_failure(self):
        (self.download_dir / "bcad_certified_2025.zip").write_bytes(b"not a zip")

        operation, output = self._dry_run()

        self.assertIn("source extraction failed for 2025", output)
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn("History 2025: source_extract_failed (dry run)", operation.warnings)
        self._assert_wrote_nothing(operation)

    def test_dry_run_reports_a_portal_listing_failure(self):
        out = StringIO()
        with (
            self._settings(),
            patch(
                "counties.brazos.management.commands.import_brazos_assessment_history.requests.get",
                side_effect=requests.RequestException("portal down"),
            ),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--end-year",
                "2025",
                "--years",
                "1",
                "--all-accounts",
                "--dry-run",
                stdout=out,
            )

        operation = ImportOperation.objects.get(county="brazos", intent="assessment_history")
        self.assertIn("could not verify 2025-2025", out.getvalue())
        self.assertNotIn("recorded the failure", out.getvalue())
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn("History 2025: source_listing_failed (dry run)", operation.warnings)
        self._assert_wrote_nothing(operation)

    def test_dry_run_cleanup_failure_is_not_called_post_commit(self):
        with zipfile.ZipFile(self.download_dir / "bcad_certified_2025.zip", "w") as zf:
            zf.writestr(ENTITY_INFO_FILENAME, REAL_2025_ROW + "\r\n")

        with patch(
            "counties.brazos.management.commands.import_brazos_assessment_history.shutil.rmtree",
            side_effect=OSError("disk busy"),
        ):
            operation, _ = self._dry_run()

        self.assertTrue(
            any("Dry-run extraction cleanup failed" in w for w in operation.warnings),
            operation.warnings,
        )
        self.assertFalse(any("Post-commit" in w for w in operation.warnings), operation.warnings)
        self._assert_wrote_nothing(operation)

    def test_missing_staged_archive_is_recorded_as_unavailable_coverage(self):
        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
            )
        coverage = BrazosHistoricalCoverage.objects.get(tax_year=2025)
        self.assertEqual(coverage.status, HistoricalCoverageStatus.UNAVAILABLE)
        self.assertEqual(coverage.failure_category, "source_unavailable")

    def test_extract_failure_is_recorded_without_blocking_a_qualified_year(self):
        self._stage_year(
            2024,
            [
                _entity_info_line(
                    "000000010013",
                    "02024",
                    "G1",
                    assessed_raw="000000000220000",
                    market_raw="000000000650000",
                    appraised_raw="000000000220000",
                )
            ],
        )
        self._stage_year(2025, [REAL_2025_ROW])

        def fail_only_2024(command, archive, extract_dir, *, dry_run):
            if "2024" in str(archive):
                raise CommandError("broken archive")
            return None

        with (
            self._settings(),
            patch.object(Command, "_extract", new=fail_only_2024),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2024",
                "--end-year",
                "2025",
                "--skip-download",
            )

        unavailable = BrazosHistoricalCoverage.objects.get(tax_year=2024)
        self.assertEqual(unavailable.status, HistoricalCoverageStatus.UNAVAILABLE)
        self.assertEqual(unavailable.failure_category, "source_extract_failed")
        self.assertTrue(AssessmentHistory.objects.filter(tax_year=2025, county="brazos").exists())

    def test_unreadable_entity_file_is_recorded_without_blocking_a_qualified_year(self):
        self._stage_year(2024, [REAL_2025_ROW.replace("02025", "02024", 1)])
        self._stage_year(2025, [REAL_2025_ROW])

        def fail_only_2024(entity_info_path: Path) -> Iterator[PacsRecord]:
            if entity_info_path.parent.name == "2024":
                raise OSError("permission denied")
            return iter_pacs_records(entity_info_path)

        with (
            self._settings(),
            patch("counties.brazos.history_year.iter_pacs_records", new=fail_only_2024),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2024",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
            )

        unavailable = BrazosHistoricalCoverage.objects.get(tax_year=2024)
        self.assertEqual(unavailable.failure_category, "entity_info_read_failed")
        self.assertTrue(AssessmentHistory.objects.filter(tax_year=2025, county="brazos").exists())

    def test_skip_download_without_end_year_raises(self):
        with self._settings():
            with self.assertRaises(CommandError) as ctx:
                call_command(
                    "import_brazos_assessment_history",
                    "--skip-download",
                    "--skip-extract",
                )
        self.assertIn("--end-year is required", str(ctx.exception))

    def test_start_year_after_end_year_raises(self):
        with self._settings():
            with self.assertRaises(CommandError):
                call_command(
                    "import_brazos_assessment_history",
                    "--start-year",
                    "2026",
                    "--end-year",
                    "2025",
                    "--skip-download",
                    "--skip-extract",
                )

    def test_bad_layout_year_is_recorded_without_blocking_other_history_years(self):
        """A year whose market/appraised/assessed values violate the expected
        order must not be silently written -- it's the signal that the
        field layout drifted for that year (see ENTITY_INFO_LAYOUT's
        docstring: only 2022 and 2025 are verified)."""
        self._stage_year(
            2025,
            [
                _entity_info_line(
                    f"{i:012d}",
                    "02025",
                    "G1",
                    assessed_raw="000000000300000",
                    appraised_raw="000000000200000",
                    market_raw="000000000100000",  # market < appraised < assessed: backwards
                )
                for i in range(20)
            ],
        )

        with self._settings():
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
                "--all-accounts",
            )

        self.assertFalse(AssessmentHistory.objects.filter(county="brazos").exists())
        coverage = BrazosHistoricalCoverage.objects.get(tax_year=2025)
        self.assertEqual(coverage.status, HistoricalCoverageStatus.UNAVAILABLE)
        self.assertEqual(coverage.failure_category, "entity_info_preflight_failed")


class EvaluateCapStatusIntegrationTests(TestCase):
    """The point of this ticket: a real year-over-year cap analysis works
    once multiple years are loaded, with no code changes to
    assessment_history_rows -- it was already county-agnostic.

    evaluate_cap_status itself is intentionally NOT county-agnostic for cap
    *type*: Brazos's cap_account is a derived "some reduction was applied"
    signal, not HCAD's homestead-specific Y/N/Pending flag, so it can only
    report an honest "unknown" cap type here -- see counties/common/cap_status.py.
    """

    def setUp(self):
        PropertyAccount.objects.create(prop_id="000000010013", tax_year=2025)

    def test_prior_year_row_feeds_the_cap_calculation(self):
        from counties.common.analysis import assessment_history_rows
        from counties.common.contracts import ValueBasis

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            download_dir = root / "downloads"
            extract_root = root / "extracted"
            for year, assessed, market, appraised in [
                (2024, "000000000220000", "000000000650000", "000000000220000"),
                (2025, "000000000242613", "000000000676378", "000000000243298"),
            ]:
                download_dir.mkdir(parents=True, exist_ok=True)
                row = _entity_info_line(
                    "000000010013",
                    f"0{year}",
                    "G1",
                    assessed_raw=assessed,
                    market_raw=market,
                    appraised_raw=appraised,
                )
                _stage_year(download_dir, extract_root, year, [row])

            with self.settings(
                BCAD_DOWNLOAD_DIR=str(download_dir), BCAD_EXTRACT_DIR=str(extract_root)
            ):
                call_command(
                    "import_brazos_assessment_history",
                    "--start-year",
                    "2024",
                    "--end-year",
                    "2025",
                    "--skip-download",
                    "--skip-extract",
                )

        rows = assessment_history_rows(
            "000000010013", county="brazos", value_basis=ValueBasis.CAPPED
        )
        self.assertEqual([r["tax_year"] for r in rows], [2025, 2024])
        self.assertIsNotNone(rows[0]["increase_percent"])
        # cap_type stays "unknown" -- Brazos's derived flag can't tell us
        # whether this was a homestead cap or something else. See
        # counties/common/tests/test_cap_status.py for the dedicated coverage.
        self.assertEqual(rows[0]["cap_status"]["cap_type"], "unknown")


class MalformedHistoryValueTests(TestCase):
    """A non-blank value that is not a number is counted, not quietly read as None."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _run(self, lines: list[str]) -> ImportOperation:
        (self.root / "downloads").mkdir()
        _stage_year(self.root / "downloads", self.root / "extracted", 2025, lines)
        with self.settings(
            BCAD_DOWNLOAD_DIR=str(self.root / "downloads"),
            BCAD_EXTRACT_DIR=str(self.root / "extracted"),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--skip-extract",
                "--all-accounts",
                stdout=StringIO(),
            )
        return ImportOperation.objects.get(county="brazos", intent="assessment_history")

    def test_malformed_values_are_counted_in_the_evidence(self):
        sane = [
            _entity_info_line(
                f"{i:012d}",
                "02025",
                "G1",
                assessed_raw="000000000100000",
                appraised_raw="000000000100000",
                market_raw="000000000100000",
            )
            for i in range(19)
        ]
        malformed = _entity_info_line(
            "000000099999",
            "02025",
            "G1",
            assessed_raw="000000000100000",
            appraised_raw="0000000001O0000",  # letter O, not zero
            market_raw="00000000010000X",
        )

        operation = self._run([*sane, malformed])

        self.assertEqual(operation.evidence["malformed_values_by_year"], {"2025": 2})
        self.assertEqual(operation.evidence["rows_by_year"], {"2025": 20})

    def test_a_year_that_reads_as_the_right_one_is_not_malformed(self):
        """Property imports refuse such a year (``pacs.malformed_whole_numbers``)."""
        operation = self._run(
            [
                _entity_info_line(
                    f"{i:012d}",
                    year,
                    "G1",
                    assessed_raw="000000000100000",
                    appraised_raw="000000000100000",
                    market_raw="000000000100000",
                )
                for i, year in enumerate(("+2025", "2_025"))
            ]
        )

        self.assertEqual(operation.evidence["malformed_values_by_year"], {"2025": 0})
        self.assertEqual(operation.evidence["rows_by_year"], {"2025": 2})

    def test_a_mostly_malformed_year_fails_the_sanity_check(self):
        lines = [
            _entity_info_line(
                f"{i:012d}",
                "02025",
                "G1",
                assessed_raw="000000000100000",
                appraised_raw="00000000BAD0000",
                market_raw="000000000100000" if i == 0 else "00000000BAD0000",
            )
            for i in range(10)
        ]

        operation = self._run(lines)

        self.assertFalse(AssessmentHistory.objects.filter(county="brazos").exists())
        self.assertEqual(operation.evidence["malformed_values_by_year"], {"2025": 19})
        coverage = BrazosHistoricalCoverage.objects.get(tax_year=2025)
        self.assertEqual(coverage.failure_category, "entity_info_preflight_failed")

    def test_years_zero_raises_clear_command_error(self):
        with self.settings(
            BCAD_DOWNLOAD_DIR=str(self.root / "downloads"),
            BCAD_EXTRACT_DIR=str(self.root / "extracted"),
        ):
            with self.assertRaisesMessage(CommandError, "--years must be at least 1"):
                call_command(
                    "import_brazos_assessment_history",
                    "--end-year",
                    "2025",
                    "--years",
                    "0",
                    "--skip-download",
                    "--skip-extract",
                    stdout=StringIO(),
                )

    def test_post_commit_cleanup_oserror_records_warning_and_keeps_succeeded_status(self):
        downloads = self.root / "downloads"
        downloads.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(downloads / certified_archive_name(2025), "w") as zf:
            zf.writestr(ENTITY_INFO_FILENAME, REAL_2025_ROW + "\r\n")

        with (
            self.settings(
                BCAD_DOWNLOAD_DIR=str(downloads),
                BCAD_EXTRACT_DIR=str(self.root / "extracted"),
            ),
            patch(
                "counties.brazos.management.commands.import_brazos_assessment_history.shutil.rmtree",
                side_effect=OSError("disk busy"),
            ),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                "2025",
                "--end-year",
                "2025",
                "--skip-download",
                "--all-accounts",
                stdout=StringIO(),
            )

        operation = ImportOperation.objects.get(county="brazos", intent="assessment_history")
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertTrue(operation.evidence["committed"])
        self.assertTrue(
            any("Post-commit cleanup failed" in w for w in operation.warnings),
            operation.warnings,
        )


class EntityInfoRejectionTests(TestCase):
    """A wrong-year or truncated entity row makes its whole year unavailable (#188)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "downloads").mkdir()

    def _stage_year(self, year: int, lines: list[str]) -> None:
        _stage_year(self.root / "downloads", self.root / "extracted", year, lines)

    def _run(self, start_year: int, end_year: int) -> ImportOperation:
        with self.settings(
            BCAD_DOWNLOAD_DIR=str(self.root / "downloads"),
            BCAD_EXTRACT_DIR=str(self.root / "extracted"),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                str(start_year),
                "--end-year",
                str(end_year),
                "--skip-download",
                "--skip-extract",
                "--all-accounts",
                stdout=StringIO(),
            )
        return ImportOperation.objects.get(county="brazos", intent="assessment_history")

    def _assert_year_unavailable(
        self, operation: ImportOperation, year: int, category: str
    ) -> None:
        coverage = BrazosHistoricalCoverage.objects.get(tax_year=year)
        self.assertEqual(coverage.status, HistoricalCoverageStatus.UNAVAILABLE)
        self.assertEqual(coverage.failure_category, category)
        self.assertFalse(AssessmentHistory.objects.filter(county="brazos", tax_year=year).exists())
        self.assertIn(f"History {year}: {category}", operation.warnings)

    def test_one_prior_year_row_makes_the_year_unavailable(self):
        self._stage_year(2025, [REAL_2025_ROW, _entity_info_line("000000010013", "02024", "S1")])

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_year_mismatch")
        self.assertEqual(
            operation.evidence["entity_info_rejections_by_year"]["2025"],
            {"year_mismatch": 1, "truncated": 0},
        )

    def test_one_zero_year_row_makes_the_year_unavailable(self):
        self._stage_year(2025, [REAL_2025_ROW, _entity_info_line("000000010013", "00000", "S1")])

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_year_mismatch")
        self.assertEqual(
            operation.evidence["entity_info_rejections_by_year"]["2025"],
            {"year_mismatch": 1, "truncated": 0},
        )

    def test_one_blank_year_row_makes_the_year_unavailable(self):
        self._stage_year(2025, [REAL_2025_ROW, _entity_info_line("000000010013", "     ", "S1")])

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_year_mismatch")
        self.assertEqual(
            operation.evidence["entity_info_rejections_by_year"]["2025"],
            {"year_mismatch": 1, "truncated": 0},
        )

    def test_one_truncated_line_makes_the_year_unavailable(self):
        self._stage_year(2025, [REAL_2025_ROW, "000000099999SHORT"])

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_truncated")
        self.assertEqual(
            operation.evidence["entity_info_rejections_by_year"]["2025"],
            {"year_mismatch": 0, "truncated": 1},
        )

    def test_a_year_mismatch_outranks_truncation(self):
        self._stage_year(
            2025,
            [
                REAL_2025_ROW,
                "000000099999SHORT",
                _entity_info_line("000000010013", "02024", "S1"),
            ],
        )

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_year_mismatch")
        self.assertEqual(
            operation.evidence["entity_info_rejections_by_year"]["2025"],
            {"year_mismatch": 1, "truncated": 1},
        )

    def test_a_clean_year_still_loads_next_to_a_mismatched_year(self):
        self._stage_year(
            2024,
            [
                _entity_info_line(
                    "000000010013",
                    "02024",
                    "G1",
                    assessed_raw="000000000220000",
                    market_raw="000000000650000",
                    appraised_raw="000000000220000",
                ),
                _entity_info_line("000000010013", "02023", "S1"),
            ],
        )
        self._stage_year(2025, [REAL_2025_ROW])

        operation = self._run(2024, 2025)

        self._assert_year_unavailable(operation, 2024, "entity_info_year_mismatch")
        coverage = BrazosHistoricalCoverage.objects.get(tax_year=2025)
        self.assertEqual(coverage.status, HistoricalCoverageStatus.AVAILABLE)
        self.assertEqual(operation.evidence["rows_by_year"], {"2025": 1})
        self.assertEqual(
            operation.evidence["entity_info_rejections_by_year"],
            {
                "2024": {"year_mismatch": 1, "truncated": 0},
                "2025": {"year_mismatch": 0, "truncated": 0},
            },
        )


class HistoryImportSequenceTestCase(TestCase):
    """Runs one import after another over the same source roots."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "downloads").mkdir()

    def _stage_year(self, year: int, lines: list[str]) -> None:
        shutil.rmtree(self.root / "extracted" / str(year), ignore_errors=True)
        _stage_year(self.root / "downloads", self.root / "extracted", year, lines)

    def _stage_archive(self, year: int, lines: list[str]) -> None:
        """Put a real archive for ``year`` on disk, with nothing extracted from it."""
        (self.root / "extracted").mkdir(exist_ok=True)
        with zipfile.ZipFile(self._archive(year), "w") as zf:
            zf.writestr(ENTITY_INFO_FILENAME, "\r\n".join(lines) + "\r\n")

    def _archive(self, year: int) -> Path:
        return self.root / "downloads" / certified_archive_name(year)

    def _run(self, start_year: int, end_year: int) -> ImportOperation:
        return self._run_with(start_year, end_year, "--skip-extract")

    def _run_with(self, start_year: int, end_year: int, *flags: str) -> ImportOperation:
        self.output = StringIO()
        with self.settings(
            BCAD_DOWNLOAD_DIR=str(self.root / "downloads"),
            BCAD_EXTRACT_DIR=str(self.root / "extracted"),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--start-year",
                str(start_year),
                "--end-year",
                str(end_year),
                "--skip-download",
                "--all-accounts",
                *flags,
                stdout=self.output,
            )
        return ImportOperation.objects.filter(county="brazos", intent="assessment_history").latest(
            "started_at"
        )


class RerunOfALoadedYearTests(HistoryImportSequenceTestCase):
    """A later run's outcome for a year that already loaded (#227).

    A year keeps its history rows only while its coverage is available: a later
    run that rejects the year's source removes them, and a later run that cannot
    obtain the source leaves the loaded year as it was.
    """

    def _assert_year_unavailable(
        self, operation: ImportOperation, year: int, category: str
    ) -> None:
        coverage = BrazosHistoricalCoverage.objects.get(tax_year=year)
        self.assertEqual(coverage.status, HistoricalCoverageStatus.UNAVAILABLE)
        self.assertEqual(coverage.failure_category, category)
        self.assertFalse(AssessmentHistory.objects.filter(county="brazos", tax_year=year).exists())
        self.assertIn(f"History {year}: {category}", operation.warnings)
        self.assertEqual(operation.evidence["unavailable_years"], {str(year): category})

    def test_a_rerun_that_rejects_a_loaded_year_removes_its_rows(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2025
        )
        self._stage_year(2025, [REAL_2025_ROW])
        self._run(2025, 2025)
        self._stage_year(2025, [REAL_2025_ROW, _entity_info_line("000000010013", "02024", "S1")])

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_year_mismatch")
        latest = BrazosActiveSnapshotReadiness().history_view("000000010013")[0]
        self.assertEqual(
            (latest["tax_year"], latest["coverage_status"], latest["coverage_reason"]),
            (2025, "unavailable", "BCAD's records for this year did not pass data checks."),
        )
        self.assertIsNone(latest["assessed_value"])

    def test_a_rerun_with_a_truncated_line_removes_the_loaded_rows(self):
        self._stage_year(2025, [REAL_2025_ROW])
        self._run(2025, 2025)
        self._stage_year(2025, [REAL_2025_ROW, "000000099999SHORT"])

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_truncated")

    def test_a_rerun_that_fails_preflight_removes_the_loaded_rows(self):
        self._stage_year(2025, [REAL_2025_ROW])
        self._run(2025, 2025)
        backwards = _entity_info_line(
            "000000010013",
            "02025",
            "G1",
            assessed_raw="000000000300000",
            appraised_raw="000000000200000",
            market_raw="000000000100000",
        )
        self._stage_year(2025, [backwards])

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_preflight_failed")

    def test_a_rerun_without_an_entity_file_removes_the_loaded_rows(self):
        self._stage_year(2025, [REAL_2025_ROW])
        self._run(2025, 2025)
        (self.root / "extracted" / "2025" / ENTITY_INFO_FILENAME).unlink()

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_missing")

    def test_a_rerun_that_cannot_read_the_entity_file_removes_the_loaded_rows(self):
        self._stage_year(2025, [REAL_2025_ROW])
        self._run(2025, 2025)
        with zipfile.ZipFile(self._archive(2025), "w") as archive:
            # A folder with the entity file's name is found like the file, and opening it fails.
            archive.writestr(f"{ENTITY_INFO_FILENAME}/README.TXT", "not an entity file")
        self._stage_archive(2024, [REAL_2025_ROW.replace("02025", "02024", 1)])

        operation = self._run_with(2024, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_read_failed")
        self.assertIn(
            "  entity information could not be read for 2025: [Errno 21] Is a directory: ",
            self.output.getvalue(),
        )
        self.assertEqual(operation.evidence["rows_by_year"], {"2024": 1})
        self.assertEqual(set(operation.evidence["malformed_values_by_year"]), {"2024"})

    def test_a_dry_run_that_refuses_a_loaded_year_leaves_it_as_it_was(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        self._run_with(2025, 2025)
        rows = list(AssessmentHistory.objects.values())
        coverage = list(BrazosHistoricalCoverage.objects.values())
        self.assertEqual((len(rows), coverage[0]["status"]), (1, "available"))
        self._stage_archive(2025, [REAL_2025_ROW[:388] + " " * 15 + REAL_2025_ROW[403:]])

        operation = self._run_with(2025, 2025, "--dry-run")

        self.assertEqual(
            operation.warnings, ["History 2025: entity_info_preflight_failed (dry run)"]
        )
        self.assertEqual(list(AssessmentHistory.objects.values()), rows)
        self.assertEqual(list(BrazosHistoricalCoverage.objects.values()), coverage)
        for key in (
            "sources",
            "entity_info_rejections_by_year",
            "malformed_values_by_year",
            "unavailable_years",
            "rows_by_year",
            "committed",
        ):
            self.assertNotIn(key, operation.evidence)

    def test_a_dry_run_over_a_good_loaded_year_leaves_it_as_it_was(self):
        self._stage_archive(2025, _rows(2025))
        self._run_with(2025, 2025)
        rows = list(AssessmentHistory.objects.order_by("pk").values())
        coverage = list(BrazosHistoricalCoverage.objects.values())
        self.assertEqual((len(rows), coverage[0]["status"]), (20, "available"))
        self._stage_archive(2025, _rows(2025, count=3))

        operation = self._run_with(2025, 2025, "--dry-run")

        self.assertIn("rolled up 3 properties for 2025", self.output.getvalue())
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(list(AssessmentHistory.objects.order_by("pk").values()), rows)
        self.assertEqual(list(BrazosHistoricalCoverage.objects.values()), coverage)
        for key in ("rows_by_year", "committed", "records_loaded", "years_processed"):
            self.assertNotIn(key, operation.evidence)

    def test_a_rerun_without_any_market_value_removes_the_loaded_rows(self):
        self._stage_year(2025, [REAL_2025_ROW])
        self._run(2025, 2025)
        self._stage_archive(2025, [REAL_2025_ROW[:388] + " " * 15 + REAL_2025_ROW[403:]])

        operation = self._run_with(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "entity_info_preflight_failed")
        after_extraction = self.output.getvalue().split("  Extracted into ")[1].splitlines()[1:]
        self.assertEqual(
            after_extraction[:2],
            [
                "  entity preflight failed for 2025: No rows for tax_year 2025 had a market_value "
                "-- refusing to trust this year's field layout. Confirm APPRAISAL_ENTITY_INFO.TXT "
                "for this year matches the offsets documented in parsers/pacs.py's "
                "ENTITY_INFO_LAYOUT before retrying; continuing",
                "",
            ],
        )
        self.assertEqual(
            [Path(source["path"]).name for source in operation.evidence["sources"]],
            [certified_archive_name(2025), ENTITY_INFO_FILENAME],
        )
        self.assertEqual(
            operation.evidence["entity_info_rejections_by_year"],
            {"2025": {"year_mismatch": 0, "truncated": 0}},
        )
        self.assertEqual(operation.evidence["malformed_values_by_year"], {"2025": 0})
        self.assertEqual(operation.warnings, ["History 2025: entity_info_preflight_failed"])
        self.assertNotIn("rows_by_year", operation.evidence)

    def _assert_year_kept(self, operation: ImportOperation, year: int, category: str) -> None:
        coverage = BrazosHistoricalCoverage.objects.get(tax_year=year)
        self.assertEqual(coverage.status, HistoricalCoverageStatus.AVAILABLE)
        self.assertEqual(coverage.failure_category, "")
        self.assertEqual(
            list(
                AssessmentHistory.objects.filter(county="brazos", tax_year=year).values_list(
                    "account_number", "assessed_value", "appraised_value", "market_value"
                )
            ),
            [("000000010013", Decimal("242613"), Decimal("243298"), Decimal("676378"))],
        )
        self.assertIn(f"History {year}: {category} (kept the earlier load)", operation.warnings)
        self.assertNotIn(str(year), operation.evidence.get("unavailable_years", {}))
        self.assertEqual(operation.status, "completed_with_warnings")

    def test_a_rerun_without_the_archive_keeps_the_loaded_year(self):
        self._stage_year(2025, [REAL_2025_ROW])
        self._run(2025, 2025)
        (self.root / "downloads" / certified_archive_name(2025)).unlink()

        operation = self._run(2025, 2025)

        self._assert_year_kept(operation, 2025, "source_unavailable")

    def test_skip_extract_keeps_a_loaded_year_with_nothing_extracted(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        self._run_with(2025, 2025)  # removes its extracted files when it ends

        operation = self._run(2025, 2025)

        self._assert_year_kept(operation, 2025, "source_unavailable")
        self.assertIn("no extracted files found for 2025", self.output.getvalue())

    def test_a_rerun_with_corrupt_compressed_data_keeps_the_loaded_year(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        self._run_with(2025, 2025)
        write_corrupt_compressed_archive(self._archive(2025), ENTITY_INFO_FILENAME)

        operation = self._run_with(2025, 2025)

        self._assert_year_kept(operation, 2025, "source_extract_failed")

    def test_a_rerun_with_an_undecodable_file_name_keeps_the_loaded_year(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        self._run_with(2025, 2025)
        write_undecodable_name_archive(self._archive(2025), ENTITY_INFO_FILENAME, REAL_2025_ROW)

        operation = self._run_with(2025, 2025)

        self._assert_year_kept(operation, 2025, "source_extract_failed")

    def test_skip_extract_after_a_failed_extraction_keeps_the_loaded_year(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        self._run_with(2025, 2025)
        (self.root / "downloads" / certified_archive_name(2025)).write_bytes(b"not a zip")
        failed = self._run_with(2025, 2025, "--keep-extracted")
        self._assert_year_kept(failed, 2025, "source_extract_failed")

        operation = self._run(2025, 2025)

        self._assert_year_kept(operation, 2025, "source_unavailable")
        self.assertFalse((self.root / "extracted" / ".imports" / str(failed.pk) / "2025").exists())

    def test_a_failed_extraction_that_cannot_be_removed_is_a_warning(self):
        self._stage_archive(2024, [REAL_2025_ROW])
        (self.root / "downloads" / certified_archive_name(2024)).write_bytes(b"not a zip")
        self._stage_archive(2025, [REAL_2025_ROW])

        with patch(
            "counties.brazos.management.commands.import_brazos_assessment_history.shutil.rmtree",
            side_effect=OSError("disk busy"),
        ):
            operation = self._run_with(2024, 2025, "--keep-extracted")

        self._assert_year_unavailable(operation, 2024, "source_extract_failed")
        self.assertTrue(
            any("Failed-extraction cleanup failed for" in w for w in operation.warnings),
            operation.warnings,
        )
        self.assertEqual(operation.evidence["rows_by_year"], {"2025": 1})

    def test_a_failed_extraction_that_cannot_be_removed_warns_once_by_default(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        (self.root / "downloads" / certified_archive_name(2025)).write_bytes(b"not a zip")

        with patch(
            "counties.brazos.management.commands.import_brazos_assessment_history.shutil.rmtree",
            side_effect=OSError("disk busy"),
        ):
            operation = self._run_with(2025, 2025)

        self.assertEqual(sum("disk busy" in w for w in operation.warnings), 1, operation.warnings)

    def test_skip_extract_records_a_never_loaded_year_as_unavailable(self):
        self._stage_archive(2025, [REAL_2025_ROW])

        operation = self._run(2025, 2025)

        self._assert_year_unavailable(operation, 2025, "source_unavailable")

    def test_skip_extract_loads_the_extracted_year_and_keeps_the_other(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        self._run_with(2025, 2025)
        row_2024 = _entity_info_line(
            "000000010013",
            "02024",
            "G1",
            assessed_raw="000000000220000",
            market_raw="000000000650000",
            appraised_raw="000000000220000",
        )
        self._stage_archive(2024, [row_2024])
        self._run_with(2024, 2024, "--keep-extracted")

        operation = self._run(2024, 2025)

        self._assert_year_kept(operation, 2025, "source_unavailable")
        self.assertEqual(operation.evidence["rows_by_year"], {"2024": 1})

    def test_skip_extract_dry_run_reports_a_year_with_nothing_extracted(self):
        self._stage_archive(2025, [REAL_2025_ROW])

        operation = self._run_with(2025, 2025, "--skip-extract", "--dry-run")

        self.assertEqual(operation.warnings, ["History 2025: source_unavailable (dry run)"])
        self.assertFalse(BrazosHistoricalCoverage.objects.exists())
        self.assertFalse(AssessmentHistory.objects.exists())
        self.assertNotIn("unavailable_years", operation.evidence)

    def test_a_listing_failure_keeps_a_loaded_year_and_records_a_new_one(self):
        self._stage_year(2025, [REAL_2025_ROW])
        self._run(2025, 2025)
        out = StringIO()

        with (
            self.settings(
                BCAD_DOWNLOAD_DIR=str(self.root / "downloads"),
                BCAD_EXTRACT_DIR=str(self.root / "extracted"),
            ),
            patch(
                "counties.brazos.management.commands.import_brazos_assessment_history.requests.get",
                side_effect=requests.RequestException("portal down"),
            ),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--end-year",
                "2025",
                "--years",
                "2",
                "--all-accounts",
                stdout=out,
            )

        operation = ImportOperation.objects.filter(
            county="brazos", intent="assessment_history"
        ).latest("started_at")
        self._assert_year_kept(operation, 2025, "source_listing_failed")
        self._assert_year_unavailable(operation, 2024, "source_listing_failed")
        self.assertIn("recorded the failure for 2024-2025", out.getvalue())

    def test_a_rejected_year_loses_only_its_own_brazos_rows(self):
        def year_row(year: int) -> str:
            return _entity_info_line(
                "000000010013",
                f"0{year}",
                "G1",
                assessed_raw="000000000220000",
                market_raw="000000000650000",
                appraised_raw="000000000220000",
            )

        for year in (2023, 2024):
            self._stage_year(year, [year_row(year)])
        self._stage_year(2025, [REAL_2025_ROW])
        self._run(2023, 2025)
        AssessmentHistory.objects.create(
            account_number="000000010013", tax_year=2024, county="harris", assessed_value=1
        )
        self._stage_year(2024, [year_row(2024), _entity_info_line("000000010013", "02023", "S1")])

        operation = self._run(2024, 2025)

        self._assert_year_unavailable(operation, 2024, "entity_info_year_mismatch")
        self.assertEqual(operation.evidence["rows_by_year"], {"2025": 1})
        self.assertEqual(
            sorted(AssessmentHistory.objects.values_list("county", "tax_year", "assessed_value")),
            [
                ("brazos", 2023, Decimal("220000.00")),
                ("brazos", 2025, Decimal("242613.00")),
                ("harris", 2024, Decimal("1.00")),
            ],
        )
        self.assertEqual(
            BrazosHistoricalCoverage.objects.get(tax_year=2023).status,
            HistoricalCoverageStatus.AVAILABLE,
        )


class UnextractableArchiveTests(HistoryImportSequenceTestCase):
    """An archive that cannot be extracted fails only its own year (#263)."""

    def _assert_only_failed_year(
        self, operation: ImportOperation, *, failed: int, loaded: int
    ) -> None:
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(operation.warnings, [f"History {failed}: source_extract_failed"])
        self.assertEqual(
            operation.evidence["unavailable_years"], {str(failed): "source_extract_failed"}
        )
        self.assertEqual(
            list(
                AssessmentHistory.objects.filter(county="brazos").values_list(
                    "tax_year", "account_number"
                )
            ),
            [(loaded, "000000010013")],
        )

    def test_corrupt_compressed_data_does_not_stop_a_later_year(self):
        write_corrupt_compressed_archive(self._archive(2024), ENTITY_INFO_FILENAME)
        self._stage_archive(2025, [REAL_2025_ROW])

        operation = self._run_with(2024, 2025)

        self._assert_only_failed_year(operation, failed=2024, loaded=2025)

    def test_corrupt_compressed_data_does_not_discard_an_earlier_year(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        write_corrupt_compressed_archive(self._archive(2026), ENTITY_INFO_FILENAME)

        operation = self._run_with(2025, 2026)

        self._assert_only_failed_year(operation, failed=2026, loaded=2025)

    def test_corrupt_data_of_any_method_fails_only_its_own_year(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        for method in (zipfile.ZIP_LZMA, zipfile.ZIP_ZSTANDARD, zipfile.ZIP_BZIP2):
            for failed, years in ((2024, (2024, 2025)), (2026, (2025, 2026))):
                with self.subTest(method=method, failed=failed):
                    AssessmentHistory.objects.all().delete()
                    write_corrupt_compressed_archive(
                        self._archive(failed), ENTITY_INFO_FILENAME, method
                    )

                    operation = self._run_with(*years)

                    self._assert_only_failed_year(operation, failed=failed, loaded=2025)
                    self.assertIn(certified_archive_name(failed), self.output.getvalue())

    def test_an_encrypted_archive_does_not_stop_a_later_year(self):
        write_encrypted_archive(self._archive(2024), ENTITY_INFO_FILENAME)
        self._stage_archive(2025, [REAL_2025_ROW])

        operation = self._run_with(2024, 2025)

        self._assert_only_failed_year(operation, failed=2024, loaded=2025)

    def _stage_undecodable_name(self, year: int) -> None:
        write_undecodable_name_archive(self._archive(year), ENTITY_INFO_FILENAME, REAL_2025_ROW)

    def test_an_undecodable_file_name_fails_only_its_own_year(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        for failed, years in ((2024, (2024, 2025)), (2026, (2025, 2026))):
            with self.subTest(failed=failed):
                AssessmentHistory.objects.all().delete()
                self._stage_undecodable_name(failed)

                operation = self._run_with(*years)

                self._assert_only_failed_year(operation, failed=failed, loaded=2025)
                self.assertIn(certified_archive_name(failed), self.output.getvalue())

    def test_a_dry_run_reports_an_undecodable_file_name_and_checks_the_other_year(self):
        self._stage_undecodable_name(2024)
        self._stage_archive(2025, [REAL_2025_ROW])

        operation = self._run_with(2024, 2025, "--dry-run")

        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(operation.warnings, ["History 2024: source_extract_failed (dry run)"])
        self.assertIn("sanity check: 1/1 properties satisfy", self.output.getvalue())
        self.assertFalse(BrazosHistoricalCoverage.objects.exists())
        self.assertFalse(AssessmentHistory.objects.exists())

    def test_a_file_without_a_name_fails_only_its_own_year(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        for failed, years in ((2024, (2024, 2025)), (2026, (2025, 2026))):
            with self.subTest(failed=failed):
                AssessmentHistory.objects.all().delete()
                self._stage_archive(failed, [REAL_2025_ROW])
                add_member_without_a_name(self._archive(failed))

                operation = self._run_with(*years)

                self._assert_only_failed_year(operation, failed=failed, loaded=2025)
                self.assertIn(certified_archive_name(failed), self.output.getvalue())


class ReplacedArchiveTestCase(HistoryImportSequenceTestCase):
    """Loads 2025 from one archive, then puts another in its place (#283)."""

    JULY = f"2025-07-23_002022_{ENTITY_INFO_FILENAME}"
    SEPTEMBER = f"2025-09-01_101500_{ENTITY_INFO_FILENAME}"
    NESTED_SEPTEMBER = f"2025 CERTIFICATION EXPORT/{SEPTEMBER}"
    NEWER_ROW = _entity_info_line(
        "000000010013",
        "02025",
        "G1",
        assessed_raw="000000000300000",
        market_raw="000000000700000",
        appraised_raw="000000000310000",
    )
    OLDER_VALUE = Decimal("242613")
    NEWER_VALUE = Decimal("300000")

    def _stage_member(self, member: str, *lines: str, year: int = 2025) -> None:
        """Replace ``year``'s archive with one that holds only ``member``."""
        (self.root / "extracted").mkdir(exist_ok=True)
        with zipfile.ZipFile(self._archive(year), "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(member, "\r\n".join(lines) + "\r\n")

    def _stage_deflate64_member(self, member: str, *lines: str) -> None:
        """Replace the 2025 archive with a DEFLATE64 one, as BCAD's 2023 export is."""
        self._stage_member(member, *lines)
        repack_as_deflate64(self._archive(2025))

    def _tree(self, root: Path) -> dict[str, bytes]:
        return {
            str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*")
            if path.is_file() and ".imports" not in path.relative_to(root).parts
        }

    def _extracted_by(self, operation: ImportOperation) -> Path:
        return self.root / "extracted" / ".imports" / str(operation.pk)

    def _values(self, year: int = 2025) -> list[Decimal]:
        return list(
            AssessmentHistory.objects.filter(county="brazos", tax_year=year).values_list(
                "assessed_value", flat=True
            )
        )

    def _coverage(self, year: int = 2025) -> tuple[str, str]:
        coverage = BrazosHistoricalCoverage.objects.get(tax_year=year)
        return coverage.status, coverage.failure_category

    def _assert_loaded_year_kept(self, operation: ImportOperation, category: str) -> None:
        self.assertEqual(self._values(), [self.OLDER_VALUE])
        self.assertEqual(self._coverage(), ("available", ""))
        self.assertEqual(operation.warnings, [f"History 2025: {category} (kept the earlier load)"])
        self.assertNotIn("sources", operation.evidence)


class ReplacedArchiveTests(ReplacedArchiveTestCase):
    """A year loads only from the archive in use, never from an earlier one's files."""

    def _assert_newer_archive_loaded(self, operation: ImportOperation, member: str) -> None:
        self.assertEqual(self._values(), [self.NEWER_VALUE])
        self.assertEqual(operation.status, "completed", operation.warnings)
        with zipfile.ZipFile(self._archive(2025)) as zf:
            extracted = zf.read(member)
        self.assertEqual(
            [source["sha256"] for source in operation.evidence["sources"]],
            [
                hashlib.sha256(content).hexdigest()
                for content in (self._archive(2025).read_bytes(), extracted)
            ],
        )

    def _assert_only_the_newer_archive_is_used(self, *, older: str, newer: str) -> None:
        self._stage_member(older, REAL_2025_ROW)
        placed_by_hand = self.root / "extracted" / "2025" / "notes.txt"
        placed_by_hand.parent.mkdir()
        placed_by_hand.write_text("left in the base folder")
        first = self._run_with(2025, 2025, "--keep-extracted")
        self.assertEqual(self._values(), [self.OLDER_VALUE])
        retained = self._tree(self._extracted_by(first))
        self._stage_member(newer, self.NEWER_ROW)

        operation = self._run_with(2025, 2025, "--keep-extracted")

        self._assert_newer_archive_loaded(operation, newer)
        self.assertEqual(list(self._tree(self._extracted_by(operation) / "2025")), [newer])
        self.assertEqual(self._tree(self._extracted_by(first)), retained)
        self.assertEqual(
            self._tree(self.root / "extracted"), {"2025/notes.txt": b"left in the base folder"}
        )

    def test_an_archive_with_a_new_layout_replaces_the_older_files(self):
        self._assert_only_the_newer_archive_is_used(older=self.JULY, newer=self.NESTED_SEPTEMBER)

    def test_a_replacement_with_an_earlier_timestamp_is_still_the_one_used(self):
        self._assert_only_the_newer_archive_is_used(older=self.SEPTEMBER, newer=self.JULY)

    def test_a_dated_file_replaces_one_without_a_timestamp(self):
        self._assert_only_the_newer_archive_is_used(older=ENTITY_INFO_FILENAME, newer=self.JULY)

    def test_a_file_without_a_timestamp_replaces_a_dated_one(self):
        self._assert_only_the_newer_archive_is_used(older=self.JULY, newer=ENTITY_INFO_FILENAME)

    def test_an_archive_without_an_entity_file_never_loads_the_older_rows(self):
        self._stage_member(self.JULY, REAL_2025_ROW)
        self._run_with(2025, 2025, "--keep-extracted")
        self._stage_member("README.TXT", "no entity file")

        operation = self._run_with(2025, 2025)

        self.assertEqual(self._values(), [])
        self.assertEqual(self._coverage(), ("unavailable", "entity_info_missing"))
        self.assertEqual(operation.warnings, ["History 2025: entity_info_missing"])

    def test_a_truncated_older_file_does_not_reject_a_good_new_archive(self):
        self._stage_member(self.JULY, REAL_2025_ROW, "000000099999SHORT")
        self._run_with(2025, 2025, "--keep-extracted")
        self.assertEqual(self._coverage(), ("unavailable", "entity_info_truncated"))
        self._stage_member(self.NESTED_SEPTEMBER, self.NEWER_ROW)

        operation = self._run_with(2025, 2025)

        self._assert_newer_archive_loaded(operation, self.NESTED_SEPTEMBER)
        self.assertEqual(self._coverage(), ("available", ""))

    def test_a_split_record_that_does_not_add_up_rejects_the_year_and_names_its_line(self):
        broken = REAL_CAD_ROW[:80] + "\n" + REAL_CAD_ROW[90:]
        self._stage_member(self.JULY, REAL_2025_ROW, broken, REAL_2025_ROW, REAL_2025_ROW)

        operation = self._run_with(2025, 2025)

        self.assertEqual(self._values(), [])
        self.assertEqual(operation.warnings, ["History 2025: entity_info_truncated"])
        self.assertIn(
            "0 wrong-year row(s) and 2 wrong-length line(s), the first on line 2; continuing",
            self.output.getvalue(),
        )

    def test_a_record_of_another_length_rejects_the_year_even_if_its_values_are_readable(self):
        cases = {
            "cut short after every field": REAL_CAD_ROW[:900],
            "split, with a blank second piece that is too short": (
                REAL_CAD_ROW[:900] + "\n" + " " * 100
            ),
            "too long": REAL_CAD_ROW + " ",
        }
        for name, row in cases.items():
            with self.subTest(name):
                self._stage_member(self.JULY, REAL_2025_ROW, row, REAL_2025_ROW, REAL_2025_ROW)

                operation = self._run_with(2025, 2025)

                self.assertEqual(self._values(), [])
                self.assertEqual(operation.warnings, ["History 2025: entity_info_truncated"])
                self.assertIn("the first on line 2", self.output.getvalue())

    def test_a_deflate64_archive_replaces_the_older_files_and_skip_extract_accepts_it(self):
        self._stage_member(self.SEPTEMBER, REAL_2025_ROW)
        self._run_with(2025, 2025, "--keep-extracted")
        self._stage_deflate64_member(self.JULY, self.NEWER_ROW)

        operation = self._run_with(2025, 2025, "--keep-extracted")

        self.assertIn("falling back to 7z", self.output.getvalue())
        self.assertEqual(self._values(), [self.NEWER_VALUE])
        self.assertEqual(list(self._tree(self._extracted_by(operation) / "2025")), [self.JULY])

        again = self._run_with(2025, 2025, "--skip-extract")

        self.assertEqual((again.status, again.warnings), ("completed", []))
        self.assertEqual(again.evidence["rows_by_year"], {"2025": 1})

    def test_an_older_folder_that_cannot_be_removed_keeps_the_loaded_year(self):
        self._stage_member(self.JULY, REAL_2025_ROW)
        self._run_with(2025, 2025, "--keep-extracted")
        self._stage_member(self.NESTED_SEPTEMBER, self.NEWER_ROW)

        with patch("shutil.rmtree", side_effect=OSError("disk busy")):
            operation = self._run_with(2025, 2025)

        self.assertEqual(self._values(), [self.OLDER_VALUE])
        self.assertEqual(self._coverage(), ("available", ""))
        self.assertIn(
            "History 2025: source_extract_failed (kept the earlier load)", operation.warnings
        )
        self.assertNotIn("sources", operation.evidence)


class SkipExtractSourceTests(ReplacedArchiveTestCase):
    """``--skip-extract`` loads a year only when its zip holds the extracted entity file."""

    def _archives_that_do_not_match(self) -> Iterator[str]:
        """Put each kind of 2025 zip that the extracted entity file cannot be traced to."""
        self._stage_member(self.JULY, self.NEWER_ROW)
        yield "replaced"
        self._stage_member("README.TXT", "no entity file")
        yield "no entity file"
        self._archive(2025).write_bytes(b"not a zip")
        yield "not a zip"
        write_undecodable_name_archive(self._archive(2025), self.JULY, REAL_2025_ROW + "\r\n")
        yield "undecodable member name"

    def _extract_by_hand(self, name: str, *lines: str, year: int = 2025) -> None:
        folder = self.root / "extracted" / str(year)
        folder.mkdir(parents=True)
        (folder / name).write_bytes(("\r\n".join(lines) + "\r\n").encode())

    def test_a_loaded_year_is_kept_when_its_files_did_not_come_from_the_zip(self):
        self._stage_member(self.JULY, REAL_2025_ROW)
        self._run_with(2025, 2025, "--keep-extracted")

        for case in self._archives_that_do_not_match():
            with self.subTest(case):
                operation = self._run_with(2025, 2025, "--skip-extract")

                self._assert_loaded_year_kept(operation, "source_unavailable")
                self.assertIn(certified_archive_name(2025), self.output.getvalue())
                self.assertIn("run again without --skip-extract", self.output.getvalue())

        self._stage_member(self.JULY, self.NEWER_ROW)
        self._run_with(2025, 2025)
        self.assertEqual(self._values(), [self.NEWER_VALUE])

    def test_a_year_that_never_loaded_becomes_unavailable(self):
        self._extract_by_hand(self.JULY, REAL_2025_ROW)

        for case in self._archives_that_do_not_match():
            with self.subTest(case):
                operation = self._run_with(2025, 2025, "--skip-extract")

                self.assertEqual(self._values(), [])
                self.assertEqual(self._coverage(), ("unavailable", "source_unavailable"))
                self.assertEqual(operation.warnings, ["History 2025: source_unavailable"])
                self.assertNotIn("sources", operation.evidence)

    def test_a_year_that_does_not_match_does_not_stop_the_other(self):
        row_2024 = _entity_info_line(
            "000000010013",
            "02024",
            "G1",
            assessed_raw="000000000220000",
            market_raw="000000000650000",
            appraised_raw="000000000220000",
        )
        self._stage_member(self.JULY, self.NEWER_ROW)
        self._extract_by_hand(self.JULY, REAL_2025_ROW)
        self._stage_member(ENTITY_INFO_FILENAME, row_2024, year=2024)
        self._extract_by_hand(ENTITY_INFO_FILENAME, row_2024, year=2024)

        operation = self._run_with(2024, 2025, "--skip-extract")

        self.assertEqual(operation.evidence["rows_by_year"], {"2024": 1})
        self.assertEqual(operation.evidence["unavailable_years"], {"2025": "source_unavailable"})
        self.assertEqual(self._values(2025), [])

    def test_a_dry_run_reports_the_mismatch_and_writes_nothing(self):
        self._stage_member(self.JULY, self.NEWER_ROW)
        self._extract_by_hand(self.JULY, REAL_2025_ROW)

        operation = self._run_with(2025, 2025, "--skip-extract", "--dry-run")

        self.assertEqual(operation.warnings, ["History 2025: source_unavailable (dry run)"])
        self.assertIn(certified_archive_name(2025), self.output.getvalue())
        self.assertFalse(BrazosHistoricalCoverage.objects.exists())
        self.assertFalse(AssessmentHistory.objects.exists())

    def test_a_file_placed_by_hand_without_its_timestamp_still_loads(self):
        self._stage_member(self.JULY, REAL_2025_ROW)
        self._extract_by_hand(ENTITY_INFO_FILENAME, REAL_2025_ROW)

        operation = self._run_with(2025, 2025, "--skip-extract")

        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(self._values(), [self.OLDER_VALUE])
        self.assertEqual(len(operation.evidence["sources"]), 2)


class DryRunLeavesNothingBehindTests(HistoryImportSequenceTestCase):
    """A dry run reads its sources in place, so no later import can start from it (#232)."""

    def _files(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
        }

    def test_a_dry_run_copies_no_source(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        (self.root / "downloads" / certified_archive_name(2016)).write_bytes(b"unrelated")
        before = self._files()

        operation = self._run_with(2025, 2025, "--dry-run")

        self.assertIn("sanity check: 1/1 properties satisfy", self.output.getvalue())
        self.assertEqual(self._files(), before)
        self.assertEqual(
            [p.name for p in (self.root / "extracted").iterdir() if p.name != ".imports"], []
        )
        self.assertNotIn("working_sources", operation.evidence)
        self.assertEqual(operation.evidence["retained_source_digests"], {})
        self.assertEqual(
            set(operation.evidence["base_sources"]),
            {str(self.root / "downloads"), str(self.root / "extracted")},
        )

    def _assert_verified(self, operation: ImportOperation) -> None:
        self.assertIn("sanity check: 1/1 properties satisfy", self.output.getvalue())
        self.assertEqual(operation.status, "completed")

    def _assert_loaded(self, operation: ImportOperation) -> None:
        self.assertEqual(operation.evidence["rows_by_year"], {"2025": 1})
        self.assertEqual(operation.status, "completed")
        coverage = BrazosHistoricalCoverage.objects.get(tax_year=2025)
        self.assertEqual(coverage.status, HistoricalCoverageStatus.AVAILABLE)
        self.assertEqual(
            list(
                AssessmentHistory.objects.filter(county="brazos", tax_year=2025).values_list(
                    "account_number", "assessed_value"
                )
            ),
            [("000000010013", Decimal("242613"))],
        )

    def test_a_dry_run_does_not_cost_a_later_import_its_extracted_year(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        loaded = self._run_with(2025, 2025, "--keep-extracted")
        self._run_with(2025, 2025, "--dry-run")

        operation = self._run(2025, 2025)

        self._assert_loaded(operation)
        self.assertEqual(
            operation.evidence["reused_from"],
            {str(self.root / kind): str(loaded.pk) for kind in ("downloads", "extracted")},
        )

    def test_a_dry_run_reads_an_earlier_import_s_retained_copy_and_leaves_it_as_it_was(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        loaded = self._run_with(2025, 2025, "--keep-extracted")
        before = self._files()

        for flags in ((), ("--skip-extract",)):
            with self.subTest(flags=flags):
                operation = self._run_with(2025, 2025, "--dry-run", *flags)

                self._assert_verified(operation)
                self.assertEqual(set(operation.evidence["reused_from"].values()), {str(loaded.pk)})
                self.assertEqual(self._files(), before)

    def test_a_dry_run_verifies_an_archive_only_an_earlier_import_retained(self):
        (self.root / "extracted").mkdir()
        listing = {2025: "https://example.test/2025.zip"}

        def download(command, url, destination, *, force, dry_run):
            with zipfile.ZipFile(destination, "w") as zf:
                zf.writestr(ENTITY_INFO_FILENAME, REAL_2025_ROW + "\r\n")

        with (
            self.settings(
                BCAD_DOWNLOAD_DIR=str(self.root / "downloads"),
                BCAD_EXTRACT_DIR=str(self.root / "extracted"),
            ),
            patch.object(Command, "_list_archives", return_value=listing),
            patch.object(Command, "_download", new=download),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--end-year",
                "2025",
                "--years",
                "1",
                "--all-accounts",
                stdout=StringIO(),
            )
        self.assertFalse((self.root / "downloads" / certified_archive_name(2025)).exists())

        self._assert_verified(self._run_with(2025, 2025, "--dry-run"))
        self._assert_loaded(self._run_with(2025, 2025))

    def test_a_dry_run_without_the_retained_copy_reads_the_base_root(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        loaded = self._run_with(2025, 2025)
        for working in loaded.evidence["working_sources"]:
            shutil.rmtree(working)

        operation = self._run_with(2025, 2025, "--dry-run")

        self.assertIn("sanity check: 1/1 properties satisfy", self.output.getvalue())
        self.assertEqual(
            operation.warnings,
            [f"Retained sources of {loaded.pk} are unavailable; read the base root"],
        )

    def test_a_dry_run_refuses_a_retained_copy_that_changed(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        loaded = self._run_with(2025, 2025)
        (Path(loaded.evidence["working_sources"][0]) / "extra.zip").write_bytes(b"tampered")

        with self.assertRaisesMessage(
            RuntimeError, f"Retained source files changed or are unavailable: {loaded.pk}"
        ):
            self._run_with(2025, 2025, "--dry-run")

    def test_an_interrupted_dry_run_removes_its_extraction(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        before = self._files()

        for interruption in (RuntimeError("unexpected"), KeyboardInterrupt()):
            with (
                self.subTest(interruption=interruption),
                patch(
                    "counties.brazos.history_year.iter_pacs_records", side_effect=interruption
                ) as read_records,
                self.assertRaises(type(interruption)),
            ):
                self._run_with(2025, 2025, "--dry-run")
            extracted = read_records.call_args.args[0]
            self.assertTrue(extracted.is_relative_to(self.root / "extracted" / ".imports"))
            self.assertEqual(self._files(), before)

    def test_a_dry_run_whose_extraction_cannot_be_removed_warns_once_and_is_not_reused(self):
        self._stage_archive(2025, [REAL_2025_ROW])
        loaded = self._run_with(2025, 2025)
        with patch(
            "counties.brazos.management.commands.import_brazos_assessment_history.shutil.rmtree",
            side_effect=OSError("disk busy"),
        ):
            operation = self._run_with(2025, 2025, "--dry-run")

        scratch = self.root / "extracted" / ".imports" / str(operation.pk)
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(
            operation.warnings, [f"Dry-run extraction cleanup failed for {scratch}: disk busy"]
        )
        later = self._run_with(2025, 2025)
        self.assertEqual(set(later.evidence["reused_from"].values()), {str(loaded.pk)})


def _rows(year: int, count: int = 20) -> list[str]:
    """One good entity row for each of ``count`` properties."""
    return [
        _entity_info_line(
            f"{i:012d}",
            f"0{year}",
            "G1",
            assessed_raw="000000000100000",
            appraised_raw="000000000200000",
            market_raw="000000000300000",
        )
        for i in range(count)
    ]


def _with_value(row: str, field: str, text: str) -> str:
    """``row`` with ``text`` in one of its three values."""
    start = {"assessed_value": 148, "market_value": 388, "appraised_value": 403}[field]
    return row[:start] + text.rjust(15) + row[start + 15 :]


class PreflightReasonTests(HistoryImportSequenceTestCase):
    """The line for a year that the value check refused says why."""

    REFUSED = {
        "no market value": (
            [_with_value(row, "market_value", "") for row in _rows(2025)],
            "No rows for tax_year 2025 had a market_value",
        ),
        "wrong order": (
            [_with_value(row, "market_value", "1") for row in _rows(2025)],
            "Only 0.0% of tax_year 2025 rows",
        ),
        "no property": ([], "The file has no row of a property to load"),
    }

    def test_a_refused_value_check_prints_its_reason_and_stores_none(self):
        for name, (lines, reason) in self.REFUSED.items():
            for flags in ((), ("--dry-run",)):
                with self.subTest(name, flags=flags):
                    self._stage_archive(2025, lines)

                    operation = self._run_with(2025, 2025, *flags)

                    [line] = [
                        line
                        for line in self.output.getvalue().splitlines()
                        if "entity preflight failed" in line
                    ]
                    self.assertTrue(
                        line.startswith(f"  entity preflight failed for 2025: {reason}"), line
                    )
                    self.assertTrue(line.endswith("; continuing"), line)
                    suffix = " (dry run)" if flags else ""
                    self.assertEqual(
                        operation.warnings,
                        [f"History 2025: entity_info_preflight_failed{suffix}"],
                    )
                    self.assertNotIn(reason, str(operation.evidence))


class NonFiniteValueTests(HistoryImportSequenceTestCase):
    """``Decimal`` reads texts such as "NaN" that are no number; they count as malformed."""

    TEXTS = ("NaN", "sNaN", "Infinity", "-Infinity")

    def test_one_such_value_is_empty_and_its_year_loads(self):
        for field in ("assessed_value", "appraised_value", "market_value"):
            for text in self.TEXTS:
                with self.subTest(field, text=text):
                    rows = _rows(2025)
                    self._stage_archive(2025, [*rows[:19], _with_value(rows[19], field, text)])

                    operation = self._run_with(2025, 2025)

                    self.assertEqual(operation.status, "completed")
                    self.assertEqual(operation.evidence["malformed_values_by_year"], {"2025": 1})
                    self.assertEqual(operation.evidence["rows_by_year"], {"2025": 20})
                    loaded = AssessmentHistory.objects.get(account_number=f"{19:012d}")
                    expected = {
                        "assessed_value": Decimal(100000),
                        "appraised_value": Decimal(200000),
                        "market_value": Decimal(300000),
                        field: None,
                    }
                    self.assertEqual({name: getattr(loaded, name) for name in expected}, expected)

    def test_a_year_with_one_in_every_property_is_refused_and_another_year_loads(self):
        for text in self.TEXTS:
            with self.subTest(text):
                self._stage_archive(
                    2024, [_with_value(row, "market_value", text) for row in _rows(2024)]
                )
                self._stage_archive(2025, _rows(2025))

                operation = self._run_with(2024, 2025)

                self.assertEqual(operation.warnings, ["History 2024: entity_info_preflight_failed"])
                self.assertEqual(
                    operation.evidence["malformed_values_by_year"], {"2024": 20, "2025": 0}
                )
                self.assertEqual(operation.evidence["rows_by_year"], {"2025": 20})


class UnstorableValueTests(HistoryImportSequenceTestCase):
    """A number that its column cannot hold counts as malformed and is read as empty."""

    VALUES = {
        "assessed_value": Decimal(100000),
        "appraised_value": Decimal(200000),
        "market_value": Decimal(300000),
    }
    TOO_LARGE = ("999999999999999", "001000000000000", "-01000000000000", "1E999")
    #: PostgreSQL reads at most 16,383 decimals, and no zero with an exponent this large.
    UNREADABLE = ("1E-16384", "0E-20000", "0E1073741823")

    def _loaded(self, account_number: str, year: int = 2025) -> dict[str, Decimal | str | None]:
        return AssessmentHistory.objects.values(*self.VALUES, "cap_account").get(
            account_number=account_number, tax_year=year, county="brazos"
        )

    def _stage_one_text_a_year(self, field: str, texts: tuple[str, ...]) -> dict[int, str]:
        """Give each text a year of its own, in one of the year's 20 properties."""
        by_year = dict(enumerate(texts, start=2026 - len(texts)))
        for year, text in by_year.items():
            rows = _rows(year)
            self._stage_archive(year, [*rows[:19], _with_value(rows[19], field, text)])
        return by_year

    def test_a_property_with_three_too_large_values_loads_empty_and_every_year_loads(self):
        for year in (2024, 2025, 2026):
            self._stage_archive(year, _rows(year))
        rows = _rows(2025)
        for field in self.VALUES:
            rows[19] = _with_value(rows[19], field, "999999999999999")
        self._stage_archive(2025, rows)

        operation = self._run_with(2024, 2026)

        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(operation.evidence["rows_by_year"], {"2024": 20, "2025": 20, "2026": 20})
        self.assertEqual(
            operation.evidence["malformed_values_by_year"], {"2024": 0, "2025": 3, "2026": 0}
        )
        self.assertEqual(
            self._loaded(f"{19:012d}"), {**dict.fromkeys(self.VALUES), "cap_account": ""}
        )

    def test_only_the_value_that_does_not_fit_is_empty_and_it_counts_once(self):
        for field in self.VALUES:
            by_year = self._stage_one_text_a_year(field, self.TOO_LARGE + self.UNREADABLE)

            operation = self._run_with(min(by_year), 2025)

            counts = operation.evidence["malformed_values_by_year"]
            cap_account = "Y" if field == "market_value" else ""
            for year, text in by_year.items():
                with self.subTest(field, text=text):
                    self.assertEqual(counts[str(year)], 1)
                    self.assertEqual(
                        self._loaded(f"{19:012d}", year),
                        {**self.VALUES, field: None, "cap_account": cap_account},
                    )

    def test_the_outermost_values_that_fit_load_as_they_are(self):
        expected = {
            "000999999999999": Decimal("999999999999"),
            "999999999999.99": Decimal("999999999999.99"),
            "-99999999999.99": Decimal("-99999999999.99"),
            "-999999999999.9": Decimal("-999999999999.9"),
            "1E-16383": Decimal(0),
            "0E1073741822": Decimal(0),
        }
        for field in self.VALUES:
            by_year = self._stage_one_text_a_year(field, tuple(expected))

            operation = self._run_with(min(by_year), 2025)

            counts = operation.evidence["malformed_values_by_year"]
            for year, text in by_year.items():
                with self.subTest(field, text=text):
                    self.assertEqual(counts[str(year)], 0)
                    self.assertEqual(self._loaded(f"{19:012d}", year)[field], expected[text])

    def test_a_year_with_one_in_every_property_is_refused_and_another_year_loads(self):
        self._stage_archive(
            2024, [_with_value(row, "market_value", "999999999999999") for row in _rows(2024)]
        )
        self._stage_archive(2025, _rows(2025))

        operation = self._run_with(2024, 2025)

        self.assertEqual(operation.warnings, ["History 2024: entity_info_preflight_failed"])
        self.assertEqual(operation.evidence["malformed_values_by_year"], {"2024": 20, "2025": 0})
        self.assertEqual(operation.evidence["rows_by_year"], {"2025": 20})

    def test_an_appraisal_district_row_without_its_assessed_value_gives_way_to_the_county(self):
        def district(field: str, text: str) -> str:
            row = _entity_info_line(
                f"{19:012d}",
                "02025",
                "CAD",
                assessed_raw="000000000000001",
                appraised_raw="000000000000002",
                market_raw="000000000000003",
            )
            return _with_value(row, field, text)

        small = dict(zip(self.VALUES, (Decimal(1), Decimal(2), Decimal(3)), strict=True))
        for field, text, count, kept in (
            ("assessed_value", "999999999999999", 0, self.VALUES),
            ("assessed_value", "0E1073741823", 0, self.VALUES),
            ("market_value", "999999999999999", 1, {**small, "market_value": None}),
        ):
            rows = _rows(2025)
            row = district(field, text)
            for name, lines in {"first": [row, *rows], "last": [*rows, row]}.items():
                with self.subTest(field, text=text, district_row=name):
                    self._stage_archive(2025, lines)

                    operation = self._run_with(2025, 2025)

                    self.assertEqual(
                        operation.evidence["malformed_values_by_year"], {"2025": count}
                    )
                    self.assertEqual(self._loaded(f"{19:012d}"), {**kept, "cap_account": "Y"})

    def test_a_dry_run_prints_the_count_and_writes_no_row(self):
        rows = _rows(2025)
        for field, text in zip(self.VALUES, ("999999999999999", "1E-16384", "1"), strict=True):
            rows[19] = _with_value(rows[19], field, text)
        self._stage_archive(2025, rows)

        self._run_with(2025, 2025, "--dry-run")

        self.assertIn("  2 malformed numeric values read as empty", self.output.getvalue())
        self.assertFalse(AssessmentHistory.objects.exists())

    def test_each_kind_of_malformed_value_counts_once(self):
        rows = _rows(2025)
        for field, text in zip(self.VALUES, ("NaN", "1O0", "1E999"), strict=True):
            rows[19] = _with_value(rows[19], field, text)
        self._stage_archive(2025, rows)

        operation = self._run_with(2025, 2025)

        self.assertEqual(operation.evidence["malformed_values_by_year"], {"2025": 3})


class YearSavedAsCheckedTests(HistoryImportSequenceTestCase):
    """Each year is settled before the next one is read, so a later error does not cost it (#541).

    2023 is loaded, and its new zip is refused. BCAD's page also offers 2024 and 2025, which are
    good. The import runs with the command that ``docs/guides/DATABASE.md`` gives, without flags,
    so it also asks for 2021 and 2022, which the page lacks.
    """

    READ_RECORDS = "counties.brazos.history_year.iter_pacs_records"

    def setUp(self):
        super().setUp()
        for row in _rows(2025):
            PropertyAccount.objects.create(prop_id=row[:12], tax_year=2025)
        self._stage_archive(2023, _rows(2023))
        self._run_with(2023, 2023)
        self.assertEqual(self._loaded(), {2023: 20})
        self.bcad = FakeBcad()
        refused = [*_rows(2023), "000000099999SHORT"]
        for year, rows in ((2023, refused), (2024, _rows(2024)), (2025, _rows(2025))):
            self._stage_archive(year, rows)
            address = f"https://brazoscad.org/files/{year}.zip"
            self.bcad.links[BCAD_PORTAL_URL].append((f"Download {year} Certified Data", address))
            self.bcad.files[address] = self._archive(year).read_bytes()
            if year != 2023:
                self._archive(year).unlink()

    def _import(self) -> ImportOperation:
        self.output = StringIO()
        with (
            self.settings(
                BCAD_DOWNLOAD_DIR=str(self.root / "downloads"),
                BCAD_EXTRACT_DIR=str(self.root / "extracted"),
            ),
            self.bcad.online(),
        ):
            call_command("import_brazos_assessment_history", stdout=self.output)
        return ImportOperation.objects.latest("started_at")

    @staticmethod
    def _loaded() -> dict[int, int]:
        """The number of rows of each year that has any."""
        years = AssessmentHistory.objects.filter(county="brazos").values_list("tax_year", flat=True)
        return dict(Counter(years))

    @staticmethod
    def _available() -> list[int]:
        available = BrazosHistoricalCoverage.objects.filter(
            status=HistoricalCoverageStatus.AVAILABLE
        )
        return sorted(available.values_list("tax_year", flat=True))

    def _fail_in_2025(self) -> ImportOperation:
        def read(entity_info_path: Path) -> Iterator[PacsRecord]:
            if entity_info_path.parent.name == "2025":
                raise RuntimeError("unexpected")
            return iter_pacs_records(entity_info_path)

        with (
            patch(self.READ_RECORDS, side_effect=read),
            self.assertRaisesMessage(RuntimeError, "unexpected"),
        ):
            self._import()
        return ImportOperation.objects.latest("started_at")

    def test_an_error_in_a_later_year_does_not_cost_a_good_year(self):
        operation = self._fail_in_2025()

        self.assertEqual((operation.status, operation.errors), ("failed", ["unexpected"]))
        self.assertEqual(self._loaded(), {2024: 20})
        self.assertEqual(self._available(), [2024])
        self.assertEqual(operation.evidence["rows_by_year"], {"2024": 20})
        self.assertIs(operation.evidence["committed"], True)
        self.assertEqual(
            BrazosHistoricalCoverage.objects.get(tax_year=2023).failure_category,
            "entity_info_truncated",
        )
        self.assertFalse(BrazosHistoricalCoverage.objects.filter(tax_year=2025).exists())

    def test_the_same_command_after_the_error_loads_each_good_year_once(self):
        self._fail_in_2025()

        operation = self._import()

        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(operation.evidence["rows_by_year"], {"2024": 20, "2025": 20})
        self.assertEqual(self._loaded(), {2024: 20, 2025: 20})
        self.assertEqual(self._available(), [2024, 2025])
        accounts = AssessmentHistory.objects.values_list("tax_year", "account_number")
        self.assertEqual(len(set(accounts)), 40)
        self.assertIn(
            "Loaded 40 AssessmentHistory rows for 2 year(s) (2021-2025).", self.output.getvalue()
        )

    def test_a_good_year_is_written_and_let_go_before_the_next_file_is_read(self):
        read_with = []

        def read(entity_info_path: Path) -> Iterator[PacsRecord]:
            in_memory = sum(type(thing) is YearRollup for thing in gc.get_objects())
            read_with.append((entity_info_path.parent.name, self._loaded(), in_memory))
            return iter_pacs_records(entity_info_path)

        gc.collect()  # An earlier test can have left rows that wait for it.
        with patch(self.READ_RECORDS, side_effect=read):
            self._import()

        self.assertEqual(
            read_with, [("2023", {2023: 20}, 0), ("2024", {}, 0), ("2025", {2024: 20}, 0)]
        )


class ClosedOutput(StringIO):
    """Takes ``lines`` prints, and then fails like a pipe whose reader has gone."""

    def __init__(self, lines: int) -> None:
        super().__init__()
        self._left = lines

    def write(self, text: str) -> int:
        if self._left == 0:
            raise BrokenPipeError(32, "Broken pipe")
        self._left -= 1
        return super().write(text)


class FailedPrintTests(HistoryImportSequenceTestCase):
    """A print that fails ends the import, and never makes a good year a refused one."""

    ADDRESS = "https://brazoscad.org/files/2025.zip"

    def setUp(self):
        super().setUp()
        rows = _rows(2025)
        self._stage_archive(2025, [*rows[:19], _with_value(rows[19], "market_value", "BAD")])
        self.bcad = FakeBcad()
        self.bcad.links[BCAD_PORTAL_URL] = [("Download 2025 Certified Data", self.ADDRESS)]
        self.bcad.files[self.ADDRESS] = self._archive(2025).read_bytes()
        for row in rows:
            PropertyAccount.objects.create(prop_id=row[:12], tax_year=2025)

    def _import(self, output: StringIO, *flags: str) -> None:
        with (
            self.settings(
                BCAD_DOWNLOAD_DIR=str(self.root / "downloads"),
                BCAD_EXTRACT_DIR=str(self.root / "extracted"),
            ),
            self.bcad.online(),
        ):
            call_command(
                "import_brazos_assessment_history",
                "--end-year",
                "2025",
                "--years",
                "1",
                *flags,
                stdout=output,
            )

    def _assert_no_print_can_refuse_the_year(self, *flags: str, printed: tuple[str, ...]) -> None:
        complete = ClosedOutput(-1)
        self._import(complete, *flags)
        prints = complete.getvalue()
        for text in printed:
            self.assertIn(text, prints)

        for loaded in (False, True):
            if loaded:
                self._import(StringIO(), *flags)
            taken = 0
            while True:
                if not loaded:
                    AssessmentHistory.objects.all().delete()
                    BrazosHistoricalCoverage.objects.all().delete()
                output = ClosedOutput(taken)
                try:
                    self._import(output, *flags)
                except BrokenPipeError:
                    pass
                else:
                    break
                with self.subTest(loaded=loaded, after=output.getvalue().splitlines()[-1:]):
                    operation = ImportOperation.objects.latest("started_at")
                    self.assertEqual(operation.status, "failed")
                    self.assertEqual(operation.errors, ["[Errno 32] Broken pipe"])
                    self.assertEqual(operation.warnings, [])
                    coverage = BrazosHistoricalCoverage.objects.values_list("tax_year", "status")
                    rows = AssessmentHistory.objects.filter(county="brazos", tax_year=2025)
                    stored = (list(coverage), rows.count())
                    if loaded:
                        self.assertEqual(stored, ([(2025, "available")], 20))
                    else:
                        self.assertIn(stored, [([], 0), ([(2025, "available")], 20)])
                taken += 1
            self.assertGreaterEqual(taken, len(printed))

    def test_while_a_zip_on_disk_is_read(self):
        self._assert_no_print_can_refuse_the_year(
            "--skip-download",
            printed=(
                "Loading Brazos assessment history for [2025]",
                "== 2025 ==",
                "Extracted into",
                "scoped to already-ingested accounts: kept 20",
                "1 malformed numeric values read as empty",
                "sanity check: 19/20",
                "rolled up 20 properties",
                "Loaded 20 AssessmentHistory rows",
                "Cleaned up",
            ),
        )

    def test_while_the_page_and_the_zip_are_downloaded(self):
        self._assert_no_print_can_refuse_the_year(
            "--force", printed=("Scraping BCAD portal", "found 1 certified years", "Downloading")
        )

    def test_while_the_zip_on_disk_is_compared_with_the_page(self):
        self._assert_no_print_can_refuse_the_year(printed=("Archive already on disk",))

    def test_while_7z_extracts_the_zip(self):
        repack_as_deflate64(self._archive(2025))

        self._assert_no_print_can_refuse_the_year(
            "--skip-download", printed=("falling back to 7z", "Extracted into")
        )


class FailedWriteTests(HistoryImportSequenceTestCase):
    """An error while a good year is written is no refusal of its source."""

    def test_it_fails_the_import_and_keeps_the_earlier_rows(self):
        self._stage_archive(2025, _rows(2025))
        self._run_with(2025, 2025)
        self._stage_archive(2025, _rows(2025, count=3))
        for error in (OSError("disk full"), UnicodeError("text"), CommandError("refused")):
            for write in (AssessmentHistory.objects, BrazosHistoricalCoverage.objects):
                method = "bulk_create" if write is AssessmentHistory.objects else "update_or_create"
                with (
                    self.subTest(error=error, method=method),
                    patch.object(type(write), method, side_effect=error),
                    self.assertRaisesMessage(type(error), str(error)),
                ):
                    self._run_with(2025, 2025)

                operation = ImportOperation.objects.latest("started_at")
                self.assertEqual((operation.status, operation.warnings), ("failed", []))
                self.assertNotIn("committed", operation.evidence)
                self.assertNotIn("rows_by_year", operation.evidence)
                self.assertEqual(
                    AssessmentHistory.objects.filter(county="brazos", tax_year=2025).count(), 20
                )
                self.assertEqual(
                    BrazosHistoricalCoverage.objects.get(tax_year=2025).status, "available"
                )

    def test_a_refusal_that_cannot_be_stored_keeps_the_earlier_rows(self):
        self._stage_archive(2025, _rows(2025))
        self._run_with(2025, 2025)
        self._stage_archive(2025, [])

        with (
            patch.object(
                type(BrazosHistoricalCoverage.objects),
                "update_or_create",
                side_effect=OSError("disk full"),
            ),
            self.assertRaisesMessage(OSError, "disk full"),
        ):
            self._run_with(2025, 2025)

        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual((operation.status, operation.warnings), ("failed", []))
        self.assertEqual(
            AssessmentHistory.objects.filter(county="brazos", tax_year=2025).count(), 20
        )
