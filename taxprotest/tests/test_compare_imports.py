"""Contract tests for scripts/compare_imports.py, which compares two versions of an import."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import tracemalloc
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from django.apps import apps
from django.core.management import CommandError, call_command
from django.db import connection
from django.db.models import Model, UniqueConstraint
from django.db.models.expressions import DatabaseDefault
from django.test import SimpleTestCase, TransactionTestCase
from django.test.utils import override_settings

from counties.brazoria import models as brazoria
from counties.brazoria.tests.helpers import (
    PROP,
    YEAR,
    edit_member,
    write_cad_archive,
    write_parcel_zip,
)
from counties.brazos.tests.test_bcad_archives import BcadArchiveTestCase
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation
from counties.common.tax_models import (
    AssessmentHistory,
    PropertyJurisdictionExemption,
    TaxUnitRate,
)
from counties.harris import models as harris
from counties.harris.tests.hcad_imports import MixedYearTestCase

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "compare_imports.py"
_spec = importlib.util.spec_from_file_location("compare_imports", _SCRIPT)
assert _spec is not None and _spec.loader is not None
compare_imports = importlib.util.module_from_spec(_spec)
sys.modules["compare_imports"] = compare_imports
_spec.loader.exec_module(compare_imports)

ACCOUNTS = "brazoria_cad_propertyaccount"
FEATURES = "brazoria_cad_propertyextrafeature"
OWNER = "A. Owner"


class TwoDatabases:
    """Copies of the test's own database, which the comparison reads as the old and new version."""

    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        # An imported dataset needs no more than its server; the database name comes from each call.
        settings = connection.settings_dict
        self.server = (
            f"postgresql://{settings['USER']}:{settings['PASSWORD']}"
            f"@{settings['HOST']}:{settings['PORT'] or 5432}/"
        )
        self.run_id = uuid4().hex

    def copy(self, name: str) -> str:
        """Copy the test's database as it is now, and drop the copy after the test."""
        database = f"compare_{self.run_id}_{name}"
        source = str(connection.settings_dict["NAME"])
        connection.close()  # PostgreSQL copies only a database that nobody is connected to.
        self.administer(f'CREATE DATABASE "{database}" TEMPLATE "{source}"')
        self.addCleanup(  # type: ignore[attr-defined]
            self.administer, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'
        )
        return database

    def administer(self, statement: str) -> None:
        admin = psycopg2.connect(self.server + "postgres")
        try:
            admin.autocommit = True
            with admin.cursor() as cursor:
                cursor.execute(statement)
        finally:
            admin.close()

    def sql(self, database: str, statement: str, values: Sequence[object] = ()) -> None:
        session = psycopg2.connect(self.server + database)
        try:
            with session, session.cursor() as cursor:
                cursor.execute(statement, values)
        finally:
            session.close()

    def compare(self, *arguments: str) -> int:
        """Run the script and keep what it printed in ``output``."""
        output = StringIO()
        with (
            redirect_stdout(output),
            redirect_stderr(output),
            patch.dict(os.environ, {"DATABASE_URL": self.server + "unused"}),
        ):
            status = compare_imports.main(list(arguments))
        self.output = output.getvalue()
        return status


