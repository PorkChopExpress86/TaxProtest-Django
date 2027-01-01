"""Rows built in Python as the text that PostgreSQL ``COPY ... WITH (FORMAT text)`` reads.

A parcel load stages what it takes from the layer this way, and ``copy_rows`` writes the rows of
any table. ``replace_year`` and ``temporary_table`` are its two uses in a load of a certified roll.
``replace_year_with_text`` is for rows that a reader gives as this text already.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Protocol

from django.db import DatabaseError, connection, models, transaction
from django.db.models.fields import NOT_PROVIDED


def escape_copy_text(value: str) -> str:
    """``value`` as one ``COPY`` column, with the characters that end or escape one escaped."""
    return (
        value.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")
    )


class CopyTextStream(io.RawIOBase):
    """Expose a text generator as the file object psycopg needs for COPY."""

    def __init__(self, lines: Iterator[str]) -> None:
        self._lines = lines
        self._buffer = ""

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunks = [self._buffer, *self._lines]
            self._buffer = ""
            return "".join(chunks).encode("utf-8")
        while len(self._buffer) < size:
            try:
                self._buffer += next(self._lines)
            except StopIteration:
                break
        value, self._buffer = self._buffer[:size], self._buffer[size:]
        return value.encode("utf-8")

    def readinto(self, buffer: bytearray) -> int:  # type: ignore[override]
        value = self.read(len(buffer))
        count = len(value)
        buffer[:count] = value
        return count


class _Readable(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


class _Blocks:
    """Blocks of ``COPY`` text, each of any length, as the file object psycopg needs."""

    def __init__(self, blocks: Iterable[bytes]) -> None:
        self._blocks = iter(blocks)
        self._rest = memoryview(b"")

    def read(self, size: int = -1) -> bytes:
        while not self._rest:
            block = next(self._blocks, None)
            if block is None:
                return b""
            self._rest = memoryview(block)
        size = len(self._rest) if size < 0 else size
        piece, self._rest = self._rest[:size], self._rest[size:]
        return bytes(piece)


class _WatchedStream:
    """Keeps what stops the reading of a stream, which the driver replaces with its own error."""

    def __init__(self, stream: _Readable) -> None:
        self._stream = stream
        self.stopped_by: BaseException | None = None

    def read(self, size: int = -1) -> bytes:
        try:
            return self._stream.read(size)
        except BaseException as exc:
            self.stopped_by = exc
            raise


#: As the driver refuses such a text in a parameter. An import stores this as its error.
NUL_REFUSAL = "A string literal cannot contain NUL (0x00) characters."


def _copy_value(value: object) -> str:
    if value is None:
        return r"\N"
    if not isinstance(value, str):
        return str(value)
    if "\0" in value:
        raise ValueError(NUL_REFUSAL)
    return escape_copy_text(value)


def copy_rows(table: str, columns: Sequence[str], rows: Iterable[Iterable[object]]) -> int:
    """Write ``rows`` to ``table`` in their order, one at a time, and return their number.

    None is stored as NULL. A column that is not in ``columns`` gets its default of the database:
    those of Django do not apply. ``rows`` must not use the database connection. What it raises,
    an interruption included, is raised here unchanged, and no row of this call is then stored.
    What the database refuses has the text that an INSERT would give it.
    """
    return _copy(table, columns, _as_text(rows))


def _as_text(rows: Iterable[Iterable[object]]) -> CopyTextStream:
    return CopyTextStream("\t".join(map(_copy_value, row)) + "\n" for row in rows)


def _copy(table: str, columns: Sequence[str], source: _Readable) -> int:
    """Write the ``COPY`` text of ``source`` as ``copy_rows`` says, and return its rows."""
    stream = _WatchedStream(source)
    quote = connection.ops.quote_name
    statement = (
        f"COPY {quote(table)} ({', '.join(map(quote, columns))}) FROM STDIN WITH (FORMAT text)"
    )
    try:
        # Django leaves the driver's own errors of this method as they are.
        with connection.cursor() as cursor, connection.wrap_database_errors:
            cursor.copy_expert(statement, stream)
            return cursor.rowcount
    except DatabaseError as error:
        if stream.stopped_by is not None:
            raise stream.stopped_by from None
        # An import stores this text. The line that COPY adds quotes the row, which can be a
        # person's name. The cause keeps it.
        refusal, added, _ = str(error).partition("\nCONTEXT:  COPY ")
        if added:
            error.args = (f"{refusal}\n",)
        raise


def replace_year(
    model: type[models.Model],
    names: Iterable[str],
    records: Iterable[Mapping[str, Any]],
    *,
    tax_year: int,
    source_file: str,
    log: logging.Logger,
) -> int:
    """Replace a tax year's rows with ``records``, in their order, and return their number.

    ``names`` are the columns that a record can give. A column that a record does not give gets
    its default, of the model or of the database.
    """
    given = {"tax_year": tax_year, "source_file": source_file}
    defaults = _defaults(model)
    columns = tuple({**defaults, **dict.fromkeys(names), **given})

    def rows() -> Iterator[list[object]]:
        for record in records:
            values = {**defaults, **record, **given}
            yield [values[column] for column in columns]

    return _replace_year(model, columns, _as_text(rows()), tax_year=tax_year, log=log)


def replace_year_with_text(
    model: type[models.Model],
    names: Sequence[str],
    open_blocks: Callable[[Sequence[str | None]], Iterable[bytes]],
    *,
    tax_year: int,
    source_file: str,
    log: logging.Logger,
) -> int:
    """Like ``replace_year``, for a reader that gives the rows as ``COPY`` text.

    ``open_blocks`` gets the values that every row has in common, and gives the text in blocks:
    for each row its ``names``, then those values. ``names`` does not hold the tax year, which is
    one of them.
    """
    common = {**_defaults(model), "tax_year": tax_year, "source_file": source_file}
    common = {name: value for name, value in common.items() if name not in names}
    blocks = open_blocks([None if value is None else str(value) for value in common.values()])
    columns = (*names, *common)
    return _replace_year(model, columns, _Blocks(blocks), tax_year=tax_year, log=log)


def _defaults(model: type[models.Model]) -> dict[str, Any]:
    """The defaults of the model's columns. COPY applies those of the database only."""
    return {
        field.name: field.get_default()
        for field in model._meta.concrete_fields
        if not field.primary_key and field.db_default is NOT_PROVIDED
    }


def _replace_year(
    model: type[models.Model],
    columns: Sequence[str],
    source: _Readable,
    *,
    tax_year: int,
    log: logging.Logger,
) -> int:
    with transaction.atomic():
        model._default_manager.filter(tax_year=tax_year).delete()
        written = _copy(model._meta.db_table, columns, source)
    log.info("Loaded %s rows into %s (tax_year=%s)", written, model._meta.db_table, tax_year)
    return written


@contextmanager
def temporary_table(
    name: str, columns: Mapping[str, str], rows: Iterable[Sequence[object]]
) -> Iterator[None]:
    """A temporary table with ``rows``, for one statement that joins it.

    It is dropped here and not at the commit, because one transaction can hold several loads.
    ``columns`` gives each column's type. Numbers are ``numeric``, which rounds nothing.
    """
    definition = ", ".join(f"{column} {kind}" for column, kind in columns.items())
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE TEMPORARY TABLE {name} ({definition})")
        copy_rows(name, tuple(columns), rows)
        cursor.execute(f"ANALYZE {name}")
        yield
        cursor.execute(f"DROP TABLE {name}")
