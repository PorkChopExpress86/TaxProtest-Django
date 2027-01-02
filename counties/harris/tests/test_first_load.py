"""The Harris first load, from the files of a fake HCAD site to the pages (#695)."""

from __future__ import annotations

import os
import pickle
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.urls import reverse

from counties.common.candidate_lifecycle import apply
from counties.common.first_load import NOT_IN_DATABASE, RUNNER_LOCK, FirstLoadStopped
from counties.common.import_review import captured_binding, review_candidate
from counties.common.import_writers import WriterConflict, recover_writer, writer_status
from counties.common.models import CountyWriter, FirstLoad, ImportCandidate, ImportOperation
from counties.common.tax_models import (
    AssessmentHistory,
    PropertyJurisdictionExemption,
    TaxUnitRate,
)
from counties.harris.etl_pipeline.tests.test_import_publication import publish_baseline
from counties.harris.management.commands.import_assessment_history import (
    Command as HistoryCommand,
)
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.tests.first_load_site import (
    HEARINGS,
    RATES,
    ZIP_CODE,
    everything,
    hearings_file,
    market_value,
    owners_file,
    rates_file,
    url,
)
from counties.harris.tests.hcad_imports import (
    ACCOUNT,
    BUILDINGS,
    FOUR_HOMES,
    OWNERS,
    PARCELS,
    DefaultImportYearTestCase,
    parcels_zip,
    zipped,
)

ROOT = Path(__file__).resolve().parents[3]
GUIDE = "docs/guides/import-facts/harris.md"
YEARS = (2022, 2023, 2024, 2025, 2026)
HISTORY = tuple(f"history_{year}" for year in YEARS)
TABLES = (
    PropertyRecord,
    BuildingDetail,
    ExtraFeature,
    AssessmentHistory,
    TaxUnitRate,
    PropertyJurisdictionExemption,
    ImportOperation,
    ImportCandidate,
    FirstLoad,
)


class HarrisFirstLoadTestCase(DefaultImportYearTestCase):
    accounts = FOUR_HOMES

    def setUp(self):
        super().setUp()
        self.enterContext(
            patch(
                "counties.common.first_load.sleep",
                side_effect=AssertionError("The first load waits"),
            )
        )
        os.environ["ETL_DATA_YEAR"] = "2026"
        self.site = everything(2026)

    def start(self) -> str:
        return "\n".join(self.call("run_first_load"))

    def stops(self, *words: str) -> str:
        with self.assertRaises(FirstLoadStopped) as raised:
            self.start()
        for text in words:
            self.assertIn(text, str(raised.exception))
        return str(raised.exception)

    def states(self) -> dict[str, str]:
        return {part["key"]: part["state"] for part in FirstLoad.objects.get().parts}

    def reason(self, key: str) -> str:
        (part,) = [part for part in FirstLoad.objects.get().parts if part["key"] == key]
        return part["reason"]

    def assert_loaded_except(self, **others: str) -> None:
        keys = ("homes", "map_data", "exemptions", "tax_rates", *HISTORY)
        self.assertEqual(self.states(), dict.fromkeys(keys, "loaded") | others)
        finished = FirstLoad.objects.get().finished_at is not None
        self.assertEqual(finished, "missing" not in others.values())

    def rows(self, *models) -> dict:
        return {model: list(model.objects.order_by("pk").values()) for model in models}

    def history_years(self) -> set[int]:
        return set(
            AssessmentHistory.objects.filter(county="harris").values_list("tax_year", flat=True)
        )

    def publish_homes(self) -> None:
        """Publish 2026's homes, buildings and map data as an operator does."""
        self.assertTrue(self.run_import("full", 2026).wrote_data)
        self.requested.clear()