class ComparisonTests(TwoDatabases, TransactionTestCase):
    """Rows written by hand, one difference at a time."""

    def setUp(self) -> None:
        super().setUp()
        self.old = self.copy("old")
        self.new = self.copy("new")
        # The versions number their rows differently.
        for model in (brazoria.PropertyAccount, harris.PropertyRecord, ImportAuditEntry):
            table = model._meta.db_table
            self.sql(self.new, f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), 700)")

    def insert(self, database: str, model: type[Model], **values: Any) -> None:
        row = model(**values)
        # The database fills an identifier that is not given, and a column with a default there.
        fields = [
            field
            for field in model._meta.concrete_fields
            if not isinstance(getattr(row, field.attname), DatabaseDefault)
            and (not field.primary_key or getattr(row, field.attname) is not None)
        ]
        self.sql(
            database,
            f"INSERT INTO {model._meta.db_table} ({', '.join(str(f.column) for f in fields)}) "
            f"VALUES ({', '.join(['%s'] * len(fields))})",
            [field.get_db_prep_save(field.pre_save(row, True), connection) for field in fields],
        )

    def both(self, model: type[Model], **values: Any) -> None:
        for database in (self.old, self.new):
            self.insert(database, model, **values)

    def operation(self, database: str, **values: Any) -> ImportOperation:
        operation = ImportOperation(
            **{"county": "brazoria", "intent": "annual", "status": "published", **values}
        )
        self.insert(database, ImportOperation, **self.values(operation))
        self.sql(database, "UPDATE data_importoperation SET finished_at = started_at")
        return operation

    def candidate(self, database: str, operation: ImportOperation, **values: Any) -> None:
        candidate = ImportCandidate(
            operation=operation,
            county=operation.county,
            storage_schema=f"{operation.county}_candidate_{uuid4().hex}",
            **values,
        )
        self.insert(database, ImportCandidate, **self.values(candidate))
        self.schema = candidate.storage_schema

    def values(self, row: Model) -> dict[str, Any]:
        return {field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}

    def account(self, database: str, prop_id: str = PROP, **values: Any) -> None:
        self.insert(
            database,
            brazoria.PropertyAccount,
            **{"prop_id": prop_id, "tax_year": 2026, "owner_name": OWNER, **values},
        )

    def fill(self, *databases: str) -> None:
        """One row in each table that a property import of Brazoria writes, and its operation."""
        home = {"prop_id": PROP, "tax_year": 2026}
        for database in databases or (self.old, self.new):
            self.account(database)
            self.insert(database, brazoria.PropertyLand, **home, land_seq=1)
            self.insert(database, brazoria.PropertyImprovement, **home, imp_id="1")
            self.insert(database, brazoria.PropertyImprovementDetail, **home, imp_id="1")
            self.insert(database, brazoria.PropertyBuildingCharacteristic, **home, imp_id="1")
            self.feature(database)
            self.insert(
                database,
                PropertyJurisdictionExemption,
                county="brazoria",
                account_number=PROP,
                tax_year=2026,
                tax_unit_code="GBC",
            )
            self.operation(database)

    def feature(self, database: str, value: str = "1P1") -> None:
        self.insert(
            database,
            brazoria.PropertyExtraFeature,
            prop_id=PROP,
            imp_id="1",
            tax_year=2026,
            feature_type="Fireplace",
            feature_value=value,
        )

    def compare_property(self, *options: str) -> int:
        return self.compare("brazoria", "property", self.old, self.new, *options)

    def assert_same(self) -> None:
        self.assertEqual(self.compare_property(), 0, self.output)

    def assert_differs(self, *texts: str, options: Sequence[str] = ()) -> None:
        self.assertEqual(self.compare_property(*options), 1, self.output)
        for text in texts:
            self.assertIn(text, self.output)

    # What is the same.

    def test_the_same_rows_under_other_identifiers_and_times_are_the_same(self):
        self.fill()

        self.assert_same()

        self.assertIn("No differences in 7 rows of 7 tables", self.output)
        self.assertRegex(self.output, rf"public\.{ACCOUNTS}: 1 row\b.*the same")

    # One difference in the rows.

    def test_a_changed_value_is_named_with_its_table_key_column_and_both_values(self):
        self.fill()
        self.sql(self.new, f"UPDATE {ACCOUNTS} SET owner_name = 'B. Owner'")

        self.assert_differs(
            f"public.{ACCOUNTS}: 1 difference",
            f"changed: prop_id='{PROP}', tax_year='2026': owner_name: "
            "old 'A. Owner', new 'B. Owner'",
            "1 difference in all",
        )

    def test_a_row_that_only_one_version_has_is_missing_or_extra(self):
        self.fill()
        self.account(self.old, "8")
        self.account(self.new, "9")

        self.assert_differs(
            f"public.{ACCOUNTS}: 2 differences",
            "missing in new: prop_id='8', tax_year='2026'",
            "extra in new: prop_id='9', tax_year='2026'",
        )

    def test_a_stored_decimal_with_another_last_digit_differs(self):
        self.fill()
        for database, area in ((self.old, "1.10"), (self.new, "1.11")):
            self.sql(database, f"UPDATE {ACCOUNTS} SET living_area = %s", [Decimal(area)])

        self.assert_differs("living_area: old '1.10', new '1.11'")

    def test_null_and_an_empty_text_differ(self):
        self.fill()
        self.sql(self.old, f"ALTER TABLE {ACCOUNTS} ALTER situs_city DROP NOT NULL")
        self.sql(self.old, f"UPDATE {ACCOUNTS} SET situs_city = NULL")

        self.assert_differs("situs_city: old NULL, new ''")

    def test_a_time_that_only_one_version_stored_differs(self):
        self.fill()
        self.sql(self.new, f"ALTER TABLE {ACCOUNTS} ALTER ingested_at DROP NOT NULL")
        self.sql(self.new, f"UPDATE {ACCOUNTS} SET ingested_at = NULL")

        self.assert_differs("ingested_at: old '(a value)', new NULL")

    def test_a_key_with_null_or_an_empty_text_is_not_mixed_up(self):
        for database in (self.old, self.new):
            self.operation(database, county="harris")
            for number, account in enumerate(("10", "2", "é", "Z", "a"), start=1):
                self.insert(
                    database,
                    harris.PropertyRecord,
                    account_number=account,
                    address="1 MAIN",
                )
                parent = f"(SELECT id FROM data_propertyrecord WHERE account_number = '{account}')"
                for building in ("NULL", "NULL", str(number)):
                    self.sql(
                        database,
                        "INSERT INTO data_buildingdetail (property_id, account_number, "
                        "building_number, building_type, building_style, building_class, "
                        "quality_code, condition_code, foundation_type, exterior_wall, "
                        "roof_cover, roof_type, is_active, import_batch_id, created_at, "
                        f"updated_at) VALUES ({parent}, %s, {building}, '', '', '', '', '', '', "
                        "'', '', '', true, '', now(), now())",
                        [account],
                    )
                self.sql(
                    database,
                    "INSERT INTO data_extrafeature (property_id, account_number, feature_code, "
                    "source_ordinal, feature_description, quality_code, condition_code, "
                    f"is_active, import_batch_id, created_at, updated_at) VALUES ({parent}, %s, "
                    "'POOL', 1, '', '', '', true, '', now(), now())",
                    [account],
                )

        self.assertEqual(self.compare("harris", "property", self.old, self.new), 0, self.output)
        self.assertIn("public.data_buildingdetail: 15 rows", self.output)

        self.sql(
            self.new,
            "UPDATE data_buildingdetail SET bedrooms = 3 WHERE id = (SELECT min(id) FROM "
            "data_buildingdetail WHERE account_number = 'é' AND building_number IS NULL)",
        )
        self.assertEqual(self.compare("harris", "property", self.old, self.new), 1)
        # The two rows share a key, so nothing says which one changed.
        self.assertIn("public.data_buildingdetail: 2 differences", self.output)
        self.assertIn("missing in new: account_number='é', building_number=NULL", self.output)

        self.sql(self.new, "UPDATE data_buildingdetail SET bedrooms = NULL")
        self.sql(
            self.new,
            "UPDATE data_buildingdetail SET property_id = (SELECT id FROM data_propertyrecord "
            "WHERE account_number = 'a') WHERE building_number = 1",
        )
        self.assertEqual(self.compare("harris", "property", self.old, self.new), 1)
        self.assertIn(
            "changed: account_number='10', building_number='1': property_id: "
            "old \"account_number='10'\", new \"account_number='a'\"",
            self.output,
        )

    def test_a_table_without_a_unique_key_compares_whole_rows_and_their_copies(self):
        self.fill()
        self.feature(self.old)
        self.feature(self.old, "2P2")
        self.feature(self.new, "3P3")

        self.assert_differs(f"public.{FEATURES}: 3 differences")

        lines = [line for line in self.output.splitlines() if "feature_value=" in line]
        self.assertEqual(len(lines), 3, self.output)
        for line, start, value, copies in zip(
            lines,
            ("missing in new", "missing in new", "extra in new"),
            ("1P1", "2P2", "3P3"),
            ("(old has 2 copies, new has 1)", "", ""),
            strict=True,
        ):
            self.assertIn(start, line)
            self.assertIn(f"feature_value='{value}'", line)
            self.assertIn("detail_seq='0'", line)
            self.assertTrue(line.endswith(copies), line)

    def test_rows_without_a_partner_do_not_shift_the_rows_after_them(self):
        """Both sides are read in one order, which a language's own alphabet would change."""
        self.fill()
        for database, alone in ((self.old, "C"), (self.new, "b")):
            for account in ("10", "2", "B", "a", "D", "d", "é", "z", alone):
                self.account(database, account)

        self.assert_differs(
            f"public.{ACCOUNTS}: 2 differences",
            "missing in new: prop_id='C'",
            "extra in new: prop_id='b'",
        )

    def test_null_and_an_empty_text_are_told_apart_in_a_table_without_a_key(self):
        self.fill()
        old = ((1, None), (1, ""), (1, "1"), (2, None), (2, "1"))
        for database, values in ((self.old, old), (self.new, ((1, ""), (2, None)))):
            self.sql(database, f"ALTER TABLE {FEATURES} ALTER feature_value DROP NOT NULL")
            for sequence, value in values:
                self.feature(database)
                self.sql(
                    database,
                    f"UPDATE {FEATURES} SET detail_seq = %s, feature_value = %s "
                    f"WHERE id = (SELECT max(id) FROM {FEATURES})",
                    [sequence, value],
                )

        self.assert_differs(f"public.{FEATURES}: 3 differences", "feature_value=NULL")
        self.assertNotIn("extra in new", self.output)

    def test_rows_of_another_county_are_left_out_and_a_missing_county_is_found(self):
        self.fill()
        unit = {"tax_year": 2026, "tax_unit_code": "GBC", "adopted_rate": Decimal("0.01")}
        self.insert(self.old, TaxUnitRate, county="brazos", **unit)

        self.assert_same()

        self.insert(self.old, TaxUnitRate, county="brazoria", **unit)
        self.assert_differs("missing in new: tax_year='2026', tax_unit_code='GBC'")

    def test_rows_in_another_order_are_reported_by_themselves(self):
        self.fill()
        for database, accounts in ((self.old, ("8", "9")), (self.new, ("9", "8"))):
            for account in accounts:
                self.account(database, account)

        self.assert_differs(
            f"public.{ACCOUNTS}: 1 difference\n  row order: row 2 by id is prop_id='8', "
            "tax_year='2026' in old and prop_id='9', tax_year='2026' in new",
            "1 difference in all",
        )

    def test_it_counts_every_difference_and_says_that_it_shows_only_some(self):
        self.fill()
        for number in range(20):
            self.account(self.old, f"9{number:02}")

        self.assert_differs(f"public.{ACCOUNTS}: 20 differences", "... and 17 more missing rows")
        self.assertEqual(self.output.count("missing in new:"), 3)
        self.assert_differs("... and 19 more missing rows", options=("--examples", "1"))

    def test_copies_of_one_row_are_one_example_that_counts_each_copy(self):
        self.fill()
        for value in ("a", "a", "a", "a", "b"):
            self.feature(self.old, value)

        self.assert_differs(
            f"public.{FEATURES}: 5 differences",
            "(old has 4 copies, new has 0)",
            "... and 1 more missing rows",
            options=("--examples", "1"),
        )

    # Nothing passes without a comparison.

    def test_a_table_that_is_empty_on_both_sides_is_no_match(self):
        self.fill()
        for database in (self.old, self.new):
            self.sql(database, f"TRUNCATE {FEATURES}")

        self.assert_differs(f"public.{FEATURES}: 1 difference\n  empty in old and new, although")

        self.assertEqual(self.compare_property("--empty", FEATURES), 0, self.output)
        self.assertIn("empty in old and new, as --empty says", self.output)

    def test_a_table_said_to_be_empty_must_be_empty(self):
        self.fill()
        self.assert_differs(
            f"public.{FEATURES}: 1 difference\n  holds rows, but --empty names it",
            options=("--empty", FEATURES),
        )

    def test_empty_names_only_a_table_that_is_compared(self):
        with self.assertRaises(SystemExit) as stopped:
            self.compare_property("--empty", "no_such_table")
        self.assertEqual(stopped.exception.code, 2)

    def test_two_empty_databases_are_no_match(self):
        self.assert_differs(
            "no import operation of brazoria",
            f"public.{ACCOUNTS}: 1 difference\n  empty",
        )

    def test_a_table_that_a_database_lacks_is_reported(self):
        self.fill()
        self.sql(self.new, f"DROP TABLE {ACCOUNTS}")
        self.assert_differs(f"public.{ACCOUNTS}: 1 difference\n  not in new")

        self.sql(self.old, f"DROP TABLE {ACCOUNTS}")
        self.assert_differs(f"public.{ACCOUNTS}: 1 difference\n  not in old or new")

    def test_a_table_that_the_tool_does_not_know_is_reported(self):
        self.fill()
        self.sql(self.new, "CREATE TABLE brazoria_cad_newfacts (id int)")

        self.assert_differs(
            "public.brazoria_cad_newfacts: 1 difference\n  this tool does not know this table"
        )

    def test_a_column_that_one_version_lacks_is_reported(self):
        self.fill()
        self.sql(self.new, f"ALTER TABLE {ACCOUNTS} ADD pool_area int")

        self.assert_differs(f"public.{ACCOUNTS}: 1 difference\n  column pool_area is only in new")

    def test_a_database_is_not_compared_with_itself(self):
        self.fill()
        self.assertEqual(self.compare("brazoria", "property", self.old, self.old), 2)
        self.assertIn("the same database", self.output)

    def test_a_database_that_does_not_exist_stops_the_comparison(self):
        self.assertEqual(self.compare("brazoria", "property", self.old, "no_such_database"), 2)
        self.assertIn("no_such_database", self.output)

    # The operations.

    def test_a_missing_operation_is_reported(self):
        self.fill()
        self.operation(self.old)

        self.assert_differs("operations: 1 difference\n  2 in old, 1 in new")

    def test_evidence_and_warnings_are_compared_and_operation_ids_are_not(self):
        self.fill()
        for database in (self.old, self.new):
            self.sql(database, "TRUNCATE data_importoperation CASCADE")
            operation = ImportOperation(id=uuid4())
            path = f"/app/var/downloads/.imports/{operation.pk}/roll.zip"
            operation = self.operation(
                database,
                id=operation.pk,
                evidence={
                    "sources": [{"path": path, "sha256": "1"}],
                    "base_sources": {path: "2"},
                    "rows": 5,
                    "share": 0.5,
                },
                warnings=["first", "second"],
                publication_after={"sha256": uuid4().hex, "tax_year": 2026},
            )
            self.candidate(database, operation, state="published")
            self.insert(
                database,
                ImportAuditEntry,
                operation=operation,
                kind="publication",
                evidence={"operation_id": str(operation.pk)},
            )

        self.assert_same()

        self.sql(
            self.new,
            'UPDATE data_importoperation SET warnings = \'["second", "first"]\', '
            "evidence = jsonb_set(jsonb_set(evidence, '{rows}', '5.0'), '{sources,0,sha256}', "
            "'\"9\"') || '{\"share\": 0.50}', publication_after = '{\"tax_year\": 2026}'",
        )
        self.sql(self.new, "UPDATE data_importauditentry SET kind = 'recovery'")
        self.assert_differs(
            "operation 1 (annual): 7 differences",
            "warnings.0: old 'first', new 'second'",
            "evidence.rows: old 5, new 5.0",
            "evidence.share: old 0.5, new 0.50",
            "evidence.sources.0.sha256: old '1', new '9'",
            "publication_after.sha256: old '(a value)', new (absent)",
            "audit entry 1: kind: old 'publication', new 'recovery'",
            options=("--examples", "9"),
        )

    def evidence(self, old: dict[str, Any], new: dict[str, Any]) -> None:
        """Give each database one more import, with a candidate of this evidence."""
        for database, evidence in ((self.old, old), (self.new, new)):
            operation = self.operation(database)
            self.candidate(database, operation, state="published", evidence=evidence)

    def test_the_order_of_the_listed_positions_is_no_difference(self):
        self.fill()
        entries = [{"prop_id": prop_id, "coordinate_source_year": 2026} for prop_id in "1223"]
        self.evidence({"coordinate_provenance": entries}, {"coordinate_provenance": entries[::-1]})

        self.assert_same()

    def test_the_listed_positions_must_be_the_same_ones_as_often(self):
        self.fill()
        one, two, three = ({"prop_id": prop_id, "year": 2026} for prop_id in "123")
        self.evidence(
            {"coordinate_provenance": [one, two, two, three, three, three]},
            {"coordinate_provenance": [{**three, "year": 2025}, two, one, one, three]},
        )

        listed = "candidate.evidence.coordinate_provenance"
        self.assert_differs(
            "operation 2 (annual): 5 differences",
            f'{listed}: missing in new: {{"prop_id": "2", "year": 2026}}\n',
            f'{listed}: missing in new: {{"prop_id": "3", "year": 2026}} (2 times)',
            f'{listed}: extra in new: {{"prop_id": "1", "year": 2026}}\n',
            f'{listed}: extra in new: {{"prop_id": "3", "year": 2025}}',
        )

    def test_positions_that_only_one_version_lists_differ(self):
        self.fill()
        listed = "candidate.evidence.coordinate_provenance"
        entries = [{"prop_id": "1"}]
        for old, new, text in (
            ({}, {"coordinate_provenance": entries}, f"{listed}.0.prop_id: old (absent), new '1'"),
            (
                {"coordinate_provenance": entries},
                {"coordinate_provenance": None},
                f"{listed}.0.prop_id: old '1', new (absent)",
            ),
            (
                {"coordinate_provenance": entries},
                {"coordinate_provenance": []},
                f'{listed}: missing in new: {{"prop_id": "1"}}',
            ),
        ):
            with self.subTest(text):
                for database in (self.old, self.new):
                    self.sql(database, "TRUNCATE data_importoperation CASCADE")
                self.evidence(old, new)
                self.assert_differs(text)

    def test_every_other_list_is_compared_in_its_order(self):
        self.fill()
        self.evidence({"positions": ["1", "2"]}, {"positions": ["2", "1"]})

        self.assert_differs("candidate.evidence.positions.0: old '1', new '2'")

    def test_evidence_of_another_shape_differs_when_its_dotted_paths_are_the_same(self):
        self.fill()
        for old, new, texts in (
            (
                {"names": ["x"]},
                {"names": {"0": "x"}},
                ("names.0: old 'x', new (absent)", "names.0: old (absent), new 'x'"),
            ),
            (
                {"rows": {"a.txt": 1}},
                {"rows": {"a": {"txt": 1}}},
                ("rows.a.txt: old 1, new (absent)", "rows.a.txt: old (absent), new 1"),
            ),
        ):
            with self.subTest(old=old, new=new):
                for database in (self.old, self.new):
                    self.sql(database, "TRUNCATE data_importoperation CASCADE")
                self.evidence(old, new)
                self.assert_differs(*(f"candidate.evidence.{text}" for text in texts))

    def test_the_random_folder_of_a_measured_import_is_no_difference(self):
        self.fill()
        for database, folder in ((self.old, "measure-x1_abcd9"), (self.new, "measure-q2zzzz_0")):
            root = f"/app/.scratch/{folder}/downloads"
            self.operation(
                database,
                evidence={"base_sources": {root: "1"}, "sources": [{"path": f"{root}/roll.zip"}]},
            )

        self.assert_same()

        self.sql(
            self.new,
            "UPDATE data_importoperation SET evidence = "
            "replace(evidence::text, '/roll.zip', '/other.zip')::jsonb",
        )
        self.assert_differs(
            "evidence.sources.0.path: old '/app/.scratch/<work folder>/downloads/roll.zip', "
            "new '/app/.scratch/<work folder>/downloads/other.zip'"
        )

    def test_a_missing_audit_entry_or_candidate_is_reported(self):
        self.fill()
        operation = self.operation(self.old, intent="gis")
        self.operation(self.new, intent="gis")
        self.candidate(self.old, operation, state="published")
        self.insert(self.old, ImportAuditEntry, operation=operation, kind="publication")

        self.assert_differs(
            "operation 2 (gis): 2 differences\n  candidate is only in old\n"
            "  audit entries: 1 in old, 0 in new",
        )

    def test_two_imports_that_failed_match_only_as_refusals(self):
        refusal = "APPRAISAL_INFO.TXT: line 3 is cut off"
        for database in (self.old, self.new):
            self.operation(database, status="failed", errors=[refusal])

        self.assert_differs(
            "operation 1 (annual): 1 difference\n  failed in old and new", "--refused"
        )
        self.assertEqual(self.compare_property("--refused"), 0, self.output)
        self.assertIn(refusal, self.output)

        self.sql(self.new, "UPDATE data_importoperation SET errors = '[\"line 4\"]'")
        self.assert_differs(f"errors.0: old '{refusal}', new 'line 4'", options=("--refused",))

    def test_a_failed_import_before_the_last_one_needs_no_option(self):
        for database in (self.old, self.new):
            self.operation(database, status="failed", errors=["line 3 is cut off"])
        self.fill()

        self.assert_same()
        self.assertIn("operation 1 (annual): failed, the same", self.output)
        self.assertIn("operation 2 (annual): published, the same", self.output)

        self.sql(
            self.new,
            "UPDATE data_importoperation SET errors = '[\"line 4\"]' WHERE status = 'failed'",
        )
        self.assert_differs("errors.0: old 'line 3 is cut off', new 'line 4'")

    def test_a_refusal_needs_a_refused_import_with_its_message(self):
        self.fill()
        self.assert_differs(
            "operation 1 (annual): 1 difference\n  published in old and new, not refused",
            options=("--refused",),
        )
        for database in (self.old, self.new):
            self.sql(database, "UPDATE data_importoperation SET status = 'failed'")
        self.assert_differs(
            "operation 1 (annual): 1 difference\n  refused without a message",
            options=("--refused",),
        )

    def test_an_import_that_never_ended_is_reported(self):
        self.fill()
        for database in (self.old, self.new):
            self.sql(database, "UPDATE data_importoperation SET finished_at = NULL")

        self.assert_differs("operation 1 (annual): 1 difference\n  did not end in old and new")

    # The staged rows of a candidate that waits.

    def stage(self, database: str) -> None:
        """Move the rows of ``database`` to a candidate that waits for a review."""
        self.fill(database)
        self.sql(database, "TRUNCATE data_importoperation CASCADE")
        operation = self.operation(database, status="awaiting_review")
        self.candidate(database, operation, state="awaiting_review")
        self.sql(database, f"CREATE SCHEMA {self.schema}")
        for table in compare_imports.REQUIRED["brazoria", "property"]:
            self.sql(database, f"CREATE TABLE {self.schema}.{table} (LIKE {table} INCLUDING ALL)")
            self.sql(database, f"INSERT INTO {self.schema}.{table} SELECT * FROM {table}")
            self.sql(database, f"DELETE FROM {table}")

    def test_staged_rows_are_compared(self):
        self.stage(self.old)
        self.stage(self.new)

        self.assert_same()
        self.assertIn(f"staged 1.{ACCOUNTS}: 1 row", self.output)

        self.sql(self.new, f"UPDATE {self.schema}.{ACCOUNTS} SET owner_name = 'B. Owner'")
        self.assert_differs(
            f"staged 1.{ACCOUNTS}: 1 difference", "owner_name: old 'A. Owner', new 'B. Owner'"
        )

        self.sql(self.new, f"DROP TABLE {self.schema}.{ACCOUNTS}")
        self.assert_differs(f"staged 1.{ACCOUNTS}: 1 difference\n  not in new")

        self.sql(self.new, f"DROP SCHEMA {self.schema} CASCADE")
        self.assert_differs("operation 1 (annual): 1 difference\n  staged tables are only in old")

    def test_a_waiting_candidate_without_its_staged_tables_is_reported(self):
        self.fill()
        for database in (self.old, self.new):
            self.sql(database, "TRUNCATE data_importoperation CASCADE")
            operation = self.operation(database, status="awaiting_review")
            self.candidate(database, operation, state="awaiting_review")

        self.assert_differs(
            "operation 1 (annual): 1 difference\n"
            "  awaiting_review candidate has no staged tables in old and new"
        )

    # Size.

    def test_a_large_table_is_not_loaded_into_memory(self):
        self.fill()
        rows, width = 40_000, 1_000
        for database, shift in ((self.old, 0), (self.new, 20_000)):
            # The rows of the second half have no partner on the other side.
            self.sql(
                database,
                "INSERT INTO data_assessmenthistory (account_number, tax_year, county, "
                "cap_account, created_at, updated_at) "
                "SELECT (100000 + n)::text, 2026, 'brazoria', 'N', now(), now() "
                f"FROM generate_series({shift} + 1, {shift} + {rows}) n",
            )
            self.sql(
                database,
                f"INSERT INTO {FEATURES} (prop_id, imp_id, tax_year, detail_seq, feature_type, "
                f"feature_value) SELECT n::text, '1', 2026, 0, 'Dock', '' "
                f"FROM generate_series(1, {rows}) n",
            )
            self.sql(database, f"ALTER TABLE {FEATURES} ALTER feature_value TYPE text")
            self.sql(database, f"UPDATE {FEATURES} SET feature_value = repeat('x', {width})")

        tracemalloc.start()
        try:
            status = self.compare_property()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertEqual(status, 1, self.output)
        self.assertIn("public.data_assessmenthistory: 40,000 differences", self.output)
        self.assertRegex(self.output, rf"{FEATURES}: 40,001 rows.*the same")
        self.assertLess(peak, rows * width / 2)


