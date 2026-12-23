"""``check_running_imports`` tells a deploy whether it would cut off an import."""

from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TransactionTestCase

from counties.common.import_audit import audited_operation
from counties.common.import_states import CandidateState
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation


class CheckRunningImportsTests(TransactionTestCase):
    def check(self) -> str:
        output = StringIO()
        call_command("check_running_imports", stdout=output)
        return output.getvalue()

    def test_nothing_is_running(self):
        self.assertEqual(self.check(), "No import is running.\n")

    def test_a_running_import_of_any_county_and_kind_exits_3(self):
        for county, intent in (("harris", "assessment_history"), ("brazos", "tax_rates")):
            with (
                self.subTest(county),
                audited_operation(county, intent) as operation,
                self.assertRaises(CommandError) as raised,
            ):
                self.check()

            self.assertEqual(raised.exception.returncode, 3)
            self.assertIn(f"{county} {intent} {operation.pk}", str(raised.exception))
        self.assertEqual(self.check(), "No import is running.\n")

    def test_an_import_whose_worker_died_is_not_running(self):
        operation = ImportOperation.objects.create(county="harris", intent="full", status="running")
        CountyWriter.objects.create(county="harris", operation=operation, backend_pid=1)

        self.assertIn("No import is running.", self.check())

    def test_only_candidates_that_can_still_be_published_are_listed(self):
        for state in CandidateState:
            operation = ImportOperation.objects.create(county="harris", intent="full")
            ImportCandidate.objects.create(
                county="harris", operation=operation, state=state, storage_schema=f"c_{state}"
            )

        listed = [line for line in self.check().splitlines() if "candidate" in line]

        self.assertEqual(
            [line.split()[2] for line in listed], ["approved", "awaiting_review", "prepared"]
        )
