"""The readiness refresh writes only the properties whose readiness changes."""

from decimal import Decimal

from django.db import connection, transaction
from django.test import TestCase

from counties.harris.etl_pipeline.readiness import ReadinessSummary, refresh_property_readiness
from counties.harris.models import BuildingDetail, PropertyRecord


def property_row_versions() -> dict[str, str]:
    """Where each property row's current version is stored. Writing a row moves it, even
    when the write changes no value and stays inside the test's own transaction."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT account_number, ctid::text FROM data_propertyrecord")
        return dict(cursor.fetchall())


class ReadinessRefreshTests(TestCase):
    def setUp(self):
        self.add_property("STEADY")
        self.add_property("PAIR", buildings=2)
        self.add_property("SUBJECT")
        self.add_property("NOBUILDING", buildings=0)
        self.add_property("OFFICE", is_residential=False)
        self.first_run = refresh_property_readiness()

    def add_property(self, account, *, buildings=1, is_residential=True) -> None:
        prop = PropertyRecord.objects.create(
            account_number=account, address=f"{account} ST", is_residential=is_residential
        )
        for number in range(1, buildings + 1):
            self.add_building(prop, number)

    def add_building(self, prop, number) -> None:
        BuildingDetail.objects.create(
            property=prop,
            account_number=prop.account_number,
            building_number=number,
            bedrooms=3,
            bathrooms=Decimal("2.0"),
        )

    def refresh(self) -> tuple[ReadinessSummary, set[str]]:
        """Refresh, and return the summary with the accounts whose rows were rewritten."""
        before = property_row_versions()
        summary = refresh_property_readiness()
        after = property_row_versions()
        self.assertEqual(after.keys(), before.keys())
        return summary, {account for account in after if after[account] != before[account]}

    def assert_ready(self, summary: ReadinessSummary, accounts: set[str]) -> None:
        """Exactly ``accounts`` are ready, and the summary counts each of them once."""
        ready = PropertyRecord.objects.filter(is_data_ready=True)
        self.assertEqual(set(ready.values_list("account_number", flat=True)), accounts)
        self.assertEqual(summary.ready_properties_set, len(accounts))

    def test_a_repeat_refresh_rewrites_nothing(self):
        summary, rewritten = self.refresh()

        self.assertEqual(rewritten, set())
        self.assertEqual(summary.ready_properties_cleared, 0)
        self.assert_ready(summary, {"STEADY", "PAIR", "SUBJECT"})

    def test_a_property_that_stops_qualifying_is_the_only_row_rewritten(self):
        building = BuildingDetail.objects.filter(account_number="SUBJECT")
        subject = PropertyRecord.objects.filter(account_number="SUBJECT")
        causes = {
            "building becomes inactive": lambda: building.update(is_active=False),
            "building loses its bedroom count": lambda: building.update(bedrooms=None),
            "building loses its bathroom count": lambda: building.update(bathrooms=None),
            "building is deleted": building.delete,
            "property stops being residential": lambda: subject.update(is_residential=False),
        }
        for cause, apply in causes.items():
            with self.subTest(cause), transaction.atomic():
                apply()

                summary, rewritten = self.refresh()

                self.assertEqual(rewritten, {"SUBJECT"})
                self.assertEqual(summary.ready_properties_cleared, 1)
                self.assert_ready(summary, {"STEADY", "PAIR"})
                transaction.set_rollback(True)

    def test_a_property_that_starts_to_qualify_is_the_only_row_rewritten(self):
        self.add_building(PropertyRecord.objects.get(account_number="NOBUILDING"), 1)

        summary, rewritten = self.refresh()

        self.assertEqual(rewritten, {"NOBUILDING"})
        self.assertEqual(summary.ready_properties_cleared, 0)
        self.assert_ready(summary, {"STEADY", "PAIR", "SUBJECT", "NOBUILDING"})

    def test_losing_one_of_two_qualifying_buildings_rewrites_nothing(self):
        BuildingDetail.objects.filter(account_number="PAIR", building_number=2).update(
            is_active=False
        )

        summary, rewritten = self.refresh()

        self.assertEqual(rewritten, set())
        self.assertEqual(summary.ready_properties_cleared, 0)
        self.assert_ready(summary, {"STEADY", "PAIR", "SUBJECT"})

    def test_a_first_run_counts_each_ready_property_once(self):
        self.assertEqual(
            self.first_run,
            ReadinessSummary(
                properties_evaluated=5,
                residential_properties=4,
                ready_properties_cleared=0,
                ready_properties_set=3,
            ),
        )
        self.assert_ready(self.first_run, {"STEADY", "PAIR", "SUBJECT"})

    def test_a_run_with_several_changes_counts_every_ready_property(self):
        BuildingDetail.objects.filter(account_number="PAIR").update(bedrooms=None)
        self.add_building(PropertyRecord.objects.get(account_number="NOBUILDING"), 1)
        self.add_building(PropertyRecord.objects.get(account_number="NOBUILDING"), 2)
        PropertyRecord.objects.filter(account_number="OFFICE").update(is_residential=True)

        summary, rewritten = self.refresh()

        self.assertEqual(rewritten, {"PAIR", "NOBUILDING", "OFFICE"})
        self.assertEqual(summary.ready_properties_cleared, 1)
        self.assert_ready(summary, {"STEADY", "SUBJECT", "NOBUILDING", "OFFICE"})
