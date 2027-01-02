"""Each year of ``import_assessment_history`` loads, or fails, on its own (#727).

A failed year keeps its rows and does not stop the others, and the command still fails. An error
that says nothing about one year's files ends the import, and the years before it stay loaded.
"""

from __future__ import annotations

import io
import shutil
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError
from django.db import DatabaseError, Error, connection

from counties.common.import_writers import FencedWriter
from counties.common.models import CountyWriter, ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.common.tests.lost_session import end_session
from counties.harris.assessment_history import (
    AssessmentHistoryImporter,
    SourceYearError,
    iter_dict_rows,
)
from counties.harris.etl_pipeline.extract import ExtractManager
from counties.harris.tests.hcad_imports import DefaultImportYearTestCase, zipped
from counties.harris.tests.test_assessment_history_sources import (
    HEARING,
    HEARING_MEMBER,
    REAL_ACCOUNT,
    REAL_MEMBER,
)
from counties.harris.tests.test_assessment_history_years import (
    HcadSiteTestCase,
    certified,
    heard,
    real_accounts,
)

COMMAND = "counties.harris.management.commands.import_assessment_history"


class YearByYearTestCase(HcadSiteTestCase):
    def store_rows(self, *years: int) -> None:
        """Store ten rows for each year, far more than the files of a test hold for a year."""
        for year in years:
            AssessmentHistory.objects.bulk_create(
                AssessmentHistory(
                    county="harris", account_number=f"STORED{n}", tax_year=year, assessed_value=1
                )
                for n in range(10)
            )

    def assert_stored_rows_stay(self, year: int) -> None:
        self.assertEqual(self.values(year), {f"STORED{n}": Decimal(1) for n in range(10)})

    def import_and_fail(
        self, *flags: str, start: int, end: int, error: type[BaseException] = CommandError
    ) -> str:
        with self.assertRaises(error) as failed:
            self.download_and_import(*flags, start=start, end=end)
        self.assertEqual(self.operation.status, "failed")
        return str(failed.exception)


