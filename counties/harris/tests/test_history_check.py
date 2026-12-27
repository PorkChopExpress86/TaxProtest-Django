"""Operators learn when the published Harris values and the year's history do not match (#319).

Read through what an operator sees: the stored Import operation, the admin import list and the
commands' output. Publications run the real import on small source files. The warnings are
written out here as literals from the ticket.
"""

from __future__ import annotations

import logging
import re
import tempfile
import zipfile
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from html import unescape
from io import StringIO
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils.html import strip_tags

from counties.common.candidate_lifecycle import recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.harris.etl_pipeline import HarrisImportRequest, HarrisImportResult, run_harris_import
from counties.harris.etl_pipeline.completeness import CompletenessFailure, CompletenessReport
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings, extracted
from counties.harris.etl_pipeline.tests.test_import_publication import harris_request
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.source_catalog import HcadSourceId
from counties.harris.tests.hcad_imports import UNRECORDED_2026, HcadSite, zipped
from counties.harris.tests.test_readiness import publish_year

#: The published values of every home the source files hold, unless a test says otherwise.
MARKET, CAPPED = "300000", "250000"
LOAD_HISTORY = "python manage.py import_assessment_history --start-year 2026 --end-year 2026"
PUBLISH_NEWER = (
    "Loading the history again will not fix this. Publish newer property values: "
    "python manage.py etl_pipeline run --year 2026, which publishes at once when the "
    "candidate qualifies."
)


def home_keys(count: int) -> list[str]:
    return [f"P{100 + number}" for number in range(count)]


def add_history(
    keys: Sequence[str],
    *,
    market: str | None = MARKET,
    capped: str | None = CAPPED,
    year: int = 2026,
    loaded: datetime | None = None,
) -> None:
    AssessmentHistory.objects.bulk_create(
        AssessmentHistory(
            county="harris",
            account_number=key,
            tax_year=year,
            assessed_value=market,
            appraised_value=capped,
        )
        for key in keys
    )
    if loaded is not None:
        AssessmentHistory.objects.filter(tax_year=year).update(created_at=loaded)


def properties_loaded() -> str:
    """The date the published property rows were loaded, as a warning prints it."""
    created = PropertyRecord.objects.order_by("-created_at").values_list("created_at", flat=True)
    return created[0].date().isoformat()


def failing_comparison(failure: Exception | None):
    """Make the check's query raise ``failure``, or fail in the database when it is ``None``."""

    def execute(run, sql, params, many, context):
        if "IS DISTINCT FROM" not in sql:
            return run(sql, params, many, context)
        if failure is not None:
            raise failure
        return run("SELECT 1 / 0", None, many, context)

    return execute


