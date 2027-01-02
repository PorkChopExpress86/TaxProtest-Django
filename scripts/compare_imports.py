#!/usr/bin/env python3
"""Compare what two versions of an import stored, row by row.

    scripts/dc python scripts/compare_imports.py brazoria property compare_old compare_new

Each version of the code first runs the same import, on the same source files, in a database of its
own. docs/guides/MEASURING_IMPORTS.md, "Comparing two versions of an import", has the commands for
that. The arguments are the county, what was imported (``property``, ``history`` or, for Harris,
``exemptions``) and the old and the new database: names on the server of DATABASE_URL, or URLs. The
script only reads.

It compares, for the one county:

- every table of ``TABLES``, in ``public`` and in the staged tables of each candidate that waits.
  Rows are matched by the table's natural key, and a parent row is named by its own natural key. A
  table without a unique key is compared as whole rows with their number of copies;
- the order of the rows by id, as a check of its own, because identifiers follow the source order;
- the import operations, in the order they started, with their candidate and audit entries: status,
  counts, warnings, errors and evidence.

What may differ is listed once, with the reason: ``IGNORED_COLUMNS`` and ``IGNORED_EVIDENCE``. Such
a value must still be there on both sides. Of a list in ``UNORDERED_EVIDENCE`` only the order may
differ: both versions must have the same entries, each as often. The identifiers of operations,
candidates and their schemas are read as "<operation 1>" and so on wherever they occur in evidence,
paths included. So is the random folder that scripts/measure_imports gives each run
(``WORK_FOLDER``).

Nothing passes without a comparison. These are reported like a difference: a table that the import
writes but that is empty on both sides (name it with ``--empty`` when the files hold no such row), a
table or column that a database lacks, a table that this script does not know, a missing operation,
and a last import that failed on both sides. To compare two refusals, add ``--refused``.

Exits 0 when nothing differs, 1 when something does, and 2 when it could not compare. The examples
can show owners' names, so keep them out of the public repository.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from fnmatch import fnmatchcase
from itertools import zip_longest
from typing import Any
from urllib.parse import urlparse, urlunparse

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import connection as Connection

#: Rows held at once, for each of the two databases, are at most three times this number.
BLOCK_ROWS = 1000
#: A longer value is cut around its first difference.
SHOWN_CHARACTERS = 160

Row = tuple[str | None, ...]


@dataclass(frozen=True)
class Table:
    """How the rows of one table are matched."""

    counties: tuple[str, ...]
    #: The natural key. A table without one is compared as whole rows.
    key: tuple[str, ...] = ()
    #: The table has rows of every county, told apart by its column ``county``.
    by_county: bool = False
    #: For each column that refers to another row: that row's table and natural key.
    parents: Mapping[str, tuple[str, tuple[str, ...]]] = field(default_factory=dict)


HARRIS, BRAZOS, BRAZORIA = "harris", "brazos", "brazoria"
COUNTIES = (HARRIS, BRAZOS, BRAZORIA)


def _pacs_tables(county: str) -> dict[str, Table]:
    keys: dict[str, tuple[str, ...]] = {
        "propertyaccount": ("prop_id", "tax_year"),
        "propertyland": ("prop_id", "tax_year", "land_seq"),
        "propertyimprovement": ("prop_id", "imp_id", "tax_year"),
        "propertyimprovementdetail": ("prop_id", "imp_id", "tax_year", "detail_seq"),
        "propertybuildingcharacteristic": ("prop_id", "imp_id", "tax_year"),
        "propertyextrafeature": (),
        f"{county}propertysnapshot": (),
        f"{county}historicalcoverage": ("tax_year",),
    }
    return {f"{county}_cad_{name}": Table((county,), key) for name, key in keys.items()}


_HARRIS_PARENT = {"property_id": ("data_propertyrecord", ("account_number",))}
_BRAZOS_SNAPSHOT = {
    "snapshot_id": (
        "brazos_cad_brazospropertysnapshot",
        ("tax_year", "outcome", "cad_source_year", "gis_source_year", "is_active"),
    )
}

#: Every table that an import of a county can write.
TABLES: dict[str, Table] = {
    "data_propertyrecord": Table((HARRIS,), ("account_number",)),
    "data_buildingdetail": Table(
        (HARRIS,), ("account_number", "building_number"), parents=_HARRIS_PARENT
    ),
    "data_extrafeature": Table(
        (HARRIS,),
        ("account_number", "feature_code", "feature_number", "source_ordinal"),
        parents=_HARRIS_PARENT,
    ),
    "data_downloadrecord": Table((HARRIS,)),
    **_pacs_tables(BRAZOS),
    **_pacs_tables(BRAZORIA),
    "brazos_cad_propertyentity": Table((BRAZOS,), ("entity_id", "tax_year")),
    "brazos_cad_coordinateenrichmentaudit": Table((BRAZOS,), parents=_BRAZOS_SNAPSHOT),
    "brazos_cad_addresspointenrichmentaudit": Table((BRAZOS,), parents=_BRAZOS_SNAPSHOT),
    "data_assessmenthistory": Table(COUNTIES, ("account_number", "tax_year"), by_county=True),
    "data_taxunitrate": Table(COUNTIES, ("tax_year", "tax_unit_code"), by_county=True),
    "data_propertyjurisdictionexemption": Table(
        COUNTIES,
        ("account_number", "tax_year", "tax_unit_code", "exemption_code"),
        by_county=True,
    ),
}

OPERATIONS = "data_importoperation"
CANDIDATES = "data_importcandidate"
AUDIT_ENTRIES = "data_importauditentry"

#: Tables that are not compared row by row, each with the reason.
NOT_COMPARED: dict[str, str] = {
    OPERATIONS: "compared as operations",
    CANDIDATES: "compared with its operation",
    AUDIT_ENTRIES: "compared with its operation",
    "data_countywriter": "the lock of a running import",
    "data_firstload": "how far a first load is, which no import writes",
    **dict.fromkeys(
        (
            "auth_group",
            "auth_group_permissions",
            "auth_permission",
            "auth_user",
            "auth_user_groups",
            "auth_user_user_permissions",
            "django_admin_log",
            "django_content_type",
            "django_migrations",
            "django_session",
        ),
        "a table of Django, which no import writes",
    ),
}


def _pacs_property_tables(county: str) -> tuple[str, ...]:
    return (
        *(
            f"{county}_cad_property{name}"
            for name in (
                "account",
                "land",
                "improvement",
                "improvementdetail",
                "buildingcharacteristic",
                "extrafeature",
            )
        ),
        "data_propertyjurisdictionexemption",
    )


#: The tables that must hold rows after each import, published or staged.
REQUIRED: dict[tuple[str, str], tuple[str, ...]] = {
    (HARRIS, "property"): ("data_propertyrecord", "data_buildingdetail", "data_extrafeature"),
    (BRAZOS, "property"): _pacs_property_tables(BRAZOS),
    (BRAZORIA, "property"): _pacs_property_tables(BRAZORIA),
    (HARRIS, "history"): ("data_assessmenthistory",),
    (BRAZOS, "history"): ("data_assessmenthistory", "brazos_cad_brazoshistoricalcoverage"),
    (BRAZORIA, "history"): ("data_assessmenthistory", "brazoria_cad_brazoriahistoricalcoverage"),
    (HARRIS, "exemptions"): ("data_propertyjurisdictionexemption", "data_taxunitrate"),
}

#: Columns whose values must differ between two loads. Only whether they hold a value is compared.
IGNORED_COLUMNS: dict[str, str] = {
    **dict.fromkeys(
        (
            "created_at",
            "updated_at",
            "ingested_at",
            "published_at",
            "recorded_at",
            "downloaded_at",
            "import_date",
        ),
        "the time of the load",
    ),
    "import_batch_id": "a random name that each Harris load gives its rows",
}

#: The same for a stored operation: the path of the value, where "*" is any text.
IGNORED_EVIDENCE: dict[str, str] = {
    **dict.fromkeys(
        (
            "started_at",
            "finished_at",
            "writer_held_at",
            "candidate.*_at",
            "audit entry *: created_at",
            "*evidence.result.started_at",
            "*evidence.result.completed_at",
            "*evidence.result.duration_seconds",
            "*evidence.result.stages.*.duration",
        ),
        "the time of the import, or how long it took",
    ),
    **dict.fromkeys(
        (
            "publication_before.sha256",
            "publication_after.sha256",
            "candidate.baseline.sha256",
            "candidate.evidence.content_identity.sha256",
            "audit entry *: evidence.before.sha256",
            "audit entry *: evidence.after.sha256",
            "audit entry *: evidence.baseline.sha256",
            "audit entry *: evidence.content_identity.sha256",
            "audit entry *: evidence.binding",
            "audit entry *: evidence.qualification_binding",
        ),
        "a digest that covers identifiers and times; the rows and evidence are compared instead",
    ),
    **dict.fromkeys(
        (
            "publication_before.snapshot_id",
            "publication_after.snapshot_id",
            "candidate.baseline.snapshot_id",
            "audit entry *: evidence.before.snapshot_id",
            "audit entry *: evidence.after.snapshot_id",
            "audit entry *: evidence.baseline.snapshot_id",
            "audit entry *: evidence.review_id",
        ),
        "the number of a row; the row itself is compared",
    ),
}

#: Lists in the evidence that are compared without regard to order, each with the reason.
UNORDERED_EVIDENCE: dict[str, str] = {
    "candidate.evidence.coordinate_provenance": "older versions read it from the table without an "
    "order, so it follows where the updates of the load left the rows",
}

#: The folder with the source files of one run of scripts/measure_imports. Its name is random, so
#: the stored paths of two runs differ there.
WORK_FOLDER = re.compile(r"(?<=/)measure-[a-z0-9_]{8}(?=/)")

REFUSED = ("failed", "blocked")
#: The states in which a candidate keeps its staged tables.
WAITING = ("prepared", "awaiting_review", "approved")

_IDENTIFIER = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|"
    r"[a-z_]+_candidate_[0-9a-f]{32}"
)


class CannotCompare(Exception):
    """The two databases cannot be compared at all."""


def counted(number: int, noun: str, plural: str | None = None) -> str:
    return f"{number:,} {noun if number == 1 else plural or noun + 's'}"


def quoted(value: str | None) -> str:
    if value is None:
        return "NULL"
    return f'"{value}"' if "'" in value else f"'{value}'"


def shown(old: str, new: str) -> tuple[str, str]:
    """Both texts, cut around their first difference when they are long."""
    first = next((at for at, (a, b) in enumerate(zip_longest(old, new)) if a != b), 0)
    start = max(0, first - SHOWN_CHARACTERS // 4)

    def cut(text: str) -> str:
        if len(text) <= SHOWN_CHARACTERS:
            return text
        part = text[start : start + SHOWN_CHARACTERS]
        before = "..." if start else ""
        after = "..." if start + SHOWN_CHARACTERS < len(text) else ""
        return f"{before}{part}{after} ({len(text):,} characters)"

    return cut(old), cut(new)


def named(columns: Sequence[str], values: Sequence[str | None]) -> str:
    return ", ".join(
        f"{column}={quoted(value)}" for column, value in zip(columns, values, strict=False)
    )


class Findings:
    """The differences of one check, all counted and only the first of each kind kept."""

    def __init__(self, check: str, examples: int) -> None:
        self.check = check
        self.examples = examples
        self.counts: Counter[str] = Counter()
        self.lines: dict[str, list[str]] = {}
        self.shown: Counter[str] = Counter()
        self.changed_columns: Counter[str] = Counter()

    def add(self, kind: str, *lines: str, number: int = 1) -> None:
        """Count ``number`` differences of one kind, which ``lines`` show as one example."""
        self.counts[kind] += number
        examples = self.lines.setdefault(kind, [])
        if len(examples) < self.examples:
            examples.append("\n".join(f"  {line}" for line in lines))
            self.shown[kind] += number

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def report(self, same: str) -> int:
        """Print the check's result, and return the number of its differences."""
        if not self.total:
            print(f"{self.check}: {same}")
            return 0
        print(f"{self.check}: {counted(self.total, 'difference')}")
        for kind, examples in self.lines.items():
            print(*examples, sep="\n")
            left_out = self.counts[kind] - self.shown[kind]
            if left_out > 0:
                print(f"  ... and {left_out:,} more {kind}")
        if len(self.changed_columns) > 1 or self.counts["changed rows"] > self.examples:
            columns = ", ".join(f"{name} {n:,}" for name, n in self.changed_columns.most_common())
            print(f"  changed rows by column: {columns}")
        return self.total