class FailedYearTests(YearByYearTestCase):
    """2023 fails, and has ten stored rows that no file of these tests could replace."""

    OTHERS = (2022, 2024, 2025, 2026)

    def setUp(self):
        super().setUp()
        self.post_hearings(2022, 2023, 2024, 2025, 2026)
        self.post_real_accounts(*self.OTHERS)
        self.store_rows(2023)

    def answer(self, posted: bytes | int) -> None:
        self.site[self.url(2023, REAL_ACCOUNT)] = posted

    def unreachable(self) -> str:
        self.answer(503)
        return "Failed to download Real Account Owner for 2023"

    def not_posted(self) -> str:
        self.answer(404)
        return "Failed to download Real Account Owner for 2023"

    def damaged_zip(self) -> str:
        self.answer(b"not a zip")
        return "Failed to extract Real Account Owner for 2023"

    def zip_without_the_file(self) -> str:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as contents:
            contents.writestr("readme.txt", "no accounts")
        self.answer(archive.getvalue())
        return "Missing real account file for 2023"

    def rows_of_another_year(self) -> str:
        self.post(2023, REAL_ACCOUNT, real_accounts(2027))
        return "real_acct.txt for 2023 has no rows for 2023, only for 2027"

    def far_fewer_rows(self) -> str:
        self.post(2023, REAL_ACCOUNT, real_accounts(2023))
        return "refusing to replace 10 live rows with 3 staged rows"

    def renamed_column(self) -> str:
        self.post(2023, REAL_ACCOUNT, "account\tyr\tassessed_val\nACCT1\t2023\t1\n")
        return "real_acct.txt: missing required column(s) acct"

    def text_that_is_no_table(self) -> str:
        self.post(2023, REAL_ACCOUNT, f"acct\tyr\tassessed_val\n{'9' * 200_000}\n")
        return "field larger than field limit"

    def post_bad_row(self, account: str, value: str, cap_account: str = "N") -> None:
        row = f"{account}\t2023\t{value}\t{cap_account}\n"
        self.post(2023, REAL_ACCOUNT, f"acct\tyr\tassessed_val\tCap_acct\nGOOD\t2023\t1\tN\n{row}")

    def account_listed_twice(self) -> str:
        self.post_bad_row("GOOD", "1")
        return "duplicate key value violates unique constraint"

    def account_that_is_too_long(self) -> str:
        self.post_bad_row("9" * 30, "1")
        return "value too long for type character varying"

    def value_that_is_too_large(self) -> str:
        self.post_bad_row("ODD", "9" * 17)
        return "numeric field overflow"

    def value_that_is_no_number(self) -> str:
        self.post_bad_row("ODD", "NaN")
        return "the value NaN is not an amount"

    def hearing_value_that_is_no_number(self) -> str:
        self.post_real_accounts(2023)
        columns = "acct\tTax_Year\tFinal_Appraised_Value\tFinal_Market_Value"
        self.post(2023, HEARING, f"{columns}\nACCT1\t2023\t1\tNaN\n")
        return "the value NaN is not an amount"

    def market_value_that_is_no_number(self) -> str:
        """ACCT1 has hearing values, which the import compares with this one."""
        self.post(2023, REAL_ACCOUNT, "acct\tyr\tassessed_val\ttot_mkt_val\nACCT1\t2023\t1\tNaN\n")
        return "the value NaN is not an amount"

    def account_with_a_nul(self) -> str:
        self.post_bad_row("O\0DD", "1")
        return "real_acct.txt for 2023 holds a NUL character"

    def cap_account_with_a_nul(self) -> str:
        self.post_bad_row("ODD", "1", "\0")
        return "real_acct.txt for 2023 holds a NUL character"

    def test_the_other_years_load_and_the_command_names_the_failed_one(self):
        for fail in (
            self.unreachable,
            self.not_posted,
            self.damaged_zip,
            self.zip_without_the_file,
            self.rows_of_another_year,
            self.far_fewer_rows,
            self.renamed_column,
            self.text_that_is_no_table,
            self.account_listed_twice,
            self.account_that_is_too_long,
            self.value_that_is_too_large,
            self.value_that_is_no_number,
            self.market_value_that_is_no_number,
            self.hearing_value_that_is_no_number,
            self.account_with_a_nul,
            self.cap_account_with_a_nul,
        ):
            with self.subTest(fail.__name__):
                self.use_new_roots()
                self.store_rows(2023)
                self.post_hearings(2023)
                reason = fail()

                message = self.import_and_fail(start=2022, end=2026)

                self.assert_stored_rows_stay(2023)
                for year in self.OTHERS:
                    self.assertEqual(self.values(year), heard(year))
                self.assertIn("assessment history of 2023 was not loaded", message)
                self.assertIn("Loaded: 2022, 2024, 2025, 2026.", message)
                self.assertIn(
                    f"\n2023: {reason}", message.replace("Harris AssessmentHistory 2023: ", "")
                )
                self.assertIn(f"2023 failed: {message.partition('2023: ')[2]}", self.output)
                self.assertEqual(self.operation.errors, [message])

    def test_the_failed_operation_says_what_it_loaded(self):
        self.rows_of_another_year()

        self.import_and_fail(start=2022, end=2026)

        evidence = self.operation.evidence
        self.assertEqual(evidence["rows_by_tax_year"], {str(year): 3 for year in self.OTHERS})
        self.assertEqual((evidence["records_loaded"], evidence["years_processed"]), (12, 4))
        self.assertIs(evidence["committed"], True)
        # Only of the years that loaded: the file of 2023 held rows of 2027 alone.
        self.assertEqual(evidence["observed_source_years"], list(self.OTHERS))
        self.assertEqual(evidence["target_years"], [2022, 2023, 2024, 2025, 2026])

    def test_a_loaded_year_is_stored_before_the_next_one_is_downloaded(self):
        """A killed import stores nothing more, so the operation must already say what is live."""
        stored = []

        def look(url: str) -> None:
            if url == self.url(2025, REAL_ACCOUNT):
                stored.append(ImportOperation.objects.latest("started_at").evidence)

        self.during_request = look
        self.unreachable()
        self.import_and_fail(start=2022, end=2026)

        self.assertEqual([e["rows_by_tax_year"] for e in stored], [{"2022": 3, "2024": 3}])

    def test_a_lost_hearing_file_is_stored_however_the_import_ends(self):
        """Before the year's rows are, so that an import that is killed then has said it too."""
        lost = "years_with_lost_hearing_file"
        replace_year = AssessmentHistoryImporter.replace_year
        seen = {}

        def look(importer, year, folder):
            seen[year] = ImportOperation.objects.latest("started_at").evidence.get(lost)
            if year == 2026 and error is KeyboardInterrupt:
                raise KeyboardInterrupt
            return replace_year(importer, year, folder)

        for error in (CommandError, KeyboardInterrupt):
            with (
                self.subTest(error.__name__),
                patch.object(AssessmentHistoryImporter, "replace_year", look),
            ):
                self.use_new_roots()
                self.unreachable()
                self.site[self.url(2024, HEARING)] = 503
                self.site[self.url(2025, HEARING)] = b"not a zip"

                self.import_and_fail(start=2022, end=2026, error=error)

                self.assertEqual((seen[2024], seen[2025]), ([2024], [2024, 2025]))
                self.assertEqual(self.operation.evidence[lost], [2024, 2025])

    def test_every_failed_year_is_named_and_a_skipped_one_is_not(self):
        self.unreachable()
        self.site[self.url(2025, REAL_ACCOUNT)] = b"not a zip"
        self.store_rows(2024)
        self.site[self.url(2024, HEARING)] = 503

        message = self.import_and_fail(start=2022, end=2027)

        self.assertIn("The assessment history of 2023, 2025 was not loaded", message)
        self.assertIn("Loaded: 2022, 2026.", message)
        self.assertEqual(
            [line.partition(":")[0] for line in message.splitlines()[1:]], ["2023", "2025"]
        )
        self.assert_stored_rows_stay(2024)
        for skipped in (
            "skipped 2024 and left its stored rows as they were",
            "Real Account Owner for 2027 is not posted yet; skipped 2027",
        ):
            self.assertIn(skipped, str(self.operation.warnings))

    def test_when_every_year_fails_nothing_is_recorded_as_loaded(self):
        self.unreachable()
        self.site[self.url(2024, REAL_ACCOUNT)] = 503

        message = self.import_and_fail(start=2023, end=2024)

        self.assertIn("of 2023, 2024 was not loaded", message)
        self.assertIn("No year was loaded.", message)
        self.assertNotIn("committed", self.operation.evidence)
        self.assertNotIn("rows_by_tax_year", self.operation.evidence)
        self.assertEqual(self.loaded_years(), {2023})

    def test_the_failed_year_can_be_loaded_again_alone(self):
        self.damaged_zip()
        self.import_and_fail(start=2022, end=2026)
        failed = self.operation
        AssessmentHistory.objects.filter(tax_year=2023, account_number__gt="STORED3").delete()
        self.post_real_accounts(2023)

        operation = self.download_and_import(start=2023, end=2023)

        self.assertEqual(operation.status, "completed")
        for year in (2023, *self.OTHERS):
            self.assertEqual(self.values(year), heard(year))
        # The files of a failed import are not reused, although some of its years loaded.
        self.assertNotIn(str(failed.pk), str(operation.evidence.get("reused_from")))

    def test_the_history_check_runs_once_for_the_years_that_loaded(self):
        self.rows_of_another_year()
        for mismatch, warnings in (("They differ.", ["They differ."]), (None, [])):
            with (
                self.subTest(mismatch=mismatch),
                patch(f"{COMMAND}.check_imported_history", return_value=mismatch) as check,
            ):
                self.import_and_fail(start=2022, end=2026)

                check.assert_called_once()
                self.assertEqual(list(check.call_args.args[0]), list(self.OTHERS))
                self.assertEqual(self.operation.warnings, warnings)