def end_session(pid: int) -> None:
    """End another database session, from one of this thread's own."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s, 10000)", [pid])
    finally:
        connection.close()


#: How a check can fail, and what is stored about it.
FAILURES = (
    (RuntimeError("Check broke"), "Check broke"),
    (None, "division by zero"),
)


class HistoryCheckTestCase(TransactionTestCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(self.settings(**_runtime_settings(self.root)))
        self.operator = get_user_model().objects.create_superuser("operator", password="test")
        self.client.force_login(self.operator)

    def tearDown(self):
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.all():
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')
        super().tearDown()

    def write_sources(
        self, homes: int = 4, *, market: str = MARKET, prepare: bool = False
    ) -> HarrisImportRequest:
        """Write full 2026 sources for ``homes`` homes and return a request for them."""
        import geopandas as gpd
        from shapely.geometry import Point

        keys = home_keys(homes)
        request = harris_request(self.root, prepare=prepare)
        owners = extracted(self.root, HcadSourceId.REAL_ACCOUNT_OWNER)
        buildings = extracted(self.root, HcadSourceId.REAL_BUILDING_LAND)
        for path, header, rows in (
            (
                owners / "real_acct.txt",
                "acct\tyr\tstate_class\ttot_appr_val\tassessed_val",
                [f"{key}\t2026\tA1\t{CAPPED}\t{market}" for key in keys],
            ),
            (
                buildings / "building_res.txt",
                "acct\tbld_num\timpr_tp\theat_ar",
                [f"{key}\t1\t1001\t1800" for key in keys],
            ),
            (
                buildings / "fixtures.txt",
                "acct\tbld_num\ttype\tunits",
                [
                    f"{key}\t1\t{fixture}"
                    for key in keys
                    for fixture in ("RMB\t3", "RMF\t2", "STY\t1")
                ],
            ),
            (
                buildings / "extra_features.txt",
                "acct\tbld_num\tcd",
                [f"{key}\t1\tGAR" for key in keys],
            ),
            (
                buildings / "structural_elem1.txt",
                "acct\tbld_num\ttype\tcategory_dscr",
                [f"{key}\t1\tPCR\tAverage" for key in keys],
            ),
        ):
            path.write_text("\n".join([header, *rows]) + "\n")
        gpd.GeoDataFrame(
            {"ACCT": keys},
            geometry=[Point(3100000 + number, 13800000) for number in range(homes)],
            crs="EPSG:2278",
        ).to_file(extracted(self.root, HcadSourceId.GIS_PARCELS) / "parcels.shp")
        return request

    def publish_baseline(self, homes: int = 4) -> None:
        """The same homes, published before without a recorded source year."""
        for key in home_keys(homes):
            prop = PropertyRecord.objects.create(
                account_number=key,
                address="Old address",
                is_residential=True,
                is_data_ready=True,
                latitude=Decimal("29.7"),
                longitude=Decimal("-95.4"),
                assessed_value=1,
                value=1,
            )
            BuildingDetail.objects.create(
                property=prop,
                account_number=key,
                building_number=1,
                bedrooms=3,
                bathrooms=2,
                heat_area=1800,
            )

    def apply_in_admin(self, candidate_id) -> ImportOperation:
        """Apply a candidate as an operator does, and return the apply's own operation."""
        response = self.client.post(
            reverse("admin:data_importcandidate_apply", args=[candidate_id]),
            {"reason": "Apply reviewed candidate"},
        )
        self.assertEqual(response.status_code, 302)
        operation = ImportOperation.objects.filter(intent="apply").first()
        assert operation is not None
        return operation

    @staticmethod
    def operation(result: HarrisImportResult) -> ImportOperation:
        return ImportOperation.objects.get(pk=result.operation_id)

    def one_more_warning(self, operation: ImportOperation) -> str:
        """The one warning stored after those of the source files, whose year is unrecorded."""
        *first, last = operation.warnings
        self.assertEqual(first, UNRECORDED_2026)
        return last


class AutomaticPublicationTests(HistoryCheckTestCase):
    def test_a_history_loaded_first_is_reported_with_the_command_that_loads_it_again(self):
        self.publish_baseline()
        add_history(home_keys(4), market="280000", loaded=datetime(2026, 7, 4, tzinfo=UTC))

        operation = self.operation(run_harris_import(self.write_sources()))

        self.assertEqual(operation.status, "published")
        self.assertEqual(
            operation.warnings,
            [
                *UNRECORDED_2026,
                "The 2026 assessment history does not match the published property values for "
                "4 of 4 searchable homes (100.00%). The history was loaded first, on 2026-07-04; "
                f"the property values on {properties_loaded()}. Load the history again: "
                f"{LOAD_HISTORY}",
            ],
        )

    def test_a_year_without_history_is_reported_with_the_command_that_loads_it(self):
        self.publish_baseline()
        add_history(home_keys(4), year=2025)
        AssessmentHistory.objects.create(county="brazos", account_number="P100", tax_year=2026)

        operation = self.operation(run_harris_import(self.write_sources()))

        self.assertEqual(operation.status, "published")
        self.assertEqual(
            operation.warnings,
            [
                *UNRECORDED_2026,
                "No 2026 assessment history is loaded, so 4 of 4 searchable homes (100.00%) do "
                f"not match the published property values. Load it: {LOAD_HISTORY}",
            ],
        )

    def test_history_for_other_accounts_alone_is_not_called_missing(self):
        """The rows are there but match no home, so loading them again is not "Load it"."""
        self.publish_baseline()
        add_history(["ELSEWHERE"], loaded=datetime(2026, 7, 4, tzinfo=UTC))

        warning = self.one_more_warning(self.operation(run_harris_import(self.write_sources())))

        self.assertIn("4 of 4 searchable homes (100.00%). The history was loaded first", warning)

    def test_matching_values_give_no_history_warning(self):
        self.publish_baseline()
        add_history(home_keys(4))

        operation = self.operation(run_harris_import(self.write_sources()))

        self.assertEqual((operation.status, operation.warnings), ("published", UNRECORDED_2026))

        newer = self.write_sources(market="280000")
        self.one_more_warning(self.operation(run_harris_import(newer)))

    def test_one_percent_of_homes_is_allowed_and_one_home_more_is_reported(self):
        keys = home_keys(100)
        self.publish_baseline(100)
        add_history(keys[1:])
        add_history(keys[:1], market="280000")

        at_limit = self.operation(run_harris_import(self.write_sources(100)))

        self.assertEqual(PropertyRecord.objects.queryable().count(), 100)
        self.assertEqual((at_limit.status, at_limit.warnings), ("published", UNRECORDED_2026))

        AssessmentHistory.objects.filter(account_number=keys[1]).update(appraised_value=240000)
        over_limit = self.operation(run_harris_import(self.write_sources(100)))

        warning = self.one_more_warning(over_limit)
        self.assertIn("for 2 of 100 searchable homes (2.00%).", warning)

    def test_a_publication_that_loads_no_property_values_is_not_checked(self):
        self.publish_baseline()
        add_history(home_keys(4))
        request = self.write_sources()
        self.assertEqual(self.operation(run_harris_import(request)).warnings, UNRECORDED_2026)
        AssessmentHistory.objects.update(assessed_value=1)

        for scope in ("building-only", "gis-only", "building-and-gis"):
            with self.subTest(scope):
                plan = HarrisImportPlan.from_legacy_scope(scope)
                operation = self.operation(run_harris_import(replace(request, plan=plan)))

                self.assertEqual(operation.status, "published")
                self.assertNotIn("assessment history", " ".join(operation.warnings))

        # The same publication with property values does say it.
        self.one_more_warning(self.operation(run_harris_import(request)))


