"""County-owned import of one Brazoria detailed property snapshot.

The module owns source-year checks, the candidate load and its evidence; the
shared Candidate lifecycle stages, qualifies, publishes and retains the
candidate's sources. CAD and GIS source stages remain their own adapters,
including CAD inspection and preflight rules.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from django.core.management.base import CommandError

from counties.brazoria.cad_refresh import CadRefreshStage, inspect_cad
from counties.brazoria.models import (
    BrazoriaPropertySnapshot,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
)
from counties.brazoria.parcel_layer import ParcelLayerStage
from counties.brazoria.readiness import BrazoriaActiveSnapshotReadiness, BrazoriaSnapshotFacts
from counties.brazoria.stage_contract import (
    AnnualRefreshStage,
    ParcelSourcePayload,
    PropertyImportMode,
    PropertyImportOutcome,
    PropertyImportRequest,
    PropertyImportResult,
    PropertyImportStage,
    RefreshOptions,
    StagePreparation,
    StageResult,
)
from counties.common.candidate_lifecycle import (
    CandidateLoad,
    Ending,
    Loaded,
    apply_candidate,
    candidate_operation,
    prepare,
)
from counties.common.import_coverage import OutcomePopulation
from counties.common.import_states import CandidateState, OperationStatus, operation_status_for
from counties.common.import_writers import fenced_write
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption


@dataclass(frozen=True)
class AnnualRefreshResult:
    """The stage-aware outcome of a completed or dry-run annual refresh."""

    tax_year: int
    cad: StageResult
    gis: StageResult
    dry_run: bool
    candidate_state: str = CandidateState.PUBLISHED
    candidate_id: str | None = None
    operation_id: str | None = None


PROPERTY_MODELS = (
    PropertyAccount,
    PropertyLand,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
)
MODELS = (*PROPERTY_MODELS, PropertyJurisdictionExemption, BrazoriaPropertySnapshot)


def outcome_populations(
    *, claimed_gis=False, deliberately_absent_gis=False
) -> dict[str, OutcomePopulation]:
    reader = BrazoriaActiveSnapshotReadiness()
    snapshot = reader.active_snapshot()
    names = ("search", "comparable", "report", "tax")
    eligible = {name: set() for name in names}
    exclusions = {name: {} for name in names}
    # One readiness rule surveys the whole snapshot; coverage never searches.
    projections = reader.survey(snapshot=snapshot) if snapshot else {}
    accounts = (
        PropertyAccount.objects.filter(tax_year=snapshot.tax_year)
        if snapshot
        else PropertyAccount.objects.none()
    )
    for prop_id, projection in projections.items():
        for name, ready in (
            ("search", projection.search_ready),
            ("comparable", projection.comparable_ready),
            ("report", projection.report_ready),
            ("tax", projection.tax_impact_ready),
        ):
            if ready and not (deliberately_absent_gis and name != "search"):
                eligible[name].add(prop_id)
            else:
                exclusions[name][prop_id] = [
                    projection.reason_for(name)
                    or "GIS deliberately absent from explicit Partial candidate"
                ]
    structural_inputs = accounts.filter(living_area__isnull=False).exists() or bool(
        snapshot
        and PropertyLand.objects.filter(tax_year=snapshot.tax_year, acreage__isnull=False).exists()
    )
    has_gis = (
        claimed_gis
        or accounts.exclude(coordinate_source="")
        .filter(coordinate_source_year__isnull=False)
        .exists()
    )
    comparable_supported = has_gis and structural_inputs and not deliberately_absent_gis
    # Supported follows the same report-pool count that decides report-ready.
    report_supported = (
        comparable_supported
        and BrazoriaSnapshotFacts.surveyed(projections.values()).report_pool_reached
    )
    # A tax gap is independently unavailable. The authoritative projection
    # requires complete matching-year rates and values before claiming it.
    tax_supported = bool(eligible["tax"]) and not deliberately_absent_gis
    supported = {
        "search": snapshot is not None,
        "comparable": comparable_supported,
        "report": report_supported,
        "tax": tax_supported,
    }
    reasons = {
        "search": "Active property snapshot unavailable",
        "comparable": "GIS or structural comparable prerequisites unavailable",
        "report": "Equity facts and at least three qualifying comparables are required",
        "tax": "Complete matching-year report, jurisdiction, values and rates are required",
    }
    return {
        name: OutcomePopulation(
            eligible[name],
            supported=supported[name],
            reason="" if supported[name] else reasons[name],
            exclusions=exclusions[name],
            deliberately_absent=deliberately_absent_gis and name != "search",
        )
        for name in names
    }


class _CandidateSource:
    """Keep actual county source inspection beside candidate-only persistence."""

    def __init__(self, stage: AnnualRefreshStage, operation: ImportOperation):
        self.stage, self.operation, self.name = stage, operation, stage.name

    def prepare(self, options):
        preparation = self.stage.prepare(options)
        measured = self.stage.inspect(preparation, self.operation)
        self.operation.evidence.setdefault("inspection", {})[self.name] = dict(measured.metrics)
        return preparation

    def persist(self, preparation):
        result = self.stage.persist(preparation)
        self.operation.warnings.extend(result.warnings)
        return result


def brazoria_candidate_load(
    cad: AnnualRefreshStage, gis: AnnualRefreshStage | None, request: PropertyImportRequest
) -> CandidateLoad:
    """Load the requested Brazoria snapshot into a staged candidate schema."""

    def run(candidate: ImportCandidate, operation: ImportOperation) -> Loaded:
        operation.evidence["validation"] = {
            "valid": False,
            "database_publication": "Database publication untested",
        }
        importer = BrazoriaPropertyImport(
            _CandidateSource(cad, operation), _CandidateSource(gis, operation) if gis else None
        )
        result = importer._run_unstaged(replace(request, prepare_only=False), operation)
        operation.evidence["validation"]["valid"] = True
        operation.requested_year = result.tax_year
        return Loaded(
            complete=True,
            identity={"tax_year": result.tax_year},
            evidence={
                "population": {
                    model._meta.model_name: model.objects.filter(tax_year=result.tax_year).count()
                    for model in PROPERTY_MODELS
                },
                "coordinate_provenance": list(
                    PropertyAccount.objects.filter(tax_year=result.tax_year)
                    .exclude(coordinate_source="")
                    .values("prop_id", "coordinate_source", "coordinate_source_year")
                ),
                "outcome": result.outcome.value,
                "tax_year": result.tax_year,
                "cad": dict(result.cad.metrics) if result.cad else None,
                "gis": dict(result.gis.metrics) if result.gis else None,
                "inspection": operation.evidence.get("inspection", {}),
            },
            audit={
                "capabilities": (
                    "Parcel-layer capabilities unavailable"
                    if result.gis is None
                    else "Current parcel layer inspected"
                )
            },
            result=result,
        )

    return CandidateLoad(
        identity={"mode": request.mode.value, "tax_year": request.options.tax_year},
        # GIS recovery keeps the published CAD rows, so inherits their sources.
        carries_published=request.mode is PropertyImportMode.GIS_RECOVERY,
        run=run,
    )


def _published_after_failure(ending: Ending, operation: ImportOperation) -> PropertyImportResult:
    """The result when a committed publication's later failure was suppressed."""
    observed = operation.publication_after
    return PropertyImportResult(
        tax_year=observed["tax_year"],
        outcome=PropertyImportOutcome(observed["outcome"]),
        cad=None,
        gis=None,
        snapshot_id=observed["snapshot_id"],
        dry_run=False,
        operation_id=operation.pk,
        candidate_id=ending.candidate_id,
        cleanup_warnings=ending.warnings,
    )


