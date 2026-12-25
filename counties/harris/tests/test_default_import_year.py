"""Which source year a Harris import uses when it is given none (#335).

Cases run the real entry points against a fake HCAD site with the clock at January 2027. Unless
a class says that nothing is published, 2026 was published first through a real full import.
Values and living areas differ between years, so a published row names the year of the file it
came from.
"""

from __future__ import annotations

import io
import os
import tempfile
import zipfile
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import geopandas as gpd
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils.functional import cached_property
from shapely.geometry import Point

from counties.common.candidate_lifecycle import recover
from counties.common.import_recovery import ReplayRejected, replay_binding
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.etl_pipeline import (
    HarrisImportPlan,
    HarrisImportRequest,
    HarrisImportResult,
    run_harris_import,
)
from counties.harris.etl_pipeline.completeness import CompletenessReport
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings
from counties.harris.etl_pipeline.tests.test_import_publication import publish_baseline
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.readiness import published_year
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tasks_new import (
    download_and_import_building_data,
    download_and_import_gis_data,
    run_etl_pipeline,
)
from counties.harris.tests.test_assessment_history_years import HcadSite

ACCOUNT = "P100"
#: The fewest homes with which a report is available for any of them.
FOUR_HOMES = (ACCOUNT, "P101", "P102", "P103")
OWNERS = HcadSourceId.REAL_ACCOUNT_OWNER
BUILDINGS = HcadSourceId.REAL_BUILDING_LAND
PARCELS = HcadSourceId.GIS_PARCELS
UNDATED_PARCELS = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(PARCELS).fallback_url

#: The account's market value and living area in each year's files.
VALUES = {2025: 240000, 2026: 250000, 2027: 260000}
AREAS = {2025: 1700, 2026: 1800, 2027: 1900}


class January2027(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2027, 1, 12, 2, tzinfo=tz)


def zipped(members: dict[str, str | bytes]) -> bytes:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as contents:
        for name, content in members.items():
            contents.writestr(name, content)
    return archive.getvalue()


def owners_row(year: int, account: str = ACCOUNT) -> str:
    return f"{account}\t{year}\tA1\t{VALUES[year]}\n"


def owners_text(year: int, account: str = ACCOUNT, *others: str) -> str:
    rows = "".join(owners_row(year, key) for key in (account, *others))
    return f"acct\tyr\tstate_class\ttot_appr_val\n{rows}"


def owners_zip(year: int, *accounts: str) -> bytes:
    return zipped({"real_acct.txt": owners_text(year, *accounts)})


def building_files(year: int, account: str = ACCOUNT, *others: str) -> dict[str, str]:
    accounts = (account, *others)
    return {
        "building_res.txt": "acct\tbld_num\theat_ar\n"
        + "".join(f"{key}\t1\t{AREAS[year]}\n" for key in accounts),
        "fixtures.txt": "acct\tbld_num\ttype\tunits\n"
        + "".join(f"{key}\t1\tRMB\t3\n{key}\t1\tRMF\t2\n" for key in accounts),
        "extra_features.txt": "acct\tbld_num\tcd\n"
        + "".join(f"{key}\t1\tGAR\n" for key in accounts),
    }


def buildings_zip(year: int, *accounts: str) -> bytes:
    return zipped(building_files(year, *accounts))


def parcels_zip(account: str = ACCOUNT, *others: str) -> bytes:
    accounts = (account, *others)
    with tempfile.TemporaryDirectory() as folder:
        gpd.GeoDataFrame(
            {"ACCT": accounts},
            geometry=[Point(3100000 + place, 13800000) for place in range(len(accounts))],
            crs="EPSG:2278",
        ).to_file(Path(folder) / "ParcelsCity.shp")
        return zipped({path.name: path.read_bytes() for path in sorted(Path(folder).iterdir())})


def other_parcels_zip() -> bytes:
    """The same layer in a zip of its own: a byte-identical zip would be the downloaded file."""
    archive = io.BytesIO(parcels_zip())
    with zipfile.ZipFile(archive, "a") as contents:
        contents.comment = b"another release"
    return archive.getvalue()