class WholeLoadTests(HarrisFirstLoadTestCase):
    def test_an_empty_database_gets_every_part_and_the_pages_work(self):
        output = self.start()

        self.assert_loaded_except()
        load = FirstLoad.objects.get()
        self.assertEqual((load.county, load.origin), ("harris", "began_from_empty"))
        self.assertEqual(
            set(ImportCandidate.objects.values_list("state", flat=True)), {"published"}
        )
        self.assertIn("Homes ready in this import: 4 for search", output)
        for name in ("Homes", "Map data", "Exemptions of 2026", "Tax rates of 2026"):
            self.assertIn(f"{name}: loaded", output)
        self.assertIn("Assessment history of 2022: loaded", output)

        search = self.client.get(reverse("index"), {"zip_code": ZIP_CODE})
        self.assertContains(search, "4 total results")
        comparables = self.client.get(reverse("similar_properties", args=[ACCOUNT]))
        self.assertContains(comparables, "3 matching properties")
        report = self.client.get(reverse("protest_analysis", args=[ACCOUNT]))
        self.assertContains(report, "UNIT 001")
        self.assertContains(report, "$3,148")  # 1.25926% of 260,000 less 10,000
        for year in YEARS:
            self.assertContains(report, f"${market_value(year):,}")

    def test_a_second_start_changes_nothing(self):
        self.start()
        before = self.rows(*TABLES)
        self.requested.clear()

        output = self.start()

        self.assertEqual(self.rows(*TABLES), before)
        self.assertEqual(self.requested, [])
        self.assertIn("Nothing to do", output)

    def test_every_file_is_downloaded_also_one_that_is_on_the_disk(self):
        posted = datetime(2026, 7, 1, tzinfo=UTC)
        self.dated = dict.fromkeys(self.site, posted)
        folder = self.root / "downloads"
        history = folder / "assessment_history"
        kept = {
            folder / "Real_acct_owner.zip": url(2026, OWNERS),
            folder / "Real_building_land.zip": url(2026, BUILDINGS),
            folder / "Parcels.zip": url(2026, PARCELS),
            folder / "Real_jur_exempt.zip": url(2026, RATES),
            **{history / str(year) / "Real_acct_owner.zip": url(year, OWNERS) for year in YEARS},
        }
        for path, address in kept.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.site[address])
            os.utime(path, (posted.timestamp(), posted.timestamp()))

        self.start()

        fetched = [
            address
            for address, method in zip(self.requested, self.methods, strict=True)
            if method == "GET" and address in self.site
        ]
        self.assertEqual(sorted(fetched), sorted(kept.values()))

    def test_the_advice_for_leftovers_leads_to_a_finished_load(self):
        """A candidate that waits, and the rows of a history import that came before the homes."""
        self.call("etl_pipeline", "run", "--prepare-only")
        AssessmentHistory.objects.create(county="harris", tax_year=2025, account_number="OLD")
        before = self.rows(*TABLES)

        self.stops("an unpublished import candidate", "histor", "Nothing was removed")

        self.assertEqual(self.rows(*TABLES), before)
        self.assertFalse(FirstLoad.objects.exists())

        self.call("import_all_data")
        self.start()
        self.assert_loaded_except()
        self.assertEqual(FirstLoad.objects.get().origin, "adopted")


