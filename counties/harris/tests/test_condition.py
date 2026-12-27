"""The physical condition reaches the published homes, their scores and the comparables CSV (#478).

HCAD puts it in ``structural_elem1.txt``, as a word in the rows of type ``PCR``. Every test imports
small source files.
"""

from __future__ import annotations

import csv
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from django.urls import reverse

from counties.common.models import ImportOperation
from counties.harris.etl_pipeline import HarrisImportResult, source_reading
from counties.harris.etl_pipeline.fixtures_aggregator import FixturesAggregator
from counties.harris.etl_pipeline.source_reading import HcadDataset, read_hcad_source
from counties.harris.models import BuildingDetail
from counties.harris.similarity import CONDITION_RANK, find_similar_properties
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, DataSource
from counties.harris.tests.hcad_imports import (
    AREAS,
    BUILDING_RUN,
    BUILDINGS,
    FOUR_HOMES,
    KEPT,
    VALUES,
    DefaultImportYearTestCase,
    building_files,
    publish_baseline,
    structural_elements,
    zipped,
)
from counties.harris.tests.hcad_releases import (
    FIRST,
    SECOND,
    RecoveredFilesTestCase,
    Release,
)

CONDITION_FILE = "structural_elem1.txt"
CONDITION_MISSING = (
    "No building of this import has a condition. HCAD may have changed where it puts it, or this "
    "import has no structural_elem1.txt: it is read from the PCR rows of that file."
)

#: (account, building number, type, word) of the rows in the source file.
ROWS: tuple[tuple[str, int, str, str], ...] = (
    ("P100", 1, "CDU ", "Poor"),
    ("P100", 1, "PCR ", "Very Good"),
    ("P100", 2, "PCR ", "Unsound"),
    ("P101", 1, "PCR ", "Splendid"),
    ("P102", 1, "CDU ", "Good"),
    ("P103", 1, "PCR ", "Good"),
    ("P103", 1, "PCR ", "Fair"),
)
EXPECTED = {
    ("P100", 1): "Very Good",
    ("P100", 2): "Unsound",
    ("P101", 1): "",  # a word that is not listed
    ("P102", 1): "",  # no PCR row
    ("P103", 1): "",  # two different words
}


def source_files(rows=ROWS) -> dict[str, str]:
    files = building_files(2026, *FOUR_HOMES)
    # The column that the importer once looked for is not read.
    files["building_res.txt"] = "acct\tbld_num\timpr_tp\tcndtn_cd\theat_ar\n" + "".join(
        f"{account}\t{number}\t1001\tAV\t{AREAS[2026]}\n" for account, number in EXPECTED
    )
    files[CONDITION_FILE] = structural_elements(rows)
    return files


class ConditionTestCase(DefaultImportYearTestCase):
    accounts = FOUR_HOMES

    def setUp(self):
        super().setUp()
        publish_baseline(self.accounts, value=VALUES[2026])

    def import_files(self, files: dict[str, str]) -> HarrisImportResult:
        self.post_year(2026)
        self.site[self.url(2026, BUILDINGS)] = zipped(files)
        return self.run_import("full", 2026)

    def import_words(self, *words: str) -> None:
        """Publish the homes with these conditions, one for each home in turn."""
        rows = [
            (account, 1, "PCR", word) for account, word in zip(self.accounts, words, strict=False)
        ]
        files = {**building_files(2026, *self.accounts), CONDITION_FILE: structural_elements(rows)}
        self.assertTrue(self.import_files(files).wrote_data)

    def condition_component(self, other: str = "P101") -> dict[str, Any]:
        (match,) = [
            result
            for result in find_similar_properties("P100", min_score=0.0)
            if result["property"].account_number == other
        ]
        (component,) = [part for part in match["score_breakdown"] if part["name"] == "condition"]
        return component


