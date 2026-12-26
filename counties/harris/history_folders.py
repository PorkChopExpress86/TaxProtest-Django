"""Which files of an old history import are the last good ones.

The source cleanup removes the folders of an old history import and keeps the newest. A newer
download can be damaged, and the newest copy can lack a year, so the files themselves decide what
an old folder still has to be kept for. What the imports recorded does not show it: they also
record a zip that they could not use.
"""

from __future__ import annotations

import filecmp
import zipfile
from collections.abc import Callable
from io import TextIOWrapper
from pathlib import Path
from typing import NamedTuple, TextIO

from counties.harris.assessment_history import (
    HEARING_MEMBER,
    HEARING_REQUIRED,
    REAL_ACCT_REQUIRED,
    has_rows_for,
)
from counties.harris.etl_pipeline.candidate import source_roots
from counties.harris.etl_pipeline.extract import ZIP_READ_ERRORS, check_member_names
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
    Extracted text counts only where neither import has a good zip of it.
    """
    old_zips, old_texts = old
    new_zips, new_texts = (folder or Path("/nonexistent") for folder in newest)
    kept = []
    for source in _SOURCES:
        for year in _years(old_zips, old_texts):
            old_zip, new_zip = (root / str(year) / source.archive for root in (old_zips, new_zips))
            if old_zip.is_file() and not _same(old_zip, new_zip):
                if _is_good(_zip_has_rows, old_zip, source, year, unreadable=True) and not (
                    _is_good(_zip_has_rows, new_zip, source, year, unreadable=False)
                ):
                    kept.append(old_zip)
            old_text, new_text = (
                root / str(year) / source.member for root in (old_texts, new_texts)
            )
            if (
                old_text.is_file()
                and not _is_good(_zip_has_rows, new_zip, source, year, unreadable=False)
                and not _is_good(_zip_has_rows, old_zip, source, year, unreadable=False)
                and not _is_good(_text_has_rows, new_text, source, year, unreadable=False)
                and _is_good(_text_has_rows, old_text, source, year, unreadable=True)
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


def _same(old: Path, new: Path) -> bool:
    try:
        return filecmp.cmp(old, new, shallow=False)
    except OSError:
        return False


def _is_good(
    has_rows: Callable[[Path, _Source, int], bool],
    path: Path,
    source: _Source,
    year: int,
    *,
    unreadable: bool,
) -> bool:
    """Say whether an import of ``year`` could load the file.

    ``unreadable`` is the answer for a file that the disk cannot give, about which nothing is known.
    """
    try:
        return path.is_file() and has_rows(path, source, year)
    except OSError:
        return unreadable


def _zip_has_rows(path: Path, source: _Source, year: int) -> bool:
    try:
        with zipfile.ZipFile(path) as contents:
            check_member_names(contents)
            if source.member.name not in contents.namelist() or contents.testzip() is not None:
                return False
            with contents.open(source.member.name) as stream:
                return _has_rows(
                    TextIOWrapper(stream, encoding="latin-1", newline=""), source, year
                )
    except OSError:
        raise
    except ZIP_READ_ERRORS:
        return False


def _text_has_rows(path: Path, source: _Source, year: int) -> bool:
    with path.open(encoding="latin-1", newline="") as stream:
        return _has_rows(stream, source, year)


def _has_rows(stream: TextIO, source: _Source, year: int) -> bool:
    try:
        return has_rows_for(
            dict_rows(stream, source.member.name, source.required), source.year_column, year
        )
    except SourceLayoutError:
        return False
