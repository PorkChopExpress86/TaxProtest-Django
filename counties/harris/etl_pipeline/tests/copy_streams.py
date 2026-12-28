"""Small HCAD files through the Rust COPY streams, for tests: read as text, or stored."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import hcad_fast
from django.db import connection

from counties.harris.etl_pipeline.persistence import (
    CopyStreamSource,
    HarrisPersistence,
    PersistenceDataset,
    PersistenceRequest,
    PersistenceResult,
    PersistenceWriteMode,
)


def source_file(test: TestCase, text: str, name: str = "source.txt") -> Path:
    """A latin-1 file of ``text`` that lasts as long as ``test``."""
    directory = TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    path = Path(directory.name) / name
    path.write_text(text, encoding="latin-1")
    return path


def check_stored_rows() -> None:
    """Check the foreign keys of the rows that a ``TestCase`` stored in its transaction.

    PostgreSQL refuses to empty a table while a check of its rows waits for the commit.
    """
    connection.check_constraints()


def copied_rows(stream: hcad_fast.DatasetCopyReader) -> list[dict[str, str]]:
    r"""The stream's rows as ``COPY`` text by column: ``t`` is true and ``\N`` is unknown."""
    lines = stream.read(-1).decode().split("\n")[:-1]
    return [dict(zip(stream.column_names, line.split("\t"), strict=True)) for line in lines]


def persist_files(
    dataset: PersistenceDataset,
    *paths: Path,
    account_map: dict[str, int] | None = None,
    write_mode: PersistenceWriteMode = PersistenceWriteMode.REPLACE,
) -> PersistenceResult:
    """Store the files as one stream; buildings have no room counts from ``fixtures.txt``."""
    names = [str(path) for path in paths]

    def open_stream(metadata: tuple[str, ...]) -> hcad_fast.DatasetCopyReader:
        if dataset is PersistenceDataset.PROPERTY:
            return hcad_fast.open_property_copy_stream(names, metadata=list(metadata))
        assert account_map is not None
        if dataset is PersistenceDataset.BUILDING:
            return hcad_fast.open_building_copy_stream(
                names, account_map, hcad_fast.FixturesTable.empty(), metadata=list(metadata)
            )
        return hcad_fast.open_extra_feature_copy_stream(names, account_map, metadata=list(metadata))

    return HarrisPersistence().persist(
        PersistenceRequest(
            dataset=dataset,
            rows=CopyStreamSource(open_stream=open_stream),
            write_mode=write_mode,
        )
    )
