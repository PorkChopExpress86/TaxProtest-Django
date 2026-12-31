"""Deep Harris import boundary and its private per-call implementation."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, StrEnum
from types import MappingProxyType
from typing import Any, Protocol
from uuid import UUID

from django.db import DatabaseError
from django.db.models import Q

from counties.common.candidate_lifecycle import (
    Applied,
    CandidateLoad,
    Ending,
    Loaded,
    apply_candidate,
    candidate_operation,
    prepare,
)
from counties.common.candidate_staging import DeferredIndexes, defer_secondary_indexes
from counties.common.import_source_selection import warn_of_newer_version, working_source_root
from counties.common.import_states import CandidateState, OperationStatus
from counties.common.import_writers import fenced_write
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.readiness import published_year
from counties.harris.source_catalog import (
    DEFAULT_HCAD_SOURCE_CATALOG,
    HarrisImportStage,
    HcadSourceId,
)

from .completeness import CompletenessLineLevel, check_harris_completeness
from .config import DataSource, DataSourceType, ETLConfig
from .download import DownloadManager
from .extract import ExtractManager
from .import_plan import HarrisImportPlan
from .logging import ETLLogger
from .source_pipeline import HarrisSourcePipeline
from .source_reading import HcadDataset, HcadSourceReading, read_hcad_sources


class HarrisImportPhase(Enum):
    """Stable serialized phases in a Harris import result."""

    DOWNLOAD = "download"
    EXTRACT = "extract"
    SOURCE_VALIDATION = "source_validation"
    LOAD = "load"


class HarrisImportStatus(Enum):
    """Overall Harris import status."""

    COMPLETED = "completed"
    FAILED = "failed"
    PARTIAL = "partial"
    PREPARED = "prepared"
    AWAITING_REVIEW = "awaiting_review"
    BLOCKED = "blocked"


# Explicit pairings with the shared vocabulary, never by matching spelling (ADR-0023).
OPERATION_STATUS_FOR_HARRIS_STATUS = MappingProxyType(
    {
        HarrisImportStatus.COMPLETED: OperationStatus.COMPLETED,
        HarrisImportStatus.FAILED: OperationStatus.FAILED,
        HarrisImportStatus.PARTIAL: OperationStatus.PARTIAL,
        HarrisImportStatus.PREPARED: OperationStatus.PREPARED,
        HarrisImportStatus.AWAITING_REVIEW: OperationStatus.AWAITING_REVIEW,
        HarrisImportStatus.BLOCKED: OperationStatus.BLOCKED,
    }
)
HARRIS_STATUS_FOR_HELD_CANDIDATE = MappingProxyType(
    {
        CandidateState.PREPARED: HarrisImportStatus.PREPARED,
        CandidateState.AWAITING_REVIEW: HarrisImportStatus.AWAITING_REVIEW,
        CandidateState.BLOCKED: HarrisImportStatus.BLOCKED,
    }
)


@dataclass(frozen=True)
class HarrisImportStageResult:
    """Result for one completed Harris import phase."""

    stage: HarrisImportPhase
    success: bool
    started_at: datetime = field(default_factory=datetime.now)
    completed_at: datetime | None = None
    error: str | None = None
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def duration(self) -> float:
        if self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return 0.0


@dataclass
class _StageResult:
    """Mutable phase builder that never crosses the import boundary."""

    stage: HarrisImportPhase
    success: bool
    started_at: datetime = field(default_factory=datetime.now)
    completed_at: datetime | None = None
    error: str | None = None
    metrics: Mapping[str, Any] = field(default_factory=dict)

    def freeze(self) -> HarrisImportStageResult:
        return HarrisImportStageResult(
            stage=self.stage,
            success=self.success,
            started_at=self.started_at,
            completed_at=self.completed_at,
            error=self.error,
            metrics=MappingProxyType(
                {key: value for key, value in self.metrics.items() if not key.startswith("_")}
            ),
        )


@dataclass(frozen=True)
class HarrisImportResult:
    """Immutable result returned by the Harris import boundary."""

    status: HarrisImportStatus
    started_at: datetime
    completed_at: datetime | None = None
    stages: Mapping[HarrisImportPhase, HarrisImportStageResult] = field(default_factory=dict)
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    wrote_data: bool = False
    already_applied: bool = False
    operation_id: UUID | None = None
    candidate_id: UUID | None = None

    @property
    def duration(self) -> float:
        if self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return 0.0

    @property
    def success(self) -> bool:
        return self.status == HarrisImportStatus.COMPLETED

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for serialization."""
        return {
            "status": self.status.value,
            "started_at": self.started_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "duration_seconds": round(self.duration, 2),
            "stages": {
                stage.value: {
                    "success": result.success,
                    "duration": round(result.duration, 2),
                    "error": result.error,
                    "metrics": {
                        key: value
                        for key, value in result.metrics.items()
                        if not key.startswith("_")
                    },
                }
                for stage, result in self.stages.items()
            },
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


class HarrisAcquisitionMode(StrEnum):
    FETCH = "fetch"
    #: Fetch every file, also one that is unchanged at HCAD.
    FETCH_FRESH = "fetch_fresh"
    REUSE_DOWNLOADED = "reuse_downloaded"


class HarrisExtractionMode(StrEnum):
    EXTRACT = "extract"
    REUSE_EXTRACTED = "reuse_extracted"


class HarrisFailurePolicy(StrEnum):
    STRICT = "strict"
    BEST_EFFORT = "best_effort"


@dataclass(frozen=True, slots=True)
class HarrisPreview:
    """Translate selected sources without changing persisted Harris data."""


@dataclass(frozen=True, slots=True)
class HarrisApply:
    """Apply translated rows and own all post-write obligations."""

    refresh_readiness: bool = True
    validate_completeness: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.refresh_readiness, bool):
            raise InvalidHarrisImportRequest("refresh_readiness must be a boolean")
        if not isinstance(self.validate_completeness, bool):
            raise InvalidHarrisImportRequest("validate_completeness must be a boolean")


