"""Case-insensitive search queryset tests for Harris (PostgreSQL ILIKE / pg_trgm)."""

from django.db import connection
from django.db.backends.sqlite3.base import DatabaseWrapper as SQLiteDatabaseWrapper
from django.test import TestCase

from counties.harris.models import PropertyRecord
from counties.harris.query import build_property_search_queryset


def _create_property(
    account_number: str,
    *,
    address: str = "100 Main St",
    street_name: str = "Main St",
    zipcode: str = "77003",
    owner_name: str = "Alice Smith",
    street_number: str = "100",
) -> PropertyRecord:
    return PropertyRecord.objects.create(
        account_number=account_number,
        is_residential=True,
        is_data_ready=True,
        address=address,
        city="Houston",
        zipcode=zipcode,
        owner_name=owner_name,
        street_number=street_number,
        street_name=street_name,
        value=250000,
    )


class HarrisSearchQueryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.st_charles = _create_property(
            "H001",
            address="1700 St Charles St",
            street_name="St Charles St",
            zipcode="77003",
            owner_name="Smith Jane",
            street_number="1700",
        )
        cls.smith_john = _create_property(
            "H002",
            address="2200 Elm Ave",
            street_name="Elm Ave",
            zipcode="77003",
            owner_name="Smith John",
            street_number="2200",
        )
        cls.other_zip = _create_property(
            "H003",
            address="3300 Oak Rd",
            street_name="Oak Rd",
            zipcode="77099",
            owner_name="Smith Jane",
            street_number="3300",
        )
        cls.wildcard_percent = _create_property(
            "H004",
            address="100% Real St",
            street_name="100% Real",
            zipcode="770%1",
            owner_name="Lee 100% Trust",
            street_number="100",
        )
        cls.wildcard_percent_decoy = _create_property(
            "H005",
            address="1000 Real St",
            street_name="1000 Real",
            zipcode="77001",
            owner_name="Lee 1000 Trust",
            street_number="1000",
        )
        cls.wildcard_underscore = _create_property(
            "H006",
            address="UNIT_A Pine St",
            street_name="UNIT_A Pine",
            zipcode="77_02",
            owner_name="O_BRIEN PAT",
            street_number="10",
        )
        cls.wildcard_underscore_decoy = _create_property(
            "H007",
            address="UNITXA Pine St",
            street_name="UNITXA Pine",
            zipcode="77902",
            owner_name="OXBRIEN PAT",
            street_number="11",
        )
        cls.wildcard_backslash = _create_property(
            "H008",
            address=r"BLK\12 Cedar Ln",
            street_name=r"Cedar\Ln",
            zipcode=r"77\04",
            owner_name=r"A\B HOLDINGS",
            street_number="12",
        )
        cls.wildcard_backslash_decoy = _create_property(
            "H009",
            address="BLK12 Cedar Ln",
            street_name="CedarLn",
            zipcode="7704",
            owner_name="AB HOLDINGS",
            street_number="13",
        )

    def _accounts(self, params: dict[str, str]) -> set[str]:
        return set(build_property_search_queryset(params).values_list("account_number", flat=True))

    def test_case_insensitive_substring_for_all_five_filters(self):
        cases = [
            ({"address": "1700 st charles"}, {"H001"}),
            ({"street_name": "st charles"}, {"H001"}),
            ({"zip_code": "77003"}, {"H001", "H002"}),
            ({"last_name": "smith"}, {"H001", "H002", "H003"}),
            ({"first_name": "jane"}, {"H001", "H003"}),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                self.assertEqual(self._accounts(params), expected)

    def test_combined_filters_use_and(self):
        self.assertEqual(
            self._accounts({"last_name": "smith", "first_name": "jane"}),
            {"H001", "H003"},
        )
        self.assertEqual(
            self._accounts({"last_name": "smith", "first_name": "jane", "zip_code": "77003"}),
            {"H001"},
        )

    def test_like_metacharacters_match_literally(self):
        cases = [
            ({"address": "100%"}, {"H004"}),
            ({"street_name": "100%"}, {"H004"}),
            ({"zip_code": "770%"}, {"H004"}),
            ({"last_name": "100%"}, {"H004"}),
            ({"address": "unit_a"}, {"H006"}),
            ({"street_name": "unit_a"}, {"H006"}),
            ({"zip_code": "77_02"}, {"H006"}),
            ({"first_name": "o_brien"}, {"H006"}),
            ({"address": r"blk\12"}, {"H008"}),
            ({"street_name": r"cedar\ln"}, {"H008"}),
            ({"zip_code": r"77\04"}, {"H008"}),
            ({"last_name": r"a\b"}, {"H008"}),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                self.assertEqual(self._accounts(params), expected)

    def test_short_queries_return_matching_rows(self):
        self.assertEqual(self._accounts({"address": "17"}), {"H001"})
        self.assertEqual(self._accounts({"street_name": "st"}), {"H001"})
        self.assertEqual(self._accounts({"zip_code": "99"}), {"H003"})
        self.assertEqual(self._accounts({"first_name": "jo"}), {"H002"})

    def test_empty_and_whitespace_params_are_ignored(self):
        all_accounts = {f"H00{i}" for i in range(1, 10)}
        self.assertEqual(
            self._accounts(
                {
                    "address": "",
                    "street_name": "   ",
                    "zip_code": "\t",
                    "last_name": " ",
                    "first_name": "",
                }
            ),
            all_accounts,
        )

    def test_postgresql_sql_emits_ilike_without_upper(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL SQL assertion requires PostgreSQL backend")

        params = {
            "address": "1700 St Charles",
            "street_name": "St Charles",
            "zip_code": "77003",
            "last_name": "Smith",
            "first_name": "Jane",
        }
        qs = build_property_search_queryset(params)
        sql, sql_params = qs.query.sql_with_params()

        self.assertEqual(sql.count(" ILIKE "), 5, sql)
        self.assertNotIn("UPPER(", sql)
        self.assertNotIn("LIKE UPPER(", sql)
        self.assertEqual(
            sql_params,
            (
                "%1700 St Charles%",
                "%St Charles%",
                "%77003%",
                "%Smith%",
                "%Jane%",
            ),
        )

    def test_postgresql_sql_escapes_like_metacharacters(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL SQL assertion requires PostgreSQL backend")

        qs = build_property_search_queryset({"address": r"100%_a\b"})
        sql, sql_params = qs.query.sql_with_params()

        self.assertIn(" ILIKE ", sql)
        self.assertEqual(sql_params[-1], r"%100\%\_a\\b%")

    def test_postgresql_explain_uses_ilike_without_upper(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL EXPLAIN assertion requires PostgreSQL backend")

        qs = build_property_search_queryset({"address": "1700 St Charles"})
        plan = qs.explain()

        self.assertIn("~~*", plan)
        self.assertNotIn("upper(", plan.lower())

    def test_non_postgresql_backend_falls_back_to_icontains(self):
        sqlite_conn = SQLiteDatabaseWrapper(
            {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
        )
        qs = build_property_search_queryset({"address": "1700 St Charles"})
        compiler = qs.query.get_compiler(connection=sqlite_conn)
        sql, sql_params = compiler.as_sql()

        self.assertNotIn(" ILIKE ", sql)
        self.assertIn("LIKE", sql)
        self.assertEqual(sql_params[-1], "%1700 St Charles%")
