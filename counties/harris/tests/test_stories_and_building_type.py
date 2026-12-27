"""Story heights and building types reach the published homes and their scores (#472).

HCAD puts the story height in ``fixtures.txt``, type ``STY``, and the building type in
``building_res.txt``, column ``impr_tp``. Every test imports small source files.
"""

from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from counties.harris.etl_pipeline import (
    HarrisFailurePolicy,
    HarrisImportRequest,
    HarrisImportResult,
    HarrisImportStatus,
    run_harris_import,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.source_reading import HcadDataset, read_hcad_source
from counties.harris.models import BuildingDetail
from counties.harris.similarity import find_similar_properties
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG
from counties.harris.tests.hcad_imports import (
    AREAS,
    BUILDINGS,
    FOUR_HOMES,
    VALUES,
    DefaultImportYearTestCase,
    building_files,
    publish_baseline,
    zipped,
)

STORIES_MISSING = (
    "No building of this import has stories. HCAD may have changed where it puts them: "
    "they are read from the STY rows of fixtures.txt."
)
TYPE_MISSING = (
    "No building of this import has a building type. HCAD may have changed where it puts it: "
    "it is read from the impr_tp column of building_res.txt."
)

#: (account, building number, building type) of every building in the source file.
BUILDING_ROWS = (
    ("P100", 1, "1001"),
    ("P100", 2, "1008"),
    ("P101", 1, "1002"),
    ("P102", 1, "1001"),
    ("P103", 1, "1007"),
)
STORY_ROWS = (
    ("P100", 1, "1.50"),
    ("P100", 2, "1.00"),
    ("P101", 1, "0.00"),
    ("P103", 1, "1.00"),
    ("P103", 1, "2.00"),
)
EXPECTED = {
    ("P100", 1): ("1001", Decimal("1.50")),
    ("P100", 2): ("1008", Decimal("1.00")),
    ("P101", 1): ("1002", None),  # HCAD's 0 is no story height
    ("P102", 1): ("1001", None),  # no row
    ("P103", 1): ("1007", None),  # two different values
}


def source_files(
    *, buildings=BUILDING_ROWS, stories=STORY_ROWS, type_column: str = "impr_tp"
) -> dict[str, str]:
    files = building_files(2026, *FOUR_HOMES)
    files["building_res.txt"] = f"acct\tbld_num\t{type_column}\theat_ar\n" + "".join(
        f"{account}\t{number}\t{kind}\t{AREAS[2026]}\n" for account, number, kind in buildings
    )
    rooms = "".join(f"{account}\t1\tRMB\t3\n{account}\t1\tRMF\t2\n" for account in FOUR_HOMES)
    files["fixtures.txt"] = f"acct\tbld_num\ttype\tunits\n{rooms}" + "".join(
        f"{account}\t{number}\tSTY\t{height}\n" for account, number, height in stories
    )
    return files


class StoriesAndBuildingTypeTests(DefaultImportYearTestCase):
    accounts = FOUR_HOMES

    def import_files(self, files: dict[str, str], scope: str = "full") -> HarrisImportResult:
        self.post_year(2026)
        self.site[self.url(2026, BUILDINGS)] = zipped(files)
        return self.run_import(scope, 2026)

    def test_an_import_publishes_each_buildings_stories_and_type(self):
        publish_baseline(self.accounts, value=VALUES[2026])

        result = self.import_files(source_files())

        self.assertTrue(result.wrote_data, result.errors)
        published = {
            (row.account_number, row.building_number): (row.building_type, row.stories)
            for row in BuildingDetail.objects.all()
        }
        self.assertEqual(published, EXPECTED)
        (fixtures,) = [
            file
            for file in self.last_operation().evidence["validation"]["files"]
            if file["schema"] == "fixtures"
        ]
        # The STY rows count as loaded, not as skipped: eight room rows and five of these.
        self.assertEqual((fixtures["loaded"], fixtures["skipped"]), (13, 0))
        self.assertEqual(self.field_warnings(result), [])

    def test_the_python_rows_hold_the_same_stories_and_type(self):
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
                (row["account_number"], row["building_number"]): (
                    row["building_type"],
                    row["stories"],
                )
                for row in rows
            },
            EXPECTED,
        )

    def test_identical_homes_score_higher_once_stories_and_type_are_known(self):
        publish_baseline(self.accounts, value=VALUES[2026])
        buildings = [(account, 1, "1001") for account in self.accounts]
        stories = [(account, 1, "2.00") for account in self.accounts]

        self.import_files(source_files(buildings=buildings, stories=(), type_column="other"))
        without = self.best_match()
        self.import_files(source_files(buildings=buildings, stories=stories))
        known = self.best_match()

        components = {part["name"]: part for part in known["score_breakdown"]}
        self.assertEqual(components["stories"]["similarity"], 1.0)
        self.assertEqual(components["building_character"]["similarity"], 1.0)
        self.assertGreater(known["similarity_score"], without["similarity_score"])

    def best_match(self) -> dict:
        return find_similar_properties("P100", max_results=5, min_score=0.0)[0]

    def test_an_import_warns_of_a_field_that_no_building_has(self):
        publish_baseline(self.accounts, value=VALUES[2026])
        for case, files, expected in (
            ("no STY row", source_files(stories=()), [STORIES_MISSING]),
            ("no impr_tp column", source_files(type_column="imprv_type"), [TYPE_MISSING]),
        ):
            with self.subTest(case):
                result = self.import_files(files)

                self.assertTrue(result.wrote_data, result.errors)
                self.assertEqual(self.field_warnings(result), expected)
                self.assertEqual(
                    [text for text in self.last_operation().warnings if text in expected], expected
                )

    def test_an_import_that_loads_no_buildings_does_not_warn_of_their_fields(self):
        publish_baseline(self.accounts, value=VALUES[2026])

        result = self.import_files(source_files(), scope="gis-only")

        self.assertTrue(result.success, result.errors)
        self.assertEqual(self.field_warnings(result), [])

    def test_an_import_whose_buildings_fail_to_load_does_not_blame_the_fields(self):
        publish_baseline(self.accounts, value=VALUES[2026])
        self.post_year(2026)
        self.site[self.url(2026, BUILDINGS)] = zipped(
            source_files(buildings=[("UNKNOWN", 1, "1001")])
        )
        for scope in ("full", "building-only"):
            with self.subTest(scope), self.serving():
                result = run_harris_import(
                    HarrisImportRequest(
                        plan=HarrisImportPlan.from_legacy_scope(scope),
                        data_year=2026,
                        failure_policy=HarrisFailurePolicy.BEST_EFFORT,
                    )
                )

                self.assertEqual(result.status, HarrisImportStatus.PARTIAL)
                self.assertIn("no loadable rows", str(result.errors))
                self.assertEqual(self.field_warnings(result), [])

    def field_warnings(self, result: HarrisImportResult) -> list[str]:
        return [text for text in result.warnings if text.startswith("No building of this import")]