class ImportedConditionTests(ConditionTestCase):
    def condition_evidence(self) -> list[dict[str, Any]]:
        return [
            file
            for file in self.last_operation().evidence["validation"]["files"]
            if file["schema"] == "structural_elem1"
        ]

    def test_an_import_publishes_the_condition_of_each_building(self):
        result = self.import_files(source_files())

        self.assertTrue(result.wrote_data, result.errors)
        published = {
            (row.account_number, row.building_number): row.condition_code
            for row in BuildingDetail.objects.all()
        }
        self.assertEqual(published, EXPECTED)
        self.assertNotIn(CONDITION_MISSING, result.warnings)
        (evidence,) = self.condition_evidence()
        self.assertEqual(Path(evidence.pop("path")).name, CONDITION_FILE)
        self.assertEqual(
            evidence,
            {
                "schema": "structural_elem1",
                "records": 7,
                "loaded": 4,
                "invalid": 1,
                "skipped": 2,
                "observed_source_years": [],
            },
        )
        # The file is kept and recorded like the others that the import loads.
        self.assertIn(
            CONDITION_FILE,
            [Path(source["path"]).name for source in self.last_operation().candidate.sources],
        )
        # Its rows are not rows of the dataset: 4 homes, 5 buildings and 4 features.
        validated = result.to_dict()["stages"]["source_validation"]["metrics"]
        self.assertEqual(len(validated["files"]), 6)
        self.assertEqual(
            self.run_preview_metrics(),
            {"records_loaded": 13, "records_invalid": 0, "records_skipped": 0},
        )

    def run_preview_metrics(self) -> dict[str, int]:
        operation = self.run_task(scope="full", data_year=2026, skip_load=True)
        metrics = operation.evidence["result"]["stages"]["load"]["metrics"]
        return {
            key: metrics[key] for key in ("records_loaded", "records_invalid", "records_skipped")
        }

    def test_the_python_rows_hold_the_same_condition(self):
        with TemporaryDirectory() as folder:
            for name, text in source_files().items():
                (Path(folder) / name).write_text(text, encoding="latin-1")
            source = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(BUILDINGS)
            (translated,) = read_hcad_source(source, Path(folder)).translated_files(
                HcadDataset.BUILDING
            )
            rows = [row.as_dict() for row in translated.rows({key: 1 for key in self.accounts})]

        self.assertEqual(
            {
                (row["account_number"], row["building_number"]): row["condition_code"]
                for row in rows
            },
            EXPECTED,
        )

    def test_every_ranked_word_is_imported(self):
        words = [
            "Excellent",
            "Very Good",
            "Good",
            "Average",
            "Fair",
            "Poor",
            "Very Poor",
            "Unsound",
        ]
        files = building_files(2026, *self.accounts)
        files["building_res.txt"] = "acct\tbld_num\timpr_tp\theat_ar\n" + "".join(
            f"{account}\t{number}\t1001\t{AREAS[2026]}\n"
            for account in self.accounts
            for number in range(1, len(words) + 1)
        )
        files[CONDITION_FILE] = structural_elements(
            [("P100", number, "PCR", word) for number, word in enumerate(words, start=1)]
        )

        self.import_files(files)

        published = BuildingDetail.objects.filter(account_number="P100").order_by("building_number")
        self.assertEqual([row.condition_code for row in published], words)
        self.assertEqual(
            sorted(CONDITION_RANK, key=CONDITION_RANK.__getitem__, reverse=True),
            [word.upper() for word in words],
        )

    def test_an_unreadable_file_of_conditions_fails_the_import_and_is_named(self):
        load = FixturesAggregator.load_fixtures_file

        def load_a_folder(aggregator, path, conditions=None):
            return load(aggregator, path, conditions and conditions.parent)

        with patch.object(FixturesAggregator, "load_fixtures_file", load_a_folder):
            result = self.import_files(source_files())

        self.assertFalse(result.wrote_data)
        (error,) = [text for text in result.errors if "not loaded" in text]
        self.assertRegex(
            error, r"^Real Building Land: fixtures.txt not loaded: .*Real_building_land"
        )

    def test_an_import_without_any_condition_ends_as_before_with_a_warning(self):
        without_file = source_files()
        del without_file[CONDITION_FILE]
        for case, files in (
            ("no file", without_file),
            ("no PCR row", source_files([("P100", 1, "CDU", "Good")])),
            ("no listed word", source_files([("P100", 1, "PCR", "Splendid")])),
            ("other columns", {**without_file, CONDITION_FILE: "acct\tbld_num\nP100\t1\n"}),
        ):
            with self.subTest(case):
                result = self.import_files(files)

                self.assertTrue(result.success and result.wrote_data, result.errors)
                operation = self.last_operation()
                self.assertEqual((operation.status, operation.errors), ("published", []))
                self.assertEqual(operation.warnings.count(CONDITION_MISSING), 1)
                self.assertEqual(
                    set(BuildingDetail.objects.values_list("condition_code", flat=True)), {""}
                )
                self.assertEqual(len(self.condition_evidence()), 0 if case == "no file" else 1)

    def test_a_second_condition_file_fails_the_import(self):
        files = source_files()
        files[f"older/{CONDITION_FILE}"] = files[CONDITION_FILE]

        result = self.import_files(files)

        self.assertFalse(result.wrote_data)
        self.assertIn("Real Building Land: more than one structural_elem1 file", str(result.errors))

    def test_the_comparables_csv_shows_the_condition(self):
        self.import_words("Good", "Very Good", "Fair", "Average")

        response = self.client.get(reverse("protest_analysis_export", args=["P100"]))

        rows = csv.DictReader(StringIO(response.content.decode()))
        self.assertEqual(
            sorted(row["condition_code"] for row in rows), ["Average", "Fair", "Very Good"]
        )