class DefaultImportYearTestCase(HcadSite, TransactionTestCase):
    #: The homes that are published first and that HCAD's files list.
    accounts: tuple[str, ...] = (ACCOUNT,)

    def setUp(self):
        super().setUp()
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.enterContext(override_settings(**_runtime_settings(root.name)))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("ETL_DATA_YEAR", None)
        # The small source files hold none of the optional facts that completeness counts.
        self.enterContext(
            patch(
                "counties.harris.etl_pipeline.orchestrator.check_harris_completeness",
                return_value=CompletenessReport(lines=(), failures=()),
            )
        )
        self.addCleanup(self.drop_candidate_schemas)

    def drop_candidate_schemas(self) -> None:
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.filter(county="harris"):
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')

    def post_year(self, year: int) -> None:
        """Serve every file HCAD posts for ``year``, and the undated parcels."""
        self.site[self.url(year, OWNERS)] = owners_zip(year, *self.accounts)
        self.site[self.url(year, BUILDINGS)] = buildings_zip(year, *self.accounts)
        self.site[self.url(year, PARCELS)] = parcels_zip(*self.accounts)
        self.site[UNDATED_PARCELS] = parcels_zip(*self.accounts)

    def place(self, name: str, content: bytes) -> None:
        """Put a zip in the download folder by hand."""
        folder = self.root / "downloads"
        folder.mkdir(exist_ok=True)
        (folder / name).write_bytes(content)

    def run_import(self, scope: str, year: int | None = None) -> HarrisImportResult:
        with self.serving():
            return run_harris_import(
                HarrisImportRequest(plan=HarrisImportPlan.from_legacy_scope(scope), data_year=year)
            )

    def publish(self, year: int) -> None:
        """Publish ``year`` through a full import that names it."""
        publish_baseline(self.accounts, value=VALUES[year])
        self.post_year(year)
        self.assertTrue(self.run_import("full", year).wrote_data)
        self.requested.clear()

    def enter_january(self) -> None:
        for module in (
            "counties.harris.etl_pipeline.orchestrator",
            "counties.harris.management.commands.etl_pipeline",
        ):
            self.enterContext(patch(f"{module}.datetime", January2027))

    def run_task(self, task=run_etl_pipeline, **kwargs) -> ImportOperation:
        with self.serving(), patch.object(task, "update_state"):
            task.run(**kwargs)
        return self.last_operation()

    def call(self, *arguments: str) -> list[str]:
        """Run a management command, keep its output lines and return them."""
        output = StringIO()
        try:
            with self.serving():
                call_command(*arguments, stdout=output)
        finally:
            self.lines = output.getvalue().splitlines()
        return self.lines

    @cached_property
    def operator(self):
        return get_user_model().objects.create_superuser("operator", password="test")

    def recover(self, operation: ImportOperation) -> ImportOperation:
        candidate = ImportCandidate.objects.get(operation=operation)
        return recover(
            candidate, user=self.operator, reason="Restore", binding=replay_binding(candidate)
        )

    def last_operation(self) -> ImportOperation:
        operation = ImportOperation.objects.first()
        assert operation is not None
        return operation

    def assert_published(self, operation: ImportOperation, *, year: int, area: int) -> None:
        self.assertEqual((operation.status, operation.requested_year), ("published", year))
        self.assertEqual(operation.candidate.request["data_year"], year)
        self.assertEqual(BuildingDetail.objects.get().heat_area, area)
        self.assertEqual(PropertyRecord.objects.get().value, VALUES[2026])

    def assert_fails_without_advice(self, *errors: str) -> None:
        operation = self.last_operation()
        self.assertEqual(operation.status, "failed")
        for error in errors:
            self.assertIn(error, str(operation.errors))
        self.assertNotIn("This import is for", str(operation.errors))


