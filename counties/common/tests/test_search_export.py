"""The search export's row limit, and what the search page says about it, in every county."""

from __future__ import annotations

import csv
import io
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.core.paginator import Paginator
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.brazos.adapter import BrazosAdapter
from counties.brazos.models import (
    BrazosPropertySnapshot,
    PropertyAccount,
    PropertyExtraFeature,
    PropertyLand,
    SnapshotOutcome,
)
from counties.common import views
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord

#: Each county's URL name prefix, its key column's label and the search that finds its rows.
SEARCHES = (
    ("", "Account Number", {"zip_code": "77433", "sort": "owner_name", "dir": "desc"}),
    ("brazos_", "Prop ID", {"zip_code": "77845", "sort": "owner_name", "dir": "desc"}),
)


def create_homes(count):
    """``count`` homes in each county, each with a building or land and a feature.

    Owner names run against the order of creation, so only a sort by owner gives the page's order.
    """
    owners = [f"OWNER {(index * 7919) % 100_003:06d}" for index in range(count)]
    homes = PropertyRecord.objects.bulk_create(
        PropertyRecord(
            is_residential=True,
            is_data_ready=True,
            address=f"{index} Export St",
            zipcode="77433",
            owner_name=owner,
            account_number=f"H{index:06d}",
            street_number=str(index),
            street_name="Export St",
            assessed_value=100000 + index,
        )
        for index, owner in enumerate(owners)
    )
    BuildingDetail.objects.bulk_create(
        BuildingDetail(
            property=home,
            account_number=home.account_number,
            building_number=1,
            bedrooms=index % 1000,
        )
        for index, home in enumerate(homes)
    )
    ExtraFeature.objects.bulk_create(
        ExtraFeature(
            property=home,
            account_number=home.account_number,
            feature_code="POOL",
            feature_description=f"Pool {home.account_number}",
        )
        for home in homes
    )

    BrazosPropertySnapshot.objects.create(
        tax_year=2025,
        outcome=SnapshotOutcome.COMPLETED,
        cad_source_year=2025,
        gis_source_year=2025,
    )
    accounts = PropertyAccount.objects.bulk_create(
        PropertyAccount(
            prop_id=f"{index:012d}",
            tax_year=2025,
            owner_name=owner,
            situs_address=f"{index} EXPORT ST",
            situs_zip="77845",
        )
        for index, owner in enumerate(owners)
    )
    PropertyLand.objects.bulk_create(
        PropertyLand(
            prop_id=account.prop_id, tax_year=2025, land_seq=1, land_value=index, acreage=1
        )
        for index, account in enumerate(accounts)
    )
    PropertyExtraFeature.objects.bulk_create(
        PropertyExtraFeature(prop_id=account.prop_id, tax_year=2025, feature_type="POOL")
        for account in accounts
    )