class Side:
    """One of the two databases, read in one transaction."""

    def __init__(self, label: str, database: str) -> None:
        self.label = label
        try:
            self.connection: Connection = psycopg2.connect(database_url(database))
        except psycopg2.OperationalError as error:
            raise CannotCompare(f"cannot open the {label} database: {error}") from error
        self.connection.set_session(isolation_level="REPEATABLE READ", readonly=True)
        # The tables are read whole and sorted, so plan for all rows and sort in memory if possible.
        self.all("SET LOCAL cursor_tuple_fraction = 1")
        self.all("SET LOCAL work_mem = '128MB'")
        self.name: str = self.connection.info.dbname
        #: The county's schemas: "public", then "staged 1" for the candidate of operation 1.
        self.schemas = {"public": "public"}
        self.identifiers: dict[str, str] = {}

    def all(self, query: str | sql.Composable, values: Sequence[object] = ()) -> list[tuple]:
        with self.connection.cursor() as cursor:
            cursor.execute(query, values)
            return cursor.fetchall() if cursor.description else []

    def identity(self) -> tuple:
        return self.all("SELECT system_identifier, current_database() FROM pg_control_system()")[0]

    def tables(self, schema: str) -> set[str]:
        return {
            name
            for (name,) in self.all(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'm', 'f')",
                [schema],
            )
        }

    def columns(self, schema: str, table: str) -> list[str]:
        return [
            name
            for (name,) in self.all(
                "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
                "AND NOT attisdropped ORDER BY attnum",
                [f'"{schema}"."{table}"'],
            )
        ]

    def without_identifiers(self, text: str) -> str:
        """``text`` with this database's operations, candidates and schemas numbered."""
        text = WORK_FOLDER.sub("<work folder>", text)
        return _IDENTIFIER.sub(lambda found: self.identifiers.get(found[0], found[0]), text)