@dataclass(frozen=True, slots=True)
class HarrisPrepare(HarrisApply):
    """Persist an isolated candidate for inspection without publication."""


HarrisLoadIntent = HarrisPreview | HarrisApply | HarrisPrepare


@dataclass(frozen=True)
class HarrisReplay:
    """A replayed candidate's retained inputs, copied into the working roots before any phase.

    ``seed`` copies the files that were loaded last for each selected source; the candidate
    module supplies it. ``property_source_year`` is the year the replayed property rows came from.
    """

    property_source_year: int | None
    seed: Callable[[ETLConfig, list[DataSource], ImportOperation], None]


@dataclass(frozen=True, kw_only=True, slots=True)
class HarrisImportRequest:
    """One complete, validated request to import catalog-selected HCAD data."""

    plan: HarrisImportPlan
    data_year: int | None = None
    acquisition: HarrisAcquisitionMode = HarrisAcquisitionMode.FETCH
    extraction: HarrisExtractionMode = HarrisExtractionMode.EXTRACT
    load: HarrisLoadIntent = field(default_factory=HarrisApply)
    failure_policy: HarrisFailurePolicy = HarrisFailurePolicy.STRICT
    actor: str = ""
    origin: str = "operator"
    candidate_id: UUID | None = None
    application_reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.plan, HarrisImportPlan):
            raise InvalidHarrisImportRequest("plan must be a HarrisImportPlan")
        if self.candidate_id is not None and (
            not isinstance(self.load, HarrisApply) or isinstance(self.load, HarrisPrepare)
        ):
            raise InvalidHarrisImportRequest(
                "Candidate application requires explicit HarrisApply intent"
            )
        if self.data_year is not None and (
            not isinstance(self.data_year, int) or isinstance(self.data_year, bool)
        ):
            raise InvalidHarrisImportRequest("Harris import data year must be an integer")
        if self.data_year is not None and self.data_year < 2000:
            raise InvalidHarrisImportRequest("Harris import data year must be 2000 or later")
        if not isinstance(self.acquisition, HarrisAcquisitionMode):
            raise InvalidHarrisImportRequest("acquisition must be a HarrisAcquisitionMode")
        if not isinstance(self.extraction, HarrisExtractionMode):
            raise InvalidHarrisImportRequest("extraction must be a HarrisExtractionMode")
        if not isinstance(self.load, (HarrisPreview, HarrisApply)):
            raise InvalidHarrisImportRequest("load must be HarrisPreview or HarrisApply")
        if not isinstance(self.failure_policy, HarrisFailurePolicy):
            raise InvalidHarrisImportRequest("failure_policy must be a HarrisFailurePolicy")


class InvalidHarrisImportRequest(ValueError):
    """Raised before side effects when an import request is invalid."""


@dataclass(frozen=True, slots=True)
class HarrisImportEvent:
    """An observational progress event emitted by a Harris import."""

    phase: HarrisImportPhase
    message: str


