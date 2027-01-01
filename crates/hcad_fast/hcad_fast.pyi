from collections.abc import Mapping, Sequence
from decimal import Decimal
from os import PathLike
from typing import Literal, TypedDict, Unpack

def module_version() -> str: ...

class FixturesTable:
    @staticmethod
    def empty() -> FixturesTable: ...
    @property
    def total_fixture_records(self) -> int: ...
    @property
    def records_used(self) -> int: ...
    @property
    def invalid(self) -> int: ...
    @property
    def skipped(self) -> int: ...
    @property
    def misaligned(self) -> int: ...
    @property
    def blank(self) -> int: ...
    @property
    def building_count(self) -> int: ...
    @property
    def conflict_building_count(self) -> int: ...
    @property
    def conflict_field_count(self) -> int: ...
    @property
    def missing_required_columns(self) -> bool: ...
    @property
    def problems(self) -> list[tuple[int, str, str]]: ...
    @property
    def problem_counts(self) -> dict[str, int]: ...
    def get_bedroom_count(self, account_number: str, building_number: int) -> int: ...
    def get_bathroom_count(self, account_number: str, building_number: int) -> float: ...
    def get_condition(self, account_number: str, building_number: int) -> str: ...
    @property
    def condition_counts(self) -> dict[str, int] | None: ...
    def get_fixtures(self, account_number: str, building_number: int) -> dict[str, float]: ...
    def get_stats(self) -> dict[str, int]: ...
    def to_fixtures_cache(self) -> dict[tuple[str, int], dict[str, float]]: ...
    def to_fixture_fields(self) -> dict[tuple[str, int], frozenset[str]]: ...
    def to_conflicting_fields(self) -> dict[tuple[str, int], frozenset[str]]: ...

class AccountMap:
    @staticmethod
    def from_dict(mapping: dict[str, int]) -> AccountMap: ...
    def __len__(self) -> int: ...
    def get(self, account: str) -> int | None: ...

class DatasetCopyReader:
    @property
    def column_names(self) -> tuple[str, ...]: ...
    @property
    def candidates(self) -> int: ...
    @property
    def invalid(self) -> int: ...
    @property
    def skipped(self) -> int: ...
    @property
    def eof(self) -> bool: ...
    def readable(self) -> bool: ...
    def read(self, size: int = -1) -> bytes: ...
    def readinto(self, buffer: bytearray | memoryview) -> int: ...

class FileValidation:
    @property
    def path(self) -> str: ...
    @property
    def records(self) -> int: ...
    @property
    def loaded(self) -> int: ...
    @property
    def invalid(self) -> int: ...
    @property
    def skipped(self) -> int: ...
    @property
    def misaligned(self) -> int: ...
    @property
    def blank(self) -> int: ...
    @property
    def observed_source_years(self) -> list[int]: ...
    @property
    def problems(self) -> list[tuple[int, str, str]]: ...
    @property
    def problem_counts(self) -> dict[str, int]: ...

class ValidationSummary:
    @property
    def loaded(self) -> int: ...
    @property
    def invalid(self) -> int: ...
    @property
    def skipped(self) -> int: ...
    @property
    def conflicts(self) -> list[tuple[str, tuple[object, ...]]]: ...
    @property
    def account_map(self) -> AccountMap | None: ...
    @property
    def files(self) -> list[FileValidation]: ...

def load_fixtures_file(path: str, structural_elements: str | None = None) -> FixturesTable: ...
def open_property_copy_stream(
    paths: list[str],
    metadata: list[str] | None = None,
    limit: int | None = None,
) -> DatasetCopyReader: ...
def open_building_copy_stream(
    paths: list[str],
    account_map: AccountMap | dict[str, int],
    fixtures: FixturesTable,
    metadata: list[str] | None = None,
) -> DatasetCopyReader: ...
def open_extra_feature_copy_stream(
    paths: list[str],
    account_map: AccountMap | dict[str, int],
    metadata: list[str] | None = None,
) -> DatasetCopyReader: ...
def validate_dataset(
    dataset: str,
    paths: list[str],
    account_map: AccountMap | dict[str, int] | None = None,
    fixtures: list[FixturesTable] | None = None,
    expected_year: int | None = None,
) -> ValidationSummary: ...

PacsKind = Literal["text", "whole", "whole_or_zero", "decimal"]
PacsProblemKind = Literal[
    "length",
    "short",
    "unexpected",
    "blank",
    "digits",
    "malformed",
    "not_plain",
    "too_large",
    "conflict",
    "nul",
]