class PublishedYearByDefaultTests(DefaultImportYearTestCase):
    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()

    def test_the_scheduled_building_import_loads_the_published_years_file(self):
        operation = self.run_task(scope="building-only", strict=True)

        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assertEqual(set(self.requested), {self.url(2026, BUILDINGS)})

    def test_every_other_building_entry_point_loads_the_published_years_file(self):
        with self.subTest("admin button"):
            operation = self.run_task(download_and_import_building_data)
            self.assert_published(operation, year=2026, area=AREAS[2026])

        for command in (
            ("import_building_data",),
            ("import_building_data", "--skip-download"),
            ("import_building_data", "--with-gis"),
            ("import_all_data", "--skip-property"),
            ("etl_pipeline", "run", "--scope", "building-only"),
        ):
            with self.subTest(command):
                self.call(*command)

                self.assert_published(self.last_operation(), year=2026, area=AREAS[2026])
        self.assertIn("Starting ETL pipeline (year=2026,", self.lines[0])

    def test_a_dry_run_checks_the_published_years_file(self):
        lines = self.call("etl_pipeline", "run", "--scope", "building-only", "--dry-run")

        operation = self.last_operation()
        self.assertEqual((operation.status, operation.requested_year), ("completed", 2026))
        self.assertIn("(year=2026,", lines[0])

    def test_a_bad_year_ends_the_command_before_anything_runs(self):
        before = ImportOperation.objects.count()

        with self.assertRaisesMessage(CommandError, "must be 2000 or later"):
            self.call("etl_pipeline", "run", "--year", "1999")
        with (
            patch.dict(os.environ, {"ETL_DATA_YEAR": "soon"}),
            self.assertRaisesMessage(CommandError, "Invalid Harris import data year: soon"),
        ):
            self.call("etl_pipeline", "run")

        self.assertEqual((ImportOperation.objects.count(), self.requested), (before, []))

    def test_a_building_file_posted_early_is_not_loaded_beside_the_published_values(self):
        self.site[self.url(2027, BUILDINGS)] = buildings_zip(2027)

        operation = self.run_task(scope="building-only", strict=True)

        self.assert_published(operation, year=2026, area=AREAS[2026])

    def test_a_leftover_environment_year_does_not_move_a_building_import(self):
        self.site[self.url(2027, BUILDINGS)] = buildings_zip(2027)
        os.environ["ETL_DATA_YEAR"] = "2027"

        operation = self.run_task(scope="building-only", strict=True)

        self.assert_published(operation, year=2026, area=AREAS[2026])

    def test_a_given_year_wins_and_leaves_the_published_source_year(self):
        self.site[self.url(2027, BUILDINGS)] = buildings_zip(2027)

        self.call("etl_pipeline", "run", "--scope", "building-only", "--year", "2027")

        self.assert_published(self.last_operation(), year=2027, area=AREAS[2027])
        self.assertEqual(published_year(), 2026)

    def gis_file(self, operation: ImportOperation) -> dict:
        (file,) = operation.evidence["validation"]["files"]
        self.assertEqual(file["schema"], "gis")
        return file

    def test_a_gis_import_loads_the_published_years_dated_parcels(self):
        for task, options in (
            (run_etl_pipeline, {"scope": "gis-only", "strict": True}),
            (download_and_import_gis_data, {}),
        ):
            with self.subTest(task.name):
                operation = self.run_task(task, **options)

                self.assert_published(operation, year=2026, area=AREAS[2026])
                self.assertEqual(
                    operation.evidence["acquired_sources"]["Parcels.zip"]["source_url"],
                    "https://download.hcad.org/data/GIS/Parcels_2026_Oct.zip",
                )
                self.assertNotIn("source_year_unconfirmed", self.gis_file(operation))

    def test_a_gis_import_still_falls_back_to_the_undated_parcels(self):
        del self.site[self.url(2026, PARCELS)]

        operation = self.run_task(scope="gis-only", strict=True)

        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assertEqual(
            operation.evidence["acquired_sources"]["Parcels.zip"]["source_url"], UNDATED_PARCELS
        )
        self.assertIs(self.gis_file(operation)["source_year_unconfirmed"], True)

    def test_a_january_gis_import_can_be_recovered(self):
        first = self.run_task(scope="gis-only", strict=True)
        self.run_task(scope="gis-only", strict=True)

        recovery = self.recover(first)

        self.assertEqual((recovery.status, recovery.errors), ("prepared", []))
        self.assertEqual(recovery.candidate.state, "prepared")


