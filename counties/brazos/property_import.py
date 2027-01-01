"""County-owned import of one Brazos detailed property snapshot.

The module owns source-year checks, the candidate load and its evidence; the
shared Candidate lifecycle stages, qualifies, publishes and retains the
candidate's sources. CAD and GIS source stages remain their own adapters,
including CAD inspection and preflight rules. A preview and a load acquire and
check their sources in one step, so they stop at the same fault.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from django.core.management.base import CommandError

from counties.brazos.cad_refresh import CadRefreshStage
from counties.brazos.carried_positions import carry_positions, published_placements
from counties.brazos.gis_refresh import GisRefreshStage
from counties.brazos.models import (
    BrazosPropertySnapshot,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
)
from counties.brazos.readiness import BrazosActiveSnapshotReadiness, BrazosSnapshotFacts
from counties.brazos.stage_contract import (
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
from counties.common.candidate_staging import defer_secondary_indexes
from counties.common.import_coverage import OutcomePopulation
from counties.common.import_states import CandidateState, OperationStatus, operation_status_for
from counties.common.import_writers import fenced_write
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption

PROPERTY_MODELS = (
    PropertyAccount,
    PropertyLand,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
)
MODELS = (*PROPERTY_MODELS, PropertyJurisdictionExemption, BrazosPropertySnapshot)


def outcome_populations(
    *, claimed_gis=False, deliberately_absent_gis=False
) -> dict[str, OutcomePopulation]:
    reader = BrazosActiveSnapshotReadiness()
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
        and BrazosSnapshotFacts.surveyed(projections.values()).report_pool_reached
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


def brazos_candidate_load(
    cad: PropertyImportStage, gis: PropertyImportStage | None, request: PropertyImportRequest
) -> CandidateLoad:
    """Load the requested Brazos snapshot into a staged candidate schema."""
    # GIS recovery keeps the published CAD rows, so inherits their sources.
    carries_published = request.mode is PropertyImportMode.GIS_RECOVERY

    def run(candidate: ImportCandidate, operation: ImportOperation) -> Loaded:
        # A load of the certified roll writes every row of its year, so it maintains only the keys.
        deferred = None if carries_published else defer_secondary_indexes(candidate, MODELS)
        operation.evidence["validation"] = {
            "valid": False,
            "database_publication": "Database publication untested",
        }
        result = BrazosPropertyImport(cad, gis)._load(request, operation)
        if deferred is not None:
            deferred.build()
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
                    .order_by("pk")
                    .values("prop_id", "coordinate_source", "coordinate_source_year")
                ),
                "outcome": result.outcome.value,
                "tax_year": result.tax_year,
                "cad": dict(result.cad.metrics) if result.cad else None,
                "gis": dict(result.gis.metrics) if result.gis else None,
                "inspection": operation.evidence.get("inspection", {}),
                **(
                    {}
                    if result.carried_positions is None
                    else {"carried_positions": dict(result.carried_positions)}
                ),
            },
            audit={
                "capabilities": (
                    "GIS capabilities unavailable"
                    if result.gis is None
                    else "Year-matched GIS inspected"
                )
            },
            result=result,
        )

    return CandidateLoad(
        identity={"mode": request.mode.value, "tax_year": request.options.tax_year},
        carries_published=carries_published,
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
class _CheckedSource:
    """An acquired source that passed inspection and is of the year it is imported as."""

    stage: PropertyImportStage
    preparation: StagePreparation
    inspected: StageResult

    def persist(self, operation: ImportOperation) -> StageResult:
        result = self.stage.persist(self.preparation)
        operation.warnings.extend(result.warnings)
        return result


@dataclass(frozen=True)
class _CheckedSources:
    """Every source that one request needs, all of ``target_year``."""

    target_year: int
    cad_source_year: int
    cad: _CheckedSource | None
    gis: _CheckedSource | None

    @property
    def outcome(self) -> PropertyImportOutcome:
        # Without GIS, an explicit partial publication (ADR-0015).
        return PropertyImportOutcome.COMPLETED if self.gis else PropertyImportOutcome.PARTIAL


class BrazosPropertyImport:
    """Prepare and publish a completed or Partial Brazos property snapshot."""

    def __init__(self, cad: PropertyImportStage, gis: PropertyImportStage | None):
        self._cad = cad
        self._gis = gis

    def run(self, request: PropertyImportRequest, *, reviewer=None) -> PropertyImportResult:
        active = BrazosPropertySnapshot.objects.filter(is_active=True).first()
        with candidate_operation(
            "brazos",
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
                candidate = ImportCandidate.objects.get(pk=request.candidate_id, county="brazos")
                if candidate.request != {
                    "mode": request.mode.value,
                    "tax_year": request.options.tax_year or candidate.request["tax_year"],
                }:
                    raise ValueError("Candidate request identity differs from application")
                operation.requested_year = candidate.request["tax_year"]
                applied = apply_candidate(
                    operation, candidate.pk, user=reviewer, reason=request.application_reason
                )
                active = BrazosPropertySnapshot.objects.get(is_active=True)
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
                    workflow_state=status,
                    already_applied=applied.already_applied,
                )
            elif request.options.dry_run:
                completed = self._preview(request, operation)
                status = OperationStatus.COMPLETED
            else:
                # An automatic publication runs under the reservation that prepared it.
                prepared = prepare(
                    operation,
                    brazos_candidate_load(self._cad, self._gis, request),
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
                    workflow_state=state,
                )
                if state is CandidateState.PUBLISHED:
                    active = BrazosPropertySnapshot.objects.get(is_active=True)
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
            operation.warnings.extend(result.cleanup_warnings)
            handle.result = result
        return handle.result

    def _checked_sources(
        self, request: PropertyImportRequest, operation: ImportOperation
    ) -> _CheckedSources:
        """Acquire and check what ``request`` needs, for a preview and for a load.

        CAD is finished before GIS is started. What rules an import out without a file comes first.
        """
        options = request.options
        gis_stage = (
            None if request.mode is PropertyImportMode.CAD_RECOVERY else self._required_gis()
        )
        cad = gis = None
        if request.mode is PropertyImportMode.GIS_RECOVERY:
            # The published CAD rows and their year carry over from the active Partial snapshot.
            recovered = self._recoverable_snapshot(options.tax_year)
            target_year, cad_source_year = recovered.tax_year, recovered.cad_source_year
        else:
            cad = self._checked_source(self._cad, options, operation)
            target_year = options.tax_year or cad.preparation.target_year
            cad_source_year = cad.preparation.source_year
        if gis_stage is not None:
            gis = self._checked_source(
                gis_stage,
                replace(
                    options,
                    tax_year=target_year,
                    source_year=target_year,
                    named_year=options.tax_year,
                ),
                operation,
            )
        return _CheckedSources(target_year, cad_source_year, cad, gis)

    @staticmethod
    def _checked_source(
        stage: PropertyImportStage, options: RefreshOptions, operation: ImportOperation
    ) -> _CheckedSource:
        with fenced_write():
            # A preview too acquires and extracts the files: only persistence is left out of it.
            preparation = stage.prepare(replace(options, dry_run=False))
            inspected = stage.inspect(preparation, operation)
            if not options.dry_run:
                # Stored before the year check, so a load refused there keeps it.
                inspections = operation.evidence.setdefault("inspection", {})
                inspections[stage.name] = dict(inspected.metrics)
        target_year = options.tax_year or preparation.target_year
        if preparation.target_year != target_year or preparation.source_year != target_year:
            raise CommandError(
                f"{stage.name.upper()} source year {preparation.source_year} does not match "
                f"requested year {target_year}."
            )
        return _CheckedSource(stage, preparation, inspected)

    @staticmethod
    def _recoverable_snapshot(tax_year: int | None) -> BrazosPropertySnapshot:
        """The active Partial snapshot that GIS recovery completes, of ``tax_year`` if given."""
        active = BrazosPropertySnapshot.objects.filter(is_active=True).first()
        if (
            active is None
            or active.outcome != PropertyImportOutcome.PARTIAL
            or active.tax_year != (tax_year or active.tax_year)
        ):
            raise CommandError(
                "GIS recovery requires an active Partial Brazos property snapshot of the "
                "requested year."
            )
        return active

    def _preview(
        self, request: PropertyImportRequest, operation: ImportOperation
    ) -> PropertyImportResult:
        operation.evidence["validation"] = {
            "valid": False,
            "database_publication": "Database publication untested",
        }
        sources = self._checked_sources(request, operation)
        operation.evidence["validation"]["valid"] = True
        operation.evidence["capabilities"] = (
            "GIS capabilities unavailable" if sources.gis is None else "Year-matched GIS inspected"
        )
        return PropertyImportResult(
            tax_year=sources.target_year,
            outcome=sources.outcome,
            cad=sources.cad.inspected if sources.cad else None,
            gis=sources.gis.inspected if sources.gis else None,
            snapshot_id=None,
            dry_run=True,
            workflow_state="validated",
        )

    def _load(
        self, request: PropertyImportRequest, operation: ImportOperation
    ) -> PropertyImportResult:
        """Write the checked sources and one snapshot of them, under one write fence.

        This is the only path that replaces the active snapshot, in the staged tables of the
        candidate that is being prepared.
        """
        sources = self._checked_sources(request, operation)
        with fenced_write():
            # Without a roll the published rows stay. Without parcel data the import publishes no
            # position at all, on purpose (ADR-0015).
            carries = sources.cad is not None and sources.gis is not None
            placements = published_placements() if carries else []
            cad = sources.cad.persist(operation) if sources.cad else None
            gis = sources.gis.persist(operation) if sources.gis else None
            carried = carry_positions(placements, sources.target_year) if carries else None
            snapshot = self._publish_snapshot(
                tax_year=sources.target_year,
                outcome=sources.outcome,
                cad_source_year=sources.cad_source_year,
                gis_source_year=sources.gis.preparation.source_year if sources.gis else None,
            )
        return PropertyImportResult(
            tax_year=sources.target_year,
            outcome=sources.outcome,
            cad=cad,
            gis=gis,
            snapshot_id=snapshot.pk,
            dry_run=False,
            carried_positions=carried,
        )

    def _publish_snapshot(
        self,
        *,
        tax_year: int,
        outcome: PropertyImportOutcome,
        cad_source_year: int,
        gis_source_year: int | None,
    ) -> BrazosPropertySnapshot:
        active_snapshots = list(
            BrazosPropertySnapshot.objects.select_for_update().filter(is_active=True)
        )
        if active_snapshots:
            BrazosPropertySnapshot.objects.filter(
                pk__in=[row.pk for row in active_snapshots]
            ).update(is_active=False)
        return BrazosPropertySnapshot.objects.create(
            tax_year=tax_year,
            outcome=outcome,
            cad_source_year=cad_source_year,
            gis_source_year=gis_source_year,
            is_active=True,
        )

    def _required_gis(self) -> PropertyImportStage:
        if self._gis is None:
            raise CommandError("This Brazos property import requires a GIS source stage.")
        return self._gis


def build_default_property_import(reporter: object) -> BrazosPropertyImport:
    """Build the county-owned property import from its two source adapters."""

    return BrazosPropertyImport(CadRefreshStage(reporter), GisRefreshStage(reporter))


__all__ = [
    "MODELS",
    "PROPERTY_MODELS",
    "BrazosPropertyImport",
    "PropertyImportMode",
    "PropertyImportOutcome",
    "PropertyImportRequest",
    "PropertyImportResult",
    "PropertyImportStage",
    "RefreshOptions",
    "StagePreparation",
    "StageResult",
    "build_default_property_import",
    "outcome_populations",
    "brazos_candidate_load",
]