class KnownTablesTests(SimpleTestCase):
    """Every table of the project is compared by its true key, or left out for a stated reason."""

    def test_every_model_is_compared_or_left_out_with_a_reason(self):
        known = {**compare_imports.TABLES, **compare_imports.NOT_COMPARED}
        tables = {model._meta.db_table for model in apps.get_models(include_auto_created=True)}

        self.assertEqual(tables - known.keys(), set())
        self.assertEqual(compare_imports.TABLES.keys() - tables, set())
        self.assertEqual(compare_imports.TABLES.keys() & compare_imports.NOT_COMPARED.keys(), set())
        self.assertTrue(all(compare_imports.NOT_COMPARED.values()))
        self.assertTrue(all(compare_imports.IGNORED_COLUMNS.values()))
        self.assertTrue(all(compare_imports.IGNORED_EVIDENCE.values()))

    def test_every_key_is_the_unique_key_of_its_model(self):
        models = {model._meta.db_table: model for model in apps.get_models()}
        for name, table in compare_imports.TABLES.items():
            with self.subTest(table=name):
                model = models[name]
                unique = {
                    frozenset(constraint.fields)
                    for constraint in model._meta.constraints
                    if isinstance(constraint, UniqueConstraint) and constraint.condition is None
                } | {
                    frozenset([field.name])
                    for field in model._meta.concrete_fields
                    if field.unique and not field.primary_key
                }
                county = {"county"} if table.by_county else set()
                if table.key:
                    self.assertIn(frozenset(table.key) | county, unique)
                else:
                    self.assertEqual(unique, set())
                self.assertEqual(
                    "county" in {field.name for field in model._meta.concrete_fields},
                    table.by_county,
                )

    def test_every_parent_is_matched_by_a_natural_key(self):
        for name, table in compare_imports.TABLES.items():
            model = next(m for m in apps.get_models() if m._meta.db_table == name)
            with self.subTest(table=name):
                self.assertEqual(
                    {
                        str(field.column): field.related_model._meta.db_table
                        for field in model._meta.concrete_fields
                        if field.is_relation
                    },
                    {column: parent for column, (parent, _) in table.parents.items()},
                )