class HarrisImportReporter(Protocol):
    """Observe import progress without controlling execution."""

    def report(self, event: HarrisImportEvent) -> None: ...


class _HarrisImportExecution:
    """Private state for one call to :func:`run_harris_import`.

    Features:
    - Stage-by-stage execution
    - Dependency management
    - Error handling and recovery
    - Comprehensive logging
    - Metrics collection
    A new instance is created for every request, so no execution state or
    progress hooks survive into a later import.
    """

    def __init__(
        self,
        request: HarrisImportRequest,
        sources: list[DataSource],
        data_year: int,
        config: ETLConfig | None = None,
        logger: ETLLogger | None = None,
        reporter: HarrisImportReporter | None = None,
        operation: ImportOperation | None = None,
        replay: HarrisReplay | None = None,
    ):
        self.request = request
        self.operation = operation
        self.is_recovery = replay is not None
        self.sources = sources
        self.data_year = data_year
        self.config = config or ETLConfig.from_env()
        if request.acquisition is HarrisAcquisitionMode.FETCH_FRESH:
            self.config.download.skip_if_unchanged = False
        self.config.download_dir = working_source_root(self.config.download_dir)
        self.config.extract_dir = working_source_root(self.config.extract_dir, extracted=True)
        if replay is not None:
            assert operation is not None
            replay.seed(self.config, sources, operation)
        self.logger = logger or ETLLogger(
            name="etl_orchestrator",
            log_dir=self.config.log_dir,
            log_level=self.config.logging.level,
            operation_id=str(operation.pk) if operation else None,
        )

        # Initialize managers
        self.download_manager = DownloadManager(
            self.config,
            self.logger,
            data_year=data_year,
        )
        self.extract_manager = ExtractManager(self.config, self.logger)

        self.reporter = reporter
        self.stages: dict[HarrisImportPhase, HarrisImportStageResult] = {}
        self.errors: list[str] = []
        self.warnings: list[str] = []
        # Every tiered completeness result, once the check has run (ADR-0024 evidence).
        self.completeness: list[dict[str, Any]] | None = None

    def run(self, deferred_indexes: DeferredIndexes | None = None) -> HarrisImportResult:
        """Execute the request while keeping ordering and policy inside this module.

        ``deferred_indexes`` are built once the load and readiness have written their rows.
        """
        started_at = datetime.now()
        plan = self.request.plan
        sources = self.sources

        preview = isinstance(self.request.load, HarrisPreview)
        strict = self.request.failure_policy is HarrisFailurePolicy.STRICT

        self.logger.info(
            f"Starting ETL pipeline for {len(sources)} sources "
            f"(year={self.data_year}, plan={plan.legacy_scope}, "
            f"strict={strict}, preview={preview})"
        )

        if self.request.acquisition is not HarrisAcquisitionMode.REUSE_DOWNLOADED:
            with fenced_write():
                download_result = self._execute_download(sources)
            if not self._record_stage(download_result, strict=strict):
                return self._finish(started_at, HarrisImportStatus.FAILED, wrote_data=False)

        acquired = self.operation.evidence.get("acquired_sources", {}) if self.operation else {}
        for source in sources:
            if source.filename not in acquired:
                warn_of_newer_version(self.extract_manager.get_archive_path(source))

        if self.request.extraction is HarrisExtractionMode.EXTRACT:
            with fenced_write():
                extract_result = self._execute_extract(sources)
            if not self._record_stage(extract_result, strict=strict):
                return self._finish(started_at, HarrisImportStatus.FAILED, wrote_data=False)

        # One reading of the extracted sources, shared by source validation and the load.
        reading = read_hcad_sources(
            (source, self.extract_manager.get_extract_path(source)) for source in sources
        )

        if preview or isinstance(self.request.load, HarrisPrepare):
            from .source_validation import validate_harris_sources

            assert self.operation is not None
            validation = validate_harris_sources(
                self.config, sources, self.data_year, self.operation, reading=reading
            )
            source_result = _StageResult(
                stage=HarrisImportPhase.SOURCE_VALIDATION,
                success=not validation.errors,
                error="; ".join(validation.errors) or None,
                metrics=validation.evidence(),
                completed_at=datetime.now(),
            )
            if not self._record_stage(source_result, strict=True):
                advice = self._earlier_year_advice(validation.files)
                if advice:
                    self.errors.insert(0, advice)
                return self._finish(started_at, HarrisImportStatus.FAILED, wrote_data=False)

        if preview:
            load_result = _StageResult(
                stage=HarrisImportPhase.LOAD,
                success=True,
                metrics=validation.metrics(),
                completed_at=datetime.now(),
            )
        else:
            with fenced_write():
                load_result = self._execute_transform_load(sources, reading, strict=strict)
        wrote_data = bool(load_result.metrics.get("_wrote_data", False))
        useful_work = bool(load_result.metrics.get("_sources_succeeded", 0))
        if not self._record_stage(load_result, strict=strict):
            return self._finish(started_at, HarrisImportStatus.FAILED, wrote_data=wrote_data)

        apply = self.request.load
        if wrote_data:
            assert isinstance(apply, HarrisApply)
            if load_result.success and HarrisImportStage.BUILDING in plan.stages:
                self._warn_of_empty_building_fields()
            if apply.refresh_readiness:
                try:
                    self._refresh_readiness_once()
                except DatabaseError as exc:
                    if not self._record_expected_failure(
                        f"Readiness refresh failed: {exc}", strict=strict
                    ):
                        return self._finish(started_at, HarrisImportStatus.FAILED, wrote_data=True)

        if deferred_indexes is not None:
            deferred_indexes.build()

        if wrote_data and isinstance(apply, HarrisApply) and apply.validate_completeness:
            if not self._judge_completeness(plan=plan, strict=strict):
                return self._finish(started_at, HarrisImportStatus.FAILED, wrote_data=True)

        all_success = all(result.success for result in self.stages.values()) and not self.errors
        if all_success:
            status = HarrisImportStatus.COMPLETED
        elif useful_work:
            status = HarrisImportStatus.PARTIAL
        else:
            status = HarrisImportStatus.FAILED

        return self._finish(started_at, status, wrote_data=wrote_data)

    def _earlier_year_advice(self, files: list[dict[str, Any]]) -> str | None:
        """Say how to load the earlier year whose files a property import found, if any.

        When the import skipped its download or extraction and its files are known to be of more
        than one year, it also says to download them. ``files`` are the validated files' evidence.
        A recovery has no year to name: it replays each file as the year recorded for it.
        """
        if self.is_recovery or HarrisImportStage.PROPERTY not in self.request.plan.stages:
            return None
        assert self.operation is not None
        acquired = self.operation.evidence.get("acquired_sources", {})
        # The property file's rows carry its year, downloaded or not; no other file's rows do.
        row_years = {
            year
            for file in files
            if file["schema"] == HcadDataset.PROPERTY
            for year in file["observed_source_years"]
        }
        known_years = set(row_years)
        earlier: dict[str, int] = {}
        for source in self.sources:
            year = acquired.get(source.filename, {}).get("source_year")
            # A property file can lie beside a kept zip of another year, so both years count.
            if year is not None:
                known_years.add(year)
            if source.source_id is HcadSourceId.REAL_ACCOUNT_OWNER and len(row_years) == 1:
                (year,) = row_years
            if year is not None and year < self.data_year:
                earlier[source.name] = year
        if len(set(earlier.values())) != 1:
            return None
        found = next(iter(earlier.values()))
        published = published_year()
        if published is not None and found < published:
            return None
        advice = (
            f"This import is for {self.data_year}, but these files are for {found}: "
            f"{', '.join(earlier)}. HCAD may not have posted {self.data_year} yet. "
            f"To load {found}, name the year: --year {found}, or ETL_DATA_YEAR={found} "
            "for a command without that option."
        )
        uses_files_on_disk = (
            self.request.acquisition is HarrisAcquisitionMode.REUSE_DOWNLOADED
            or self.request.extraction is HarrisExtractionMode.REUSE_EXTRACTED
        )
        if uses_files_on_disk and len(known_years) > 1:
            advice += (
                " The files on disk are of more than one year, so for either year run an import "
                "that downloads them, without --skip-download or --skip-extract."
            )
        return advice

    def _record_stage(self, result: _StageResult, *, strict: bool) -> bool:
        frozen = result.freeze()
        self.stages[result.stage] = frozen
        self._report(result.stage, f"{result.stage.value} stage")
        if result.success:
            return True
        message = result.error or f"{result.stage.value} stage failed"
        self.errors.append(message)
        return not strict

    def _record_expected_failure(self, message: str, *, strict: bool) -> bool:
        self.errors.append(message)
        return not strict

    def _report(self, phase: HarrisImportPhase, message: str) -> None:
        if self.reporter is None:
            return
        try:
            self.reporter.report(HarrisImportEvent(phase=phase, message=message))
        except Exception as exc:
            warning = f"Import progress reporter failed: {exc}"
            self.warnings.append(warning)
            self.logger.warning(warning)

    def _finish(
        self,
        started_at: datetime,
        status: HarrisImportStatus,
        *,
        wrote_data: bool,
    ) -> HarrisImportResult:
        result = HarrisImportResult(
            status=status,
            started_at=started_at,
            completed_at=datetime.now(),
            stages=MappingProxyType(dict(self.stages)),
            errors=tuple(self.errors),
            warnings=tuple(self.warnings),
            wrote_data=wrote_data,
        )
        self.logger.info(f"Pipeline {result.status.value}: {result.duration:.1f}s total")
        return result

    def _refresh_readiness_once(self) -> None:
        """Refresh property readiness exactly once per successful load run."""
        from .readiness import refresh_property_readiness

        self.logger.info("Refreshing property readiness once after load stage")
        with fenced_write():
            refresh_property_readiness()

    def _warn_of_empty_building_fields(self) -> None:
        """Warn of each building fact that no loaded building has (#472, #478)."""
        for empty, warning in (
            (
                Q(stories=None),
                "No building of this import has stories. HCAD may have changed where it puts "
                "them: they are read from the STY rows of fixtures.txt.",
            ),
            (
                Q(building_type=""),
                "No building of this import has a building type. HCAD may have changed where it "
                "puts it: it is read from the impr_tp column of building_res.txt.",
            ),
            (
                Q(condition_code=""),
                "No building of this import has a condition. HCAD may have changed where it puts "
                "it, or this import has no structural_elem1.txt: it is read from the PCR rows of "
                "that file.",
            ),
        ):
            if not BuildingDetail.objects.exclude(empty).exists():
                self.warnings.append(warning)
                self.logger.warning(warning)

    def _judge_completeness(self, plan: HarrisImportPlan, strict: bool) -> bool:
        """Judge the loaded data with the Harris completeness check for this plan."""
        report = check_harris_completeness(plan)
        # Evidence, not warnings: a stored warning would reclassify the operation.
        self.completeness = report.evidence()
        if self.operation is not None:
            self.operation.evidence["completeness"] = self.completeness
        # Info, not warning: the operation wrapper stores warning records as evidence.
        for line in report.lines:
            if line.level in (CompletenessLineLevel.WARNING, CompletenessLineLevel.FAILURE):
                self.logger.info(f"Completeness check: {line.text.strip()}")
        if report.passed:
            return True
        msg = f"Completeness validation failed: {report.failure_text}"
        self.errors.append(msg)
        if strict:
            return False
        self.logger.warning(msg)
        return True

    def _execute_download(self, sources: list[DataSource]) -> _StageResult:
        """Execute download stage."""
        stage_result = _StageResult(stage=HarrisImportPhase.DOWNLOAD, success=True)

        self.logger.info(f"Download stage: {len(sources)} sources")

        with self.logger.stage("download") as metrics:
            results = self.download_manager.download_batch(sources)
            if self.operation is not None:
                self.operation.evidence["acquired_sources"] = {
                    result.source.filename: {
                        "source_url": result.source_url,
                        "source_year": next(
                            (
                                candidate
                                for candidate in DEFAULT_HCAD_SOURCE_CATALOG.candidate_years(
                                    self.data_year
                                )
                                if "{year}" in result.source.url_template
                                and result.source.get_url(candidate) == result.source_url
                            ),
                            None,
                        ),
                    }
                    for result in results
                    if result.success
                }

            # Collect metrics
            success_count = sum(1 for r in results if r.success)
            total_bytes = sum(r.bytes_downloaded for r in results)

            metrics.records_processed = len(results)
            metrics.records_success = success_count
            metrics.records_failed = len(results) - success_count
            metrics.bytes_downloaded = total_bytes

            stage_result.metrics = {
                "sources_total": len(sources),
                "sources_success": success_count,
                "bytes_downloaded": total_bytes,
            }

            if success_count < len(sources):
                failed = [r.source.name for r in results if not r.success]
                stage_result.error = f"Failed downloads: {', '.join(failed)}"

                # Only fail if required sources failed
                required_failed = [r for r in results if not r.success and r.source.required]
                stage_result.success = len(required_failed) == 0

        stage_result.completed_at = datetime.now()
        return stage_result

    def _execute_extract(self, sources: list[DataSource]) -> _StageResult:
        """Execute extract stage."""
        stage_result = _StageResult(stage=HarrisImportPhase.EXTRACT, success=True)

        self.logger.info(f"Extract stage: {len(sources)} archives")

        with self.logger.stage("extract") as metrics:
            results = self.extract_manager.extract_batch(sources)

            success_count = sum(1 for r in results if r.success)
            total_bytes = sum(r.bytes_extracted for r in results)
            total_files = sum(len(r.files_extracted or []) for r in results)

            metrics.records_processed = len(results)
            metrics.records_success = success_count
            metrics.bytes_extracted = total_bytes

            stage_result.metrics = {
                "archives_total": len(sources),
                "archives_success": success_count,
                "files_extracted": total_files,
                "bytes_extracted": total_bytes,
            }

            if success_count < len(sources):
                failed = [r.source.name for r in results if not r.success]
                stage_result.error = f"Failed extractions: {', '.join(failed)}"

                required_failed = [r for r in results if not r.success and r.source.required]
                stage_result.success = len(required_failed) == 0

        stage_result.completed_at = datetime.now()
        return stage_result

    def _execute_transform_load(
        self,
        sources: list[DataSource],
        reading: HcadSourceReading,
        strict: bool = True,
    ) -> _StageResult:
        """Execute transform and load stages.

        These are combined for memory efficiency - records are streamed
        from transform directly to load without buffering.
        """
        stage_result = _StageResult(stage=HarrisImportPhase.LOAD, success=True)

        self.logger.info("Transform/Load stage")

        with self.logger.stage("transform_load") as metrics:
            total_loaded = 0
            total_invalid = 0
            total_skipped = 0
            total_failed = 0
            gis_loaded = 0
            source_errors: list[str] = []
            sources_succeeded = 0

            pipeline = HarrisSourcePipeline(
                reading=reading,
                logger=self.logger,
            )
            pipeline.preload_fixtures()

            for source in sources:
                if source.source_type == DataSourceType.GIS_DATA:
                    gis_result = self._process_gis_source(source)
                    gis_loaded += gis_result.get("loaded", 0)
                    total_invalid += gis_result.get("invalid", 0)
                    total_skipped += gis_result.get("skipped", 0)
                    total_failed += gis_result.get("failed", 0)
                    if gis_result.get("source_error"):
                        source_errors.append(str(gis_result["source_error"]))
                        if strict:
                            break
                    else:
                        sources_succeeded += 1
                    continue

                source_result = pipeline.process_tabular_source(source, strict=strict)
                if source_result.errors:
                    source_errors.extend(source_result.errors)
                total_loaded += source_result.loaded
                total_invalid += source_result.invalid
                total_skipped += source_result.skipped
                total_failed += source_result.failed
                if source_result.did_work:
                    sources_succeeded += 1

                if strict and source_errors:
                    break

            metrics.records_processed = total_loaded + total_invalid + total_skipped + total_failed
            metrics.records_success = total_loaded
            metrics.records_failed = total_failed
            metrics.records_skipped = total_skipped

            stage_result.metrics = {
                "records_loaded": total_loaded,
                "records_invalid": total_invalid,
                "records_skipped": total_skipped,
                "records_failed": total_failed,
                "gis_coordinates_updated": gis_loaded,
                "_sources_succeeded": sources_succeeded,
                "_wrote_data": sources_succeeded > 0,
            }

            if source_errors:
                stage_result.success = False
                stage_result.error = "; ".join(source_errors)
            elif total_failed > 0:
                stage_result.success = False
                stage_result.error = f"{total_failed} source processing failure(s)"

        stage_result.completed_at = datetime.now()
        return stage_result

    def _process_gis_source(self, source: DataSource) -> dict[str, Any]:
        """Process GIS data source.

        Finds shapefiles in the extracted GIS data and loads coordinates
        into PropertyRecord latitude/longitude fields.

        Args:
            source: The GIS data source configuration

        Returns:
            Dictionary with loaded/invalid/skipped/failed counts.
        """
        self.logger.info(f"Processing GIS source: {source.name}")

        from .gis_loader import select_preferred_gis_shapefile

        extract_path = self.extract_manager.get_extract_path(source)
        shapefile_path = select_preferred_gis_shapefile(extract_path)
        if shapefile_path is None:
            msg = f"No GIS layer found in {extract_path}"
            self.logger.error(msg)
            return {"loaded": 0, "invalid": 0, "skipped": 0, "failed": 1, "source_error": msg}

        self.logger.info(f"Loading GIS data from: {shapefile_path}")

        try:
            from .gis_loader import load_gis_parcels

            count = load_gis_parcels(str(shapefile_path), refresh_readiness=False)
            self.logger.info(f"Updated {count} properties with GIS coordinates")
            return {"loaded": count, "invalid": 0, "skipped": 0, "failed": 0}

        except ImportError as e:
            self.logger.error(f"GIS processing requires geopandas: {e}")
            return {"loaded": 0, "invalid": 0, "skipped": 0, "failed": 1, "source_error": str(e)}
        except (DatabaseError, OSError, ValueError) as e:
            self.logger.exception(f"Error processing GIS data: {e}")
            return {"loaded": 0, "invalid": 0, "skipped": 0, "failed": 1, "source_error": str(e)}


