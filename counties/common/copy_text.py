"""Rows built in Python as the text that PostgreSQL ``COPY ... WITH (FORMAT text)`` reads.

A parcel load stages what it takes from the layer this way, and ``copy_rows`` writes the rows of
any table.
"""

from __future__ import annotations

import io
from collections.abc import Iterable, Iterator, Sequence

from django.db import DatabaseError, connection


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


class _WatchedStream:
    """Keeps what stops the reading of a stream, which the driver replaces with its own error."""

    def __init__(self, stream: CopyTextStream) -> None:
        self._stream = stream
        self.stopped_by: BaseException | None = None

    def read(self, size: int = -1) -> bytes:
        try:
            return self._stream.read(size)
        except BaseException as exc:
            self.stopped_by = exc
            raise


def _copy_value(value: object) -> str:
    if value is None:
        return r"\N"
    if not isinstance(value, str):
        return str(value)
    if "\0" in value:
        # As the driver refuses it in a parameter. An import stores this text as its error.
        raise ValueError("A string literal cannot contain NUL (0x00) characters.")
    return escape_copy_text(value)


def copy_rows(table: str, columns: Sequence[str], rows: Iterable[Iterable[object]]) -> int:
    """Write ``rows`` to ``table`` in their order, one at a time, and return their number.

    None is stored as NULL. A column that is not in ``columns`` gets its default of the database:
    those of Django do not apply. ``rows`` must not use the database connection. What it raises,
    an interruption included, is raised here unchanged, and no row of this call is then stored.
    """
    written = 0

    def lines() -> Iterator[str]:
        nonlocal written
        for row in rows:
            written += 1
            yield "\t".join(map(_copy_value, row)) + "\n"

    stream = _WatchedStream(CopyTextStream(lines()))
    quote = connection.ops.quote_name
    statement = (
        f"COPY {quote(table)} ({', '.join(map(quote, columns))}) FROM STDIN WITH (FORMAT text)"
    )
    try:
        # Django leaves the driver's own errors of this method as they are.
        with connection.cursor() as cursor, connection.wrap_database_errors:
            cursor.copy_expert(statement, stream)
    except DatabaseError:
        if stream.stopped_by is not None:
            raise stream.stopped_by from None
        raise
    return written