def database_url(database: str) -> str:
    if "://" in database:
        return database
    server = os.environ.get("DATABASE_URL")
    if not server:
        raise CannotCompare("DATABASE_URL is not set, so give the databases as URLs")
    return urlunparse(urlparse(server)._replace(path=f"/{database}"))


class Rows:
    """The rows of a query, read in blocks. The next block is fetched while one is compared."""

    def __init__(self, side: Side, query: sql.Composable) -> None:
        self._cursor = side.connection.cursor(name="compare_imports")
        self._worker = ThreadPoolExecutor(max_workers=1)
        self._next: Future[list[Row]] = self._worker.submit(self._first, query)
        self.block: list[Row] = []
        self.position = 0
        self.read = 0
        self.advance()

    def _first(self, query: sql.Composable) -> list[Row]:
        self._cursor.execute(query)
        return self._cursor.fetchmany(BLOCK_ROWS)

    def advance(self) -> None:
        """Go to the next block, which is empty at the end."""
        self.block = self._next.result()
        self.position = 0
        self.read += len(self.block)
        if self.block:
            self._next = self._worker.submit(self._cursor.fetchmany, BLOCK_ROWS)

    def head(self) -> Row | None:
        if self.position == len(self.block) and self.block:
            self.advance()
        return self.block[self.position] if self.block else None

    def take(self, key_length: int) -> dict[Row, int]:
        """The next rows that share a key, each with its number of copies."""
        first = self.head()
        assert first is not None
        self.position += 1
        rows = {first: 1}
        while (row := self.head()) is not None and row[:key_length] == first[:key_length]:
            rows[row] = rows.get(row, 0) + 1
            self.position += 1
        return rows

    def close(self) -> None:
        self._worker.shutdown()
        self._cursor.close()