def run_harris_import(
    request: HarrisImportRequest,
    *,
    reporter: HarrisImportReporter | None = None,
    reviewer=None,
) -> HarrisImportResult:
    """Run one Harris import through the catalog-owned, stateless boundary."""
    if not isinstance(request, HarrisImportRequest):
        raise InvalidHarrisImportRequest("request must be a HarrisImportRequest")
    data_year = resolve_data_year(request.plan, request.data_year)
    sources = _selected_sources(request)
    applied: Applied | None = None
    with candidate_operation(
        "harris",
        "preview" if isinstance(request.load, HarrisPreview) else request.plan.legacy_scope,
        actor=request.actor,
        origin=request.origin,
        requested_year=data_year,
        shape=_published_after_failure,
    ) as handle:
        operation = handle.import_operation
        if request.candidate_id is not None:
            candidate = ImportCandidate.objects.get(pk=request.candidate_id, county="harris")
            if {key: candidate.request[key] for key in ("plan", "data_year")} != {
                "plan": request.plan.legacy_scope,
                "data_year": data_year,
            }:
                raise InvalidHarrisImportRequest(
                    "Candidate request identity differs from application"
                )
            applied = apply_candidate(
                operation, candidate.pk, user=reviewer, reason=request.application_reason
            )
            completed = HarrisImportResult(
                status=HarrisImportStatus.COMPLETED,
                started_at=datetime.now(),
                completed_at=datetime.now(),
                wrote_data=applied.wrote_data,
                already_applied=applied.already_applied,
                candidate_id=candidate.pk,
            )
        elif isinstance(request.load, HarrisApply):
            # An automatic publication runs under the reservation that prepared it.
            prepared = prepare(
                operation,
                harris_candidate_load(
                    replace(request, data_year=data_year), operation, reporter=reporter
                ),
                automatic_publication=not isinstance(request.load, HarrisPrepare),
                user=reviewer,
                reason=request.application_reason,
            )
            completed = replace(prepared.result, candidate_id=prepared.candidate.pk)
            if completed.status is HarrisImportStatus.COMPLETED:
                state = CandidateState(prepared.candidate.state)
                published = state is CandidateState.PUBLISHED
                completed = replace(
                    completed,
                    status=(
                        HarrisImportStatus.COMPLETED
                        if published
                        else HARRIS_STATUS_FOR_HELD_CANDIDATE[state]
                    ),
                    wrote_data=published,
                    completed_at=datetime.now(),
                )
            else:
                completed = replace(completed, wrote_data=False)
        else:
            completed = _HarrisImportExecution(
                request, sources, data_year, reporter=reporter, operation=operation
            ).run()
        result = replace(completed, operation_id=operation.pk)
        if applied is not None:
            operation.status = applied.operation_status
        else:
            operation.status = (
                OperationStatus.PUBLISHED
                if result.wrote_data
                else OPERATION_STATUS_FOR_HARRIS_STATUS[result.status]
            )
        operation.evidence = {
            **operation.evidence,
            "result": result.to_dict(),
            "wrote_data": result.wrote_data,
            "qualified_publication": operation.evidence.get(
                "qualified_publication", "Published data unchanged"
            ),
        }
        operation.warnings.extend(result.warnings)
        operation.errors = list(result.errors)
        handle.result = result
    # The result has only the execution's own warnings. Others go straight to the operation, the
    # logged ones as it ends.
    return replace(handle.result, warnings=tuple(operation.warnings))