class AdoptedTests(HarrisFirstLoadTestCase):
    def test_homes_without_history_stay_as_they_are(self):
        self.publish_homes()
        for year in YEARS:
            self.site[url(year, OWNERS)] = owners_file(year)
        homes = (PropertyRecord, BuildingDetail, ExtraFeature, ImportCandidate)
        before = self.rows(*homes)

        self.start()

        self.assert_loaded_except()
        self.assertEqual(FirstLoad.objects.get().origin, "adopted")
        self.assertEqual(self.rows(*homes), before)
        self.assertEqual(self.history_years(), set(YEARS))

    def test_the_other_parts_are_of_the_published_year_and_not_of_the_clock(self):
        self.publish_homes()
        os.environ["ETL_DATA_YEAR"] = "2027"
        self.enter_january()

        self.start()

        self.assert_loaded_except()
        self.assertEqual(self.history_years(), set(YEARS))
        self.assertEqual(set(TaxUnitRate.objects.values_list("tax_year", flat=True)), {2026})
        self.assertFalse([address for address in self.requested if "2027" in address])

    def test_homes_that_are_not_ready_are_adopted_and_loaded(self):
        publish_baseline(FOUR_HOMES)
        PropertyRecord.objects.update(is_data_ready=False)

        self.start()

        self.assert_loaded_except()
        self.assertEqual(FirstLoad.objects.get().origin, "adopted")

    def test_a_published_candidate_without_rows_is_adopted(self):
        self.publish_homes()
        PropertyRecord.objects.all().delete()

        self.start()

        self.assertEqual(FirstLoad.objects.get().origin, "adopted")
        self.assert_loaded_except()

    def test_homes_of_an_unknown_year_stay_and_the_reason_says_what_to_do(self):
        publish_baseline(FOUR_HOMES, value=market_value(2026))
        before = self.rows(PropertyRecord, BuildingDetail)

        message = self.stops("year", "import_all_data")

        self.assertEqual(self.rows(PropertyRecord, BuildingDetail), before)
        self.assertEqual(self.requested, [])
        self.assertNotIn("Homes", message)
        # Its advice.
        self.call("import_all_data")
        self.start()
        self.assert_loaded_except()

    def test_map_data_of_an_unknown_year_is_not_loaded_alone(self):
        publish_baseline(FOUR_HOMES, value=market_value(2026))
        PropertyRecord.objects.update(latitude=None)

        self.stops("Map data", "import_all_data")

        self.assertEqual(self.requested, [])

    def test_a_held_import_does_not_count_although_it_ended_normally(self):
        """Map data for homes that had none is held for a review until #700."""
        self.assertTrue(self.run_import("property-and-building", 2026).wrote_data)
        before = self.rows(PropertyRecord, BuildingDetail)
        os.environ["ETL_DATA_YEAR"] = "2027"  # not the year of the published homes

        self.stops("Map data", "awaiting_review", "Approve and apply it there")

        operation = self.last_operation()
        self.assertEqual((operation.intent, operation.status), ("gis-only", "awaiting_review"))
        self.assertEqual(operation.requested_year, 2026)
        self.assertEqual(self.states()["homes"], "loaded")
        self.assertEqual(self.states()["map_data"], "missing")
        self.assertIsNone(FirstLoad.objects.get().finished_at)
        self.assertEqual(self.rows(PropertyRecord, BuildingDetail), before)

        # Its advice.
        self.approve_and_apply()
        self.start()
        self.assert_loaded_except()
        self.assertEqual(ImportCandidate.objects.filter(operation__intent="gis-only").count(), 1)

    def approve_and_apply(self) -> None:
        candidate = ImportCandidate.objects.get(state="awaiting_review")
        review_candidate(
            candidate,
            user=self.operator,
            reason="The map data is new",
            decision="approved",
            expected_binding=captured_binding(candidate),
        )
        candidate.refresh_from_db()
        apply(candidate, user=self.operator, reason="The map data is new")

    def test_the_advice_for_map_data_after_a_cut_off_step_takes_the_published_year(self):
        """Its step was cut off, and since January the clock has another year than the homes."""
        self.assertTrue(self.run_import("property-and-building", 2026).wrote_data)
        os.environ["ETL_DATA_YEAR"] = "2027"
        with (
            patch("counties.harris.first_load.run_harris_import", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.start()
        self.stops("cut off", "Missing: Map data", "harris.md")

        # The commands that the guide gives there.
        self.call("import_all_data", "--skip-property", "--skip-building")
        self.approve_and_apply()
        self.call(
            *("etl_pipeline", "download", "--source", "Real Jur Exempt"),
            *("--year", "2026", "--exact-year"),
        )
        self.call("import_hcad_jur_exempt", "--tax-year", "2026")
        self.call(
            *("import_assessment_history", "--start-year", "2022", "--end-year", "2026"),
            "--skip-years-not-offered",
        )

        self.start()

        self.assert_loaded_except()
        self.assertFalse([address for address in self.requested if "2027" in address])

    def test_a_blocked_import_does_not_ask_for_an_approval(self):
        self.site[url(2026, PARCELS)] = parcels_zip("P900")

        message = self.stops("Map data", "blocked")

        self.assertNotIn("Approve", message)

    def test_fewer_homes_with_map_data_than_a_report_needs_do_not_count(self):
        self.publish_homes()
        PropertyRecord.objects.filter(account_number=ACCOUNT).update(latitude=None)

        self.stops("Map data")

        PropertyRecord.objects.update(latitude=29.7)
        FirstLoad.objects.all().delete()
        self.start()
        self.assertEqual(self.states()["map_data"], "loaded")


class NotOfferedTests(HarrisFirstLoadTestCase):
    def test_a_year_that_hcad_does_not_have_is_noted_and_the_load_is_finished(self):
        for year in (2022, 2024):
            del self.site[url(year, OWNERS)]

        self.start()

        self.assert_loaded_except(history_2022="not_offered", history_2024="not_offered")
        self.assertEqual(self.history_years(), {2023, 2025, 2026})
        self.assertIn("HCAD does not have", self.reason("history_2022"))

    def test_only_the_missing_years_are_loaded(self):
        self.publish_homes()
        for year in (2022, 2024, 2025):
            self.site[url(year, OWNERS)] = owners_file(year)
            self.call(
                "import_assessment_history", "--start-year", str(year), "--end-year", str(year)
            )
        del self.site[url(2023, OWNERS)]
        stored = self.rows(AssessmentHistory)[AssessmentHistory]
        self.requested.clear()

        output = self.start()

        self.assert_loaded_except(history_2023="not_offered")
        self.assertIn(
            "None of its parts is missing, although it ended with an error: "
            "HCAD has no Real Account Owner file for 2023",
            output,
        )
        kept = [row for row in self.rows(AssessmentHistory)[AssessmentHistory] if row in stored]
        self.assertEqual(kept, stored)
        asked = {year for year in YEARS if url(year, HEARINGS) in self.requested}
        self.assertEqual(asked, {2023, 2026})

    def test_an_earlier_import_does_not_show_that_a_year_is_not_offered_now(self):
        self.publish_homes()
        offered = self.site.pop(url(2026, OWNERS))
        self.call(
            *("import_assessment_history", "--start-year", "2022", "--end-year", "2026"),
            "--skip-years-not-offered",
        )
        self.assertEqual(self.history_years(), set(YEARS) - {2026})
        self.site[url(2026, OWNERS)] = offered

        self.start()

        self.assert_loaded_except()

    def test_a_damaged_or_refused_year_is_missing(self):
        for name, content in (
            ("damaged", b"no zip"),
            ("another year", owners_file(2021)),
            ("no answer", 503),
        ):
            with self.subTest(name):
                FirstLoad.objects.all().delete()
                AssessmentHistory.objects.all().delete()
                self.site[url(2024, OWNERS)] = content

                message = self.stops("2024")
                self.assertNotIn(NOT_IN_DATABASE, message)

                self.assertEqual(self.states()["history_2024"], "missing")
                self.assertNotIn(2024, self.history_years())
                self.assertIsNone(FirstLoad.objects.get().finished_at)

                self.site[url(2024, OWNERS)] = owners_file(2024)
                self.start()
                self.assert_loaded_except()

    def test_a_year_whose_hearing_file_is_lost_is_missing_until_it_has_its_hearing_values(self):
        for name, content in (
            ("no answer", 503),
            ("damaged", b"no zip"),
            ("no hearing file in it", zipped({"readme.txt": ""})),
        ):
            with self.subTest(name):
                FirstLoad.objects.all().delete()
                AssessmentHistory.objects.all().delete()
                self.site[url(2024, HEARINGS)] = content

                # The second start finds the rows of the first, and does not replace them.
                for _ in range(2):
                    message = self.stops("history of 2024", "without hearing values")
                    self.assertNotIn(NOT_IN_DATABASE, message)
                    self.assert_loaded_except(history_2024="missing")
                    self.assertEqual(self.value_of_2024(), market_value(2024))

                self.site[url(2024, HEARINGS)] = hearings_file(2024, ACCOUNT, 202_000)
                self.requested.clear()
                self.start()

                self.assert_loaded_except()
                self.assertEqual(self.value_of_2024(), 202_000)
                self.assertEqual(set(self.requested), {url(2024, OWNERS), url(2024, HEARINGS)})

    def value_of_2024(self) -> int:
        return AssessmentHistory.objects.get(tax_year=2024, account_number=ACCOUNT).assessed_value

    def test_a_lost_hearing_file_matters_only_while_its_rows_are_the_ones_it_was_lost_for(self):
        """An operator repairs the year, and then another import of it loses the file again."""
        self.site[url(2024, HEARINGS)] = 503
        self.stops("history of 2024")
        import_2024 = ("import_assessment_history", "--start-year", "2024", "--end-year", "2024")
        self.site[url(2024, HEARINGS)] = hearings_file(2024, ACCOUNT, 202_000)
        self.call(*import_2024)
        self.site[url(2024, HEARINGS)] = b"no zip"
        self.call(*import_2024, "--force-download")
        self.assertIn("left its stored rows as they were", str(self.last_operation().warnings))
        self.requested.clear()

        self.start()

        self.assert_loaded_except()
        self.assertEqual((self.value_of_2024(), self.requested), (202_000, []))

    def test_a_lost_hearing_file_counts_when_the_import_ended_as_the_year_was_committed(self):
        """Then its operation does not say yet that the year is loaded.

        The reason of an earlier try, whose property file was not there, is not true any more.
        """
        self.site[url(2024, OWNERS)] = 503
        self.stops("history of 2024", "Failed to download Real Account Owner for 2024")
        AssessmentHistory.objects.exclude(tax_year__in=(2022, 2023)).delete()
        self.site[url(2024, OWNERS)] = owners_file(2024)
        self.site[url(2024, HEARINGS)] = 503
        record = HistoryCommand._record_loaded

        def interrupted(command, loaded):
            if 2024 in loaded:
                raise KeyboardInterrupt
            record(command, loaded)

        with (
            patch.object(HistoryCommand, "_record_loaded", interrupted),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.start()
        self.assertEqual(self.history_years(), {2022, 2023, 2024})

        self.stops("cut off", "Assessment history of 2024 (Loaded without hearing values")

    def test_a_year_that_was_not_offered_and_then_lost_its_hearing_file_is_loaded_again(self):
        rates = self.site.pop(url(2026, RATES))  # which keeps the first load open
        del self.site[url(2024, OWNERS)]
        self.stops("Exemptions of 2026")
        self.assert_loaded_except(
            exemptions="missing", tax_rates="not_offered", history_2024="not_offered"
        )
        # HCAD has the year now, and an operator loads it.
        self.site[url(2024, OWNERS)] = owners_file(2024)
        self.site[url(2024, HEARINGS)] = 503
        self.call("import_assessment_history", "--start-year", "2024", "--end-year", "2024")
        self.assertEqual(self.value_of_2024(), market_value(2024))
        self.site[url(2024, HEARINGS)] = hearings_file(2024, ACCOUNT, 202_000)
        self.site[url(2026, RATES)] = rates

        self.start()

        self.assert_loaded_except()
        self.assertEqual(self.value_of_2024(), 202_000)

    def test_the_way_out_when_hcad_withdraws_a_damaged_hearing_file(self):
        """The damaged zip of the earlier import is kept, so the year is skipped every time."""
        self.site[url(2024, HEARINGS)] = b"no zip"
        self.stops("history of 2024")
        del self.site[url(2024, HEARINGS)]
        self.stops("history of 2024", "without hearing values", "withdrawn", GUIDE)

        # The command that the guide gives.
        folder = self.root / "new"
        folder.mkdir()
        self.call(
            *("import_assessment_history", "--start-year", "2024", "--end-year", "2024"),
            *("--download-root", str(folder)),
        )

        self.start()
        self.assert_loaded_except()

    def test_a_year_that_failed_is_not_said_to_be_loaded_without_hearing_values(self):
        self.site[url(2024, HEARINGS)] = 503
        self.stops("history of 2024")
        AssessmentHistory.objects.filter(tax_year=2024).delete()
        self.site[url(2024, OWNERS)] = 503

        self.assertNotIn("without hearing values", self.stops("history of 2024"))

    def test_rates_that_are_not_adopted_are_noted_and_the_load_is_finished(self):
        self.site[url(2026, RATES)] = rates_file(2026, adopted=False)

        self.start()

        self.assert_loaded_except(tax_rates="not_offered")
        self.assertIn("adopted", self.reason("tax_rates"))

    def test_exemptions_that_were_loaded_without_rates_get_the_rates(self):
        """Since that import, the units can have adopted them."""
        self.publish_homes()
        PropertyJurisdictionExemption.objects.create(
            county="harris", tax_year=2026, tax_unit_code="001", account_number=ACCOUNT
        )

        self.start()

        self.assert_loaded_except()
        self.assertEqual(TaxUnitRate.objects.count(), 2)

    def test_a_year_that_fails_does_not_keep_a_later_range_from_loading(self):
        self.publish_homes()
        AssessmentHistory.objects.create(county="harris", tax_year=2024, account_number=ACCOUNT)
        self.site[url(2023, OWNERS)] = 503

        self.stops("2023")

        self.assertEqual(self.states()["history_2023"], "missing")
        self.assertTrue({2025, 2026} <= self.history_years())

    def history_raises_once(self, error: Exception):
        """Let the first history import of the next run raise ``error``."""
        errors = [error]

        def first_raises(name, *args, **options):
            if name == "import_assessment_history" and errors:
                raise errors.pop()
            return call_command(name, *args, **options)

        return patch("counties.harris.first_load.call_command", first_raises)

    def test_another_import_that_comes_before_the_history_is_no_failure(self):
        self.publish_homes()

        with self.history_raises_once(WriterConflict("harris", None, uncertain=False)):
            self.start()

        self.assert_loaded_except()
        self.assertEqual({part["tries"] for part in FirstLoad.objects.get().parts}, {0})

    def test_an_interrupted_history_import_is_cut_off_and_has_not_failed(self):
        self.publish_homes()
        error = ValueError("The cleanup failed")
        error.__context__ = KeyboardInterrupt()

        with self.history_raises_once(error), self.assertRaises(ValueError):
            self.start()

        self.assertEqual(FirstLoad.objects.get().running_step, "history")

    def test_a_rates_file_that_hcad_does_not_have_leaves_the_exemptions_missing(self):
        """The file of the year before is there, and must not be taken for it."""
        del self.site[url(2026, RATES)]
        self.site[url(2025, RATES)] = rates_file(2025)

        self.stops("Exemptions of 2026", "HCAD does not have")

        self.assert_loaded_except(tax_rates="not_offered", exemptions="missing")
        self.assertFalse(PropertyJurisdictionExemption.objects.exists())
        self.assertFalse(TaxUnitRate.objects.exists())

        self.site[url(2026, RATES)] = rates_file(2026)
        self.start()
        self.assert_loaded_except()

    def test_a_rates_download_that_fails_leaves_both_missing_and_ends_the_run(self):
        self.site[url(2026, RATES)] = 503

        self.stops("Exemptions of 2026", "Tax rates of 2026", "could not be downloaded")

        self.assertEqual(
            (self.states()["exemptions"], self.states()["tax_rates"]), ("missing", "missing")
        )
        self.assertEqual(self.history_years(), set())

    def test_rows_of_another_county_or_year_do_not_count(self):
        self.publish_homes()
        for county, year in (("brazos", 2026), ("harris", 2025)):
            TaxUnitRate.objects.create(
                county=county, tax_year=year, tax_unit_code="X", adopted_rate=Decimal("0.01")
            )
            PropertyJurisdictionExemption.objects.create(
                county=county, tax_year=year, tax_unit_code="X", account_number=ACCOUNT
            )
        for year in YEARS:
            AssessmentHistory.objects.create(county="brazos", tax_year=year, account_number=ACCOUNT)
        del self.site[url(2026, RATES)]

        self.stops("Exemptions of 2026")

        self.assertEqual(self.states()["tax_rates"], "not_offered")
        self.assertEqual(self.history_years(), set(YEARS))

    def test_a_failed_homes_step_ends_the_run_with_its_reason(self):
        self.site[url(2026, BUILDINGS)] = 503

        self.stops("Homes, Map data", "Real Building Land")

        self.assertEqual(set(self.states().values()), {"missing"})
        self.assertEqual(FirstLoad.objects.get().origin, "began_from_empty")
        self.assertFalse(PropertyRecord.objects.exists())
        self.assertFalse([address for address in self.requested if "jur_exempt" in address])


class ProcessTests(HarrisFirstLoadTestCase):
    """The first load as processes of their own, which are really killed."""

    def process(self, moment: str = "never") -> subprocess.Popen[str]:
        (self.root / "site.pickle").write_bytes(pickle.dumps(self.site))
        database = connection.settings_dict
        account = f"{quote(database['USER'])}:{quote(database['PASSWORD'])}"
        address = f"{database['HOST']}:{database['PORT'] or 5432}"
        process = subprocess.Popen(
            [sys.executable, "-m", "counties.harris.tests.first_load_process"]
            + [str(self.root), moment],
            cwd=ROOT,
            env={
                **os.environ,
                "DATABASE_URL": f"postgresql://{account}@{address}/{database['NAME']}",
            },
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        return process

    def read_until(self, process: subprocess.Popen[str], text: str) -> str:
        """Read the output until a line has ``text``. The process is alive then."""
        seen = ""
        assert process.stdout is not None
        for line in process.stdout:
            seen += line
            if text in line:
                return seen
        self.fail(f"The process ended without {text!r}:\n{seen}")

    def kill_at(self, moment: str) -> None:
        process = self.process(moment)
        self.read_until(process, "HOLDING")
        process.kill()
        process.communicate()
        # Its sessions end a moment later, and hold their locks until then.
        for _ in range(100):
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*), pg_sleep(0.1) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                )
                if not cursor.fetchone()[0]:
                    return
        self.fail("The sessions of the killed process did not end")

    def finish(self, process: subprocess.Popen[str]) -> str:
        output, _ = process.communicate(timeout=300)
        self.assertEqual(process.returncode, 0, output)
        return output

    def test_a_kill_after_the_last_commit_leaves_a_load_that_the_next_run_finishes(self):
        self.kill_at("before-history-ends")
        load = FirstLoad.objects.get()
        self.assertEqual((load.running_step, load.finished_at), ("history", None))
        self.assertEqual(self.history_years(), set(YEARS))
        before = self.rows(*TABLES[:-1])

        output = self.start()

        self.assert_loaded_except()
        self.assertEqual(FirstLoad.objects.get().running_step, "")
        self.assertEqual(self.rows(*TABLES[:-1]), before)
        self.assertIn("finished", output)

    def test_a_kill_during_a_step_stops_the_next_run_which_removes_nothing(self):
        self.enterContext(patch("counties.common.first_load.sleep"))
        del self.site[url(2022, OWNERS)]
        self.kill_at(f"at:{url(2026, OWNERS)}")
        self.assertEqual(FirstLoad.objects.get().running_step, "homes")
        before = self.rows(*TABLES)

        self.stops("homes", "cut off", "Nothing was removed", "Missing: Homes, Map data", GUIDE)

        self.assertEqual(self.rows(*TABLES), before)
        # Its advice: recover the writer, load by hand with the commands that the guide names, and
        # start again.
        operation = CountyWriter.objects.get().operation
        self.assertEqual(writer_status("harris"), f"Recovery required: {operation.pk}")
        with self.assertRaisesMessage(CommandError, "Recovery required"):
            self.call("import_all_data")
        recover_writer(operation, actor="operator", reason="killed")
        self.call("import_all_data")
        self.call(
            *("etl_pipeline", "download", "--source", "Real Jur Exempt"),
            *("--year", "2026", "--exact-year"),
        )
        self.call("import_hcad_jur_exempt", "--tax-year", "2026")
        history = ("import_assessment_history", "--skip-years-not-offered")
        self.call(*history, "--start-year", "2023", "--end-year", "2026")
        self.stops("cut off", "Missing: Assessment history of 2022 (")
        with self.assertRaisesMessage(CommandError, "HCAD has no Real Account Owner file"):
            self.call(*history, "--start-year", "2022", "--end-year", "2022")

        self.start()

        self.assert_loaded_except(history_2022="not_offered")

    def test_two_runs_at_once_load_everything_once(self):
        first = self.process(f"at:{url(2026, RATES)}")
        self.read_until(first, "HOLDING")
        second = self.process()
        waited = self.read_until(second, "Another first load is running")
        operations = ImportOperation.objects.count()
        self.assertEqual(FirstLoad.objects.get().running_step, "rates")

        assert first.stdin is not None
        first.stdin.write("\n")
        first.stdin.flush()
        self.finish(first)
        output = waited + self.finish(second)

        self.assertIn("Nothing to do", output)
        self.assert_loaded_except()
        self.assertEqual(
            sorted(ImportOperation.objects.values_list("intent", flat=True)),
            ["assessment_history", "full", "jurisdictions_exemptions_rates"],
        )
        self.assertEqual(operations, 1)

    def lose_runner_lock(self) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid, 10000) FROM pg_locks WHERE classid = %s "
                "AND objid = %s AND objsubid = 2 AND granted AND database = "
                "(SELECT oid FROM pg_database WHERE datname = current_database())",
                RUNNER_LOCK,
            )
            self.assertEqual(cursor.fetchall(), [(True,)])

    def test_a_process_that_lost_its_lock_to_another_stops_and_that_one_goes_on(self):
        """The first one's homes import holds the county writer, so the second one waits for it."""
        first = self.process(f"at:{url(2026, PARCELS)}")
        self.read_until(first, "HOLDING")
        self.lose_runner_lock()
        second = self.process()
        self.read_until(second, "waiting for import")

        output, _ = first.communicate("\n", timeout=300)

        self.assertEqual(first.returncode, 1, output)
        self.assertIn("another one has started since", output)
        self.finish(second)
        self.assert_loaded_except()
        self.assertEqual(ImportOperation.objects.filter(intent="full").count(), 1)

    def test_a_process_that_loses_its_lock_takes_it_again_and_finishes(self):
        """The one that started meanwhile finds a step that it did not start, and stops."""
        first = self.process(f"at:{url(2026, RATES)}")
        self.read_until(first, "HOLDING")
        self.lose_runner_lock()
        second = self.process()
        output, _ = second.communicate(timeout=300)
        self.assertEqual(second.returncode, 1, output)
        self.assertIn("was cut off", output)

        assert first.stdin is not None
        first.stdin.write("\n")
        first.stdin.flush()

        self.assertIn("lost its database session", self.finish(first))
        self.assert_loaded_except()
