"""
ETL Pipeline Package for HCAD Data Processing

This package provides a modular, robust ETL (Extract, Transform, Load) pipeline
for processing Harris County Appraisal District property data.

Modules:
    config: Configuration management for data sources and settings
    download: Download manager with retry logic and validation
    extract: Archive extraction with streaming support
    persistence: Authoritative translated-row persistence
    header_keyed_reader: HCAD text files as rows keyed by their header, for other imports
    copy_text: Rows built in Python as PostgreSQL COPY text
    source_pipeline: Stateless tabular transformation and persistence pipeline
    orchestrator: Deep, stateless Harris import boundary
    logging: Structured logging infrastructure

Usage:
    from counties.harris.etl_pipeline import HarrisImportPlan, HarrisImportRequest
    from counties.harris.etl_pipeline import run_harris_import

    result = run_harris_import(
        HarrisImportRequest(plan=HarrisImportPlan.from_legacy_scope("full"))
    )
"""

from .config import DataSource, ETLConfig
from .download import DownloadManager
from .extract import ExtractManager
from .import_plan import HarrisImportPlan
from .logging import ETLLogger
from .orchestrator import (
    HarrisAcquisitionMode,
    HarrisApply,
    HarrisExtractionMode,
    HarrisFailurePolicy,
    HarrisImportEvent,
    HarrisImportPhase,
    HarrisImportReporter,
    HarrisImportRequest,
    HarrisImportResult,
    HarrisImportStageResult,
    HarrisImportStatus,
    HarrisLoadIntent,
    HarrisPrepare,
    HarrisPreview,
    InvalidHarrisImportRequest,
    resolve_data_year,
    run_harris_import,
)
from .source_pipeline import HarrisSourcePipeline

__all__ = [
    "ETLConfig",
    "DataSource",
    "DownloadManager",
    "ExtractManager",
    "ETLLogger",
    "HarrisImportPlan",
    "HarrisSourcePipeline",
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
    "InvalidHarrisImportRequest",
    "resolve_data_year",
    "run_harris_import",
]

__version__ = "1.0.0"