class SkippedParcelsTests(DefaultImportYearTestCase):
    """``import_all_data --skip-gis`` would leave every home without coordinates (#360).

    It is refused before anything runs, and says how to import instead.
    """

    accounts = FOUR_HOMES
    REFUSAL = (
        "Nothing was imported: --skip-gis would leave every home without coordinates, comparables "
        "and protest reports, because loading property values replaces every property row. Run the "
        "import without --skip-gis. If the parcels on disk are missing or of another year, leave "
        "out --skip-download and --skip-extract too. To load only buildings beside the published "
        "property values, add --skip-property."
    )

    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()

    def homes(self) -> list[dict]:
        return list(PropertyRecord.objects.order_by("account_number").values())

    def records(self) -> tuple[int, int]:
        return ImportOperation.objects.count(), ImportCandidate.objects.count()

    def assert_refused(self, *options: str) -> None:
        homes, records = self.homes(), self.records()
        self.requested.clear()

        with self.assertRaises(CommandError) as raised:
            self.call("import_all_data", "--skip-gis", *options)

        self.assertEqual(str(raised.exception), self.REFUSAL)
        self.assertEqual(self.records(), records)
        self.assertEqual(self.requested, [])
        self.assertEqual(self.homes(), homes)
        self.assertNotIn(None, [home["longitude"] for home in homes])

    def assert_loaded(self, year: int) -> None:
        """All files of ``year`` are published, so every home has coordinates."""
        operation = self.last_operation()
        self.assertEqual((operation.status, operation.requested_year), ("published", year))
        homes = self.homes()
        self.assertEqual(
            {home["account_number"]: home["value"] for home in homes},
            dict.fromkeys(self.accounts, VALUES[year]),
        )
        self.assertNotIn(None, [home["longitude"] for home in homes])
        self.assertEqual(self.areas(), {AREAS[year]})

    def areas(self) -> set[int]:
        return set(BuildingDetail.objects.values_list("heat_area", flat=True))

    def test_loading_property_values_without_the_parcels_is_refused(self):
        self.post_year(2027)
        for environment in ({"ETL_DATA_YEAR": "2026"}, {}):
            for options in (
                (),
                ("--skip-download",),
                ("--skip-extract",),
                ("--skip-download", "--skip-extract"),
                ("--skip-contract-validation",),
            ):
                with (
                    self.subTest(environment, options=options),
                    patch.dict(os.environ, environment),
                ):
                    self.assert_refused(*options)

    def test_leaving_the_option_out_as_advised_publishes_the_coordinates(self):
        for options in (
            (),
            ("--skip-download",),
            ("--skip-extract",),
            ("--skip-download", "--skip-extract"),
        ):
            with self.subTest(options), patch.dict(os.environ, {"ETL_DATA_YEAR": "2026"}):
                self.call("import_all_data", *options)

                self.assert_loaded(2026)

        self.post_year(2027)
        self.call("import_all_data")

        self.assert_loaded(2027)

    def test_files_of_the_next_year_placed_beside_the_kept_parcels(self):
        self.place("Real_acct_owner.zip", owners_zip(2027, *self.accounts))
        self.place("Real_building_land.zip", buildings_zip(2027, *self.accounts))
        self.assert_refused("--skip-download")
        homes = self.homes()

        with self.assertRaises(CommandError):
            self.call("import_all_data", "--skip-download")

        self.assertIn(
            "GIS Parcels: acquired source year 2026 differs from requested 2027",
            str(self.last_operation().errors),
        )
        self.assertEqual(self.homes(), homes)

        self.post_year(2027)
        self.call("import_all_data")

        self.assert_loaded(2027)

    def test_loading_only_buildings_as_advised_keeps_the_values_and_the_coordinates(self):
        self.site[self.url(2026, BUILDINGS)] = buildings_zip(2025, *self.accounts)
        homes = self.homes()

        self.call("import_all_data", "--skip-property", "--skip-gis")

        operation = self.last_operation()
        self.assertEqual((operation.status, operation.requested_year), ("published", 2026))
        self.assertEqual(self.areas(), {AREAS[2025]})
        self.assertEqual(self.homes(), homes)
        self.assertNotIn(None, [home["longitude"] for home in homes])
        self.assertEqual(set(self.requested), {self.url(2026, BUILDINGS)})


class NoPublishedYearTests(DefaultImportYearTestCase):
    """Without a published source year, a building import asks for the year a full one would."""

    def assert_default_years(self) -> None:
        self.assertIsNone(published_year())
        for environment, year in (({}, 2027), ({"ETL_DATA_YEAR": "2025"}, 2025)):
            with self.subTest(year=year), patch.dict(os.environ, environment):
                self.requested.clear()

                self.run_import("building-only")

                self.assertEqual(self.last_operation().requested_year, year)
                self.assertEqual(self.requested[0], self.url(year, BUILDINGS))

    def test_nothing_is_published(self):
        self.enter_january()

        self.assert_default_years()

    def test_the_published_values_have_no_recorded_year(self):
        publish_baseline()
        source = self.root / "real_acct.txt"
        source.write_text(owners_text(2026, account="P200"))
        with patch.dict(os.environ, {"ETL_DATA_YEAR": "2026"}):
            self.call("load_hcad_real_acct", str(source), "--no-truncate")
        self.assertTrue(ImportCandidate.objects.filter(state="published").exists())
        self.enter_january()

        self.assert_default_years()


