"""Rows built in Python as the text that PostgreSQL ``COPY ... WITH (FORMAT text)`` reads.

The parcel load stages its coordinates this way. Translated rows come from ``hcad_fast`` as
``COPY`` text already.
"""

from __future__ import annotations

import io
from collections.abc import Iterator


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
