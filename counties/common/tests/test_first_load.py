"""The first-load runner, with a stand-in county (#695).

The sessions, locks and county writers are real. Only the county is made up: its parts are there
when ``StandIn.loaded`` names them.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.test import TransactionTestCase, override_settings

from counties.common.first_load import (
    NOT_LOADED,
    RUNNER_LOCK,
    FirstLoadCounty,
    FirstLoadStopped,
    Part,
    PartState,
    Step,
)
from counties.common.import_audit import audited_operation
from counties.common.import_writers import WriterConflict
from counties.common.models import CountyWriter, FirstLoad, ImportCandidate, ImportOperation
from counties.common.tax_models import (
    AssessmentHistory,
    PropertyJurisdictionExemption,
    TaxUnitRate,
)
from counties.common.tests.lost_session import allow_connections, end_session
from counties.common.tests.test_blocked_candidate_atomicity import WorkerSession
from counties.harris.models import PropertyRecord

MODULE = "counties.common.first_load"
NOT_OFFERED, MISSING, LOADED = PartState.NOT_OFFERED, PartState.MISSING, PartState.LOADED


class StandIn:
    """A county with one step for each of its parts."""

    KEYS = ("homes", "rates", "history")

    def __init__(self, slug: str = "harris") -> None:
        self.slug = slug
        self.loaded: set[str] = set()
        self.waiting: set[str] = set()
        self.year = 2026
        self.ran: list[str] = []
        #: What a step does in place of loading its part, and what it returns.
        self.instead: dict[str, Callable[[], object]] = {}
        self.looks = 0
        self.since: list[datetime | None] = []

    def parts(self, since) -> list[Part]:
        self.looks += 1
        self.since.append(since)
        return [
            Part(
                key,
                key.title(),
                key,
                LOADED if key in self.loaded else MISSING,
                "" if key in self.loaded else NOT_LOADED,
                self.year,
                waits=key in self.waiting,
            )
            for key in self.KEYS
        ]

    def run(self, key: str, missing, out):
        self.ran.append(key)
        assert len(self.ran) < 50, "The runner repeats its steps without an end"
        if key in self.instead:
            return self.instead[key]()
        self.loaded.add(key)
        return None

    @property
    def county(self) -> FirstLoadCounty:
        def runs(key):
            return lambda missing, out: self.run(key, missing, out)

        return FirstLoadCounty(
            slug=self.slug,
            steps=tuple(Step(key, f"{key} step", runs(key)) for key in self.KEYS),
            has_published_homes=lambda: "homes" in self.loaded,
            parts=self.parts,
        )


class FirstLoadTestCase(TransactionTestCase):
    def setUp(self):
        self.stand_in = StandIn()
        self.counties = [self.stand_in]
        self.during_sleep: Callable[[], object] = lambda: self.fail("The runner waits")
        self.sleeps = 0
        self.enterContext(patch(f"{MODULE}.sleep", self.sleep))

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.assertLess(self.sleeps, 50, "The runner waits without an end")
        self.during_sleep()

    def start(self) -> str:
        """Run the command, and return its output, which ``self.output`` keeps after an error."""
        output = StringIO()
        try:
            with patch(
                f"{MODULE}.import_string",
                {str(n): stand_in.county for n, stand_in in enumerate(self.counties)}.get,
            ):
                with override_settings(
                    FIRST_LOAD_COUNTIES=tuple(str(n) for n in range(len(self.counties)))
                ):
                    call_command("run_first_load", stdout=output)
        finally:
            self.output = output.getvalue()
        return self.output

    def stops(self, *words: str) -> str:
        with self.assertRaises(FirstLoadStopped) as raised:
            self.start()
        for text in words:
            self.assertIn(text, str(raised.exception))
        return str(raised.exception)

    def stored(self, slug: str = "harris") -> FirstLoad:
        return FirstLoad.objects.get(county=slug)

    def states(self) -> dict[str, str]:
        return {part["key"]: part["state"] for part in self.stored().parts}

    def part(self, key: str) -> dict:
        (part,) = [part for part in self.stored().parts if part["key"] == key]
        return part

    def other_session(self) -> WorkerSession:
        session = WorkerSession()
        self.addCleanup(session.close)
        return session

    def take_runner_lock(self) -> WorkerSession:
        session = self.other_session()
        taken = session.query("SELECT pg_try_advisory_lock(%s, %s)", RUNNER_LOCK)
        session.connection.commit()
        self.assertEqual(taken, (True,))
        return session

    def end_lock_session(self) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid, 10000) FROM pg_locks WHERE locktype = 'advisory' "
                "AND classid = %s AND objid = %s AND objsubid = 2 AND granted "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())",
                RUNNER_LOCK,
            )
            self.assertEqual(cursor.fetchall(), [(True,)])


class WhichCaseTests(FirstLoadTestCase):
    def test_an_empty_county_loads_every_part_in_order_and_is_finished(self):
        output = self.start()

        self.assertEqual(self.stand_in.ran, ["homes", "rates", "history"])
        load = self.stored()
        self.assertEqual((load.origin, load.running_step), ("began_from_empty", ""))
        self.assertIsNotNone(load.finished_at)
        self.assertEqual(self.states(), dict.fromkeys(StandIn.KEYS, "loaded"))
        for name in ("Homes", "Rates", "History"):
            self.assertIn(f"{name}: loaded", output)

    def test_a_step_is_marked_as_running_while_it_runs(self):
        marks = []
        for key in StandIn.KEYS:
            self.stand_in.instead[key] = (
                lambda key=key: (
                    marks.append(self.stored().running_step),
                    self.stand_in.loaded.add(key),
                )
                and None
            )

        self.start()

        self.assertEqual(marks, ["homes", "rates", "history"])

    def test_a_finished_county_is_not_looked_at_again(self):
        self.start()
        before = FirstLoad.objects.values().get()
        self.stand_in.loaded.clear()
        self.stand_in.looks = 0
        self.stand_in.ran.clear()

        output = self.start()

        self.assertEqual((self.stand_in.looks, self.stand_in.ran), (0, []))
        self.assertEqual(FirstLoad.objects.values().get(), before)
        self.assertIn("finished", output)

    def test_a_county_with_published_homes_gets_only_its_missing_parts(self):
        self.stand_in.loaded = {"homes", "rates"}

        self.start()

        self.assertEqual(self.stand_in.ran, ["history"])
        self.assertEqual(self.stored().origin, "adopted")
        self.assertIsNotNone(self.stored().finished_at)

    def test_a_county_that_has_everything_is_adopted_and_finished(self):
        self.stand_in.loaded = set(StandIn.KEYS)

        self.start()

        self.assertEqual(self.stand_in.ran, [])
        self.assertEqual(self.stored().origin, "adopted")
        self.assertIsNotNone(self.stored().finished_at)

    def test_only_an_import_since_the_start_of_the_first_load_shows_what_is_not_offered(self):
        self.stand_in.instead["homes"] = self.fail_step
        self.stops()
        started_at = self.stored().started_at
        self.stops()
        # Each run looks before its step and after it. The first run had not begun when it looked.
        self.assertEqual(self.stand_in.since, [None, started_at, started_at, started_at])

        FirstLoad.objects.all().delete()
        self.stand_in.loaded = set(StandIn.KEYS)
        self.stand_in.since.clear()
        self.start()
        self.assertEqual(self.stand_in.since, [None])

    def fail_step(self):
        raise CommandError("The file could not be read")


class LeftoverTests(FirstLoadTestCase):
    """A county without published homes that has rows or a candidate stops the command (#696)."""

    def assert_stops_unchanged(self, *words: str) -> None:
        self.stops("harris".title(), *words, "Nothing was removed")
        self.assertFalse(FirstLoad.objects.exists())
        self.assertEqual(self.stand_in.ran, [])

    def test_rows_in_a_table_of_the_county_stop_it(self):
        PropertyRecord.objects.create(account_number="P1")
        self.assert_stops_unchanged("property record")
        self.assertEqual(PropertyRecord.objects.count(), 1)

    def test_rows_in_each_shared_tax_table_stop_it(self):
        rows = {
            "assessment histor": lambda: AssessmentHistory(
                county="harris", account_number="P1", tax_year=2026
            ),
            "tax unit rate": lambda: TaxUnitRate(
                county="harris", tax_unit_code="1", tax_year=2026, adopted_rate=1
            ),
            "property jurisdiction exemption": lambda: PropertyJurisdictionExemption(
                county="harris", account_number="P1", tax_year=2026, tax_unit_code="1"
            ),
        }
        for name, row in rows.items():
            with self.subTest(name):
                stored = row()
                stored.save()
                self.assert_stops_unchanged(name)
                stored.delete()

    def test_rows_of_another_county_do_not(self):
        AssessmentHistory.objects.create(county="brazos", account_number="P1", tax_year=2026)
        TaxUnitRate.objects.create(
            county="brazos", tax_unit_code="1", tax_year=2026, adopted_rate=1
        )
        PropertyJurisdictionExemption.objects.create(
            county="brazos", account_number="P1", tax_year=2026, tax_unit_code="1"
        )

        self.start()

        self.assertIsNotNone(self.stored().finished_at)

    def test_an_unpublished_candidate_stops_it_and_an_ended_one_does_not(self):
        operation = ImportOperation.objects.create(county="harris", intent="full")
        candidate = ImportCandidate.objects.create(
            county="harris", operation=operation, storage_schema="unused"
        )
        for state in ("preparing", "prepared", "awaiting_review", "approved", "blocked"):
            with self.subTest(state):
                ImportCandidate.objects.filter(pk=candidate.pk).update(state=state)
                self.assert_stops_unchanged("candidate")
        for state in ("rejected", "superseded"):
            with self.subTest(state):
                ImportCandidate.objects.filter(pk=candidate.pk).update(state=state)
                FirstLoad.objects.all().delete()
                self.stand_in.loaded.clear()
                self.start()
                self.assertIsNotNone(self.stored().finished_at)


class EndedStepTests(FirstLoadTestCase):
    def fail_with(self, error: BaseException, key: str = "rates") -> None:
        def fail():
            raise error

        self.stand_in.instead[key] = fail

    def test_a_failed_step_ends_the_run_and_the_next_one_tries_the_missing_parts(self):
        other = StandIn("brazos")
        self.counties.append(other)
        self.fail_with(ValueError("The file is\0 damaged"))

        message = self.stops("Rates", "The file is", "damaged")

        self.assertNotIn("Homes", message)
        self.assertEqual((self.stand_in.ran, other.ran), (["homes", "rates"], []))
        load = self.stored()
        self.assertEqual((load.running_step, load.finished_at), ("", None))
        self.assertEqual(
            self.states(), {"homes": "loaded", "rates": "missing", "history": "missing"}
        )
        self.assertIn("damaged", self.part("rates")["reason"])
        self.assertEqual([part["tries"] for part in load.parts], [0, 1, 0])

        self.stops()
        self.assertEqual(self.part("rates")["tries"], 2)
        self.stand_in.instead.clear()
        self.stand_in.ran.clear()
        self.start()
        self.assertEqual(self.stand_in.ran, ["rates", "history"])
        self.assertEqual(self.part("rates")["reason"], "")
        self.assertIsNotNone(self.stored().finished_at)
        self.assertEqual(other.ran, ["homes", "rates", "history"])

    def test_a_step_that_ends_normally_without_its_part_has_failed(self):
        self.stand_in.instead["rates"] = lambda: None

        self.stops("Rates", "not in the database")

        self.assertEqual(self.stand_in.ran, ["homes", "rates"])
        self.assertIsNone(self.stored().finished_at)

    def test_a_step_whose_data_is_there_has_not_failed_whatever_it_raised(self):
        def loads_and_fails():
            self.stand_in.loaded.add("rates")
            raise CommandError("The last check failed")

        self.stand_in.instead["rates"] = loads_and_fails

        output = self.start()

        self.assertEqual(self.stand_in.ran, ["homes", "rates", "history"])
        self.assertIsNotNone(self.stored().finished_at)
        self.assertIn(
            "None of its parts is missing, although it ended with an error: The last check failed",
            output,
        )

    def test_what_is_not_offered_is_stored_and_does_not_keep_the_load_open(self):
        self.report("rates", NOT_OFFERED, "Not adopted yet")

        output = self.start()

        self.assertEqual(self.stand_in.ran, ["homes", "rates", "history"])
        self.assertEqual(
            (self.part("rates")["state"], self.part("rates")["reason"]),
            ("not_offered", "Not adopted yet"),
        )
        self.assertIsNotNone(self.stored().finished_at)
        self.assertIn("Rates: not offered: Not adopted yet", output)

    def report(self, key: str, state: PartState, reason: str) -> None:
        self.stand_in.instead[key] = lambda: [
            Part(key, key.title(), key, state, reason, self.stand_in.year)
        ]

    def test_a_missing_part_that_its_step_explains_lets_the_next_step_run(self):
        self.report("rates", MISSING, "The source has no file")

        self.stops("Rates", "The source has no file")

        self.assertEqual(self.stand_in.ran, ["homes", "rates", "history"])
        self.assertIsNone(self.stored().finished_at)

    def test_not_offered_is_kept_for_the_same_year_only(self):
        self.report("rates", NOT_OFFERED, "Not adopted yet")
        self.fail_with(CommandError("no"), "history")
        self.stops()
        self.stand_in.ran.clear()
        self.stops()
        self.assertEqual(self.stand_in.ran, ["history"])
        self.assertEqual(self.states()["rates"], "not_offered")

        self.stand_in.year = 2027
        self.stand_in.ran.clear()
        self.stops()

        self.assertEqual(self.stand_in.ran, ["rates", "history"])

    def test_a_part_that_failed_once_and_was_loaded_is_loaded_again_when_its_data_is_gone(self):
        self.fail_with(CommandError("no"), "history")
        self.fail_with(CommandError("no"))
        self.stops()
        del self.stand_in.instead["rates"]
        self.stops()
        self.assertEqual(self.states()["rates"], "loaded")
        self.stand_in.loaded.remove("rates")
        self.stand_in.instead.clear()
        self.stand_in.ran.clear()

        self.start()

        self.assertEqual(self.stand_in.ran, ["rates", "history"])
        self.assertIsNotNone(self.stored().finished_at)

    def test_a_part_that_waits_for_another_is_not_tried(self):
        self.stand_in.waiting = {"rates", "history"}

        self.stops("Rates", "History")

        self.assertEqual(self.stand_in.ran, ["homes"])
        self.assertEqual(self.part("rates")["tries"], 0)

    def test_an_interruption_leaves_the_mark_and_the_next_run_stops_and_removes_nothing(self):
        for interruption in (KeyboardInterrupt(), SystemExit(1)):
            with self.subTest(type(interruption).__name__):
                self.fail_with(interruption)
                with self.assertRaises(type(interruption)):
                    self.start()
                self.assertEqual(self.stored().running_step, "rates")
                before = FirstLoad.objects.values().get()
                self.stand_in.instead.clear()
                self.stand_in.ran.clear()

                message = self.stops("rates step", "cut off", "Nothing was removed")

                self.assertIn("Missing: Rates, History (Not loaded yet)", message)
                self.assertIn("docs/guides/import-facts/harris.md", message)
                self.assertEqual(self.stand_in.ran, [])
                self.assertEqual(FirstLoad.objects.values().get(), before)
                FirstLoad.objects.all().delete()
                self.stand_in.loaded.clear()

    def test_an_interruption_that_a_failed_cleanup_hides_counts_too(self):
        def interrupted():
            try:
                raise KeyboardInterrupt
            except KeyboardInterrupt:
                raise ValueError("The cleanup failed")  # noqa: B904

        self.stand_in.instead["rates"] = interrupted
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(self.stored().running_step, "rates")

    def test_a_marked_step_does_not_matter_when_every_part_is_there(self):
        def commits_and_dies():
            self.stand_in.loaded.add("history")
            raise KeyboardInterrupt

        self.stand_in.instead["history"] = commits_and_dies
        with self.assertRaises(KeyboardInterrupt):
            self.start()
        self.assertEqual(self.stored().running_step, "history")
        self.stand_in.ran.clear()

        self.start()

        self.assertEqual(self.stand_in.ran, [])
        self.assertEqual(self.stored().running_step, "")
        self.assertIsNotNone(self.stored().finished_at)

    def test_a_step_that_lost_its_database_session_has_failed_and_is_not_cut_off(self):
        def loses_session():
            end_session()
            FirstLoad.objects.count()

        self.stand_in.instead["rates"] = loses_session

        self.stops("Rates")

        self.assertEqual(self.stored().running_step, "")
        self.assertEqual(self.part("rates")["tries"], 1)

    def test_a_step_that_loaded_its_part_and_lost_its_session_at_the_end_is_over(self):
        def loses_session():
            self.stand_in.loaded.add("rates")
            end_session()

        self.stand_in.instead["rates"] = loses_session

        self.start()

        self.assertIsNotNone(self.stored().finished_at)


class RunnerLockTests(FirstLoadTestCase):
    WAITING = "Another first load is running"

    def test_a_second_runner_waits_and_then_reads_the_state_afresh(self):
        other = self.take_runner_lock()

        def first_one_finishes():
            self.assertEqual((self.stand_in.looks, self.stand_in.ran), (0, []))
            if self.sleeps == 3:
                FirstLoad.objects.create(
                    county="harris", origin="began_from_empty", finished_at="2026-12-31T00:00Z"
                )
                other.terminate()

        self.during_sleep = first_one_finishes

        output = self.start()

        self.assertEqual((self.sleeps, output.count(self.WAITING)), (3, 1))
        self.assertEqual((self.stand_in.looks, self.stand_in.ran), (0, []))

    def test_a_restart_of_the_database_does_not_end_the_wait(self):
        """It ends every other session: the one that waits and the one that has the lock."""
        self.take_runner_lock()

        def restarts():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                )
                self.assertEqual(cursor.fetchall(), [(True,), (True,)])

        self.during_sleep = restarts

        self.start()

        self.assertEqual(self.sleeps, 1)
        self.assertEqual(self.stand_in.ran, ["homes", "rates", "history"])

    def test_the_lock_is_held_during_a_step_and_free_afterwards(self):
        def is_taken():
            with self.assertRaises(AssertionError):
                self.take_runner_lock()
            self.stand_in.loaded.add("homes")

        self.stand_in.instead["homes"] = is_taken

        self.start()

        self.take_runner_lock()

    def test_a_lock_lost_during_a_step_is_taken_again_and_no_step_runs_twice(self):
        def loses_lock():
            self.end_lock_session()
            self.stand_in.loaded.add("homes")

        self.stand_in.instead["homes"] = loses_lock
        real = self.stand_in.parts

        def holding_the_lock(since):
            with self.assertRaises(AssertionError):
                self.take_runner_lock()
            return real(since)

        self.stand_in.parts = holding_the_lock

        output = self.start()

        self.assertEqual(self.stand_in.ran, ["homes", "rates", "history"])
        self.assertIsNotNone(self.stored().finished_at)
        self.assertIn("lost its database session", output)

    def test_a_restart_of_the_database_between_two_steps_does_not_end_the_run(self):
        """It ends both sessions, here just before the runner stores that the first step is over."""
        real = self.stand_in.parts

        def restarted_afterwards(since):
            parts = real(since)
            if self.stand_in.looks == 2:
                self.end_lock_session()
                end_session()
            return parts

        self.stand_in.parts = restarted_afterwards

        self.start()

        self.assertEqual(self.stand_in.ran, ["homes", "rates", "history"])
        self.assertIsNotNone(self.stored().finished_at)

    def test_a_session_lost_as_the_runner_looks_what_its_step_left_does_not_end_the_run(self):
        def ends():
            end_session()
            FirstLoad.objects.count()

        def ended_before():
            end_session()
            with self.assertRaises(OperationalError):
                FirstLoad.objects.count()
            FirstLoad.objects.count()

        def ends_with_a_database_that_restarts():
            self.end_lock_session()
            allow_connections(False)
            ends()

        self.addCleanup(allow_connections, True)
        self.during_sleep = lambda: allow_connections(True)
        for lose in (ends, ended_before, ends_with_a_database_that_restarts):
            with self.subTest(lose.__name__):
                FirstLoad.objects.all().delete()
                self.stand_in = StandIn()
                self.counties = [self.stand_in]
                real = self.stand_in.parts

                def lost_while_reading(since, real=real, lose=lose):
                    parts = real(since)
                    FirstLoad.objects.count()  # as a real county reads from the database
                    if self.stand_in.looks == 2:
                        lose()
                    return parts

                self.stand_in.parts = lost_while_reading

                self.start()

                self.assertEqual(self.stand_in.ran, ["homes", "rates", "history"])
                self.assertEqual(self.stored().running_step, "")
                self.assertIsNotNone(self.stored().finished_at)

    def test_a_runner_stops_when_another_one_has_the_lock_that_it_lost(self):
        def is_replaced():
            self.end_lock_session()
            self.replacement = self.take_runner_lock()
            self.stand_in.loaded.add("homes")

        self.stand_in.instead["homes"] = is_replaced

        self.stops("another one has started", "start the command again")

        self.assertEqual(self.stand_in.ran, ["homes"])
        self.assert_the_next_run_goes_on()

    def test_a_runner_that_loses_its_lock_as_it_looks_what_its_step_left_stops_too(self):
        real = self.stand_in.parts

        def replaced_afterwards(since):
            parts = real(since)
            if self.stand_in.looks == 2:
                self.end_lock_session()
                self.replacement = self.take_runner_lock()
                end_session()  # as a restart of the database does
            return parts

        self.stand_in.parts = replaced_afterwards

        self.stops("another one has started")

        self.assertEqual(self.stand_in.ran, ["homes"])
        self.assert_the_next_run_goes_on()

    def assert_the_next_run_goes_on(self) -> None:
        """Its step ended by itself, so the next runner does not take it for a cut-off one."""
        self.assertEqual(self.stored().running_step, "")
        self.replacement.terminate()
        self.stand_in.instead.clear()
        self.stand_in.ran.clear()
        self.start()
        self.assertEqual(self.stand_in.ran, ["rates", "history"])

    def test_a_finish_that_another_runner_stored_meanwhile_stays(self):
        """It ran while this one had lost its lock, and found no part missing."""

        def is_finished_by_another():
            self.end_lock_session()
            FirstLoad.objects.update(
                running_step="", finished_at="2026-12-31T00:00Z", parts=["what the other found"]
            )
            raise CommandError("no")

        self.stand_in.instead["homes"] = is_finished_by_another

        self.assertIn("finished on 2026-12-31", self.start())

        self.assertEqual(self.stand_in.ran, ["homes"])
        self.assertEqual(self.stored().parts, ["what the other found"])

    def test_the_lock_is_checked_between_reading_the_state_and_changing_it(self):
        """Another runner does everything while this one reads which parts are there."""
        real = self.stand_in.parts

        def replaced_while_reading(since):
            parts = real(since)
            if self.stand_in.looks == 1:
                self.end_lock_session()
                FirstLoad.objects.create(
                    county="harris", origin="began_from_empty", finished_at="2026-12-31T00:00Z"
                )
            return parts

        self.stand_in.parts = replaced_while_reading

        self.start()

        self.assertEqual(self.stand_in.ran, [])


