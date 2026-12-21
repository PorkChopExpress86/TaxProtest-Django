"""Index coverage on the Harris building and extra-feature tables (#154).

A plain index whose columns are a leading prefix of a unique constraint's index
duplicates it and slows every staging clone and cutover insert. The lookups
those plain indexes served must still be index-backed.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from django.db import connection, models
from django.test import TestCase, TransactionTestCase

from counties.common.candidate_staging import staged_candidate_schema
from counties.common.import_writers import county_writer
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.etl_pipeline.candidate import HarrisCandidatePort
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.similarity import find_similar_properties

PARTIAL_LAT_LON_INDEX = "prop_lat_lon_queryable_idx"


def _index_columns(model: type[models.Model], *, unique: bool) -> list[list[str]]:
    """Return the ordered columns of each unique, or each plain, index on ``model``."""
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, model._meta.db_table)
    if unique:
        return [c["columns"] for c in constraints.values() if c["unique"]]
    return [c["columns"] for c in constraints.values() if c["index"] and not c["unique"]]


def _query_plan(sql: str, params: list[object]) -> str:
    """EXPLAIN ``sql`` with sequential scans off.

    On a table without representative statistics every index costs the same, and the
    planner's pick then follows whatever statistics earlier tests or autovacuum left. A
    test that asserts which index wins seeds its own rows and ANALYZEs them first.
    """
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL enable_seqscan = off")
        cursor.execute(f"EXPLAIN {sql}", params)
        return "\n".join(row[0] for row in cursor.fetchall())


class RedundantIndexTests(TestCase):
    def test_unique_constraint_prefixes_have_no_duplicate_plain_index(self) -> None:
        duplicated_prefixes = {
            BuildingDetail: ["account_number", "building_number"],
            ExtraFeature: ["account_number", "feature_code"],
        }
        for model, columns in duplicated_prefixes.items():
            with self.subTest(table=model._meta.db_table):
                self.assertNotIn(columns, _index_columns(model, unique=False))

    def test_unique_constraints_are_unchanged(self) -> None:
        expected = {
            BuildingDetail: ["account_number", "building_number"],
            ExtraFeature: ["account_number", "feature_code", "feature_number", "source_ordinal"],
        }
        for model, columns in expected.items():
            with self.subTest(table=model._meta.db_table):
                self.assertIn(columns, _index_columns(model, unique=True))

    def test_lookups_on_former_index_columns_still_use_an_index(self) -> None:
        lookups = [
            (
                f"SELECT * FROM {BuildingDetail._meta.db_table} "
                "WHERE account_number = %s AND building_number = %s",
                ["0000000000001", 1],
            ),
            (
                f"SELECT * FROM {ExtraFeature._meta.db_table} "
                "WHERE account_number = %s AND feature_code = %s",
                ["0000000000001", "RG1"],
            ),
        ]
        for sql, params in lookups:
            with self.subTest(sql=sql):
                plan = _query_plan(sql, params)
                self.assertRegex(plan, r"Index (Only )?Scan|Bitmap Index Scan", plan)


def _index_def(schema: str, table: str, index_name: str) -> str | None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = %s AND tablename = %s AND indexname = %s",
            [schema, table, index_name],
        )
        row = cursor.fetchone()
    return row[0] if row else None


class PropertyRecordSpatialIndexTests(TestCase):
    def test_partial_lat_lon_index_exists_with_expected_definition(self) -> None:
        self.assertLessEqual(len(PARTIAL_LAT_LON_INDEX.encode("utf-8")), 63)

        table = PropertyRecord._meta.db_table
        indexdef = _index_def("public", table, PARTIAL_LAT_LON_INDEX)
        self.assertIsNotNone(indexdef)
        assert indexdef is not None
        self.assertIn("USING btree (latitude, longitude)", indexdef)
        self.assertIn("WHERE", indexdef)
        for token in (
            "is_data_ready",
            "is_residential",
            "(latitude IS NOT NULL)",
            "(longitude IS NOT NULL)",
        ):
            self.assertIn(token, indexdef)

        plain_columns = _index_columns(PropertyRecord, unique=False)
        self.assertIn(["latitude"], plain_columns)
        self.assertIn(["longitude"], plain_columns)

    def _seed_harris_extent_rows(self, count: int = 5000) -> None:
        """Rows scattered over Harris County's extent, half of them data-ready, then ANALYZE.

        Positions span production's range (about 0.67 degrees of latitude by 1.04 of
        longitude), in an order unrelated to either. With real statistics, one scan of the
        partial index applies both coordinate ranges and the readiness predicate, where the
        best alternative ANDs bitmaps from the plain latitude and longitude indexes; the
        partial index costs about half as much. ANALYZE samples every row of a table this
        small, so the column statistics do not depend on earlier tests. Index bloat that
        earlier tests' rolled-back inserts leave behind narrows the margin, but does not
        close it.
        """
        PropertyRecord.objects.bulk_create(
            PropertyRecord(
                account_number=f"BBOX{number:06d}",
                is_residential=True,
                is_data_ready=number % 2 == 1,
                latitude=Decimal("29.5")
                + Decimal((number * 7919) % count) * Decimal("0.67") / count,
                longitude=Decimal("-95.96")
                + Decimal((number * 104729) % count) * Decimal("1.04") / count,
            )
            for number in range(count)
        )
        with connection.cursor() as cursor:
            cursor.execute(f"ANALYZE {PropertyRecord._meta.db_table}")

    def test_bounding_box_query_uses_partial_index(self) -> None:
        self._seed_harris_extent_rows()
        table = PropertyRecord._meta.db_table
        sql = (
            f"SELECT id FROM {table} "
            "WHERE is_residential = true AND is_data_ready = true "
            "AND latitude IS NOT NULL AND longitude IS NOT NULL "
            "AND latitude >= %s AND latitude <= %s "
            "AND longitude >= %s AND longitude <= %s"
        )
        plan = _query_plan(
            sql,
            [
                Decimal("29.7900000"),
                Decimal("29.8100000"),
                Decimal("-95.5100000"),
                Decimal("-95.4900000"),
            ],
        )
        self.assertIn(PARTIAL_LAT_LON_INDEX, plan)
        self.assertRegex(plan, r"Index (Only )?Scan|Bitmap Index Scan", plan)

    def test_null_coordinates_do_not_break_queries_or_similarity(self) -> None:
        PropertyRecord.objects.create(
            account_number="NULLLAT000001",
            address="1 Null Lat St",
            city="Houston",
            zipcode="77040",
            is_residential=True,
            is_data_ready=True,
            latitude=None,
            longitude=Decimal("-95.5000000"),
        )
        PropertyRecord.objects.create(
            account_number="NULLLON000001",
            address="2 Null Lon St",
            city="Houston",
            zipcode="77040",
            is_residential=True,
            is_data_ready=True,
            latitude=Decimal("29.8000000"),
            longitude=None,
        )
        subject = PropertyRecord.objects.create(
            account_number="SUBJ000000001",
            address="3 Subject St",
            city="Houston",
            zipcode="77040",
            is_residential=True,
            is_data_ready=True,
            latitude=Decimal("29.8000000"),
            longitude=Decimal("-95.5000000"),
        )
        valid_comp = PropertyRecord.objects.create(
            account_number="COMP000000001",
            address="4 Comp St",
            city="Houston",
            zipcode="77040",
            is_residential=True,
            is_data_ready=True,
            latitude=Decimal("29.8010000"),
            longitude=Decimal("-95.5000000"),
        )
        for rec in (subject, valid_comp):
            BuildingDetail.objects.create(
                property=rec,
                account_number=rec.account_number,
                building_number=1,
                heat_area=Decimal("2000"),
                is_active=True,
            )

        results = find_similar_properties(subject.account_number, max_results=50, min_score=0.0)
        self.assertEqual(
            [r["property"].account_number for r in results], [valid_comp.account_number]
        )


class PropertyRecordSpatialIndexStagingTests(TransactionTestCase):
    def tearDown(self) -> None:
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.filter(county="harris"):
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')
        super().tearDown()

    def test_candidate_staging_clones_partial_index_identically(self) -> None:
        table = PropertyRecord._meta.db_table
        public_def = _index_def("public", table, PARTIAL_LAT_LON_INDEX)
        self.assertIsNotNone(public_def)
        assert public_def is not None

        operation = ImportOperation.objects.create(county="harris", intent="full")
        candidate = ImportCandidate.objects.create(
            county="harris",
            operation=operation,
            storage_schema=f"harris_candidate_{uuid4().hex}",
        )
        tables = HarrisCandidatePort.tables
        with (
            county_writer(operation),
            staged_candidate_schema(
                "harris",
                candidate,
                tables.models,
                foreign_keys=tables.deferred_keys,
                seed=False,
            ),
        ):
            pass

        staged_def = _index_def(candidate.storage_schema, table, PARTIAL_LAT_LON_INDEX)
        self.assertIsNotNone(staged_def)
        assert staged_def is not None
        normalized_staged = staged_def.replace(
            f" ON {candidate.storage_schema}.{table} ", f" ON public.{table} "
        )
        self.assertEqual(normalized_staged, public_def)