class AdminApplyTests(HistoryCheckTestCase):
    def test_property_values_loaded_before_the_history_are_the_side_to_replace(self):
        """The candidate is published last, but its values were loaded first."""
        self.publish_baseline()
        prepared = run_harris_import(self.write_sources(prepare=True))
        self.assertEqual(self.operation(prepared).warnings, UNRECORDED_2026)
        add_history(home_keys(4), market="280000", loaded=datetime(2099, 1, 2, tzinfo=UTC))

        applied = self.apply_in_admin(prepared.candidate_id)

        self.assertEqual(applied.status, "published")
        self.assertEqual(
            applied.warnings,
            [
                "The 2026 assessment history does not match the published property values for "
                "4 of 4 searchable homes (100.00%). The property values were loaded first, on "
                f"{properties_loaded()}; the history on 2099-01-02. {PUBLISH_NEWER}"
            ],
        )

        repeated = self.apply_in_admin(prepared.candidate_id)
        self.assertEqual((repeated.status, repeated.warnings), ("already_applied", []))

    def test_recovered_property_values_are_the_side_to_replace_although_loaded_last(self):
        self.publish_baseline()
        first = run_harris_import(self.write_sources(prepare=True))
        self.apply_in_admin(first.candidate_id)
        second = run_harris_import(self.write_sources(market="280000", prepare=True))
        self.apply_in_admin(second.candidate_id)
        add_history(home_keys(4), market="280000")
        source = ImportCandidate.objects.get(pk=first.candidate_id)

        recovery = recover(
            source, user=self.operator, reason="Restore", binding=replay_binding(source)
        )
        applied = self.apply_in_admin(recovery.candidate.pk)

        self.assertEqual(applied.status, "published")
        self.assertLess(
            AssessmentHistory.objects.latest("created_at").created_at,
            PropertyRecord.objects.earliest("created_at").created_at,
        )
        self.assertEqual(
            applied.warnings,
            [
                "The 2026 assessment history does not match the published property values for "
                "4 of 4 searchable homes (100.00%). The property values were restored from "
                f"earlier files. {PUBLISH_NEWER}"
            ],
        )

    def test_recovered_property_values_without_any_history_still_ask_for_the_history(self):
        self.publish_baseline()
        first = run_harris_import(self.write_sources(prepare=True))
        self.apply_in_admin(first.candidate_id)
        source = ImportCandidate.objects.get(pk=first.candidate_id)

        recovery = recover(
            source, user=self.operator, reason="Restore", binding=replay_binding(source)
        )
        (warning,) = self.apply_in_admin(recovery.candidate.pk).warnings

        self.assertTrue(warning.startswith("No 2026 assessment history is loaded"), warning)
        self.assertIn(LOAD_HISTORY, warning)