def read_both(
    old: Side, new: Side, query: Callable[[Side], sql.Composable], compare: Callable[..., None]
) -> tuple[int, int]:
    """Stream ``query`` from both databases into ``compare``; return the numbers of rows."""
    streams: list[Rows] = []
    try:
        for side in (old, new):
            streams.append(Rows(side, query(side)))
        compare(*streams)
        return streams[0].read, streams[1].read
    finally:
        for stream in streams:
            stream.close()


def skip_equal_blocks(old: Rows, new: Rows) -> bool:
    """Pass over blocks that are the same on both sides; return whether both ended there."""
    while old.position == new.position == 0 and old.block == new.block:
        if not old.block:
            return True
        old.advance()
        new.advance()
    return old.head() is None and new.head() is None


def sort_key(key: Row | None) -> tuple:
    """Order as PostgreSQL does for ``COLLATE "C" NULLS FIRST``; the end comes last."""
    if key is None:
        return (True,)
    return (False, *((value is not None, value or "") for value in key))


class TableComparison:
    """One table of one schema, in both databases."""

    def __init__(self, name: str, schema: str, county: str, old: Side, new: Side) -> None:
        self.name, self.table = name, TABLES[name]
        self.schema, self.county = schema, county
        self.old, self.new = old, new
        both = [side.columns(side.schemas[schema], name) for side in (old, new)]
        self.one_sided = [
            (column, side.label)
            for side, columns, others in ((old, both[0], both[1]), (new, both[1], both[0]))
            for column in columns
            if column not in others
        ]
        compared = [
            column
            for column in both[0]
            if column in both[1]
            and column != "id"
            and not (self.table.by_county and column == "county")
        ]
        missing_key = [column for column in self.table.key if column not in compared]
        if missing_key:
            raise CannotCompare(f"{name} has no column {missing_key[0]}, which is in its key")
        self.key = self.table.key or tuple(compared)
        self.columns = (*self.key, *(column for column in compared if column not in self.key))

    def _value(self, column: str) -> sql.Composable:
        text = sql.SQL("r.{}::text").format(sql.Identifier(column))
        if column in IGNORED_COLUMNS:
            return sql.SQL(
                "CASE WHEN {text} IS NULL OR {text} = '' THEN {text} ELSE '(a value)' END"
            ).format(text=text)
        if column in self.table.parents:
            parent = sql.Identifier(f"parent of {column}")
            key = sql.SQL(" || ', ' || ").join(
                sql.SQL("{} || quote_nullable({}.{}::text)").format(
                    sql.Literal(f"{part}="), parent, sql.Identifier(part)
                )
                for part in self.table.parents[column][1]
            )
            return sql.SQL(
                "CASE WHEN {text} IS NULL THEN NULL WHEN {parent}.id IS NULL "
                "THEN 'no row with id ' || {text} ELSE {key} END"
            ).format(text=text, parent=parent, key=key)
        return text

    def _query(self, columns: Sequence[str], order: str) -> Callable[[Side], sql.Composable]:
        def query(side: Side) -> sql.Composable:
            schema = side.schemas[self.schema]
            rows = sql.SQL("{} r").format(sql.Identifier(schema, self.name))
            for column, (parent, _) in self.table.parents.items():
                # A staged row refers to a staged parent, when the parent's table is staged too.
                home = schema if parent in side.tables(schema) else "public"
                rows += sql.SQL(" LEFT JOIN {} {alias} ON {alias}.id = r.{}").format(
                    sql.Identifier(home, parent),
                    sql.Identifier(column),
                    alias=sql.Identifier(f"parent of {column}"),
                )
            if self.table.by_county:
                rows += sql.SQL(" WHERE r.county = {}").format(sql.Literal(self.county))
            return sql.SQL("SELECT {} FROM {} ORDER BY {}").format(
                sql.SQL(", ").join(
                    sql.SQL('({}) COLLATE "C"').format(self._value(column)) for column in columns
                ),
                rows,
                sql.SQL(order),
            )

        return query

    def compare(self, findings: Findings) -> tuple[int, int]:
        """Compare the rows, then their order; return the numbers of rows."""
        for column, label in self.one_sided:
            findings.add("columns", f"column {column} is only in {label}")
        by_key = ", ".join(f"{number} NULLS FIRST" for number in range(1, len(self.key) + 1))
        read = read_both(
            self.old,
            self.new,
            self._query(self.columns, by_key),
            lambda old, new: self._compare_rows(old, new, findings),
        )
        # Without a partner for each row there is no common order.
        if not findings.counts["missing rows"] and not findings.counts["extra rows"]:
            read_both(
                self.old,
                self.new,
                self._query(self.key, "r.id"),
                lambda old, new: self._compare_order(old, new, findings),
            )
        return read

    def _compare_rows(self, old: Rows, new: Rows, findings: Findings) -> None:
        length = len(self.key)
        while not skip_equal_blocks(old, new):
            old_head, new_head = old.head(), new.head()
            old_key = sort_key(old_head and old_head[:length])
            new_key = sort_key(new_head and new_head[:length])
            old_rows = old.take(length) if old_key <= new_key else {}
            new_rows = new.take(length) if new_key <= old_key else {}
            if old_rows != new_rows:
                self._add_rows(old_rows, new_rows, findings)

    def _add_rows(self, old: dict[Row, int], new: dict[Row, int], findings: Findings) -> None:
        """Add what differs between the rows of one key."""
        if self.table.key and sum(old.values()) == sum(new.values()) == 1:
            (old_row,), (new_row,) = old, new
            lines = []
            for column, *values in zip(self.columns, old_row, new_row, strict=True):
                if values[0] != values[1]:
                    texts = shown(quoted(values[0]), quoted(values[1]))
                    findings.changed_columns[column] += 1
                    lines.append(
                        f"changed: {named(self.key, old_row)}: {column}: "
                        f"old {texts[0]}, new {texts[1]}"
                    )
            findings.add("changed rows", *lines)
            return
        # A row of a key that several rows share is shown whole: the key does not tell them apart.
        alone = self.table.key and max(sum(old.values()), sum(new.values())) == 1
        columns = self.key if alone else self.columns
        for kind, word, rows, others in (
            ("missing rows", "missing in new", old, new),
            ("extra rows", "extra in new", new, old),
        ):
            for row, copies in rows.items():
                partners = others.get(row, 0)
                if copies <= partners:
                    continue
                note = ""
                if max(copies, partners) > 1:
                    old_copies, new_copies = old.get(row, 0), new.get(row, 0)
                    note = (
                        f" (old has {counted(old_copies, 'copy', 'copies')}, new has {new_copies})"
                    )
                findings.add(kind, f"{word}: {named(columns, row)}{note}", number=copies - partners)

    def _compare_order(self, old: Rows, new: Rows, findings: Findings) -> None:
        while not skip_equal_blocks(old, new):
            old_key, new_key = old.head(), new.head()
            if old_key != new_key:
                number = old.read - len(old.block) + old.position + 1
                findings.add(
                    "row orders",
                    f"row order: row {number:,} by id is {named(self.key, old_key or ())} in old "
                    f"and {named(self.key, new_key or ())} in new",
                )
                return
            old.position += 1
            new.position += 1


