"""Harris answers to the shared Candidate lifecycle, including exact source replay."""

from __future__ import annotations

from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import Any

from django.conf import settings

from counties.common.candidate_lifecycle import CandidateLoad
from counties.common.candidate_ports import CandidateTables
from counties.common.import_coverage import OutcomePopulation
from counties.common.import_recovery import ReplayRejected, clear_replayed, copy_exact_source
from counties.common.import_states import CandidateState
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.readiness import outcome_populations, published_year
from counties.harris.source_catalog import (
    DEFAULT_HCAD_SOURCE_CATALOG,
    HarrisImportStage,
    HcadSourceId,
)

from .config import DataSource, ETLConfig
from .extract import ExtractManager
from .import_plan import HarrisImportPlan
from .orchestrator import (
    HarrisAcquisitionMode,
    HarrisExtractionMode,
    HarrisImportRequest,
    HarrisPrepare,
    HarrisReplay,
    harris_candidate_load,
)
from .source_reading import HcadDataset, read_hcad_source

MODELS = (PropertyRecord, BuildingDetail, ExtraFeature)


def source_roots() -> tuple[Path, ...]:
    """The roots under which Harris imports keep managed sources, read on every call."""
    return (Path(settings.HCAD_DOWNLOAD_DIR), Path(settings.HCAD_EXTRACT_DIR))


class HarrisCandidatePort:
    """What the shared Candidate lifecycle asks Harris."""

    tables = CandidateTables(
        MODELS,
        deferred_keys=(
            (BuildingDetail, "property_id", PropertyRecord, "id"),
            (ExtraFeature, "property_id", PropertyRecord, "id"),
        ),
    )

    def published(self) -> dict:
        current = (
            ImportCandidate.objects.filter(county="harris", state=CandidateState.PUBLISHED)
            .values("pk", "property_source_year")
            .first()
        )
        return {
            "candidate_id": str(current["pk"]) if current else None,
            "property_source_year": current["property_source_year"] if current else None,
        }

    def outcomes(self, candidate: ImportCandidate | None) -> dict[str, OutcomePopulation]:
        if candidate is None:
            return outcome_populations(published_year())
        return outcome_populations(
            candidate.property_source_year,
            claimed_gis=HarrisImportStage.GIS
            in HarrisImportPlan.from_legacy_scope(candidate.request["plan"]).stages,
        )

    def replay(self, source: ImportCandidate, operation: ImportOperation) -> CandidateLoad:
        # A full replay cannot substitute the current dataset's dependent facts.
        plan = HarrisImportPlan.from_legacy_scope("full")
        # Checked first: the load below fills the working roots with a full copy.
        loaded = replayable_records(
            source, plan.select_sources(DEFAULT_HCAD_SOURCE_CATALOG.required_sources())
        )
        return harris_candidate_load(
            HarrisImportRequest(
                plan=plan,
                data_year=source.request["data_year"],
                acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
                extraction=HarrisExtractionMode.REUSE_EXTRACTED,
                load=HarrisPrepare(
                    validate_completeness=source.request.get("validate_completeness", True)
                ),
            ),
            operation,
            replay=HarrisReplay(
                property_source_year=source.property_source_year,
                seed=partial(seed_sources, loaded),
            ),
        )


def _import_of(record: dict[str, Any], own_import: str) -> str:
    """The import that loaded the recorded file; a candidate's own records do not name theirs."""
    return record.get("source_operation_id") or own_import