class CommandOutputTests(HcadSite, HistoryCheckTestCase):
    """``etl_pipeline run`` and ``import_all_data`` print what the operation stored."""

    COMMANDS = (
        (
            ("etl_pipeline", "run", "--skip-download", "--skip-extract", "--year", "2026"),
            "Pipeline completed successfully!",
        ),
        (
            (
                "import_all_data",
                "--skip-download",
                "--skip-extract",
                "--skip-contract-validation",
            ),
            "Authoritative modern ETL import completed successfully.",
        ),
    )

    def setUp(self):
        super().setUp()
        # The small source files hold none of the optional facts that completeness counts, and
        # ``import_all_data`` takes its year from the environment.
        self.enterContext(
            patch(
                "counties.harris.etl_pipeline.orchestrator.check_harris_completeness",
                return_value=CompletenessReport(lines=(), failures=()),
            )
        )
        self.enterContext(patch.dict("os.environ", {"ETL_DATA_YEAR": "2026"}))
        self.publish_baseline()
        self.write_sources()

    def run_command(self, arguments: Sequence[str]) -> tuple[ImportOperation, list[str]]:
        output = StringIO()
        call_command(*arguments, stdout=output)
        operation = ImportOperation.objects.first()
        assert operation is not None
        return operation, output.getvalue().splitlines()

    def download_sources(self) -> None:
        """Publish the written sources through an import that downloads them from HCAD.

        That import records their year, so a later one that keeps them has nothing to warn of.
        """
        for source_id in (
            HcadSourceId.REAL_ACCOUNT_OWNER,
            HcadSourceId.REAL_BUILDING_LAND,
            HcadSourceId.GIS_PARCELS,
        ):
            folder = extracted(self.root, source_id)
            self.site[self.url(2026, source_id)] = zipped(
                {path.name: path.read_bytes() for path in folder.iterdir()}
            )
        with self.serving():
            call_command("etl_pipeline", "run", "--year", "2026", stdout=StringIO())

    def test_a_stored_warning_is_printed_before_the_last_line(self):
        add_history(home_keys(4), market="280000", loaded=datetime(2026, 7, 4, tzinfo=UTC))
        for arguments, last_line in self.COMMANDS:
            with self.subTest(arguments[0]):
                operation, lines = self.run_command(arguments)

                self.assertEqual(operation.status, "published")
                self.assertIn("The history was loaded first", self.one_more_warning(operation))
                printed = [f"  - {warning}" for warning in operation.warnings]
                self.assertEqual(
                    lines[lines.index("Warnings:") - 1 :],
                    ["", "Warnings:", *printed, "", last_line],
                )

    def test_warnings_come_before_errors_and_leave_out_one_that_is_also_an_error(self):
        gap = "Completeness validation failed: Rooms are missing"

        def check(*args, **kwargs):
            logging.getLogger("etl_orchestrator").warning("Another warning")
            failure = CompletenessFailure("COMPLETENESS", "Rooms are missing")
            return CompletenessReport(lines=(), failures=(failure,))

        (arguments, _), _ = self.COMMANDS
        with patch("counties.harris.etl_pipeline.orchestrator.check_harris_completeness", check):
            operation, lines = self.run_command([*arguments, "--allow-partial"])

        self.assertEqual(operation.warnings, [*UNRECORDED_2026, "Another warning", gap])
        self.assertEqual(operation.errors, [gap])
        printed = lines[lines.index("Warnings:") :]
        self.assertEqual(
            printed[:7],
            [
                "Warnings:",
                *(f"  - {warning}" for warning in UNRECORDED_2026),
                "  - Another warning",
                "",
                "Errors:",
                f"  - {gap}",
            ],
        )

    def test_nothing_is_printed_when_no_warning_is_stored(self):
        add_history(home_keys(4))
        self.download_sources()
        for arguments, last_line in self.COMMANDS:
            with self.subTest(arguments[0]):
                operation, lines = self.run_command(arguments)

                self.assertEqual((operation.status, operation.warnings), ("published", []))
                self.assertNotIn("Warnings:", lines)
                self.assertEqual(lines[-2:], ["", last_line])

        AssessmentHistory.objects.update(assessed_value=1)
        _, lines = self.run_command(self.COMMANDS[0][0])
        self.assertIn("Warnings:", lines)

    def test_a_check_that_fails_leaves_the_new_data_live_and_the_command_succeeds(self):
        for arguments, last_line in self.COMMANDS:
            for failure, stored in FAILURES:
                with (
                    self.subTest(arguments[0], failure=stored),
                    connection.execute_wrapper(failing_comparison(failure)),
                ):
                    PropertyRecord.objects.update(address="Old address")

                    operation, lines = self.run_command(arguments)

                    self.assertEqual(operation.status, "published")
                    self.assertNotIn("post_publication_failure", operation.evidence)
                    warning = self.one_more_warning(operation)
                    self.assertTrue(
                        warning.startswith(f"The assessment history check failed: {stored}"),
                        warning,
                    )
                    self.assertFalse(PropertyRecord.objects.filter(address="Old address").exists())
                    self.assertIn(f"  - {warning.splitlines()[0]}", lines)
                    self.assertEqual(lines[-1], last_line)