class EarlierYearsFilesTests(DefaultImportYearTestCase):
    """A full import that finds only an earlier year's files says what to do."""

    BOTH = (
        "This import is for 2027, but these files are for 2026: Real Account Owner, Real Building "
        "Land. HCAD may not have posted 2027 yet. To load 2026, name the year: --year 2026, or "
        "ETL_DATA_YEAR=2026 for a command without that option."
    )

    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()

    def assert_refused(self, first_error: str, *, todays_error: str) -> ImportOperation:
        operation = self.last_operation()
        self.assertEqual((operation.status, operation.requested_year), ("failed", 2027))
        self.assertEqual(operation.errors[0], first_error)
        self.assertIn(todays_error, operation.errors[1])
        self.assertNotIn(first_error, operation.evidence["validation"]["errors"])
        self.assertEqual(published_year(), 2026)
        self.assertEqual(PropertyRecord.objects.get().value, VALUES[2026])
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2026])
        return operation

    def test_a_full_command_names_the_files_and_the_way_to_load_them(self):
        for command in (
            ("import_all_data",),
            ("etl_pipeline", "run"),
            ("etl_pipeline", "run", "--dry-run"),
        ):
            with self.subTest(command):
                with self.assertRaises(CommandError):
                    self.call(*command)

                self.assert_refused(
                    self.BOTH,
                    todays_error="Real Account Owner: acquired source year 2026 differs from "
                    "requested 2027",
                )
                errors = self.lines.index("Errors:")
                self.assertEqual(self.lines[errors + 1], f"  - {self.BOTH}")

    def test_the_task_raises_with_the_advice(self):
        with self.assertRaisesMessage(RuntimeError, self.BOTH):
            self.run_task()

        self.assert_refused(self.BOTH, todays_error="acquired source year 2026")

    def test_only_the_file_that_is_missing_is_named(self):
        self.site[self.url(2027, OWNERS)] = owners_zip(2027)

        with self.assertRaises(CommandError):
            self.call("import_all_data")

        self.assert_refused(
            self.BOTH.replace("Real Account Owner, ", ""),
            todays_error="Real Building Land: acquired source year 2026",
        )

    def test_a_given_year_gets_the_advice_too(self):
        self.run_import("property-only", 2027)

        self.assert_refused(
            self.BOTH.replace(", Real Building Land", ""), todays_error="acquired source year 2026"
        )

    def test_a_kept_parcels_file_is_named_when_nothing_is_downloaded(self):
        with self.assertRaises(CommandError):
            self.call("import_all_data", "--skip-download")

        self.assert_refused(
            self.BOTH.replace("Building Land.", "Building Land, GIS Parcels."),
            todays_error="GIS Parcels: acquired source year 2026",
        )

    def test_a_placed_building_zip_has_no_known_year(self):
        self.place("Real_building_land.zip", buildings_zip(2027))

        with self.assertRaises(CommandError):
            self.call("import_all_data", "--skip-download")

        self.assert_refused(
            self.BOTH.replace("Real Building Land", "GIS Parcels"),
            todays_error="Real Account Owner: acquired source year 2026",
        )

    def test_naming_the_year_as_advised_publishes_it(self):
        with patch.dict(os.environ, {"ETL_DATA_YEAR": "2026"}):
            self.call("import_all_data")
        self.assert_published(self.last_operation(), year=2026, area=AREAS[2026])

        self.call("etl_pipeline", "run", "--year", "2026")
        self.assert_published(self.last_operation(), year=2026, area=AREAS[2026])

    def test_files_older_than_the_published_values_get_no_advice(self):
        self.site.clear()
        self.post_year(2025)

        self.run_import("full", 2026)

        self.assert_fails_without_advice("acquired source year 2025 differs from requested 2026")

    def test_a_building_import_of_a_given_year_gets_no_advice(self):
        self.run_import("building-only", 2027)

        self.assert_fails_without_advice("Real Building Land: acquired source year 2026")

    def test_a_recovery_that_fails_on_the_year_gets_no_advice(self):
        self.site[self.url(2027, BUILDINGS)] = buildings_zip(2027)
        self.run_import("building-only", 2027)
        first = self.last_operation()
        self.run_import("building-only", 2026)
        # Each file is checked against the year it was imported as, so record another one.
        candidate = ImportCandidate.objects.get(operation=first)
        for record in candidate.sources:
            if record["source_id"] == OWNERS:
                record["requested_year"] = 2027
        candidate.save(update_fields=["sources"])

        with self.assertRaisesMessage(ReplayRejected, "Real Account Owner: acquired source year"):
            self.recover(first)

        self.assert_fails_without_advice("acquired source year 2026 differs from requested 2027")