@dataclass(frozen=True)
class _PreparedStage:
    """A source adapter with the preparation it must persist inside the publication fence."""

    stage: AnnualRefreshStage
    preparation: StagePreparation


class BrazoriaPropertyImport:
    """Prepare and publish a completed or Partial Brazoria property snapshot."""

    def __init__(self, cad: AnnualRefreshStage, gis: AnnualRefreshStage | None):
        self._cad = cad
        self._gis = gis

    def run(self, request: PropertyImportRequest, *, reviewer=None) -> PropertyImportResult:
        active = BrazoriaPropertySnapshot.objects.filter(is_active=True).first()
        with candidate_operation(
            "brazoria",
            "preview" if request.options.dry_run else request.mode.value,
            actor=request.actor,
            origin=request.origin,
            requested_year=request.options.tax_year,
            publication_before=(
                {"snapshot_id": active.pk, "tax_year": active.tax_year} if active else None
            ),
            shape=_published_after_failure,
        ) as handle:
            operation = handle.import_operation
            if request.candidate_id is not None:
                candidate = ImportCandidate.objects.get(pk=request.candidate_id, county="brazoria")
                if candidate.request != {
                    "mode": request.mode.value,
                    "tax_year": request.options.tax_year or candidate.request["tax_year"],
                }:
                    raise ValueError("Candidate request identity differs from application")
                operation.requested_year = candidate.request["tax_year"]
                applied = apply_candidate(
                    operation, candidate.pk, user=reviewer, reason=request.application_reason
                )
                active = BrazoriaPropertySnapshot.objects.get(is_active=True)
                status = applied.operation_status
                completed = PropertyImportResult(
                    tax_year=active.tax_year,
                    outcome=PropertyImportOutcome(active.outcome),
                    cad=(
                        StageResult("cad", candidate.evidence["cad"])
                        if candidate.evidence["cad"]
                        else None
                    ),
                    gis=(
                        StageResult("gis", candidate.evidence["gis"])
                        if candidate.evidence["gis"]
                        else None
                    ),
                    snapshot_id=active.pk,
                    dry_run=False,
                    candidate_id=candidate.pk,
                    candidate_state=status,
                    already_applied=applied.already_applied,
                )
            elif request.options.dry_run:
                completed = self._preview(request, operation)
                status = OperationStatus.COMPLETED
            else:
                # An automatic publication runs under the reservation that prepared it.
                prepared = prepare(
                    operation,
                    brazoria_candidate_load(self._cad, self._gis, request),
                    automatic_publication=not request.prepare_only,
                    user=reviewer,
                    reason=request.application_reason,
                )
                state = CandidateState(prepared.candidate.state)
                status = operation_status_for(state)
                completed = replace(
                    prepared.result,
                    snapshot_id=None,
                    prepared=True,
                    candidate_id=prepared.candidate.pk,
                    candidate_state=state,
                )
                if state is CandidateState.PUBLISHED:
                    active = BrazoriaPropertySnapshot.objects.get(is_active=True)
                    completed = replace(
                        completed,
                        tax_year=active.tax_year,
                        outcome=PropertyImportOutcome(active.outcome),
                        snapshot_id=active.pk,
                        prepared=False,
                    )
            result = replace(completed, operation_id=operation.pk)
            operation.status = status
            if result.snapshot_id is None:
                # Publication, when it happens, records the published identity itself.
                operation.publication_after = operation.publication_before
            operation.evidence = {
                **operation.evidence,
                "outcome": result.outcome.value,
                "dry_run": result.dry_run,
                "cad": dict(result.cad.metrics) if result.cad else None,
                "gis": dict(result.gis.metrics) if result.gis else None,
                "qualified_publication": operation.evidence.get(
                    "qualified_publication", "Published data unchanged"
                ),
            }
            operation.warnings.extend([*result.cleanup_warnings, *result.warnings])
            handle.result = result
        return handle.result

    def _run_unstaged(
        self, request: PropertyImportRequest, operation: ImportOperation
    ) -> PropertyImportResult:
        if request.mode is PropertyImportMode.ANNUAL:
            return self._run_annual(request.options)
        if request.mode is PropertyImportMode.CAD_RECOVERY:
            return self._run_cad_recovery(request.options)
        if request.mode is PropertyImportMode.GIS_RECOVERY:
            return self._run_gis_recovery(request.options)
        raise CommandError(f"Unsupported Brazoria property-import mode: {request.mode}.")

    def _preview(
        self, request: PropertyImportRequest, operation: ImportOperation
    ) -> PropertyImportResult:
        # Source preparation actually acquires/extracts the selected bytes. Only
        # persistence is suppressed by a property preview.
        options = replace(request.options, dry_run=False)
        operation.evidence["validation"] = {
            "valid": False,
            "database_publication": "Database publication untested",
        }
        cad = gis = None
        if request.mode in (PropertyImportMode.ANNUAL, PropertyImportMode.CAD_RECOVERY):
            preparation = self._prepare(self._cad, options)
            target_year = options.tax_year or preparation.target_year
            cad = inspect_cad(operation, preparation)
            self._validate_source_year(target_year, preparation, "CAD")
        else:
            active = BrazoriaPropertySnapshot.objects.filter(is_active=True).first()
            target_year = options.tax_year or (active.tax_year if active else None)
            if (
                active is None
                or active.tax_year != target_year
                or active.outcome != PropertyImportOutcome.PARTIAL
            ):
                raise CommandError(
                    "GIS recovery requires the active Partial Brazoria property snapshot."
                )
        if request.mode in (PropertyImportMode.ANNUAL, PropertyImportMode.GIS_RECOVERY):
            try:
                preparation = self._prepare(
                    self._required_gis(),
                    replace(options, tax_year=target_year, source_year=target_year),
                )
                gis = self._required_gis().inspect(preparation, operation)
                self._validate_gis(target_year, preparation)
            except CommandError as exc:
                if request.mode is PropertyImportMode.GIS_RECOVERY:
                    raise
                operation.warnings.append(f"Parcel layer unavailable: {exc}")
        operation.evidence["validation"]["valid"] = True
        operation.evidence["capabilities"] = (
            "Parcel-layer capabilities unavailable"
            if gis is None
            else "Current parcel layer inspected"
        )
        return PropertyImportResult(
            tax_year=target_year,
            outcome=(
                PropertyImportOutcome.PARTIAL if gis is None else PropertyImportOutcome.COMPLETED
            ),
            cad=cad,
            gis=gis,
            snapshot_id=None,
            dry_run=True,
            candidate_state="validated",
        )

    def _run_annual(self, options: RefreshOptions) -> PropertyImportResult:
        cad_preparation = self._prepare(self._cad, options)
        target_year = options.tax_year or cad_preparation.target_year
        self._validate_cad(target_year, cad_preparation)
        try:
            gis = self._required_gis()
            gis_preparation = self._prepare(
                gis, replace(options, tax_year=target_year, source_year=target_year)
            )
            self._validate_gis(target_year, gis_preparation)
        except CommandError as exc:
            return self._publish(
                tax_year=target_year,
                outcome=PropertyImportOutcome.PARTIAL,
                cad=_PreparedStage(self._cad, cad_preparation),
                cad_source_year=cad_preparation.source_year,
                warnings=(f"Parcel layer unavailable; published Partial snapshot: {exc}",),
            )
        return self._publish(
            tax_year=target_year,
            outcome=PropertyImportOutcome.COMPLETED,
            cad=_PreparedStage(self._cad, cad_preparation),
            gis=_PreparedStage(gis, gis_preparation),
            cad_source_year=cad_preparation.source_year,
        )

    def _run_cad_recovery(self, options: RefreshOptions) -> PropertyImportResult:
        preparation = self._prepare(self._cad, options)
        target_year = options.tax_year or preparation.target_year
        self._validate_cad(target_year, preparation)

        # Explicit partial publication (ADR-0015): the parcel layer is not part of it.
        return self._publish(
            tax_year=target_year,
            outcome=PropertyImportOutcome.PARTIAL,
            cad=_PreparedStage(self._cad, preparation),
            cad_source_year=preparation.source_year,
        )

    def _run_gis_recovery(self, options: RefreshOptions) -> PropertyImportResult:
        gis = self._required_gis()
        active = BrazoriaPropertySnapshot.objects.filter(is_active=True).first()
        target_year = options.tax_year or (active.tax_year if active else None)
        if active is None or target_year is None:
            raise CommandError(
                "No active Partial Brazoria property snapshot is available for "
                "parcel-layer recovery."
            )
        if active.tax_year != target_year or active.outcome != PropertyImportOutcome.PARTIAL:
            raise CommandError(
                "Parcel-layer recovery requires the requested year to be the active Partial "
                "Brazoria property snapshot."
            )
        preparation = self._prepare(
            gis, replace(options, tax_year=target_year, source_year=target_year)
        )
        self._validate_gis(target_year, preparation)

        # The published CAD rows and their year carry over from the active Partial snapshot.
        return self._publish(
            tax_year=target_year,
            outcome=PropertyImportOutcome.COMPLETED,
            gis=_PreparedStage(gis, preparation),
            cad_source_year=active.cad_source_year,
        )

    def _publish(
        self,
        *,
        tax_year: int,
        outcome: PropertyImportOutcome,
        cad_source_year: int,
        cad: _PreparedStage | None = None,
        gis: _PreparedStage | None = None,
        warnings: tuple[str, ...] = (),
    ) -> PropertyImportResult:
        """Persist the prepared stages and publish one snapshot, under one write fence.

        Each flow decides what to validate and which sources to persist; this tail is
        the only path that replaces the active snapshot.
        """
        with fenced_write():
            cad_result = cad.stage.persist(cad.preparation) if cad is not None else None
            gis_result = gis.stage.persist(gis.preparation) if gis is not None else None
            parcel_payload = gis.preparation.payload if gis is not None else None
            parcelled = parcel_payload if isinstance(parcel_payload, ParcelSourcePayload) else None
            snapshot = self._publish_snapshot(
                tax_year=tax_year,
                outcome=outcome,
                cad_source_year=cad_source_year,
                parcel_source_as_of=parcelled.source_as_of if parcelled else None,
                parcel_source_identity=parcelled.source_identity if parcelled else "",
            )
        return PropertyImportResult(
            tax_year=tax_year,
            outcome=outcome,
            cad=cad_result,
            gis=gis_result,
            snapshot_id=snapshot.id,
            dry_run=False,
            warnings=warnings,
        )

    @staticmethod
    def _prepare(stage: AnnualRefreshStage, options: RefreshOptions) -> StagePreparation:
        with fenced_write():
            return stage.prepare(options)

    @staticmethod
    def _validate_source_year(target_year: int, preparation: StagePreparation, label: str) -> None:
        if preparation.target_year != target_year or preparation.source_year != target_year:
            raise CommandError(
                f"{label} source year {preparation.source_year} does not match requested year "
                f"{target_year}."
            )

    def _validate_cad(self, target_year: int, preparation: StagePreparation) -> None:
        self._validate_source_year(target_year, preparation, "CAD")

    def _validate_gis(self, target_year: int, preparation: StagePreparation) -> None:
        if preparation.target_year != target_year:
            raise CommandError(
                f"Parcel layer target year {preparation.target_year} does not match requested "
                f"year {target_year}."
            )

    def _publish_snapshot(
        self,
        *,
        tax_year: int,
        outcome: PropertyImportOutcome,
        cad_source_year: int,
        parcel_source_as_of=None,
        parcel_source_identity: str = "",
    ) -> BrazoriaPropertySnapshot:
        active_snapshots = list(
            BrazoriaPropertySnapshot.objects.select_for_update().filter(is_active=True)
        )
        if active_snapshots:
            BrazoriaPropertySnapshot.objects.filter(
                pk__in=[row.pk for row in active_snapshots]
            ).update(is_active=False)
        return BrazoriaPropertySnapshot.objects.create(
            tax_year=tax_year,
            outcome=outcome,
            cad_source_year=cad_source_year,
            parcel_source_as_of=parcel_source_as_of,
            parcel_source_identity=parcel_source_identity,
            is_active=True,
        )

    def _required_gis(self) -> AnnualRefreshStage:
        if self._gis is None:
            raise CommandError(
                "This Brazoria property import requires a parcel-layer source stage."
            )
        return self._gis


