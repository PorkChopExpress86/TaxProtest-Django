"""Deep persistence module for Harris translated rows.

The public interface is :class:`HarrisPersistence` and its immutable
``PersistenceRequest`` / ``PersistenceResult`` values.  Source parsing and
HCAD business rules belong to ``hcad_fast``, whose rows arrive as PostgreSQL
``COPY`` text; this module owns only database writing and database-owned metadata.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import uuid4

import hcad_fast
from django.db import connection, transaction
from django.db.models import Model
from django.utils import timezone

logger = logging.getLogger(__name__)


class PersistenceDataset(StrEnum):
    """Logical Harris datasets supported by the persistence seam."""

    PROPERTY = "property"
    BUILDING = "building"
    EXTRA_FEATURE = "extra_feature"


class PersistenceWriteMode(StrEnum):
    """The two supported intents for writing one logical dataset."""

    REPLACE = "replace"
    ADD_MISSING = "add_missing"


class PersistenceError(RuntimeError):
    """Base class for deterministic persistence-contract failures."""


class InvalidPersistenceRequest(PersistenceError):
    """Raised when a request is not supported by this persistence slice."""


class UnsafeReplacementError(PersistenceError):
    """Raised when a replacement contains no loadable rows."""

    def __init__(
        self,
        *,
        dataset: PersistenceDataset,
        invalid: int,
        skipped: int,
    ) -> None:
        self.dataset = dataset
        self.invalid = invalid
        self.skipped = skipped
        super().__init__(
            f"Refusing to replace {dataset.value}: no loadable rows "
            f"(invalid={invalid}, skipped={skipped})"
        )


@dataclass(frozen=True)
class CopyStreamSource:
    """Opens the ``hcad_fast`` stream of a dataset's rows.

    ``open_stream`` takes the metadata values that the stream appends to every row.
    """

    open_stream: Callable[[tuple[str, ...]], hcad_fast.DatasetCopyReader]


@dataclass(frozen=True)
class PersistenceRequest:
    """One stateless request to persist a logical Harris dataset."""

    dataset: PersistenceDataset
    rows: CopyStreamSource
    write_mode: PersistenceWriteMode

    def __post_init__(self) -> None:
        if not isinstance(self.dataset, PersistenceDataset):
            raise InvalidPersistenceRequest("dataset must be a PersistenceDataset")
        if not isinstance(self.write_mode, PersistenceWriteMode):
            raise InvalidPersistenceRequest("write_mode must be a PersistenceWriteMode")


@dataclass(frozen=True)
class PersistenceResult:
    """Observable outcome of one persisted logical Harris dataset."""

    dataset: PersistenceDataset
    write_mode: PersistenceWriteMode
    loaded: int
    invalid: int
    skipped: int
    batch_id: str
    invalidated_datasets: frozenset[PersistenceDataset]


@dataclass(frozen=True)
class _DatasetContract:
    """The persistence-owned database contract for one translated dataset."""

    metadata_fields: tuple[str, ...]
    staging_table: str


_DATASET_CONTRACTS: dict[PersistenceDataset, _DatasetContract] = {
    PersistenceDataset.PROPERTY: _DatasetContract(
        metadata_fields=("created_at", "updated_at"),
        staging_table="harris_property_persistence_stage",
    ),
    PersistenceDataset.BUILDING: _DatasetContract(
        metadata_fields=("import_date", "import_batch_id", "created_at", "updated_at"),
        staging_table="harris_building_persistence_stage",
    ),
    PersistenceDataset.EXTRA_FEATURE: _DatasetContract(
        metadata_fields=("import_date", "import_batch_id", "created_at", "updated_at"),
        staging_table="harris_extra_feature_persistence_stage",
    ),
}


def _copy_rows(
    request: PersistenceRequest, *, timestamp: datetime, batch_id: str
) -> tuple[int, int, int]:
    """Stream the rows into a staging table, then into the dataset's own.

    Returns the loaded, invalid and skipped counts.
    """
    from ..models import BuildingDetail, ExtraFeature, PropertyRecord

    dataset = request.dataset
    contract = _DATASET_CONTRACTS[dataset]
    model_class: type[Model] = (
        PropertyRecord
        if dataset is PersistenceDataset.PROPERTY
        else (BuildingDetail if dataset is PersistenceDataset.BUILDING else ExtraFeature)
    )
    table = connection.ops.quote_name(model_class._meta.db_table)
    staging_table = connection.ops.quote_name(contract.staging_table)
    moment = timestamp.isoformat()
    metadata_values: tuple[str, ...]
    if dataset is PersistenceDataset.PROPERTY:
        metadata_values = (moment, moment)
    else:
        metadata_values = (moment, batch_id, moment, moment)

    stream = request.rows.open_stream(metadata_values)
    columns = (*stream.column_names, *contract.metadata_fields)
    quoted_columns = ", ".join(connection.ops.quote_name(column) for column in columns)
    replace = request.write_mode is PersistenceWriteMode.REPLACE
    with transaction.atomic(), connection.cursor() as cursor:
        if replace:
            cursor.execute(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE")
        cursor.execute(
            f"CREATE TEMPORARY TABLE {staging_table} ON COMMIT DROP AS "
            f"SELECT {quoted_columns} FROM {table} WHERE FALSE"
        )
        cursor.copy_expert(
            f"COPY {staging_table} ({quoted_columns}) FROM STDIN WITH (FORMAT text)",
            stream,
        )
        if replace and stream.candidates == 0:
            raise UnsafeReplacementError(
                dataset=dataset,
                invalid=stream.invalid,
                skipped=stream.skipped,
            )
        cursor.execute(
            f"INSERT INTO {table} ({quoted_columns}) "
            f"SELECT {quoted_columns} FROM {staging_table} ON CONFLICT DO NOTHING"
        )
        loaded = cursor.rowcount
        # The next file of this dataset is loaded in the same transaction.
        cursor.execute(f"DROP TABLE {staging_table}")

    return loaded, stream.invalid, stream.skipped + (stream.candidates - loaded)


class HarrisPersistence:
    """Persist translated Harris rows through one small, testable interface."""

    def persist(self, request: PersistenceRequest) -> PersistenceResult:
        """Persist one logical dataset, propagating operational database failures."""
        batch_id = uuid4().hex
        try:
            loaded, invalid, skipped = _copy_rows(
                request, timestamp=timezone.now(), batch_id=batch_id
            )
        except PersistenceError as exc:
            logger.warning(
                "Harris %s persistence rejected for write mode %s: %s",
                request.dataset.value,
                request.write_mode.value,
                exc,
            )
            raise
        except Exception:
            logger.exception(
                "Harris %s persistence failed for write mode %s",
                request.dataset.value,
                request.write_mode.value,
            )
            raise

        invalidated = (
            frozenset({PersistenceDataset.BUILDING, PersistenceDataset.EXTRA_FEATURE})
            if (
                request.dataset is PersistenceDataset.PROPERTY
                and request.write_mode is PersistenceWriteMode.REPLACE
            )
            else frozenset()
        )
        result = PersistenceResult(
            dataset=request.dataset,
            write_mode=request.write_mode,
            loaded=loaded,
            invalid=invalid,
            skipped=skipped,
            batch_id=batch_id,
            invalidated_datasets=invalidated,
        )
        logger.info(
            "Persisted Harris %s rows: loaded=%s invalid=%s skipped=%s mode=%s batch=%s",
            request.dataset.value,
            result.loaded,
            result.invalid,
            result.skipped,
            result.write_mode.value,
            result.batch_id,
        )
        return result