class FilesOfTwoYearsTests(DefaultImportYearTestCase):
    """A property import refused over files on disk of two years says to download them.

    Each case then does that for 2026, and in the class below for 2027.
    """

    DOWNLOAD_THEM = (
        " The files on disk are of more than one year, so for either year run an import that "
        "downloads them, without --skip-download or --skip-extract."
    )

    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()

    def published(self) -> tuple[int | None, int | None, float | None]:
        """The published source year, and the published value and living area."""
        return (
            published_year(),
            PropertyRecord.objects.get().value,
            BuildingDetail.objects.get().heat_area,
        )

    def assert_refused(self, *command: str, files: str, ending: str = DOWNLOAD_THEM) -> None:
        """The command loads nothing and shows its whole advice, with ``files`` as those of 2026."""
        before = self.published()

        with self.assertRaises(CommandError) as raised:
            self.call(*command)

        operation = self.last_operation()
        advice = EarlierYearsFilesTests.BOTH.replace(
            "Real Account Owner, Real Building Land", files
        )
        self.assertEqual((operation.status, operation.requested_year), ("failed", 2027))
        self.assertEqual(operation.errors[0], advice + ending)
        self.assertIn(advice + ending, "\n".join([*self.lines, str(raised.exception)]))
        self.assertTrue(operation.evidence["validation"]["errors"])
        self.assertNotIn("This import is for", str(operation.evidence["validation"]))
        self.assertEqual(self.published(), before)

    def follow_the_advice(self) -> None:
        with patch.dict(os.environ, {"ETL_DATA_YEAR": "2026"}):
            self.call("import_all_data")
        self.assert_loaded(2026)

    def assert_loaded(self, year: int) -> None:
        operation = self.last_operation()
        self.assertEqual((operation.status, operation.requested_year), ("published", year))
        self.assertEqual(self.published(), (year, VALUES[year], AREAS[year]))

    def dry_run_the_next_years_property_file(self) -> None:
        self.post_year(2027)
        self.call("etl_pipeline", "run", "--scope", "property-only", "--dry-run")
        self.assertEqual(self.last_operation().status, "completed")

    def test_placed_property_and_building_zips(self):
        self.place("Real_acct_owner.zip", owners_zip(2027))
        self.place("Real_building_land.zip", buildings_zip(2027))

        for command in (
            ("import_all_data",),
            ("etl_pipeline", "run"),
            ("etl_pipeline", "run", "--dry-run"),
            ("etl_pipeline", "run", "--prepare-only"),
        ):
            with self.subTest(command):
                self.assert_refused(*command, "--skip-download", files="GIS Parcels")
        with self.assertRaisesMessage(RuntimeError, self.DOWNLOAD_THEM):
            self.run_task(skip_download=True)

        # HCAD has posted neither file of 2027 yet.
        self.assert_refused(
            "import_all_data", files="Real Account Owner, Real Building Land", ending=""
        )
        self.follow_the_advice()

    def test_placed_property_and_parcels_zips(self):
        self.place("Real_acct_owner.zip", owners_zip(2027))
        self.place("Parcels.zip", other_parcels_zip())

        self.assert_refused("import_all_data", "--skip-download", files="Real Building Land")
        self.follow_the_advice()

    def test_a_placed_property_zip(self):
        self.place("Real_acct_owner.zip", owners_zip(2027))

        self.assert_refused(
            "import_all_data", "--skip-download", files="Real Building Land, GIS Parcels"
        )
        self.follow_the_advice()

    def test_a_placed_property_zip_with_rows_of_two_years(self):
        for one, other in ((2025, 2026), (2026, 2027)):
            with self.subTest(years=(one, other)):
                rows = owners_text(one) + owners_row(other, account="P200")
                self.place("Real_acct_owner.zip", zipped({"real_acct.txt": rows}))

                self.assert_refused(
                    "import_all_data", "--skip-download", files="Real Building Land, GIS Parcels"
                )
        self.follow_the_advice()

    def test_a_building_file_that_another_import_downloaded(self):
        self.post_year(2027)
        self.call("etl_pipeline", "run", "--scope", "building-only", "--year", "2027")
        self.assertEqual(self.published(), (2026, VALUES[2026], AREAS[2027]))

        self.assert_refused(
            "import_all_data", "--skip-download", files="Real Account Owner, GIS Parcels"
        )
        self.follow_the_advice()

    def test_parcels_that_another_import_downloaded(self):
        self.post_year(2027)
        self.call("etl_pipeline", "run", "--scope", "gis-only", "--year", "2027")
        self.assertEqual(self.last_operation().status, "published")

        self.assert_refused(
            "import_all_data", "--skip-download", files="Real Account Owner, Real Building Land"
        )
        self.follow_the_advice()

    def test_a_property_file_that_a_dry_run_downloaded(self):
        self.dry_run_the_next_years_property_file()

        self.assert_refused(
            "etl_pipeline", "run", "--skip-download", files="Real Building Land, GIS Parcels"
        )
        self.follow_the_advice()

    def test_an_extracted_property_file(self):
        self.site[self.url(2027, OWNERS)] = owners_zip(2027)
        self.place("Real_acct_owner.zip", self.site[self.url(2027, OWNERS)])
        self.call("etl_pipeline", "extract")

        self.assert_refused("import_all_data", "--skip-extract", files="Real Building Land")
        self.assert_refused(
            "import_all_data",
            "--skip-download",
            "--skip-extract",
            files="Real Building Land, GIS Parcels",
        )
        self.follow_the_advice()

    def test_a_property_file_loaded_beside_a_kept_zip(self):
        source = self.root / "real_acct.txt"
        source.write_text(owners_text(2026))
        load = ("load_hcad_real_acct", str(source))
        self.assert_refused(*load, files="Real Account Owner", ending="")

        self.dry_run_the_next_years_property_file()

        self.assert_refused(*load, files="Real Account Owner")
        self.follow_the_advice()