class CountyWriterTests(FirstLoadTestCase):
    def writer(self, *, stopped: bool = False) -> tuple[ImportOperation, WorkerSession]:
        """Another import that has the county writer, or has stopped without giving it back."""
        operation = ImportOperation.objects.create(county="harris", intent="cleanup")
        session = self.other_session()
        session.hold_county_writer(operation)
        if stopped:
            session.terminate()
        return operation, session

    def release(self) -> None:
        CountyWriter.objects.update(operation=None, backend_pid=None)

    def test_an_import_that_runs_is_waited_out_before_anything_is_decided(self):
        operation, _ = self.writer()
        PropertyRecord.objects.create(account_number="P1")

        def it_ends():
            self.assertFalse(FirstLoad.objects.exists())
            if self.sleeps == 3:
                PropertyRecord.objects.all().delete()
                self.stand_in.loaded.add("homes")
                self.release()

        self.during_sleep = it_ends

        output = self.start()

        self.assertEqual(self.stand_in.ran, ["rates", "history"])
        self.assertEqual(self.stored().origin, "adopted")
        self.assertEqual(output.count(str(operation.pk)), 1)

    def test_an_import_that_starts_just_before_the_step_is_waited_out_and_is_no_try(self):
        def refused():
            self.stand_in.instead.clear()
            self.writer()
            with audited_operation("harris", "rates"):
                self.fail("The county is taken")

        self.stand_in.instead["rates"] = refused
        marks = []

        def it_ends():
            marks.append(self.stored().running_step)
            self.release()

        self.during_sleep = it_ends

        self.start()

        self.assertEqual(self.stand_in.ran, ["homes", "rates", "rates", "history"])
        self.assertEqual(marks, [""])
        self.assertEqual(self.part("rates")["tries"], 0)

    def test_a_writer_that_reads_as_stopped_for_a_moment_is_waited_out(self):
        self.writer(stopped=True)
        self.during_sleep = self.release

        self.start()

        self.assertIsNotNone(self.stored().finished_at)

    def test_homes_of_an_import_that_ends_while_the_parts_are_read_are_not_loaded_again(self):
        self.writer()
        real = self.stand_in.parts

        def published_just_afterwards(since):
            parts = real(since)
            if self.stand_in.looks == 1:
                self.stand_in.loaded.add("homes")
                self.release()
            return parts

        self.stand_in.parts = published_just_afterwards
        self.during_sleep = lambda: None

        self.start()

        self.assertEqual(self.stand_in.ran, ["rates", "history"])
        self.assertEqual(self.stored().origin, "adopted")

    def test_a_step_that_ends_while_its_writer_is_looked_at_was_not_cut_off(self):
        """The step is of a runner that lost its lock. Its writer reads as stopped for a moment."""
        self.writer(stopped=True)
        FirstLoad.objects.create(county="harris", origin="began_from_empty", running_step="homes")

        def it_ends():
            self.stand_in.loaded.add("homes")
            self.release()
            FirstLoad.objects.update(running_step="")

        self.during_sleep = it_ends

        self.start()

        self.assertEqual(self.stand_in.ran, ["rates", "history"])

    def test_a_writer_of_a_stopped_import_ends_the_run_and_stores_nothing(self):
        operation, _ = self.writer(stopped=True)
        self.during_sleep = lambda: None

        self.stops("Recovery required", str(operation.pk), "Nothing was removed")

        self.assertFalse(FirstLoad.objects.exists())
        self.assertEqual(self.stand_in.ran, [])

    def test_a_step_that_finds_a_stopped_import_has_failed(self):
        def refused():
            raise WriterConflict("harris", None, uncertain=True)

        self.stand_in.instead["homes"] = refused

        self.stops("Recovery required")

        self.assertEqual((self.stored().running_step, self.part("homes")["tries"]), ("", 1))
