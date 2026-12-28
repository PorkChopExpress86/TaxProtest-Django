"""Load GIS parcel coordinates through the authoritative Harris pipeline."""

import shutil
import tempfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from counties.common.import_audit import audited_operation, record_sources
from counties.common.import_source_digests import is_source_file
from counties.common.import_source_selection import (
    SourceSelection,
    link_file,
    warn_of_newer_version,
    working_source_root,
)
from counties.common.import_writers import fenced_write
from counties.harris.etl_pipeline import DownloadManager, ETLConfig, ExtractManager
from counties.harris.etl_pipeline.extract import ExtractResult
from counties.harris.etl_pipeline.gis_loader import (
    gis_layer_files,
    load_gis_parcels,
    select_preferred_gis_shapefile,
)
from counties.harris.etl_pipeline.logging import ETLLogger
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, DataSource, HcadSourceId


def _extract_only(
    extract_manager: ExtractManager, source: DataSource, archive: Path
) -> ExtractResult:
    """Extract ``archive`` so that the source's extract folder holds no other source file.

    ``extract_archive`` reuses what it extracted from the same archive before, and ignores any
    file added beside it since. An added layer could then be loaded instead of the archive's.
    This can empty the folder, so it must be the Import operation's own copy.
    """
    result = extract_manager.extract_archive(source, archive)
    if result.success:
        folder = extract_manager.get_extract_path(source)
        extracted = {folder / name for name in result.files_extracted or ()}
        if any(is_source_file(path) and path not in extracted for path in folder.rglob("*")):
            extract_manager.cleanup([source])
            result = extract_manager.extract_archive(source, archive)
    return result


def _put_back_extracted(
    extract_manager: ExtractManager, source: DataSource, selection: SourceSelection
) -> None:
    """Give the Import operation's own copy the extracted files that the operation started from.

    The next import starts from this copy. Without them, it would find no extracted files after
    an operator removed the archive that replaced them here.

    ``selection`` is the one that filled the copy. Selecting again would record the base root as
    it is now, and the next import would miss a file that changed there in the meantime.
    """
    extract_manager.cleanup([source])
    folder = extract_manager.get_extract_path(source)
    with tempfile.TemporaryDirectory() as links:
        selection.copy_to(Path(links), link_file)
        extracted = Path(links) / folder.name
        if extracted.exists():
            shutil.copytree(extracted, folder)


class Command(BaseCommand):
    help = "Download and load GIS parcel data from HCAD"

    def add_arguments(self, parser):
        parser.add_argument("--actor", default="")
        default_source = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(HcadSourceId.GIS_PARCELS)
        parser.add_argument(
            "--url",
            type=str,
            default=default_source.url_template,
            help="URL to download GIS Parcels.zip from",
        )
        parser.add_argument(
            "--skip-download",
            action="store_true",
            help=(
                f"Skip download and load the {default_source.filename} on disk: the one in the "
                "download folder, or one that an earlier import downloaded and kept. Extracted "
                "files are used only when there is no such zip"
            ),
        )
        parser.add_argument(
            "--no-refresh-readiness",
            action="store_true",
            help="Skip readiness recomputation after GIS import",
        )

    def handle(self, *args, **options):
        with audited_operation("harris", "gis_coordinates", actor=options["actor"]) as operation:
            with fenced_write():
                self._handle(operation, *args, **options)
            operation.evidence["committed"] = "records_updated" in operation.evidence

    def _handle(self, operation, *args, **options):
        config = ETLConfig.from_env()
        base_download_dir = config.download_dir
        config.download_dir = working_source_root(base_download_dir)
        config.extract_dir = working_source_root(config.extract_dir, extracted=True)
        source = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(HcadSourceId.GIS_PARCELS)
        if options["url"] != source.url_template:
            source = replace(source, url_template=options["url"], fallback_url=None)

        logger = ETLLogger(name="etl_orchestrator", operation_id=str(operation.pk))
        year = datetime.now().year
        download_manager = DownloadManager(config, logger, data_year=year)
        source_url = source_year = zip_on_disk = None
        extract_manager = ExtractManager(config, logger)
        if not options["skip_download"]:
            self.stdout.write(
                self.style.SUCCESS(f"Downloading GIS data from {source.url_template}...")
            )
            download_result = download_manager.download_file(source)
            if not download_result.success or download_result.local_path is None:
                raise CommandError(f"GIS download failed: {download_result.error}")
            source_url = download_result.source_url
            # The parcel layer has no tax-year column; only a yearly archive name dates it.
            if "{year}" in source.url_template and source_url == source.get_url(year):
                source_year = year

            self.stdout.write(self.style.SUCCESS(f"Extracting {source.filename}..."))
            extract_result = _extract_only(extract_manager, source, download_result.local_path)
            if not extract_result.success:
                raise CommandError(f"GIS extraction failed: {extract_result.error}")
            self.stdout.write(self.style.SUCCESS(f"Extracted to {extract_result.extract_dir}"))
        else:
            self.stdout.write("Skipping download...")
            archive = extract_manager.get_archive_path(source)
            warning = warn_of_newer_version(archive)
            if warning is not None:
                self.stdout.write(self.style.WARNING(warning))
            if archive.exists():
                self.stdout.write(self.style.SUCCESS(f"Extracting {archive}..."))
                extract_result = _extract_only(extract_manager, source, archive)
                if not extract_result.success:
                    raise CommandError(
                        f"Cannot extract {archive}: {extract_result.error}. The stored coordinates "
                        "were not changed. If the zip is at fault, put a readable copy at "
                        f"{base_download_dir / source.filename}, otherwise remove the cause. "
                        "Then import again with --skip-download."
                    )
                zip_on_disk = archive
            else:
                self.stdout.write(f"No {source.filename} on disk, using the extracted files...")

        extract_dir = extract_manager.get_extract_path(source)
        shapefile = select_preferred_gis_shapefile(extract_dir)

        if shapefile is None:
            operation.warnings.append("No GIS shapefile is available")
            searched = zip_on_disk or extract_dir
            self.stdout.write(self.style.ERROR(f"No shapefile (.shp) found in {searched}"))
            if zip_on_disk is not None:
                selection = operation.source_selections[config.extract_dir]
                _put_back_extracted(extract_manager, source, selection)
            return

        shapefile_path = str(shapefile)
        record_sources(
            operation,
            gis_layer_files(shapefile),
            source_year=source_year,
            target_year=None,
            source_url=source_url,
        )
        if source_year is None:
            operation.evidence["source_year_unconfirmed"] = True
        self.stdout.write(self.style.SUCCESS(f"Found shapefile: {shapefile_path}"))
        self.stdout.write(self.style.SUCCESS("Loading GIS data into database..."))

        # Load the GIS data
        try:
            count = load_gis_parcels(
                shapefile_path,
                refresh_readiness=not options.get("no_refresh_readiness", False),
            )
            operation.evidence.update(records_updated=count)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Successfully updated {count} property records with GIS coordinates"
                )
            )
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Error loading GIS data: {str(e)}"))
            raise