class EndedImportTests(YearByYearTestCase):
    """What is no fault of one year's files ends the import, whatever years are left."""

    def setUp(self):
        super().setUp()
        self.post_real_accounts(2022, 2024, 2025, 2026)
        self.store_rows(2023, 2025, 2026)
        self.post(2025, REAL_ACCOUNT, real_accounts(2025) + "".join(f"MORE{n}\n" for n in range(9)))

    def assert_ended_at_2025(self, error: type[BaseException]) -> None:
        """2022 and 2024 are loaded, 2023 failed, and 2025 was being loaded."""
        message = self.import_and_fail(start=2022, end=2026, error=error)

        for year in (2022, 2024):
            self.assertEqual(self.values(year), certified(year))
        for year in (2023, 2025, 2026):
            self.assert_stored_rows_stay(year)
        self.assertEqual(self.operation.evidence["rows_by_tax_year"], {"2022": 2, "2024": 2})
        self.assertEqual(self.operation.evidence["years_processed"], 2)
        self.assertEqual(
            self.operation.errors[0], "2023: Failed to download Real Account Owner for 2023"
        )
        self.assertEqual(len(self.operation.errors), 2)
        self.assertIn(message or error.__name__, self.operation.errors[1])
        self.assertNotIn(self.url(2026, REAL_ACCOUNT), self.requested)
        working = self.extract_root / ".imports" / str(self.operation.pk)
        self.assertFalse(working.exists())

    def test_an_interruption_or_a_failed_write_leaves_the_earlier_years_complete(self):
        for error in (KeyboardInterrupt(), DatabaseError("The write failed")):
            with self.subTest(type(error).__name__):

                def fail_2025(execute, sql, params, many, context, error=error):
                    if sql.startswith('INSERT INTO "data_assessmenthistory"') and "2025" in str(
                        params
                    ):
                        raise error
                    return execute(sql, params, many, context)

                self.use_new_roots()
                self.store_rows(2023, 2025, 2026)
                self.requested.clear()
                with connection.execute_wrapper(fail_2025):
                    self.assert_ended_at_2025(type(error))

    def test_a_disk_that_cannot_be_read_ends_the_import(self):
        def read(path: Path, required):
            if "2025" in path.parts:
                raise OSError("Input/output error")
            return iter_dict_rows(path, required)

        with patch("counties.harris.assessment_history.iter_dict_rows", read):
            self.assert_ended_at_2025(OSError)

    def test_an_import_that_lost_the_county_writer_ends(self):
        def recover_the_writer(url: str) -> None:
            if url == self.url(2025, REAL_ACCOUNT):
                CountyWriter.objects.update(operation=None, backend_pid=None)

        self.during_request = recover_the_writer
        self.assert_ended_at_2025(FencedWriter)

    def test_files_that_cannot_be_removed_end_the_import(self):
        remove = shutil.rmtree

        def refuse_2024(path, *args, **kwargs):
            if Path(path).name == "2024":
                raise PermissionError("in use")
            remove(path, *args, **kwargs)

        with patch(f"{COMMAND}.shutil.rmtree", refuse_2024):
            self.assert_ended_at_2025(PermissionError)

    def test_an_interruption_after_the_last_year_still_names_the_failed_one(self):
        with patch(f"{COMMAND}.check_imported_history", side_effect=KeyboardInterrupt):
            self.import_and_fail(start=2022, end=2024, error=KeyboardInterrupt)

        self.assertEqual(
            self.operation.errors,
            [
                "2023: Failed to download Real Account Owner for 2023",
                "Interrupted (KeyboardInterrupt)",
            ],
        )
        self.assertEqual(self.operation.evidence["rows_by_tax_year"], {"2022": 2, "2024": 2})