def loaded_records(
    recorded: list[dict[str, Any]], own_import: str, source: DataSource
) -> list[dict[str, Any]]:
    """Return the records of the files that the last import of ``source`` loaded, or refuse them.

    ``recorded`` are the sources of a candidate that ``own_import`` prepared. Its own records come
    before the inherited ones, so a source's first record is of the last import that loaded it.
    Older files of the source are left out. The returned records share one ``requested_year``: the
    year the files were imported as.
    """
    records = [item for item in recorded if item.get("source_id") == source.source_id.value]
    for item in records:
        # An import keeps its files in a folder of its own. With another import in its record, a
        # file that was loaded would be left out below without a word.
        if (".imports", _import_of(item, own_import)) not in pairwise(Path(item["path"]).parts):
            raise ReplayRejected(
                f"Retained Harris records do not say which import loaded each file of {source.name}"
            )
    loaded = [
        item
        for item in records
        if _import_of(item, own_import) == _import_of(records[0], own_import)
    ]
    years = [item.get("requested_year") for item in loaded]
    # Source validation accepts rows and parcels of any year when it is given none.
    if any(type(year) is not int or year != years[0] for year in years):
        raise ReplayRejected(
            f"Retained Harris records do not give one year for the files of {source.name}"
        )
    return loaded


def replayable_records(
    replayed: ImportCandidate, sources: list[DataSource]
) -> dict[str, list[dict[str, Any]]]:
    """Return the records of the last loaded files of each source, by its name, or refuse them.

    Refused are records that do not say which files those are, or the one year they were imported
    as, a source without files, and an append or limited publication.
    """
    retained = replayed.sources
    own_import = str(replayed.operation_id)
    loaded = {source.name: loaded_records(retained, own_import, source) for source in sources}
    owners = {
        _import_of(item, own_import)
        for item in retained
        if item.get("source_id") == HcadSourceId.REAL_ACCOUNT_OWNER.value
    }
    for owner in ImportCandidate.objects.filter(county="harris", operation_id__in=owners):
        # No import stores this key since #397, but candidates from before can have it.
        options = owner.request.get("property_file", {})
        if options.get("append") or options.get("limit") is not None:
            raise ReplayRejected(
                "Automatic recovery is unavailable for append or limited publications; "
                "a reviewed county import of complete source inputs is required"
            )
    for name, records in loaded.items():
        if not records:
            raise ReplayRejected(f"Retained full Harris inputs are unavailable for {name}")
    return loaded


def _place_below(source_folder: str, original: Path) -> Path | None:
    """Where a file lay in the source's folder of extracted files, or None if it lay elsewhere.

    The source's folder is the one directly in the import's own, ``.imports/<operation id>/``. A
    folder deeper down can have the same name.
    """
    for parent in original.parents:
        if parent.name == source_folder and parent.parent.parent.name == ".imports":
            return original.relative_to(parent)
    return None


def seed_sources(
    loaded: dict[str, list[dict[str, Any]]],
    config: ETLConfig,
    sources: list[DataSource],
    operation: ImportOperation,
) -> None:
    """Fill each source's zip and extracted folder with the files that ``loaded`` records.

    Two recorded files that would get the same place are refused, because one would be left out.
    An import from before #478 did not extract the file of conditions, so it is taken from the zip.
    """
    manager = ExtractManager(config)
    for source in sources:
        copied: dict[Path, Path] = {}
        root = manager.get_extract_path(source)
        archive = manager.get_archive_path(source)
        clear_replayed(root, archive)
        for item in loaded[source.name]:
            original = Path(item["path"])
            below = _place_below(root.name, original)
            # A parcel layer can have a .zip among its own files, which is not the source's zip.
            zipped = below is None and original.suffix.lower() == ".zip"
            destination = archive if zipped else root / (below or original.name)
            other = copied.get(destination)
            if other == original:
                continue  # recorded twice
            if other is not None:
                raise ReplayRejected(
                    f"Retained Harris records give two files of {source.name} the same place: "
                    f"{other} and {original}"
                )
            copy_exact_source(item, destination)
            copied[destination] = original
            if zipped:
                operation.evidence.setdefault("acquired_sources", {})[source.filename] = {
                    "source_url": item.get("source_url"),
                    "source_year": item.get("source_year"),
                }
        if (
            source.source_id is HcadSourceId.REAL_BUILDING_LAND
            and archive.is_file()
            and not read_hcad_source(source, root).files(HcadDataset.CONDITION)
        ):
            manager.extract_member(source, "structural_elem1.txt")


__all__ = [
    "MODELS",
    "outcome_populations",
]
