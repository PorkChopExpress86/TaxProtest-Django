"""A ``fixtures.txt`` that cannot be used stops an import at source validation (#544).

Every test serves HCAD's files and runs the import command. A published home shows whether anything
was loaded.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import CommandError

from counties.common.models import ImportOperation
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.tests.hcad_imports import (
    ACCOUNT,
    AREAS,
    BUILDINGS,
    DefaultImportYearTestCase,
    building_files,
    zipped,
)
from counties.harris.tests.hcad_releases import FIRST, SECOND, RecoveredFilesTestCase

FIXTURES = "fixtures.txt"
FULL_RUN = ("etl_pipeline", "run", "--scope", "full", "--year", "2026")
DRY_RUN = (*FULL_RUN, "--dry-run")

MISSING_COLUMNS = "fixtures.txt: invalid layout; missing required columns"
NO_ROW_MATCHES = "fixtures.txt: no row matches the header layout"

HEADER = "acct\tbld_num\ttype\tunits\n"
#: The header with one more column than any row has.
WIDER_HEADER = "acct\tbld_num\ttype\ttype_dscr\tunits\n"
ROWS = [f"{ACCOUNT}\t1\t{kind}\n" for kind in ("RMB\t3", "RMF\t2", "STY\t1")]
GOOD = HEADER + "".join(ROWS)

UNUSABLE: dict[str, tuple[str, str]] = {
    **{
        f"no {column}": (GOOD.replace(column, "other", 1), MISSING_COLUMNS)
        for column in ("acct", "bld_num", "type", "units")
    },
    "empty file": ("", MISSING_COLUMNS),
    "byte-order mark": ("\ufeff" + GOOD, MISSING_COLUMNS),
    "every row shifted": (WIDER_HEADER + "".join(ROWS), NO_ROW_MATCHES),
    "every row shifted, with blank lines": (
        WIDER_HEADER + "\n" + "\n  \n\t\t\t\t\n".join(ROWS) + "\n",
        NO_ROW_MATCHES,
    ),
}

SHIFTED_ROW = f"{ACCOUNT}\t\t1\tRMF\t2\n"

#: Files that pass, with their stored counts (records, loaded, invalid and skipped) and how their
#: import ends: the checks after the load stop one that takes the rooms from the published home.
USABLE: dict[str, tuple[str, tuple[int, int, int, int], str]] = {
    "every row good": (GOOD, (3, 3, 0, 0), "published"),
    "a shifted row beside good ones": (GOOD + SHIFTED_ROW, (4, 3, 1, 0), "published"),
    "one shifted row beside a good one": (
        HEADER + SHIFTED_ROW + ROWS[0],
        (2, 1, 1, 0),
        "blocked",
    ),
    # The column names of this file can have spaces around them (ADR-0028).
    "spaces in the header": (GOOD.replace("units", " Units "), (3, 3, 0, 0), "published"),
    "a header without rows": (HEADER, (0, 0, 0, 0), "blocked"),
    "a header and blank lines": (f"{HEADER}\n  \n", (2, 0, 1, 1), "blocked"),
    "only rows of another type": (f"{HEADER}{ACCOUNT}\t1\tWH\t1\n", (1, 0, 0, 1), "blocked"),
}


def file_evidence(operation: ImportOperation, schema: str) -> list[dict[str, Any]]:
    files = operation.evidence["validation"]["files"]
    return [file for file in files if file["schema"] == schema]


def counts(file: dict[str, Any]) -> tuple[int, int, int, int]:
    return file["records"], file["loaded"], file["invalid"], file["skipped"]


class UnusableFixturesFileTests(DefaultImportYearTestCase):
    def setUp(self):
        super().setUp()
        self.publish(2026)

    def serve(self, fixtures: str, **others: str) -> None:
        """Serve buildings with another living area than the published one, and this file."""
        files = {**building_files(2026), "building_res.txt": self.changed_building()}
        self.site[self.url(2026, BUILDINGS)] = zipped({**files, FIXTURES: fixtures, **others})

    def changed_building(self) -> str:
        text = building_files(2026)["building_res.txt"]
        return text.replace(str(AREAS[2026]), str(AREAS[2027]))

    def published(self) -> list[tuple[Any, ...]]:
        return [
            *PropertyRecord.objects.values_list("pk", "account_number", "value"),
            *BuildingDetail.objects.values_list("pk", "heat_area", "bedrooms", "condition_code"),
        ]

    def assert_refused(self, command: tuple[str, ...], *errors: str) -> ImportOperation:
        published = self.published()
        with self.assertRaises(CommandError):
            self.call(*command)
        operation = self.last_operation()
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.errors, ["; ".join(errors)])
        validation = operation.evidence["validation"]
        self.assertEqual((validation["valid"], validation["errors"]), (False, list(errors)))
        stages = operation.evidence["result"]["stages"]
        self.assertIn("source_validation", stages)
        self.assertNotIn("load", stages)
        self.assertEqual(self.published(), published)
        return operation

    def test_an_import_and_a_dry_run_stop_before_the_load(self):
        for case, (fixtures, error) in UNUSABLE.items():
            self.serve(fixtures)
            for command in (DRY_RUN, FULL_RUN):
                with self.subTest(case, command=command[-1]):
                    self.assert_refused(command, error)

    def test_a_missing_column_leaves_the_counts_of_the_conditions(self):
        self.serve(UNUSABLE["no units"][0])

        operation = self.assert_refused(DRY_RUN, MISSING_COLUMNS)

        (conditions,) = file_evidence(operation, "structural_elem1")
        self.assertEqual(counts(conditions), (1, 1, 0, 0))
        (fixtures,) = file_evidence(operation, "fixtures")
        self.assertEqual(counts(fixtures), (0, 0, 0, 0))

    def test_of_two_files_each_one_that_cannot_be_used_is_named(self):
        more_than_one = "Real Building Land: more than one fixtures file"
        for case in ("no units", "every row shifted"):
            fixtures, error = UNUSABLE[case]
            with self.subTest(case):
                self.serve(GOOD, **{f"older/{FIXTURES}": fixtures})

                operation = self.assert_refused(DRY_RUN, more_than_one, error)

                self.assertEqual(
                    [file["loaded"] for file in file_evidence(operation, "fixtures")],
                    [3, 0],
                )

    def test_a_file_with_few_or_no_usable_rows_is_not_refused(self):
        for case, (fixtures, expected, end) in USABLE.items():
            for command, status in ((DRY_RUN, "completed"), (FULL_RUN, end)):
                with self.subTest(case, command=command[-1]):
                    self.serve(fixtures)

                    self.call(*command)

                    operation = self.last_operation()
                    self.assertEqual((operation.status, operation.errors), (status, []))
                    self.assertTrue(operation.evidence["validation"]["valid"])
                    self.assertIn("load", operation.evidence["result"]["stages"])
                    (file,) = file_evidence(operation, "fixtures")
                    self.assertEqual(counts(file), expected)

    def test_one_row_with_unreadable_units_fails_for_its_units_alone(self):
        self.serve(f"{HEADER}{ACCOUNT}\t1\tRMB\t$2\n")

        operation = self.assert_refused(DRY_RUN, "fixtures.txt:2: invalid numeric units")

        (file,) = file_evidence(operation, "fixtures")
        self.assertEqual(counts(file), (1, 0, 1, 0))


class RecoveredFixturesFileTests(RecoveredFilesTestCase):
    def test_a_recovery_loads_a_kept_file_that_has_a_shifted_row(self):
        self.post(FIRST)
        members = FIRST.members[BUILDINGS]
        shifted = {**members, FIXTURES: members[FIXTURES] + SHIFTED_ROW.encode()}
        self.site[self.url(FIRST.year, BUILDINGS)] = zipped(shifted)
        first = self.publish_files(*FULL_RUN)
        self.publish_release(SECOND)

        recovery = self.restore_and_apply(first)

        self.assertEqual(self.rows(), FIRST.rows)
        (file,) = file_evidence(recovery, "fixtures")
        self.assertEqual(counts(file), (4, 3, 1, 0))