class PacsRules(TypedDict, total=False):
    """What a caller can ask of a ``PacsReader``. Every name is one of its ``fields``."""

    #: The fields that tell rows apart. Two rows with one key are copies or a ``conflict``.
    key: Sequence[str]
    required: Sequence[str]
    #: The number that a whole-number field must hold.
    expected: Mapping[str, int]
    #: How many digits a text must consist of.
    digits: Mapping[str, int]
    #: The first numbers below and above those that a column holds.
    limits: Mapping[str, tuple[Decimal | int, Decimal | int]]
    #: The fields that ``PacsBatch.rows`` gives, and those of ``PacsBatch.copy_text``.
    rows: Sequence[str]
    copy: Sequence[str]
    #: What ``copy_text`` adds to every row. None is NULL.
    constants: Sequence[str | None]

class PacsProblem:
    """One thing that is wrong with one record.

    The kinds, in the order in which those of one record are reported:

    - ``length``: it does not have the length of the file's records. ``value`` is its own.
    - ``short``: it ends before the last field of the layout does. ``value`` is its length.
    - ``unexpected``: a field does not hold its ``expected`` number. ``value`` is what it holds.
    - ``blank``: a ``required`` field is blank.
    - ``digits``: a field of ``digits`` is not exactly so many digits, as ``str.isdigit`` sees them.
    - ``malformed``: a number field holds no finite number, or a whole-number field a fraction.
    - ``not_plain``: a whole-number field holds other characters than 0 to 9, such as ``+7``,
      ``7.0``, ``1_000``, or no number at all.
    - ``too_large``: PostgreSQL cannot store the number in the column with these ``limits``.
    - ``conflict``: an earlier row has the same ``key`` and other values.
    - ``nul``: a text of ``copy`` has a NUL character, which PostgreSQL cannot store.

    Several fields with one kind follow each other in the order of the layout (``required`` in
    its own).
    """

    @property
    def record(self) -> int:
        """The record's number in the file, from 1. Blank lines are not counted."""

    @property
    def line(self) -> int:
        """The line on which the record starts, from 1. Blank lines are counted."""

    @property
    def kind(self) -> PacsProblemKind: ...
    @property
    def field(self) -> str | None: ...
    @property
    def value(self) -> int | None: ...

class PacsBatch:
    """What the reader made of about 1 MiB of the file."""

    @property
    def rows(self) -> list[tuple[int | str | Decimal | None, ...]]:
        """For each row that is no copy: its record's number, then the fields of ``rows``."""

    @property
    def copy_text(self) -> bytes:
        """The same rows with the fields of ``copy``, then ``constants``, for ``COPY ... WITH
        (FORMAT text)``."""

    @property
    def problems(self) -> list[PacsProblem]:
        """All problems of these records, in the order of the file."""

class PacsReader:
    """Reads a fixed-width file of the appraisal software PACS, batch by batch.

    It decides nothing: a bad record is in ``problems``, and in the rows too, with what could be
    read of it. The caller looks at ``problems`` of each batch before it uses the rest.

    ``fields`` are (name, start, end, kind), from 0 and without the end, in any order. A number
    field has at most 18 characters. The kinds give the values of Python:

    - ``text``: stripped, and with one space for each run of ``\\s`` inside.
    - ``whole``: ``int``, or None when it is blank, all zeros or unreadable.
    - ``whole_or_zero``: ``int``, or 0 when it is blank or unreadable.
    - ``decimal``: ``Decimal``, or None when it is blank or unreadable. With ``implied_places``
      it is divided by ten to that power.

    Rows are copies when all ``fields`` are equal, where ``1.0`` and ``1.00`` are not. Only the
    first is given; ``duplicates`` counts the others. With a ``key``, a row whose key an earlier
    one has is a ``conflict`` when it is no copy of the first of them.

    Reading releases the interpreter's lock. An error of the file is the ``OSError`` that
    Python's ``open`` and ``read`` raise. A layout or rule that makes no sense is a ``ValueError``.
    """

    def __init__(
        self,
        path: str | PathLike[str],
        fields: Sequence[tuple[str, int, int, PacsKind]],
        *,
        implied_places: Mapping[str, int] = ...,
        **rules: Unpack[PacsRules],
    ) -> None: ...
    @property
    def record_length(self) -> int:
        """The commonest length of the first 1,000 lines, known before the first batch. 0 when
        the file has no record."""

    @property
    def records(self) -> int:
        """The records read so far, the copies and the bad ones included."""

    @property
    def duplicates(self) -> int: ...
    @property
    def problem_counts(self) -> dict[PacsProblemKind, int]: ...
    def __iter__(self) -> PacsReader: ...
    def __next__(self) -> PacsBatch: ...