class SearchExportTests(TestCase):
    def _export(self, prefix, search):
        """The export's rows, as dictionaries by column label."""
        response = self.client.get(reverse(f"{prefix}export_csv"), search)
        self.assertEqual(response.status_code, 200)
        return list(csv.DictReader(io.StringIO(response.content.decode())))

    def _page(self, prefix, search):
        """The search page's export link and its whole text, spaces collapsed."""
        response = self.client.get(reverse(f"{prefix}index"), search)
        self.assertEqual(response.status_code, 200)
        page = BeautifulSoup(response.content, "html.parser")
        (link,) = page.find_all("a", href=lambda href: "export/" in (href or ""))
        return " ".join(link.text.split()), " ".join(page.text.split())

    def _keys_on_pages(self, prefix, search):
        """Every result's key, in the order the search's pages show them."""
        keys = []
        number, pages = 1, 1
        while number <= pages:
            context = self.client.get(
                reverse(f"{prefix}index"), {**search, "page": str(number)}
            ).context
            key = context["columns"][0].key
            keys += [row[key] for row in context["results"]]
            pages = context["page_obj"].paginator.num_pages
            number += 1
        return keys

    def test_1001_results_export_in_full_in_the_order_of_the_page(self):
        create_homes(1001)
        for prefix, key_label, search in SEARCHES:
            with self.subTest(county=prefix):
                exported = [row[key_label] for row in self._export(prefix, search)]

                self.assertEqual(len(set(exported)), 1001)
                self.assertEqual(exported, self._keys_on_pages(prefix, search))

    def test_every_part_has_its_own_homes_and_details(self):
        create_homes(5)
        with patch.object(views, "EXPORT_CSV_PART_ROWS", 2):
            for prefix, key_label, search in SEARCHES:
                with self.subTest(county=prefix):
                    rows = self._export(prefix, search)

                    self.assertEqual(
                        [row[key_label] for row in rows], self._keys_on_pages(prefix, search)
                    )
                    for row in rows:
                        index = int(row[key_label].lstrip("H"))
                        if prefix:
                            self.assertEqual(row["Land Value"], f"{index}.00")
                        else:
                            self.assertEqual(row["Bedrooms"], str(index))
                            self.assertEqual(row["Features"], f"Pool H{index:06d}")

    def test_above_the_limit_the_file_is_cut_and_the_page_says_so(self):
        create_homes(5)
        with patch.object(views, "EXPORT_CSV_MAX_ROWS", 4):
            for prefix, key_label, search in SEARCHES:
                with self.subTest(county=prefix):
                    exported = [row[key_label] for row in self._export(prefix, search)]
                    button, text = self._page(prefix, search)

                    self.assertEqual(exported, self._keys_on_pages(prefix, search)[:4])
                    self.assertEqual(button, "Export First 4 Results to CSV")
                    self.assertIn("5 properties match, but an export holds only 4.", text)
                    self.assertIn("Narrow the search to get a complete file.", text)

    def test_a_search_that_the_export_refuses_is_offered_no_cut_file(self):
        create_homes(5)
        with patch.object(views, "EXPORT_CSV_MAX_ROWS", 4):
            for prefix, text_filter in (("", "last_name"), ("brazos_", "owner_name")):
                with self.subTest(county=prefix):
                    refused = {text_filter: "OW"}
                    button, text = self._page(prefix, refused)

                    response = self.client.get(reverse(f"{prefix}export_csv"), refused)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("5 total results", text)
                    self.assertEqual(button, "Export All Results to CSV")
                    self.assertNotIn("an export holds only", text)

    def test_the_rows_of_an_export_come_from_the_search_queryset(self):
        """An adapter may read what its search query adds to a record, on the page and here."""
        create_homes(1)
        prefix, _key_label, search = SEARCHES[1]
        with patch.object(
            BrazosAdapter, "search_rows", autospec=True, side_effect=BrazosAdapter.search_rows
        ) as search_rows:
            self._page(prefix, search)
            self._export(prefix, search)

        page, export = (call.args[1][0] for call in search_rows.call_args_list)
        self.assertEqual(page.__dict__.keys(), export.__dict__.keys())

    def test_at_the_limit_the_file_is_whole_and_the_page_shows_no_notice(self):
        create_homes(5)
        with patch.object(views, "EXPORT_CSV_MAX_ROWS", 5):
            for prefix, _key_label, search in SEARCHES:
                with self.subTest(county=prefix):
                    button, text = self._page(prefix, search)

                    self.assertEqual(len(self._export(prefix, search)), 5)
                    self.assertEqual(button, "Export All Results to CSV")
                    self.assertNotIn("an export holds only", text)

    def test_the_limit_is_50000_rows(self):
        create_homes(1)
        for prefix, _key_label, search in SEARCHES:
            with self.subTest(county=prefix):
                with patch.object(Paginator, "count", 50_000):
                    button, _text = self._page(prefix, search)
                self.assertEqual(button, "Export All Results to CSV")

                with patch.object(Paginator, "count", 55_371):
                    button, text = self._page(prefix, search)
                self.assertEqual(button, "Export First 50,000 Results to CSV")
                self.assertIn("55,371 properties match, but an export holds only 50,000.", text)

    def test_the_notice_needs_no_further_count(self):
        create_homes(5)
        with patch.object(views, "EXPORT_CSV_MAX_ROWS", 4):
            for prefix, _key_label, search in SEARCHES:
                with self.subTest(county=prefix):
                    with CaptureQueriesContext(connection) as captured:
                        self._page(prefix, search)

                    counts = [q["sql"] for q in captured if "COUNT(*)" in q["sql"]]
                    self.assertEqual(len(counts), 1)

    def test_the_query_count_grows_with_the_parts_and_not_with_the_rows(self):
        create_homes(6)

        def queries(prefix, search, limit, part_rows):
            with (
                patch.object(views, "EXPORT_CSV_MAX_ROWS", limit),
                patch.object(views, "EXPORT_CSV_PART_ROWS", part_rows),
                CaptureQueriesContext(connection) as captured,
            ):
                self.assertEqual(len(self._export(prefix, search)), limit)
            return len(captured)

        for prefix, _key_label, search in SEARCHES:
            with self.subTest(county=prefix):
                one_part = queries(prefix, search, 2, 6)
                self.assertEqual(queries(prefix, search, 6, 6), one_part)

                per_part = queries(prefix, search, 4, 2) - one_part
                self.assertGreater(per_part, 0)
                self.assertEqual(queries(prefix, search, 6, 2), one_part + 2 * per_part)