def _published_after_failure(ending: Ending, operation: ImportOperation) -> HarrisImportResult:
    """The result when a committed publication's later failure was suppressed.

    ``run_harris_import`` gives it the operation's warnings, and that failure is one of them.
    """
    return HarrisImportResult(
        status=HarrisImportStatus.COMPLETED,
        started_at=datetime.now(),
        completed_at=datetime.now(),
        wrote_data=True,
        operation_id=operation.pk,
        candidate_id=ending.candidate_id,
    )


def harris_candidate_load(
    request: HarrisImportRequest,
    operation: ImportOperation,
    *,
    reporter: HarrisImportReporter | None = None,
    replay: HarrisReplay | None = None,
) -> CandidateLoad:
    """Set up the request's Harris sources, returning the load that stages their rows.

    Setup (working source roots or a replay's retained sources) runs now, inside
    ``operation`` and before any candidate exists, so rejected sources never stage a candidate.
    """
    assert isinstance(request.load, HarrisApply)
    data_year = resolve_data_year(request.plan, request.data_year)
    execution = _HarrisImportExecution(
        replace(
            request,
            load=HarrisPrepare(
                refresh_readiness=request.load.refresh_readiness,
                validate_completeness=request.load.validate_completeness,
            ),
        ),
        _selected_sources(request),
        data_year,
        reporter=reporter,
        operation=operation,
        replay=replay,
    )
    if replay is not None:
        source_year = replay.property_source_year
    elif HarrisImportStage.PROPERTY not in request.plan.stages:
        source_year = published_year()
    else:
        source_year = data_year
    identity: dict[str, Any] = {
        "plan": request.plan.legacy_scope,
        "data_year": data_year,
        "validate_completeness": request.load.validate_completeness,
    }

    def run(candidate: ImportCandidate, operation: ImportOperation) -> Loaded:
        from .candidate import MODELS

        # A load that replaces every staged row maintains only its keys while it writes.
        deferred = None if carries_published else defer_secondary_indexes(candidate, MODELS)
        result = execution.run(deferred)
        evidence: dict[str, Any] = {
            "property_source_year": source_year,
            "population": {
                "properties": PropertyRecord.objects.count(),
                "buildings": BuildingDetail.objects.count(),
                "extra_features": ExtraFeature.objects.count(),
                "ready": PropertyRecord.objects.queryable().count(),
            },
            "result": result.to_dict(),
        }
        if execution.completeness is not None:
            evidence["completeness"] = execution.completeness
        return Loaded(
            complete=result.status is HarrisImportStatus.COMPLETED,
            evidence=evidence,
            audit={"data_year": data_year},
            errors=result.errors,
            result=result,
        )

    # A partial plan starts from the published rows, so inherits their sources.
    carries_published = not request.plan.is_full
    return CandidateLoad(
        identity=identity,
        carries_published=carries_published,
        run=run,
        # Otherwise the load replaces the account table, which empties every staged table.
        replaces_published=not carries_published,
    )