class RealImportMixin(TwoDatabases):
    """The same import run twice gives no difference, in the evidence that a county stores."""

    def run_twice(self, load, *arguments: str) -> int:
        copies = []
        for name in ("old", "new"):
            load()
            copies.append(self.copy(name))
            call_command("flush", interactive=False, verbosity=0)
        return self.compare(*arguments[:2], *copies, *arguments[2:])


class BrazoriaImportTests(RealImportMixin, TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.roll = self.root / f"brazoria_certified_{YEAR}.zip"
        write_cad_archive(self.roll, identities=(PROP, "000000020002"))
        write_parcel_zip(
            self.root / "brazoria_parcels_w_owner.zip",
            [{"prop_id": int(PROP)}, {"prop_id": 20002, "situs": "102 MAIN ST"}],
        )

    def load(self, command: str = "refresh_brazoria_annual", *options: str) -> None:
        options = options or ("--year", str(YEAR), "--skip-download")
        with override_settings(
            BRAZORIA_DOWNLOAD_DIR=str(self.root), BRAZORIA_EXTRACT_DIR=str(self.root / "extracted")
        ):
            call_command(command, *options, stdout=StringIO(), stderr=StringIO())

    def test_the_property_import(self):
        status = self.run_twice(self.load, "brazoria", "property", "--empty", FEATURES)
        self.assertEqual(status, 0, self.output)
        self.assertIn(f"public.{ACCOUNTS}: 2 rows", self.output)

    def test_a_refused_property_import(self):
        edit_member(self.roll, "APPRAISAL_INFO.TXT", lambda lines: [lines[0], lines[1][:300]])

        def load() -> None:
            with self.assertRaises(CommandError):
                self.load()

        status = self.run_twice(load, "brazoria", "property", "--refused")
        self.assertEqual(status, 0, self.output)
        self.assertIn("APPRAISAL_INFO.TXT", self.output)

    def test_the_history_import(self):
        def load() -> None:
            self.load(
                "import_brazoria_assessment_history",
                *("--start-year", str(YEAR), "--end-year", str(YEAR)),
                *("--all-accounts", "--skip-download"),
            )

        self.assertEqual(self.run_twice(load, "brazoria", "history"), 0, self.output)
        self.assertIn(f"public.{AssessmentHistory._meta.db_table}: 2 rows", self.output)


class BrazosImportTests(RealImportMixin, TransactionTestCase):
    stage_cad = BcadArchiveTestCase.stage_cad
    stage_gis = BcadArchiveTestCase.stage_gis
    gis_archive = BcadArchiveTestCase.gis_archive

    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.downloads = Path(folder.name)
        self.stage_cad("2026-07-23_002022_", assessed=250000)
        self.stage_gis("Parcels.shp")

    def test_the_property_import(self):
        def load() -> None:
            with override_settings(
                BCAD_DOWNLOAD_DIR=str(self.downloads),
                BCAD_EXTRACT_DIR=str(self.downloads / "extracted"),
            ):
                call_command(
                    "refresh_brazos_annual",
                    *("--year", "2026", "--skip-download"),
                    stdout=StringIO(),
                    stderr=StringIO(),
                )

        status = self.run_twice(
            load, "brazos", "property", "--empty", "brazos_cad_propertybuildingcharacteristic"
        )
        self.assertEqual(status, 0, self.output)
        self.assertIn("brazos_cad_propertyaccount: 1 row", self.output)


class HarrisImportTests(RealImportMixin, MixedYearTestCase):
    def test_an_import_that_published_and_one_that_was_reviewed(self):
        self.post_year(2026)
        os.environ["ETL_DATA_YEAR"] = "2026"  # setUp puts the environment back after the test

        def load() -> None:
            self.__dict__.pop("operator", None)  # the flush between two loads removes the user
            self.assertTrue(self.run_import("full", 2026).wrote_data)
            self.publish_without_parcels()

        status = self.run_twice(load, "harris", "property")
        self.assertEqual(status, 0, self.output)
        self.assertIn("public.data_buildingdetail: 1 row", self.output)
        self.assertIn("operation 4 (apply): published, the same", self.output)