def compare_tables(
    county: str, kind: str, old: Side, new: Side, empty: set[str], refused: bool, examples: int
) -> tuple[int, int, int]:
    """Compare every table; return the numbers of differences, tables with rows, and rows."""
    differences = tables = rows = 0
    required = set() if refused else set(REQUIRED[county, kind]) - empty
    held: dict[str, set[str]] = {name: set() for name in TABLES}
    empties: list[tuple[str, str]] = []
    for schema in dict.fromkeys((*old.schemas, *new.schemas)):
        if schema not in old.schemas or schema not in new.schemas:
            continue  # reported with the candidate
        present = [side.tables(side.schemas[schema]) for side in (old, new)]
        names = present[0] | present[1]
        if schema == "public":
            names |= {name for name, table in TABLES.items() if county in table.counties}
        for name in sorted(names):
            findings = Findings(f"{schema}.{name}", examples)
            if name in NOT_COMPARED:
                continue
            if name not in TABLES:
                findings.add(
                    "tables",
                    "this tool does not know this table: add it to TABLES or, with a reason, to "
                    "NOT_COMPARED in scripts/compare_imports.py",
                )
                differences += findings.report("")
                continue
            if county not in TABLES[name].counties:
                continue
            absent = [
                side.label
                for side, found in zip((old, new), present, strict=True)
                if name not in found
            ]
            if absent:
                findings.add("tables", f"not in {' or '.join(absent)}")
                differences += findings.report("")
                continue
            read = TableComparison(name, schema, county, old, new).compare(findings)
            tables += max(read) > 0
            rows += max(read)
            for side, number in zip((old, new), read, strict=True):
                if number:
                    held[name].add(side.label)
            if name in empty and max(read):
                findings.add("tables", "holds rows, but --empty names it")
            if max(read) or findings.total:
                differences += findings.report(f"{counted(read[0], 'row')}, all the same")
            else:
                empties.append((schema, name))
    for schema, name in empties:
        findings = Findings(f"{schema}.{name}", examples)
        if name in required and not held[name]:
            findings.add(
                "tables",
                f"empty in old and new, although a {kind} import fills it: did it run? Add "
                f"--empty {name} when its files hold no such row",
            )
        stated = ", as --empty says" if name in empty else ""
        differences += findings.report(f"empty in old and new{stated}")
    return differences, tables, rows