def _selected_sources(request: HarrisImportRequest) -> list[DataSource]:
    sources = request.plan.select_sources(DEFAULT_HCAD_SOURCE_CATALOG.required_sources())
    if not sources:
        raise InvalidHarrisImportRequest(
            f"No HCAD catalog sources match Harris import plan {request.plan.legacy_scope}"
        )
    return sources


def resolve_data_year(plan: HarrisImportPlan, given: int | None) -> int:
    """The source year an import of ``plan`` asks for: the ``given`` one, or its default.

    An import that loads no property values belongs beside the published ones, so it takes
    their source year before ``ETL_DATA_YEAR`` and the current year.
    """
    published = None if given or HarrisImportStage.PROPERTY in plan.stages else published_year()
    raw_year: int | str = given or published or os.getenv("ETL_DATA_YEAR") or datetime.now().year
    try:
        data_year = int(raw_year)
    except (TypeError, ValueError) as exc:
        raise InvalidHarrisImportRequest(f"Invalid Harris import data year: {raw_year}") from exc
    if data_year < 2000:
        raise InvalidHarrisImportRequest("Harris import data year must be 2000 or later")
    return data_year


__all__ = [
    "HarrisAcquisitionMode",
    "HarrisApply",
    "HarrisPrepare",
    "HarrisExtractionMode",
    "HarrisFailurePolicy",
    "HarrisImportEvent",
    "HarrisImportPhase",
    "HarrisImportReporter",
    "HarrisImportRequest",
    "HarrisImportResult",
    "HarrisImportStageResult",
    "HarrisImportStatus",
    "HarrisLoadIntent",
    "HarrisPreview",
    "HarrisReplay",
    "InvalidHarrisImportRequest",
    "harris_candidate_load",
    "resolve_data_year",
    "run_harris_import",
]