class ConditionScoreTests(ConditionTestCase):
    def test_homes_are_compared_by_how_far_apart_their_conditions_are(self):
        for words, similarity in (
            (("Very Good", "Very Good"), 1.0),
            (("Very Good", "Good"), 0.72),
            (("Excellent", "Very Good"), 0.72),
            (("Very Poor", "Unsound"), 0.72),
            (("Very Good", "Very Poor"), 0.0),
        ):
            with self.subTest(words):
                self.import_words(*words)

                component = self.condition_component()

                self.assertEqual(
                    (component["available"], component["similarity"]), (True, similarity)
                )

    def test_a_condition_that_is_not_known_is_not_compared(self):
        for words in (("Good", "Splendid"), ("Splendid", "Splendid"), ("Good",)):
            with self.subTest(words):
                self.import_words(*words)

                self.assertFalse(self.condition_component()["available"])

    def test_a_stored_word_that_is_not_ranked_is_not_compared(self):
        self.import_words("Good", "Good")
        for words in (("Good", "Goodish"), ("Goodish", "Goodish"), ("B", "B"), ("A", "B")):
            with self.subTest(words):
                for account, word in zip(self.accounts, words, strict=False):
                    BuildingDetail.objects.filter(account_number=account).update(
                        condition_code=word
                    )

                self.assertFalse(self.condition_component()["available"])


class RecoveredConditionTests(RecoveredFilesTestCase):
    """A recovery loads the condition, also from the files of an import that did not read it."""

    def condition(self) -> str:
        return BuildingDetail.objects.get().condition_code

    def recorded_files(self, operation: ImportOperation) -> list[str]:
        return [
            Path(source["path"]).name
            for source in operation.candidate.sources
            if source["source_id"] == BUILDINGS and "source_operation_id" not in source
        ]

    def publish_as_before(self, release: Release) -> ImportOperation:
        """Publish a release as an import did that neither extracted nor read the condition."""
        extract_patterns = DataSource.extract_patterns.fget
        datasets = {
            member: dataset
            for member, dataset in source_reading._MEMBER_DATASETS.items()
            if dataset is not HcadDataset.CONDITION
        }
        with (
            patch.object(source_reading, "_MEMBER_DATASETS", datasets),
            patch.object(
                DataSource,
                "extract_patterns",
                property(
                    lambda source: [
                        pattern for pattern in extract_patterns(source) if pattern != CONDITION_FILE
                    ]
                ),
            ),
        ):
            operation = self.publish_release(release)
        self.assertEqual(self.condition(), "")
        folder = self.copies(operation)[1] / "Real_building_land"
        self.assertFalse((folder / CONDITION_FILE).exists())
        self.assertNotIn(CONDITION_FILE, self.recorded_files(operation))
        return operation

    def test_a_recovery_loads_the_condition_again(self):
        first = self.publish_release(FIRST)
        self.publish_release(SECOND)

        recovery = self.restore_and_apply(first)

        self.assertEqual((self.rows(), self.condition()), (FIRST.rows, FIRST.condition))
        self.assertIn(CONDITION_FILE, self.recorded_files(recovery))

    def test_a_recovery_takes_the_condition_from_a_zip_kept_before_it_was_read(self):
        first = self.publish_as_before(FIRST)
        self.publish_release(SECOND)

        recovery = self.restore_and_apply(first)

        self.assertEqual((self.rows(), self.condition()), (FIRST.rows, FIRST.condition))
        self.assertIn(CONDITION_FILE, self.recorded_files(recovery))
        self.assertNotIn(CONDITION_MISSING, recovery.warnings)
        # Only what the import reads is taken from the zip.
        folder = self.copies(recovery)[1] / "Real_building_land"
        self.assertEqual(
            {path.name for path in folder.iterdir()}, set(self.recorded_files(recovery)[1:])
        )

    def test_a_recovery_of_files_without_the_condition_still_loads_them(self):
        first = self.publish_as_before(FIRST)
        # Extracted files alone, as an operator can place them: no zip holds the condition.
        candidate = first.candidate
        candidate.sources = [
            source
            for source in candidate.sources
            if Path(source["path"]).name != "Real_building_land.zip"
        ]
        candidate.save(update_fields=["sources"])

        recovery = self.restore_and_apply(first)

        self.assertEqual((self.rows(), self.condition()), (FIRST.rows, ""))
        self.assertEqual(recovery.warnings.count(CONDITION_MISSING), 1)

    def test_an_import_after_one_that_did_not_read_the_condition(self):
        self.publish_as_before(FIRST)

        extracted_before = self.publish_files("import_building_data", "--skip-download")

        self.assertEqual((self.rows(), self.condition()), (FIRST.rows, ""))
        self.assertEqual(extracted_before.warnings.count(CONDITION_MISSING), 1)

        # The zip has not changed since, but it is extracted again.
        extracted_again = self.publish_files(*BUILDING_RUN, KEPT)

        self.assertEqual((self.rows(), self.condition()), (FIRST.rows, FIRST.condition))
        self.assertNotIn(CONDITION_MISSING, extracted_again.warnings)