class Record:
    """One row of a table of operations, whose JSON columns are read one top-level key at a time.

    The coverage evidence of a large county names homes one by one, so it is parsed only when it
    differs.
    """

    def __init__(self, side: Side, table: str, row_id: object) -> None:
        self._side, self._row_id = side, row_id
        self._table = sql.Identifier("public", table)
        self.columns = side.columns("public", table)
        types = side.all(
            sql.SQL("SELECT {} FROM {} WHERE id = %s").format(
                sql.SQL(", ").join(
                    sql.SQL("coalesce(jsonb_typeof(to_jsonb({})), 'null')").format(
                        sql.Identifier(column)
                    )
                    for column in self.columns
                ),
                self._table,
            ),
            [row_id],
        )[0]
        self._types = dict(zip(self.columns, types, strict=True))

    def _read(self, expression: str, column: str, *values: object) -> list[tuple]:
        return self._side.all(
            sql.SQL("SELECT " + expression + " FROM {table} WHERE id = %s").format(
                column=sql.Identifier(column), table=self._table
            ),
            [*values, self._row_id],
        )

    def parts(self, column: str) -> dict[str | None, str]:
        """The top-level keys of a JSON object, as they are named in both databases."""
        if self._types.get(column) != "object":
            return {}
        return {
            self._side.without_identifiers(key): key
            for (key,) in self._read("jsonb_object_keys({column})", column)
        }

    def text(self, column: str, key: str | None = None) -> str | None:
        """The JSON text of a column, or of one of its keys; None when there is none."""
        if column not in self._types:
            return None
        if key is None:
            ((text,),) = self._read("coalesce(to_jsonb({column}), 'null')::text", column)
        else:
            ((text,),) = self._read("({column} -> %s)::text", column, key)
        return self._side.without_identifiers(text)


def leaves(value: Any, keys: tuple[str | int, ...] = ()) -> Iterator[tuple[tuple, Any]]:
    """Every value inside a JSON value with the keys that lead to it.

    The place in a list is a number, and the key of an object is a text. An empty list or object is
    a value.
    """
    if isinstance(value, dict) and value:
        for key, inner in value.items():
            yield from leaves(inner, (*keys, key))
    elif isinstance(value, list) and value:
        for index, inner in enumerate(value):
            yield from leaves(inner, (*keys, index))
    else:
        yield keys, value


def shown_json(path: str, value: Any) -> str:
    if value is _ABSENT:
        return "(absent)"
    if value is None:
        return "NULL"
    if any(fnmatchcase(path, pattern) for pattern in IGNORED_EVIDENCE):
        return "'(a value)'"
    if isinstance(value, str):
        return quoted(value)
    return str(value) if isinstance(value, Decimal) else json.dumps(value)


_ABSENT = object()


