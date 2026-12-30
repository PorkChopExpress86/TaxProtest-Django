"""The search export's row limit and order, and what the search page says about it."""

from __future__ import annotations

import csv
import dataclasses
import io
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.core.paginator import Paginator
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.brazoria import models as brazoria
from counties.brazoria.adapter import BrazoriaAdapter
from counties.brazos import models as brazos
from counties.brazos.adapter import BrazosAdapter
from counties.common import exports, views
from counties.harris.adapter import HarrisAdapter
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord

#: Each county's URL name prefix, its key column's label and the search that finds its rows.
SEARCHES = (
    ("", "Account Number", {"zip_code": "77433", "sort": "owner_name", "dir": "desc"}),
    ("brazos_", "Prop ID", {"zip_code": "77845", "sort": "owner_name", "dir": "desc"}),
    ("brazoria_", "Prop ID", {"zip_code": "77515", "sort": "owner_name", "dir": "desc"}),
)

#: What the page says in place of the export link, for a search that the export refuses.
REFUSED = (
    "To export, narrow the search: enter a whole 5-digit ZIP code, or at least 3 characters, not "
    "counting spaces, in one of the other search fields."
)
#: Each county's URL name prefix, its adapter, its owner field and the ZIP code of its homes.
COUNTIES = (
    ("", HarrisAdapter, "last_name", "77433"),
    ("brazos_", BrazosAdapter, "owner_name", "77845"),
    ("brazoria_", BrazoriaAdapter, "owner_name", "77515"),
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

    brazos.BrazosPropertySnapshot.objects.create(
        tax_year=2025, outcome="completed", cad_source_year=2025, gis_source_year=2025
    )
    brazoria.BrazoriaPropertySnapshot.objects.create(
        tax_year=2025, outcome="completed", cad_source_year=2025
    )
    for county, zip_code in ((brazos, "77845"), (brazoria, "77515")):
        accounts = county.PropertyAccount.objects.bulk_create(
            county.PropertyAccount(
                prop_id=f"{index:012d}",
                tax_year=2025,
                owner_name=owner,
                situs_address=f"{index} EXPORT ST",
                situs_zip=zip_code,
            )
            for index, owner in enumerate(owners)
        )
        county.PropertyLand.objects.bulk_create(
            county.PropertyLand(
                prop_id=account.prop_id, tax_year=2025, land_seq=1, land_value=index, acreage=1
            )
            for index, account in enumerate(accounts)
        )
        county.PropertyExtraFeature.objects.bulk_create(
            county.PropertyExtraFeature(prop_id=account.prop_id, tax_year=2025, feature_type="POOL")
            for account in accounts
        )


def create_equal_harris_homes(count):
    """``count`` homes alike in every column that a search sorts by, as the units of one building.

    They are stored in descending order of account number. Returns the numbers in ascending order.
    """
    accounts = [f"U{index:06d}" for index in range(count)]
    PropertyRecord.objects.bulk_create(
        PropertyRecord(
            is_residential=True,
            is_data_ready=True,
            address="1 Tower St",
            zipcode="77057",
            owner_name="TOWER LP",
            account_number=account,
            street_number="1",
            street_name="Tower St",
            assessed_value=100000,
            building_area=900,
        )
        for account in reversed(accounts)
    )
    return accounts


class SearchExportTests(TestCase):
    def _export(self, prefix, search):
        """The export's rows, as dictionaries by column label."""
        response = self.client.get(reverse(f"{prefix}export_csv"), search)
        self.assertEqual(response.status_code, 200)
        return list(csv.DictReader(io.StringIO(response.content.decode())))

    def _links_and_text(self, prefix, search):
        """The texts of the search page's export links and of the whole page, spaces collapsed."""
        response = self.client.get(reverse(f"{prefix}index"), search)
        self.assertEqual(response.status_code, 200)
        page = BeautifulSoup(response.content, "html.parser")
        links = page.find_all("a", href=lambda href: "export/" in (href or ""))
        return [" ".join(link.text.split()) for link in links], " ".join(page.text.split())

    def _page(self, prefix, search):
        """The search page's one export link and its whole text, spaces collapsed."""
        (link,), text = self._links_and_text(prefix, search)
        return link, text

    def _assert_refused(self, prefix, search):
        links, text = self._links_and_text(prefix, search)
        self.assertIn("Showing page 1 of 1", text)
        self.assertEqual(links, [])
        self.assertIn(REFUSED, text)
        self.assertEqual(self.client.get(reverse(f"{prefix}export_csv"), search).status_code, 400)

    def _assert_accepted(self, prefix, search):
        links, text = self._links_and_text(prefix, search)
        self.assertEqual(links, ["Export All Results to CSV"])
        self.assertNotIn("To export, narrow the search", text)
        self.assertTrue(self._export(prefix, search))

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
            for prefix, _adapter, text_filter, _zip_code in COUNTIES:
                with self.subTest(county=prefix):
                    refused = {text_filter: "OW"}
                    self._assert_refused(prefix, refused)

                    _links, text = self._links_and_text(prefix, refused)
                    self.assertIn("5 total results", text)
                    self.assertNotIn("an export holds only", text)

    def test_a_refused_search_says_what_an_export_needs_until_it_is_added(self):
        create_homes(2)
        for prefix, _adapter, owner, zip_code in COUNTIES:
            # "R 0" has 3 characters with its space.
            for refused in ({owner: "OW"}, {owner: "R 0"}, {"zip_code": zip_code[:3]}):
                with self.subTest(county=prefix, search=refused):
                    self._assert_refused(prefix, refused)
                    self._assert_accepted(prefix, {**refused, "zip_code": zip_code})
                    self._assert_accepted(prefix, {**refused, "address": "xport"})

    def test_the_page_and_the_export_name_the_same_least_number_of_characters(self):
        create_homes(1)
        with (
            patch.object(exports, "EXPORT_MIN_TEXT_FILTER_LENGTH", 4),
            patch.object(views, "EXPORT_MIN_TEXT_FILTER_LENGTH", 4),
        ):
            for prefix, _adapter, owner, _zip_code in COUNTIES:
                with self.subTest(county=prefix):
                    _links, text = self._links_and_text(prefix, {owner: "OWN"})
                    self.assertIn("at least 4 characters, not counting spaces", text)
                    response = self.client.get(reverse(f"{prefix}export_csv"), {owner: "OWN"})
                    self.assertContains(
                        response, "at least 4 non-space characters", status_code=400
                    )

    def test_a_county_without_a_search_export_shows_no_link_and_no_sentence(self):
        create_homes(1)
        reverse("export_csv")  # Loads the URLs, which leave out the route of a county without one.
        for prefix, adapter, owner, zip_code in COUNTIES:
            profile = dataclasses.replace(adapter.profile, supports_search_export=False)
            for search in ({"zip_code": zip_code}, {owner: "OW"}):
                with (
                    self.subTest(county=prefix, search=search),
                    patch.object(adapter, "profile", profile),
                ):
                    links, text = self._links_and_text(prefix, search)
                    self.assertIn("Showing page 1 of 1", text)
                    self.assertEqual(links, [])
                    # A link without an address would not be among the links.
                    self.assertNotIn("Results to CSV", text)
                    self.assertNotIn("To export, narrow the search", text)

    def test_a_posted_search_gives_the_page_without_results_or_their_links(self):
        """Every link is built from the address, so a search from elsewhere would not match them."""
        create_homes(3)
        with patch.object(views, "RESULTS_PER_PAGE", 1):
            for prefix, _key_label, search in SEARCHES:
                url = reverse(f"{prefix}index")
                # On page 2, a search has an export link, sort links and both page links.
                sent = {**search, "page": "2"}
                for method, results in (("get", 1), ("post", 0)):
                    with self.subTest(county=prefix, method=method):
                        response = getattr(self.client, method)(url, sent)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(len(response.context["results"]), results)
                        page = BeautifulSoup(response.content, "html.parser")
                        links = [link["href"] for link in page.find_all("a", href=True)]
                        for part in ("export/", "sort=", "page=1", "page=3"):
                            self.assertEqual(any(part in link for link in links), results > 0, part)

    def test_a_refused_search_runs_the_queries_of_an_accepted_one(self):
        create_homes(5)
        for prefix, _adapter, owner, _zip_code in COUNTIES:
            with self.subTest(county=prefix):
                counts = []
                for search in ({owner: "OWNER"}, {owner: "OW"}):
                    with CaptureQueriesContext(connection) as captured:
                        self._links_and_text(prefix, search)
                    counts.append(len(captured))
                self.assertEqual(counts[0], counts[1])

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

    def test_equal_harris_homes_are_on_the_pages_once_and_by_account_number(self):
        # PostgreSQL may return rows that tie in another order for each page, and so lose some.
        accounts = create_equal_harris_homes(401)
        sort_keys = [c.sort_key for c in HarrisAdapter.profile.search_columns if c.sort_key]
        self.assertGreater(len(sort_keys), 1)
        for sort_key in sort_keys:
            for direction in ("asc", "desc"):
                with self.subTest(sort=sort_key, direction=direction):
                    search = {"zip_code": "77057", "sort": sort_key, "dir": direction}
                    self.assertEqual(self._keys_on_pages("", search), accounts)

    def test_equal_harris_homes_are_exported_in_the_order_of_the_pages(self):
        # With no more than 400 of them, the order in which they are stored can hide the fault.
        create_equal_harris_homes(401)
        for direction in ("asc", "desc"):
            with self.subTest(direction=direction):
                search = {"zip_code": "77057", "sort": "zipcode", "dir": direction}
                exported = [row["Account Number"] for row in self._export("", search)]
                self.assertEqual(exported, self._keys_on_pages("", search))
