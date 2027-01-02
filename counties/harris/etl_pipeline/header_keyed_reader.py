"""Read an HCAD text file as rows keyed by its own header.

The assessment history and jurisdiction imports read their files this way. The Property, Building
and Extra Feature files are translated by ``hcad_fast`` instead (ADR-0026).
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TextIO


def _open_text(filepath: Path) -> tuple[Iterator[list[str]], TextIO]:
    """Open a HCAD data file as a tab-delimited positional csv.reader."""
    fh = open(filepath, encoding="latin-1", errors="ignore", newline="")
    reader = csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)
    return reader, fh


class SourceLayoutError(ValueError):
    """An HCAD file lacks a column its reader needs, or holds a value that cannot be stored."""


def iter_dict_rows(path: Path, required: Iterable[str]) -> Iterator[dict[str, str]]:
    """Yield header-keyed rows, failing before the first row if a required column is absent."""
    reader, fh = _open_text(path)
    with fh:
        header = next(reader, [])
        missing = [name for name in required if name not in header]
        if missing:
            raise SourceLayoutError(
                f"{path.name}: missing required column(s) {', '.join(missing)}; "
                f"header is {', '.join(header) or '(empty)'}"
            )
        for row in reader:
            if row:
                yield dict(zip(header, row, strict=False))
