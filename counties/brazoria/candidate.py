"""Brazoria answers to the shared Candidate lifecycle, including exact source replay."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from django.conf import settings

from counties.brazoria.cad_refresh import CAD_LOAD_ORDER, CadRefreshStage
from counties.brazoria.gis_refresh import GisRefreshStage
from counties.brazoria.models import BrazoriaPropertySnapshot
from counties.brazoria.portal import certified_archive_name, gis_archive_name
from counties.brazoria.property_import import (
    MODELS,
    brazoria_candidate_load,
    outcome_populations,
)
from counties.brazoria.stage_contract import (
    CadStagePayload,
    GisSourcePayload,
    PropertyImportMode,
    PropertyImportRequest,
    RefreshOptions,
    StagePreparation,
)
from counties.common.candidate_lifecycle import CandidateLoad
from counties.common.candidate_ports import CandidateTables
from counties.common.import_coverage import OutcomePopulation
from counties.common.import_recovery import ReplayRejected, clear_replayed, copy_exact_source
from counties.common.import_source_selection import working_source_root
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption


def source_roots() -> tuple[Path, ...]:
    """The roots under which Brazoria imports keep managed sources, read on every call."""
    return (Path(settings.BRAZORIA_DOWNLOAD_DIR), Path(settings.BRAZORIA_EXTRACT_DIR))


class BrazoriaCandidatePort:
    """What the shared Candidate lifecycle asks Brazoria."""

    tables = CandidateTables(MODELS, county_scoped=frozenset({PropertyJurisdictionExemption}))

    def published(self) -> dict:
        snapshot = BrazoriaPropertySnapshot.objects.filter(is_active=True).first()
        return {
            "snapshot_id": snapshot.pk if snapshot else None,
            "tax_year": snapshot.tax_year if snapshot else None,
            "outcome": snapshot.outcome if snapshot else None,
        }

    def outcomes(self, candidate: ImportCandidate | None) -> dict[str, OutcomePopulation]:
        if candidate is None:
            return outcome_populations()
        partial = candidate.request["mode"] == PropertyImportMode.CAD_RECOVERY.value
        return outcome_populations(claimed_gis=not partial, deliberately_absent_gis=partial)

    def replay(self, source: ImportCandidate, operation: ImportOperation) -> CandidateLoad:
        partial = source.evidence["outcome"] == "partial"
        return brazoria_candidate_load(
            RetainedCadStage(source.sources),
            None if partial else RetainedGisStage(source.sources),
            PropertyImportRequest(
                mode=PropertyImportMode.CAD_RECOVERY if partial else PropertyImportMode.ANNUAL,
                options=RefreshOptions(
                    tax_year=source.request["tax_year"], skip_download=True, skip_extract=True
                ),
                prepare_only=True,
            ),
        )


def _copy_archive(sources, name):
    """Put the retained zip at ``name`` in the operation's downloads, or no zip if none was kept."""
    destination = working_source_root(Path(settings.BRAZORIA_DOWNLOAD_DIR)) / name
    clear_replayed(destination)
    item = next((item for item in sources if Path(item["path"]).suffix.lower() == ".zip"), None)
    if item is None:
        return None
    copy_exact_source(item, destination)
    return destination


class RetainedCadStage(CadRefreshStage):
    """Read a candidate's retained CAD inputs exactly instead of acquiring them."""

    def __init__(self, sources):
        super().__init__()
        self.sources = [item for item in sources if item.get("stage") == "cad"]

    def prepare(self, options):
        if not self.sources:
            raise ReplayRejected("Retained CAD sources are unavailable")
        year = self.sources[0]["source_year"]
        root = working_source_root(Path(settings.BRAZORIA_EXTRACT_DIR), extracted=True) / str(year)
        clear_replayed(root)
        files = {}
        # Load order: recorded sources, warnings and replay messages follow it (ADR-0024).
        for description in CAD_LOAD_ORDER:
            filename = description.filename
            item = next(
                (
                    item
                    for item in self.sources
                    if Path(item["path"]).name.upper().endswith(filename)
                ),
                None,
            )
            if item is None:
                raise ReplayRejected(f"Retained CAD input unavailable: {filename}")
            destination = root / Path(item["path"]).name
            copy_exact_source(item, destination)
            files[filename] = destination
        archive = _copy_archive(self.sources, certified_archive_name(year))
        return StagePreparation(
            "cad",
            year,
            options.tax_year or year,
            CadStagePayload(files, root, archive, self.sources[0].get("source_url") or ""),
            (),
        )


class RetainedGisStage(GisRefreshStage):
    """Read a candidate's retained GIS layer exactly instead of acquiring it."""

    def __init__(self, sources):
        super().__init__()
        self.sources = [item for item in sources if item.get("stage") == "gis"]

    def prepare(self, options):
        shape = next(
            (item for item in self.sources if Path(item["path"]).suffix.lower() == ".shp"), None
        )
        if shape is None:
            raise ReplayRejected("Retained GIS layer unavailable")
        original = Path(shape["path"])
        year = shape["source_year"]
        extract_root = working_source_root(Path(settings.BRAZORIA_EXTRACT_DIR), extracted=True)
        root = extract_root / "gis" / str(year)
        clear_replayed(root)
        for item in self.sources:
            path = Path(item["path"])
            if path.parent == original.parent and path.stem == original.stem:
                copy_exact_source(item, root / path.name)
        archive = _copy_archive(self.sources, gis_archive_name(year))
        return StagePreparation(
            "gis",
            year,
            options.tax_year or year,
            GisSourcePayload(
                root / original.name,
                root,
                archive,
                shape.get("source_url") or "",
                source_identity=shape.get("path", ""),
                source_as_of=date.fromtimestamp(original.stat().st_mtime),
            ),
            (),
        )