def build_default_property_import(reporter: object) -> BrazoriaPropertyImport:
    """Build the county-owned property import from its two source adapters."""

    return BrazoriaPropertyImport(CadRefreshStage(reporter), ParcelLayerStage(reporter))


class BrazoriaAnnualRefresh:
    """Strict command adapter for a completed property-import publication."""

    def __init__(self, cad: PropertyImportStage, gis: PropertyImportStage):
        self._cad = cad
        self._gis = gis

    def run(self, options: RefreshOptions) -> AnnualRefreshResult:
        result = BrazoriaPropertyImport(self._cad, self._gis).run(
            PropertyImportRequest(mode=PropertyImportMode.ANNUAL, options=options)
        )
        return AnnualRefreshResult(
            tax_year=result.tax_year,
            cad=result.cad or StageResult(name=self._cad.name, metrics={}),
            gis=result.gis or StageResult(name=self._gis.name, metrics={}),
            dry_run=result.dry_run,
            candidate_state=result.candidate_state,
            candidate_id=str(result.candidate_id) if result.candidate_id else None,
            operation_id=str(result.operation_id) if result.operation_id else None,
        )


def build_default_refresh(reporter: object) -> BrazoriaAnnualRefresh:
    return BrazoriaAnnualRefresh(CadRefreshStage(reporter), ParcelLayerStage(reporter))


__all__ = [
    "MODELS",
    "PROPERTY_MODELS",
    "AnnualRefreshResult",
    "AnnualRefreshStage",
    "BrazoriaAnnualRefresh",
    "BrazoriaPropertyImport",
    "PropertyImportMode",
    "PropertyImportOutcome",
    "PropertyImportRequest",
    "PropertyImportResult",
    "PropertyImportStage",
    "RefreshOptions",
    "StagePreparation",
    "StageResult",
    "build_default_property_import",
    "build_default_refresh",
    "outcome_populations",
    "brazoria_candidate_load",
]
