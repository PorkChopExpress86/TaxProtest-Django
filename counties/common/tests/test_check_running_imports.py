"""``check_running_imports`` tells a deploy whether it would cut off an import."""

import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import DatabaseError
from django.test import TransactionTestCase

from counties.common.candidate_lifecycle import apply
from counties.common.candidate_ports import published_identity
from counties.common.import_audit import audited_operation
from counties.common.import_review import ImportReviewRejected, checked_binding
from counties.common.import_states import CandidateState
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
from counties.common.tests.candidate_contract import (
    BrazosCandidateContract,
    HarrisCandidateContract,
)


def listing() -> str:
    output = StringIO()
    call_command("check_running_imports", stdout=output)
    return output.getvalue()


class CheckRunningImportsTests(TransactionTestCase):
    def test_nothing_is_running(self):
        self.assertEqual(listing(), "No import is running.\n")

    def test_a_running_import_of_any_county_and_kind_exits_3(self):
        for county, intent in (("harris", "assessment_history"), ("brazos", "tax_rates")):
            with (
                self.subTest(county),
                audited_operation(county, intent) as operation,
                self.assertRaises(CommandError) as raised,
            ):
                listing()

            self.assertEqual(raised.exception.returncode, 3)
            self.assertIn(f"{county} {intent} {operation.pk}", str(raised.exception))
        self.assertEqual(listing(), "No import is running.\n")

    def test_an_import_whose_worker_died_is_not_running(self):
        operation = ImportOperation.objects.create(county="harris", intent="full", status="running")
        CountyWriter.objects.create(county="harris", operation=operation, backend_pid=1)

        self.assertIn("No import is running.", listing())

    def candidate(self, state: str, **fields) -> ImportCandidate:
        operation = ImportOperation.objects.create(county="harris", intent="full")
        return ImportCandidate.objects.create(
            county="harris",
            operation=operation,
            state=state,
            storage_schema=f"c_{operation.pk.hex}",
            **fields,
        )

    def listed(self) -> list[str]:
        return [line for line in listing().splitlines() if "candidate" in line]

    def test_only_candidates_in_a_publishable_state_are_listed(self):
        for state in CandidateState:
            self.candidate(state, baseline=published_identity("harris"))

        self.assertEqual(
            [line.split()[2] for line in self.listed()],
            ["approved", "awaiting_review", "prepared"],
        )

    def test_a_candidate_compared_with_replaced_data_is_marked_out_of_date(self):
        old = self.candidate("prepared", baseline=published_identity("harris"))
        self.assertNotIn("out of date", self.listed()[0])

        self.candidate("published", property_source_year=2026)
        current = self.candidate("prepared", baseline=published_identity("harris"))

        lines = {line.split()[3].rstrip(","): line for line in self.listed()}
        self.assertTrue(lines[str(old.pk)].endswith(", out of date: cannot be published"))
        self.assertNotIn("out of date", lines[str(current.pk)])

    def test_a_list_that_fails_never_hides_a_running_import(self):
        """A deploy reads any exit code but 0 and 3 as "cannot tell" and goes ahead."""
        self.candidate("prepared")
        port = "counties.harris.etl_pipeline.candidate.HarrisCandidatePort.published"

        with patch(port, side_effect=DatabaseError("no such column")):
            self.assertEqual(
                listing(), "Candidates could not be listed: no such column\nNo import is running.\n"
            )
            with (
                audited_operation("brazos", "full"),
                self.assertRaises(CommandError) as raised,
            ):
                listing()

        self.assertEqual(raised.exception.returncode, 3)

    def test_the_whole_dataset_is_never_read(self):
        """Each check of a waiting deploy runs this, and hashing the live rows takes 20 seconds."""
        self.candidate("prepared")

        with patch(
            "counties.common.candidate_ports.compute_dataset_hash", side_effect=AssertionError
        ):
            self.assertEqual(len(self.listed()), 1)


class OutOfDateContract:
    """What the command calls out of date, publication refuses, for every county."""

    def test_a_candidate_left_behind_by_a_publication_is_out_of_date(self):
        with tempfile.TemporaryDirectory() as folder:
            left_behind = self.prepare(Path(folder))
            self.assertNotIn("out of date", listing())

            self.approve()
            apply(self.candidate, user=self.reviewer, reason="Publish the other candidate")

            (line,) = [line for line in listing().splitlines() if "candidate" in line]
            self.assertIn(str(left_behind.pk), line)
            self.assertTrue(line.endswith(", out of date: cannot be published"), line)
            with self.assertRaisesMessage(ImportReviewRejected, "Published baseline changed"):
                checked_binding(left_behind)


class HarrisOutOfDateTests(OutOfDateContract, HarrisCandidateContract, TransactionTestCase):
    pass


class BrazosOutOfDateTests(OutOfDateContract, BrazosCandidateContract, TransactionTestCase):
    pass
