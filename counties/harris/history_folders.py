"""Which files of an old history import are the last good ones.

The source cleanup removes the folders of an old history import and keeps the newest. A newer
download can be damaged, and the newest copy can lack a year. So a file is given up only when the
newest folder has one in its place that an import has loaded. That is known from what the imports
recorded, not from a check of the file, because an import can refuse a file for many reasons. An
old file needs no such proof to stay: it is enough that it looks usable.
"""

from __future__ import annotations

import csv
import filecmp
import zipfile
from io import TextIOWrapper
from pathlib import Path, PurePosixPath
from typing import NamedTuple, TextIO

from counties.common.import_source_digests import file_digest
from counties.common.models import ImportOperation
from counties.harris.assessment_history import (
    HEARING_MEMBER,
    HEARING_REQUIRED,
    REAL_ACCT_REQUIRED,
    has_rows_for,
)
from counties.harris.etl_pipeline.candidate import source_roots
from counties.harris.etl_pipeline.extract import ZIP_READ_ERRORS
from counties.harris.etl_pipeline.row_reader import SourceLayoutError, dict_rows
from counties.harris.source_catalog import (
    DEFAULT_HCAD_SOURCE_CATALOG,
    REAL_ACCT_MEMBER_PATH,
    HcadSourceId,
)


def history_roots() -> tuple[Path, ...]:
    """The folders for the history import's downloads and extracted files.

    An option of the import can name others.
    """
    return tuple(root / "assessment_history" for root in source_roots())


class _Source(NamedTuple):
    archive: str
    member: Path  # relative to the folder of a year's extracted files
    required: tuple[str, ...]
    year_column: str


_SOURCES = tuple(
    _Source(DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).filename, *details)
    for source_id, *details in (
        (HcadSourceId.REAL_ACCOUNT_OWNER, REAL_ACCT_MEMBER_PATH, REAL_ACCT_REQUIRED, "yr"),
        (HcadSourceId.HEARING_FILES, HEARING_MEMBER, HEARING_REQUIRED, "Tax_Year"),
    )
)


def last_good_files(old: tuple[Path, ...], newest: tuple[Path | None, ...]) -> list[Path]:
    """The files in an ``old`` import's folders that nothing in the ``newest`` ones can replace.

    Both give the folder of downloads, then that of extracted files. ``None`` stands for no copy.
    Extracted text counts only when neither import has a good zip of it.
    """
    old_zips, old_texts = old
    new_zips, new_texts = newest
    loaded = _loaded_files()
    kept = []
    for source in _SOURCES:
        for year in _years(*old):
            old_zip = old_zips / str(year) / source.archive
            old_text = old_texts / str(year) / source.member
            new_zip = new_zips and new_zips / str(year) / source.archive
            new_text = new_texts and new_texts / str(year) / source.member
            if _was_loaded(new_zip, source, year, loaded):
                continue
            zip_is_usable = _looks_usable(old_zip, source, year)
            if zip_is_usable and not _same(old_zip, new_zip):
                kept.append(old_zip)
            if (
                not zip_is_usable
                and not _was_loaded(new_text, source, year, loaded)
                and _looks_usable(old_text, source, year)
                and not _same(old_text, new_text)
            ):
                kept.append(old_text)
    return kept


def _years(*folders: Path) -> list[int]:
    return sorted(
        {
            int(path.name)
            for folder in folders
            if folder.is_dir()
            for path in folder.iterdir()
            if path.name.isdecimal()
        }
    )


def _loaded_files() -> set[tuple[int, str, str]]:
    """The year, name and digest of each file from which a history import stored rows.

    An import records every zip of a year that it loads, also one that it could not use. So a zip
    counts only when the import recorded the text file from it too.
    """
    loaded = set()
    imports = ImportOperation.objects.filter(
        county="harris", intent="assessment_history", evidence__committed=True
    )
    for sources in imports.values_list("evidence__sources", flat=True):
        files = {
            (item.get("selected_year"), Path(item["path"]).name, item["sha256"])
            for item in sources or []
        }
        names = {(year, name) for year, name, _ in files}
        loaded |= {
            (year, name, digest)
            for year, name, digest in files
            for source in _SOURCES
            if name in (source.archive, source.member.name) and (year, source.member.name) in names
        }
    return loaded


def _was_loaded(
    path: Path | None, source: _Source, year: int, loaded: set[tuple[int, str, str]]
) -> bool:
    """Say whether an import stored rows from this very file, which the disk still has unchanged.

    A hearing file without rows for its year is loaded without an error, but gives nothing.
    """
    try:
        return (
            path is not None
            and path.is_file()
            and (year, path.name, file_digest(path)) in loaded
            and _has_rows(path, source, year)
        )
    except OSError:
        return False


def _looks_usable(path: Path, source: _Source, year: int) -> bool:
    """Say whether an import of ``year`` may be able to load the file. A doubt counts as yes."""
    try:
        return path.is_file() and _has_rows(path, source, year)
    except OSError:
        return True  # the disk cannot give the file, so nothing is known about it


def _same(old: Path, new: Path | None) -> bool:
    try:
        return new is not None and filecmp.cmp(old, new, shallow=False)
    except OSError:
        return False


def _has_rows(path: Path, source: _Source, year: int) -> bool:
    """Say whether the text, or the text in the zip, can be read and has a row for ``year``."""
    try:
        if path.name != source.archive:
            with path.open(encoding="latin-1", newline="") as text:
                return _rows_in(text, source, year)
        with zipfile.ZipFile(path) as contents:
            for name in contents.namelist():
                if PurePosixPath(name).name == source.member.name:
                    with contents.open(name) as stream:
                        text = TextIOWrapper(stream, encoding="latin-1", newline="")
                        return _rows_in(text, source, year)
        return False
    except OSError:
        raise
    except (*ZIP_READ_ERRORS, SourceLayoutError, csv.Error):
        return False


def _rows_in(text: TextIO, source: _Source, year: int) -> bool:
    return has_rows_for(
        dict_rows(text, source.member.name, source.required), source.year_column, year
    )
