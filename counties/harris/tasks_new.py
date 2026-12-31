"""
Celery tasks for HCAD data import using the new ETL pipeline.

These tasks provide async versions of the ETL pipeline operations
for use with Celery Beat scheduling and manual triggering.
"""

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from celery import shared_task

from counties.common.import_disposition import (
    ImportDisposition,
    ImportDispositionKind,
    disposition_for,
)

from .etl_pipeline.config import ETLConfig
from .etl_pipeline.download import DownloadError, DownloadManager
from .etl_pipeline.extract import ZIP_READ_ERRORS, replace_extract
from .etl_pipeline.import_plan import HarrisImportPlan
from .hcad_files import ensure_download_dir, sole_download
from .models import DownloadRecord
from .source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, DataSource

logger = logging.getLogger(__name__)


# =============================================================================
# Legacy Tasks (kept for backward compatibility during migration)
# =============================================================================


@shared_task(bind=True)
def download_and_extract_hcad(self):
    """Download every HCAD archive and extract it into the configured runtime folders.

    Returns a result per archive, in catalog order, and adds a ``DownloadRecord`` for each one that
    HCAD holds and that is now in the download folder, also when it was there already.

    - An archive whose ``url`` is set was downloaded, or is unchanged at HCAD. Its folder then holds
      exactly its files, or does not exist because it could not be extracted.
    - One without a ``url`` keeps the zip and the folder of an earlier download. It is ``skipped``
      when HCAD does not have it, and otherwise its download failed.

    Only an optional archive is reported as failed or skipped. For a required one this raises at
    once: ``DownloadError``, or one of ``ZIP_READ_ERRORS``.

    Raises ``DownloadInProgress``, having written nothing, while another command or task changes
    the HCAD files.
    """
    # Before the configuration is built, because that creates missing folders.
    with sole_download(Path(ensure_download_dir())):
        return _download_and_extract(ETLConfig.from_env())


def _download_and_extract(config: ETLConfig) -> list[dict[str, Any]]:
    manager = DownloadManager(config, data_year=datetime.now().year)
    return [
        _download_and_extract_source(manager, source, config.extract_dir)
        for source in DEFAULT_HCAD_SOURCE_CATALOG.all_sources()
    ]


def _download_and_extract_source(
    manager: DownloadManager, source: DataSource, extract_root: Path
) -> dict[str, Any]:
    archive = manager.get_local_path(source)
    download = manager.download_file(source)
    if source.required and not download.success:
        raise DownloadError(
            f"Could not download the required archive {source.filename}: {download.error}"
        )

    extracted = False
    if download.success:
        record = DownloadRecord.objects.create(url=download.source_url, filename=source.filename)
        folder = extract_root / DEFAULT_HCAD_SOURCE_CATALOG.extract_dirname(source.source_id)
        try:
            replace_extract(archive, folder)
        except ZIP_READ_ERRORS as ex:
            if source.required:
                # A zip with the size and the date of HCAD's is not downloaded again.
                logger.error(
                    "Could not extract required archive %s: %s. Move %s away before the next run.",
                    source.filename,
                    ex,
                    archive,
                )
                raise
            logger.warning("Could not extract optional archive %s: %s", source.filename, ex)
        else:
            extracted = record.extracted = True
            record.save()

    return {
        "filename": source.filename,
        "url": download.source_url if download.success else None,
        "local": str(archive),
        "extracted": extracted,
        "optional": not source.required,
        "skipped": download.not_found,
    }


@shared_task(bind=True)
def download_and_import_building_data(self, actor=""):
    """Backward-compatible wrapper that now delegates to authoritative modern ETL."""
    return _run_authoritative_pipeline(
        task_instance=self,
        skip_download=False,
        skip_extract=False,
        skip_load=False,
        data_year=None,
        plan=HarrisImportPlan.from_legacy_scope("building-only"),
        strict=True,
        actor=actor,
    )


@shared_task(bind=True)
def download_and_import_gis_data(self, actor=""):
    """Backward-compatible wrapper that now delegates to authoritative modern ETL."""
    return _run_authoritative_pipeline(
        task_instance=self,
        skip_download=False,
        skip_extract=False,
        skip_load=False,
        data_year=None,
        plan=HarrisImportPlan.from_legacy_scope("gis-only"),
        strict=True,
        actor=actor,
    )


# =============================================================================
# New ETL Pipeline Tasks
# =============================================================================