class FilesOfTwoYearsNextYearTests(FilesOfTwoYearsTests):
    """The same cases, with the advice followed for 2027 once HCAD has posted it."""

    def follow_the_advice(self) -> None:
        self.post_year(2027)
        self.call("import_all_data")
        self.assert_loaded(2027)


class NothingPublishedAdviceTests(DefaultImportYearTestCase):
    """With nothing published, the files alone decide the advice.

    A file that no import downloaded has no acquired year, so only its rows can date it.
    """

    OWNERS_ONLY = EarlierYearsFilesTests.BOTH.replace(", Real Building Land", "")

    def setUp(self):
        super().setUp()
        self.enter_january()

    def test_placed_zips_on_an_empty_database(self):
        downloads = self.root / "downloads"
        downloads.mkdir()
        (downloads / "Real_acct_owner.zip").write_bytes(owners_zip(2026))
        (downloads / "Real_building_land.zip").write_bytes(buildings_zip(2026))
        (downloads / "Parcels.zip").write_bytes(parcels_zip())

        with self.assertRaises(CommandError):
            self.call("import_all_data", "--skip-download")

        operation = self.last_operation()
        self.assertEqual(operation.errors[0], self.OWNERS_ONLY)
        self.assertIn("source year 2026 differs from requested 2027", operation.errors[1])

        with patch.dict(os.environ, {"ETL_DATA_YEAR": "2026"}):
            self.call("import_all_data", "--skip-download")
        self.assertEqual(self.last_operation().status, "awaiting_review")

    def test_a_property_file_loaded_by_itself(self):
        source = self.root / "real_acct.txt"
        source.write_text(owners_text(2026))

        with self.assertRaisesMessage(
            CommandError, f"Property source import failed: {self.OWNERS_ONLY}; real_acct.txt:2:"
        ):
            self.call("load_hcad_real_acct", str(source))

    def test_files_of_two_earlier_years_get_no_advice(self):
        self.post_year(2026)
        self.site[self.url(2026, OWNERS)] = owners_zip(2025)

        self.run_import("full")

        self.assert_fails_without_advice(
            "source year 2025 differs from requested 2027",
            "Real Building Land: acquired source year 2026",
        )