class AdminImportListTests(HistoryCheckTestCase):
    def warning_cells(self) -> list[str]:
        """The Warnings cell of each listed import, newest first."""
        page = self.client.get(reverse("admin:data_importoperation_changelist"))
        self.assertContains(page, ">Warnings<")
        return re.findall(r'<td class="field-stored_warnings">(.*?)</td>', page.content.decode())

    def test_the_import_list_shows_each_operations_warnings_in_full(self):
        self.publish_baseline()
        published = self.operation(run_harris_import(self.write_sources()))
        ImportOperation.objects.create(county="harris", intent="quiet", status="completed")

        quiet, shown = self.warning_cells()

        self.assertEqual(quiet, "Not recorded")
        warning = self.one_more_warning(published)
        self.assertTrue(warning.startswith("No 2026 assessment history is loaded, so 4 of 4"))
        self.assertEqual(unescape(strip_tags(shown)), "".join(published.warnings))

    def test_each_warning_is_a_paragraph_of_its_own_and_escaped(self):
        ImportOperation.objects.create(
            county="harris", intent="full", warnings=["First <warning>", "Second"]
        )

        (shown,) = self.warning_cells()

        self.assertEqual(
            re.findall(r"<p[^>]*>(.*?)</p>", shown), ["First &lt;warning&gt;", "Second"]
        )