def compare_entries(path: str, old: list, new: list, findings: Findings) -> None:
    """Compare two lists by their entries and the number of each, without regard to order."""
    entries = [
        Counter(json.dumps(entry, sort_keys=True, default=repr) for entry in side)
        for side in (old, new)
    ]
    for kind, only_there in (
        ("missing in new", entries[0] - entries[1]),
        ("extra in new", entries[1] - entries[0]),
    ):
        for entry, copies in only_there.items():
            times = f" ({copies} times)" if copies > 1 else ""
            findings.add(f"entries {kind}", f"{path}: {kind}: {entry}{times}", number=copies)


def compare_json(path: str, old: str | None, new: str | None, findings: Findings) -> None:
    if old == new:
        return
    values = [
        _ABSENT if text is None else json.loads(text, parse_float=Decimal) for text in (old, new)
    ]
    if path in UNORDERED_EVIDENCE and isinstance(values[0], list) and isinstance(values[1], list):
        compare_entries(path, *values, findings)
        return
    sides = [{} if value is _ABSENT else dict(leaves(value)) for value in values]
    for keys in dict.fromkeys((*sides[0], *sides[1])):
        # Two values can have one dotted text, so it only names them.
        leaf = ".".join((path, *map(str, keys)))
        texts = [shown_json(leaf, side.get(keys, _ABSENT)) for side in sides]
        if texts[0] != texts[1]:
            texts[0], texts[1] = shown(*texts)
            findings.add("values", f"{leaf}: old {texts[0]}, new {texts[1]}")


def compare_records(prefix: str, old: Record, new: Record, findings: Findings) -> None:
    for column in dict.fromkeys((*old.columns, *new.columns)):
        if column == "id":
            continue
        parts = old.parts(column), new.parts(column)
        if parts[0] and parts[1]:
            for key in dict.fromkeys((*parts[0], *parts[1])):
                old_text, new_text = (
                    record.text(column, names[key]) if key in names else None
                    for record, names in zip((old, new), parts, strict=True)
                )
                compare_json(f"{prefix}{column}.{key}", old_text, new_text, findings)
        else:
            compare_json(f"{prefix}{column}", old.text(column), new.text(column), findings)


@dataclass(frozen=True)
class Operation:
    id: str
    intent: str
    status: str
    ended: bool
    says_why: bool
    candidate: str | None
    candidate_state: str | None
    schema: str | None


def read_operations(side: Side, county: str) -> list[Operation]:
    """The county's operations as they started, with their identifiers numbered in ``side``."""
    operations = [
        Operation(*row)
        for row in side.all(
            "SELECT o.id::text, o.intent, o.status, o.finished_at IS NOT NULL, "
            "o.errors <> '[]' OR coalesce(c.evidence ->> 'error', '') <> '', "
            f"c.id::text, c.state, c.storage_schema FROM {OPERATIONS} o "
            f"LEFT JOIN {CANDIDATES} c ON c.operation_id = o.id "
            "WHERE o.county = %s ORDER BY o.started_at, o.id",
            [county],
        )
    ]
    for number, operation in enumerate(operations, start=1):
        side.identifiers[operation.id] = f"<operation {number}>"
        if operation.candidate and operation.schema:
            side.identifiers[operation.candidate] = f"<candidate {number}>"
            side.identifiers[operation.schema] = f"<schema {number}>"
            if side.tables(operation.schema):
                side.schemas[f"staged {number}"] = operation.schema
    return operations


def audit_entries(side: Side, operation: Operation) -> list[Record]:
    rows = side.all(
        f"SELECT id FROM {AUDIT_ENTRIES} WHERE operation_id = %s ORDER BY id", [operation.id]
    )
    return [Record(side, AUDIT_ENTRIES, row_id) for (row_id,) in rows]