def _run_authoritative_import(
    *,
    task_instance: Any | None,
    skip_download: bool,
    skip_extract: bool,
    skip_load: bool,
    data_year: int | None,
    strict: bool,
    scope: str | None = None,
    plan: HarrisImportPlan | None = None,
    refresh_readiness: bool = True,
    validate_contract: bool | None = None,
    prepare_only: bool = False,
    actor: str = "",
) -> tuple[dict[str, Any], ImportDisposition]:
    """Execute the authoritative modern ETL pipeline and propagate failures.

    Returns the serialized result and the run's Import disposition. Raises ``ValueError``,
    having recorded nothing, for ``prepare_only`` with ``skip_load``.
    """
    from .etl_pipeline import (
        HarrisAcquisitionMode,
        HarrisApply,
        HarrisExtractionMode,
        HarrisFailurePolicy,
        HarrisImportRequest,
        HarrisLoadIntent,
        HarrisPrepare,
        HarrisPreview,
        run_harris_import,
    )

    if prepare_only and skip_load:
        raise ValueError(
            "prepare_only cannot be combined with skip_load, which prepares no candidate."
        )
    if validate_contract is None:
        validate_contract = not skip_load

    if task_instance is not None:
        task_instance.update_state(state="INITIALIZING", meta={"step": "Initializing pipeline"})

        class CeleryHarrisImportReporter:
            def report(self, event):
                task_instance.update_state(
                    state=event.phase.value.upper(),
                    meta={"step": event.message},
                )

        reporter = CeleryHarrisImportReporter()
    else:
        reporter = None

    load: HarrisLoadIntent
    if skip_load:
        load = HarrisPreview()
    else:
        load = (HarrisPrepare if prepare_only else HarrisApply)(
            refresh_readiness=refresh_readiness,
            validate_completeness=validate_contract,
        )
    resolved_plan = plan or HarrisImportPlan.from_legacy_scope(scope or "full")
    request = HarrisImportRequest(
        actor=actor,
        origin="celery" if task_instance is not None else "command",
        plan=resolved_plan,
        data_year=data_year,
        acquisition=(
            HarrisAcquisitionMode.REUSE_DOWNLOADED if skip_download else HarrisAcquisitionMode.FETCH
        ),
        extraction=(
            HarrisExtractionMode.REUSE_EXTRACTED if skip_extract else HarrisExtractionMode.EXTRACT
        ),
        load=load,
        failure_policy=(HarrisFailurePolicy.STRICT if strict else HarrisFailurePolicy.BEST_EFFORT),
    )
    result = run_harris_import(request, reporter=reporter)

    result_dict = result.to_dict()
    result_dict.update(
        operation_id=str(result.operation_id) if result.operation_id else None,
        candidate_id=str(result.candidate_id) if result.candidate_id else None,
        wrote_data=result.wrote_data,
        already_applied=result.already_applied,
    )
    disposition = disposition_for(result.operation_id, subject="Harris import")
    # A strict run never ends incomplete, so it keeps failing if one ever does.
    if disposition.kind is ImportDispositionKind.HELD and not (strict and disposition.incomplete):
        # A held import succeeds: it waits for an operator (ADR-0023).
        if task_instance is not None:
            task_instance.update_state(
                state="SUCCESS", meta={"step": disposition.notice, **result_dict}
            )
        return result_dict, disposition
    failed = not result.success if strict else result.status.value == "failed"
    if failed:
        # Celery stores this error. A FAILURE state set here would hold none, and Celery cannot
        # read one like that.
        errors = "; ".join(result.errors) if result.errors else "unknown failure"
        raise RuntimeError(f"Authoritative ETL pipeline failed: {errors}")

    if task_instance is not None:
        # Celery keeps this state as the task's result, not the value returned after it.
        task_instance.update_state(
            state="SUCCESS", meta={"step": "Pipeline completed", **result_dict}
        )

    return result_dict, disposition


def _run_authoritative_pipeline(**options: Any) -> dict[str, Any]:
    """The serialized result of ``_run_authoritative_import``, as a Celery task returns it."""
    result, disposition = _run_authoritative_import(**options)
    if disposition.ready_homes:
        logger.info(disposition.ready_homes)
    return result


@shared_task(bind=True)
def run_etl_pipeline(
    self,
    skip_download: bool = False,
    skip_extract: bool = False,
    skip_load: bool = False,
    data_year: int | None = None,
    scope: str = "full",
    strict: bool = True,
    refresh_readiness: bool = True,
    validate_contract: bool | None = None,
    actor: str = "",
    prepare_only: bool = False,
):
    """
    Run the full ETL pipeline using the new modular system.

    A candidate that qualifies is published at once, unless ``prepare_only``; any other is held
    for review.

    Args:
        skip_download: Skip downloading files (use existing)
        skip_extract: Skip extracting archives (use existing extracted files)
        skip_load: Skip loading to database (dry run)
        data_year: Override data year (default: the published source year for a building or
            GIS import, otherwise ``ETL_DATA_YEAR``, then the current year)
        prepare_only: Stop at a prepared candidate, for an operator to review and apply. Raises
            ``ValueError`` together with ``skip_load``, which prepares no candidate

    Returns:
        Dict with pipeline execution results
    """
    logger.info("Starting authoritative ETL pipeline task...")
    return _run_authoritative_pipeline(
        task_instance=self,
        skip_download=skip_download,
        skip_extract=skip_extract,
        skip_load=skip_load,
        data_year=data_year,
        scope=scope,
        strict=strict,
        refresh_readiness=refresh_readiness,
        validate_contract=validate_contract,
        prepare_only=prepare_only,
        actor=actor,
    )


@shared_task
def check_hcad_sources() -> dict[str, Any]:
    """Warn the operator when HCAD has posted newer property values than the published ones."""
    from .source_check import run_source_check

    operation = run_source_check(origin="celery")
    return {
        "operation_id": str(operation.pk),
        "status": operation.status.value,
        "warnings": operation.warnings,
    }