class UnpackedFilesTests(YearByYearTestCase):
    def setUp(self):
        super().setUp()
        self.post_real_accounts(2022, 2024, 2026)
        self.post_hearings(2022, 2023, 2024, 2025, 2026)
        # 2023 fails after its files were unpacked, and 2024 is skipped after it. 2025 fails as its
        # real-account file is unpacked, when its hearing file already was.
        self.post(2023, REAL_ACCOUNT, real_accounts(2022))
        self.site[self.url(2024, HEARING)] = b"not a zip"
        self.store_rows(2024)
        self.site[self.url(2025, REAL_ACCOUNT)] = b"not a zip"

    def folder(self, root: Path) -> Path:
        return root / ".imports" / str(self.operation.pk)

    @staticmethod
    def files(folder: Path, kind: str) -> set[str]:
        return {path.relative_to(folder).as_posix() for path in folder.rglob(f"*.{kind}")}

    def test_they_are_gone_before_the_next_year_is_unpacked_and_the_zips_stay(self):
        found: list[set[str]] = []
        unpack = ExtractManager.extract_batch

        def unpack_and_look(manager, sources):
            found.append({path.name for path in self.extract_root.rglob("*") if path.is_file()})
            return unpack(manager, sources)

        with patch.object(ExtractManager, "extract_batch", unpack_and_look):
            self.import_and_fail(start=2022, end=2026)

        self.assertEqual(found, [set()] * 5)
        self.assertEqual(self.loaded_years(), {2022, 2024, 2026})
        self.assertFalse(self.folder(self.extract_root).exists())
        self.assertEqual(len(self.files(self.folder(self.download_root), "zip")), 10)

    def test_those_of_a_single_failed_year_are_removed_too(self):
        self.import_and_fail(start=2023, end=2023, error=SourceYearError)

        self.assertFalse(self.folder(self.extract_root).exists())

    def test_the_option_keeps_them_but_for_a_failed_extraction(self):
        self.import_and_fail("--keep-extracted", start=2022, end=2026)

        self.assertEqual(
            self.files(self.folder(self.extract_root), "txt"),
            {
                f"{year}/{folder}/{member}"
                for year, folder, member in (
                    (2022, "Real_acct_owner", REAL_MEMBER),
                    (2022, "Hearing_files", HEARING_MEMBER),
                    (2023, "Real_acct_owner", REAL_MEMBER),
                    (2023, "Hearing_files", HEARING_MEMBER),
                    (2024, "Real_acct_owner", REAL_MEMBER),
                    (2025, "Hearing_files", HEARING_MEMBER),
                    (2026, "Real_acct_owner", REAL_MEMBER),
                    (2026, "Hearing_files", HEARING_MEMBER),
                )
            },
        )

    def test_files_that_an_earlier_import_unpacked_are_not_removed(self):
        for year, text in ((2022, real_accounts(2022)), (2023, real_accounts(2022))):
            placed = self.extract_root / str(year) / "Real_acct_owner" / REAL_MEMBER
            placed.parent.mkdir(parents=True)
            placed.write_text(text, encoding="utf-8")
        shutil.rmtree(self.download_root)
        self.download_root.mkdir()

        with self.assertRaises(CommandError):
            self.run_import("--skip-extract", start=2022, end=2023)

        self.assertEqual(self.loaded_years(), {2022, 2024})
        self.assertEqual(
            self.files(self.folder(self.extract_root), "txt"),
            {f"{year}/Real_acct_owner/{REAL_MEMBER}" for year in (2022, 2023)},
        )


class LostSessionTests(DefaultImportYearTestCase):
    """With real commits: a session that ends takes only the year that was loading with it."""

    def test_a_lost_session_ends_the_import_and_keeps_the_years_before(self):
        years = (2024, 2025, 2026)
        for year in years:
            self.site[self.url(year, REAL_ACCOUNT)] = zipped({REAL_MEMBER: real_accounts(year)})
            AssessmentHistory.objects.create(
                county="harris", account_number="STORED", tax_year=year, assessed_value=1
            )

        def lose_session(url: str) -> None:
            if url == self.url(2025, REAL_ACCOUNT):
                end_session()

        self.during_request = lose_session

        with self.assertRaises((Error, FencedWriter)):
            self.call("import_assessment_history", "--start-year=2024", "--end-year=2026")

        rows = AssessmentHistory.objects.order_by("tax_year", "account_number")
        self.assertEqual(
            list(rows.values_list("tax_year", "account_number")),
            [(2024, "ACCT1"), (2024, "ACCT2"), (2025, "STORED"), (2026, "STORED")],
        )
        operation = self.last_operation()
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.evidence["rows_by_tax_year"], {"2024": 2})
        self.assertNotIn(self.url(2026, REAL_ACCOUNT), self.requested)