def compare_operations(county: str, old: Side, new: Side, refused: bool, examples: int) -> int:
    """Compare the operations; return the number of differences."""
    lacking = Findings("operations", examples)
    for table in (OPERATIONS, CANDIDATES, AUDIT_ENTRIES):
        for side in (old, new):
            if table not in side.tables("public"):
                raise CannotCompare(f"{side.label} has no table {table}: migrate it first")
    operations = [read_operations(side, county) for side in (old, new)]
    if len(operations[0]) != len(operations[1]):
        lacking.add("operations", f"{len(operations[0])} in old, {len(operations[1])} in new")
    elif not operations[0]:
        lacking.add("operations", f"no import operation of {county} in old and new")
    differences = lacking.report(f"{len(operations[0])} in old and new")
    pairs = list(zip(*operations, strict=False))
    for number, (old_one, new_one) in enumerate(pairs, start=1):
        both = (old_one, new_one)
        findings = Findings(f"operation {number} ({old_one.intent})", examples)
        _check_ending(both, refused, number == len(pairs), findings)
        _check_staged_tables(number, old, new, both, findings)
        old_record, new_record = (
            Record(side, OPERATIONS, one.id) for side, one in zip((old, new), both, strict=True)
        )
        compare_records("", old_record, new_record, findings)
        candidates = [
            Record(side, CANDIDATES, one.candidate) if one.candidate else None
            for side, one in zip((old, new), both, strict=True)
        ]
        if candidates[0] and candidates[1]:
            compare_records("candidate.", candidates[0], candidates[1], findings)
        elif candidates[0] or candidates[1]:
            findings.add("candidates", f"candidate is only in {'old' if candidates[0] else 'new'}")
        entries = [audit_entries(side, one) for side, one in zip((old, new), both, strict=True)]
        if len(entries[0]) != len(entries[1]):
            findings.add(
                "audit entries",
                f"audit entries: {len(entries[0])} in old, {len(entries[1])} in new",
            )
        for entry, (old_entry, new_entry) in enumerate(zip(*entries, strict=False), start=1):
            compare_records(f"audit entry {entry}: ", old_entry, new_entry, findings)
        differences += findings.report(f"{old_one.status}, the same")
        if refused and old_one.status in REFUSED:
            for text in old.all(
                f"SELECT jsonb_array_elements_text(errors) FROM {OPERATIONS} WHERE id = %s",
                [old_one.id],
            )[:examples]:
                print(f"  refused with: {shown(text[0], text[0])[0]}")
    return differences


def _check_ending(
    both: tuple[Operation, Operation], refused: bool, last: bool, findings: Findings
) -> None:
    """Report an ending that shows no result, also when it is the same on both sides.

    A difference between the two endings is found with the other values.
    """
    if not both[0].ended and not both[1].ended:
        findings.add("endings", "did not end in old and new")
    old, new = both
    if refused:
        if last and old.status == new.status and old.status not in REFUSED:
            findings.add("endings", f"{old.status} in old and new, not refused")
        if last and old.status in REFUSED and new.status in REFUSED:
            if not old.says_why and not new.says_why:
                findings.add("endings", "refused without a message in old and new")
    elif last and old.status == new.status and old.status in REFUSED:
        findings.add(
            "endings",
            f"{old.status} in old and new. Add --refused when this refusal is what you compare",
        )


def _check_staged_tables(
    number: int, old: Side, new: Side, both: tuple[Operation, Operation], findings: Findings
) -> None:
    held = [side.label for side in (old, new) if f"staged {number}" in side.schemas]
    if len(held) == 1:
        findings.add("staged tables", f"staged tables are only in {held[0]}")
    waiting = [one.candidate_state for one in both if one.candidate_state in WAITING]
    if len(waiting) == 2 and not held:
        findings.add("staged tables", f"{waiting[0]} candidate has no staged tables in old and new")


def main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="Compare what two versions of an import stored.")
    parser.add_argument("county", choices=COUNTIES)
    parser.add_argument("kind", choices=sorted({kind for _, kind in REQUIRED}))
    parser.add_argument("old", help="the database that the old version filled: a name or a URL")
    parser.add_argument("new", help="the database that the new version filled")
    parser.add_argument(
        "--refused", action="store_true", help="the last import is refused in both databases"
    )
    parser.add_argument(
        "--empty",
        action="append",
        default=[],
        metavar="TABLE",
        help="this table must be empty in both databases, because the files hold no such row",
    )
    parser.add_argument(
        "--examples", type=int, default=3, help="how many of each kind of difference to show"
    )
    options = parser.parse_args(arguments)
    county, kind = options.county, options.kind
    if (county, kind) not in REQUIRED:
        parser.error(f"{county} has no {kind} import")
    for name in options.empty:
        if name not in TABLES or county not in TABLES[name].counties:
            parser.error(f"--empty: {name} is no table that is compared for {county}")

    sides: list[Side] = []
    try:
        for label in ("old", "new"):
            sides.append(Side(label, getattr(options, label)))
        old, new = sides
        if old.identity() == new.identity():
            raise CannotCompare(f"old and new are the same database, {old.name}")
        print(f"{county} {kind}: old is {old.name}, new is {new.name}")
        differences = compare_operations(county, old, new, options.refused, options.examples)
        found, tables, rows = compare_tables(
            county, kind, old, new, set(options.empty), options.refused, options.examples
        )
    except CannotCompare as error:
        print(f"Cannot compare: {error}", file=sys.stderr)
        return 2
    except psycopg2.Error as error:
        print(f"Cannot compare: the database failed: {error}", file=sys.stderr)
        return 2
    finally:
        for side in sides:
            side.connection.close()
    differences += found
    if differences:
        print(f"{counted(differences, 'difference')} in all")
        return 1
    print(f"No differences in {counted(rows, 'row')} of {counted(tables, 'table')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