class HistoryImportTests(TransactionTestCase):
    """``import_assessment_history`` compares when it replaces the published year's rows."""

    maxDiff = None

    def add_home(self, key: str, *, market: str | None = "300000", capped: str | None = "250000"):
        PropertyRecord.objects.create(
            account_number=key,
            is_residential=True,
            is_data_ready=True,
            assessed_value=market,
            value=capped,
        )

    def import_history(
        self, homes: dict[str, tuple[str, str]], *, start: int = 2026, end: int = 2026
    ) -> tuple[ImportOperation, list[str]]:
        """Import each year from an archive holding ``homes``: market and capped value by key."""
        with tempfile.TemporaryDirectory() as root, self.settings(HCAD_LOG_DIR=f"{root}/logs"):
            for year in range(start, end + 1):
                year_root = Path(root) / "download" / str(year)
                year_root.mkdir(parents=True)
                rows = [
                    f"{key}\t{year}\t{market}\t{capped}\n"
                    for key, (market, capped) in homes.items()
                ]
                with zipfile.ZipFile(year_root / "Real_acct_owner.zip", "w") as archive:
                    archive.writestr(
                        "real_acct.txt", "acct\tyr\tassessed_val\ttot_appr_val\n" + "".join(rows)
                    )
            Path(root, "extract").mkdir()
            output = StringIO()
            call_command(
                "import_assessment_history",
                start_year=start,
                end_year=end,
                skip_download=True,
                download_root=f"{root}/download",
                extract_root=f"{root}/extract",
                stdout=output,
            )
        operation = ImportOperation.objects.filter(intent="assessment_history").first()
        assert operation is not None
        return operation, output.getvalue().splitlines()

    def test_a_history_that_does_not_match_older_property_values_is_reported_and_printed(self):
        publish_year(2026)
        for number in range(4):
            self.add_home(f"P{number}")
        PropertyRecord.objects.update(created_at=datetime(2026, 8, 15, tzinfo=UTC))

        operation, lines = self.import_history(
            {f"P{number}": ("280000", "250000") for number in range(4)}
        )

        loaded = AssessmentHistory.objects.latest("created_at").created_at.date().isoformat()
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(
            operation.warnings,
            [
                "The 2026 assessment history does not match the published property values for "
                "4 of 4 searchable homes (100.00%). The property values were loaded first, on "
                f"2026-08-15; the history on {loaded}. {PUBLISH_NEWER} A candidate already "
                "waiting in Django admin can be applied instead."
            ],
        )
        self.assertEqual([line for line in lines if line in operation.warnings], operation.warnings)

    def test_values_on_one_side_do_not_match_and_values_on_neither_side_do(self):
        publish_year(2026)
        self.add_home("EQUAL")
        self.add_home("NO_VALUES", market=None, capped=None)
        self.add_home("NO_VALUES_NO_ROW", market=None, capped=None)
        homes = {"EQUAL": ("300000", "250000"), "NO_VALUES": ("", "")}

        operation, _ = self.import_history(homes)

        self.assertEqual((operation.status, operation.warnings), ("completed", []))

        self.add_home("NO_ROW")
        self.add_home("NO_MARKET_IN_HISTORY")
        self.add_home("NO_CAPPED_IN_HISTORY")
        self.add_home("NO_MARKET_PUBLISHED", market=None)
        self.add_home("ONLY_CAPPED_DIFFERS")
        operation, _ = self.import_history(
            homes
            | {
                "NO_MARKET_IN_HISTORY": ("", "250000"),
                "NO_CAPPED_IN_HISTORY": ("300000", ""),
                "NO_MARKET_PUBLISHED": ("300000", "250000"),
                "ONLY_CAPPED_DIFFERS": ("300000", "240000"),
            }
        )

        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn("5 of 8 searchable homes (62.50%)", operation.warnings[0])

    def test_homes_a_search_cannot_find_and_other_counties_are_not_counted(self):
        publish_year(2026)
        self.add_home("P0")
        self.add_home("COMMERCIAL")
        self.add_home("NOT_READY")
        PropertyRecord.objects.filter(account_number="COMMERCIAL").update(is_residential=False)
        PropertyRecord.objects.filter(account_number="NOT_READY").update(is_data_ready=False)
        AssessmentHistory.objects.create(
            county="brazos", account_number="P0", tax_year=2026, assessed_value=1, appraised_value=1
        )

        operation, _ = self.import_history({"P0": ("300000", "250000")})

        self.assertEqual((operation.status, operation.warnings), ("completed", []))

        PropertyRecord.objects.update(is_residential=True, is_data_ready=True)
        operation, _ = self.import_history({"P0": ("300000", "250000")})
        self.assertIn("2 of 3 searchable homes (66.67%)", operation.warnings[0])

    def test_only_an_import_that_replaces_the_published_year_is_compared(self):
        self.add_home("P0")
        different = {"P0": ("280000", "250000")}

        operation, _ = self.import_history(different)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

        publish_year(2026)
        operation, _ = self.import_history(different, start=2024, end=2025)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

        operation, _ = self.import_history(different, start=2025, end=2026)
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn("The 2026 assessment history does not match", operation.warnings[0])

    def test_a_database_session_lost_during_the_check_does_not_fail_the_import(self):
        """Nothing after the check needs the county writer, which goes with the session."""
        publish_year(2026)
        self.add_home("P0")

        def lose_session(run, sql, params, many, context):
            if "IS DISTINCT FROM" in sql:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    (pid,) = cursor.fetchone()
                killer = Thread(target=end_session, args=(pid,))
                killer.start()
                killer.join(20)
            return run(sql, params, many, context)

        with connection.execute_wrapper(lose_session):
            operation, _ = self.import_history({"P0": ("280000", "250000")})

        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(operation.errors, [])
        self.assertIn("The assessment history check failed: ", operation.warnings[0])
        self.assertEqual(AssessmentHistory.objects.get().assessed_value, 280000)

    def test_without_searchable_homes_there_is_nothing_to_compare(self):
        publish_year(2026)

        operation, _ = self.import_history({"P0": ("280000", "250000")})

        self.assertEqual((operation.status, operation.warnings), ("completed", []))

        self.add_home("P0")
        operation, _ = self.import_history({"P0": ("280000", "250000")})
        self.assertIn("1 of 1 searchable homes", operation.warnings[0])

    def test_a_check_that_fails_leaves_the_rows_replaced_and_is_reported(self):
        """A caller's own transaction stays usable too, so the import can finish inside one."""
        publish_year(2026)
        self.add_home("P0")
        for failure, stored in FAILURES:
            with self.subTest(stored):
                self.import_history({"P0": ("300000", "250000")})
                self.assertEqual(AssessmentHistory.objects.get().assessed_value, 300000)

                with (
                    connection.execute_wrapper(failing_comparison(failure)),
                    transaction.atomic(),
                ):
                    operation, lines = self.import_history({"P0": ("280000", "250000")})

                self.assertEqual(operation.status, "completed_with_warnings")
                (warning,) = operation.warnings
                self.assertTrue(
                    warning.startswith(f"The assessment history check failed: {stored}"), warning
                )
                self.assertIn(warning.splitlines()[0], lines)
                self.assertEqual(AssessmentHistory.objects.get().assessed_value, 280000)
