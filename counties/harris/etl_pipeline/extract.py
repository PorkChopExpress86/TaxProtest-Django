"""
ETL Pipeline Extract Manager

Provides safe and efficient archive extraction with validation,
streaming support, and automatic cleanup.
"""

import hashlib
import json
import lzma
import os
import shutil
import tarfile
import zipfile
import zlib
from collections.abc import Callable, Generator
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import BinaryIO

from compression.zstd import ZstdError

from counties.common.import_source_digests import PROVENANCE_FILENAME, file_digest
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG

from .config import DataSource, ETLConfig
from .logging import ETLLogger

# What ``zipfile`` raises for damage it does not report as ``BadZipFile``: compressed data that
# does not decompress or ends too early, a member name that does not decode, and, as
# ``RuntimeError``, an encrypted member or (``NotImplementedError``) unsupported compression.
_DAMAGE_ERRORS = (
    zlib.error,
    lzma.LZMAError,
    ZstdError,
    EOFError,
    UnicodeDecodeError,
    RuntimeError,
)

#: What ``zipfile`` raises for an archive or member it cannot read. Catch these only around
#: reading the archive, because a programming error must propagate (ADR-0002).
ZIP_READ_ERRORS = (zipfile.BadZipFile, OSError, *_DAMAGE_ERRORS)


def _partial_folder(folder: Path) -> Path:
    """Name the folder that ``replace_extract`` extracts to until ``folder`` is complete."""
    return folder.with_name(f"{folder.name}.partial")


def _check_member_names(contents: zipfile.ZipFile) -> None:
    """Raise ``BadZipFile`` for a file without a usable name, or with the name of a folder.

    Names are compared as ``zipfile`` extracts them: without empty parts, ``.`` and ``..``.
    """
    files, folders = set(), set()
    for member in contents.infolist():
        parts = tuple(part for part in member.filename.split("/") if part not in ("", ".", ".."))
        if member.is_dir():
            folders.add(parts)
        elif parts:
            files.add(parts)
        else:
            raise zipfile.BadZipFile(f"it holds a file without a usable name ({member.filename!r})")
        folders.update(parts[:length] for length in range(1, len(parts)))
    if both := files & folders:
        name = "/".join(min(both))
        raise zipfile.BadZipFile(f"it holds a file and a folder of the same name ({name!r})")


def replace_extract(archive: Path | BinaryIO, folder: Path) -> None:
    """Make ``folder`` hold exactly the zip's files; if that fails, remove it and raise.

    The earlier folder goes before extraction starts, so a process killed part way leaves
    neither older files nor an incomplete set under the folder's name.

    A name that ``_check_member_names`` refuses is damage, a ``BadZipFile``.
    """
    partial = _partial_folder(folder)
    for stale in (folder, partial):
        if stale.exists():
            shutil.rmtree(stale)
    partial.mkdir(parents=True)
    try:
        with zipfile.ZipFile(archive) as contents:
            _check_member_names(contents)
            contents.extractall(partial)
        partial.rename(folder)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise


@dataclass
class ExtractResult:
    """Result of an extraction operation."""

    source: DataSource
    success: bool
    extract_dir: Path | None = None
    files_extracted: list[str] | None = None
    error: str | None = None
    bytes_extracted: int = 0

    def __post_init__(self):
        if self.files_extracted is None:
            self.files_extracted = []

    def __str__(self) -> str:
        status = "SUCCESS" if self.success else "FAILED"
        count = len(self.files_extracted or [])
        return f"ExtractResult({self.source.name}: {status}, {count} files)"


class ExtractManager:
    """Manages archive extraction with validation and streaming support.

    Features:
    - Support for ZIP, TAR, TAR.GZ formats
    - Streaming extraction for large files
    - Archive integrity validation
    - Memory-efficient processing
    - Automatic cleanup on errors
    - Pattern-based file filtering
    """

    def __init__(
        self,
        config: ETLConfig,
        logger: ETLLogger | None = None,
    ):
        self.config = config
        self.extract_config = config.extract
        self.extract_dir = config.extract_dir
        self.download_dir = config.download_dir
        self.logger = logger or ETLLogger(name="extract_manager")

    def _get_extract_path(self, source: DataSource) -> Path:
        """Get the extraction directory for a source: the configured root plus the catalog name."""
        return self.extract_dir / DEFAULT_HCAD_SOURCE_CATALOG.extract_dirname(source.source_id)

    def _validate_zip(self, archive_path: Path) -> bool:
        """Validate a ZIP archive."""
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                # Check for bad files
                bad_file = zf.testzip()
                if bad_file:
                    self.logger.error(f"Corrupt file in archive: {bad_file}")
                    return False
                return True
        except zipfile.BadZipFile as e:
            self.logger.error(f"Invalid ZIP file: {e}")
            return False
        except OSError as e:
            self.logger.error(f"Error validating ZIP: {e}")
            return False
        except _DAMAGE_ERRORS as e:
            self.logger.error(f"Unreadable ZIP file {archive_path.name}: {e}")
            return False

    @staticmethod
    def member_digest(contents: zipfile.ZipFile, name: str) -> str:
        """Return the SHA-256 of one member of an open archive."""
        digest = hashlib.sha256()
        with contents.open(name) as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _validate_tar(self, archive_path: Path) -> bool:
        """Validate a TAR archive."""
        try:
            with tarfile.open(archive_path, "r:*") as tf:
                # Just try to list members
                tf.getmembers()
                return True
        except tarfile.TarError as e:
            self.logger.error(f"Invalid TAR file: {e}")
            return False
        except OSError as e:
            self.logger.error(f"Error validating TAR: {e}")
            return False

    def verify_archive(self, archive_path: Path) -> bool:
        """Verify archive integrity.

        Args:
            archive_path: Path to the archive file

        Returns:
            True if archive is valid
        """
        if not archive_path.exists():
            self.logger.error(f"Archive not found: {archive_path}")
            return False

        suffix = archive_path.suffix.lower()
        name_lower = archive_path.name.lower()

        if suffix == ".zip":
            return self._validate_zip(archive_path)
        elif suffix in [".tar", ".gz"] or name_lower.endswith(".tar.gz"):
            return self._validate_tar(archive_path)
        else:
            self.logger.warning(f"Unknown archive format: {suffix}")
            return False

    @staticmethod
    def _validate_member_path(dest_dir: Path, member_name: str) -> None:
        normalized = member_name.replace("\\", "/")
        if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
            raise ValueError(f"Unsafe absolute archive member path: {member_name}")
        dest_root = dest_dir.resolve()
        target = (dest_root / normalized).resolve()
        if target != dest_root and dest_root not in target.parents:
            raise ValueError(f"Archive member escapes destination directory: {member_name}")

    def _should_extract_file(
        self,
        filename: str,
        patterns: list[str] | None = None,
    ) -> bool:
        """Check if a file should be extracted based on patterns."""
        normalized = filename.replace("\\", "/")
        if ".gdb/" in normalized:
            return True

        # Get file extension
        ext = Path(filename).suffix.lower()

        # Check allowed extensions
        if self.extract_config.allowed_extensions:
            if ext not in self.extract_config.allowed_extensions:
                return False

        # Check extraction patterns
        if patterns:
            base_name = Path(filename).name
            return any(fnmatch(base_name, p) for p in patterns)

        return True

    def _extract_zip(
        self,
        archive_path: Path,
        dest_dir: Path,
        patterns: list[str] | None = None,
        progress_callback: Callable[[str, int, int], None] | None = None,
    ) -> tuple[list[str], int]:
        """Extract a ZIP archive."""
        extracted_files: list[str] = []
        total_bytes = 0

        with zipfile.ZipFile(archive_path, "r") as zf:
            members = zf.infolist()
            total = len(members)

            for idx, member in enumerate(members, 1):
                if member.is_dir():
                    continue

                if not self._should_extract_file(member.filename, patterns):
                    continue

                # Check file size limit
                if self.extract_config.max_file_size:
                    if member.file_size > self.extract_config.max_file_size:
                        self.logger.warning(
                            f"Skipping large file: {member.filename} "
                            f"({member.file_size:,} bytes)"
                        )
                        continue

                self._validate_member_path(dest_dir, member.filename)

                # Extract file
                try:
                    zf.extract(member, dest_dir)
                except _DAMAGE_ERRORS as e:
                    raise zipfile.BadZipFile(f"Unreadable ZIP file {archive_path.name}: {e}") from e
                extracted_files.append(member.filename)
                total_bytes += member.file_size

                if progress_callback:
                    progress_callback(member.filename, idx, total)

        return extracted_files, total_bytes

    def _extract_tar(
        self,
        archive_path: Path,
        dest_dir: Path,
        patterns: list[str] | None = None,
        progress_callback: Callable[[str, int, int], None] | None = None,
    ) -> tuple[list[str], int]:
        """Extract a TAR archive."""
        extracted_files: list[str] = []
        total_bytes = 0

        with tarfile.open(archive_path, "r:*") as tf:
            members = tf.getmembers()
            total = len(members)

            for idx, member in enumerate(members, 1):
                if member.isdir():
                    continue

                if not self._should_extract_file(member.name, patterns):
                    continue

                # Check file size limit
                if self.extract_config.max_file_size:
                    if member.size > self.extract_config.max_file_size:
                        self.logger.warning(
                            f"Skipping large file: {member.name} " f"({member.size:,} bytes)"
                        )
                        continue

                self._validate_member_path(dest_dir, member.name)

                # Extract file
                tf.extract(member, dest_dir, filter="data")
                extracted_files.append(member.name)
                total_bytes += member.size

                if progress_callback:
                    progress_callback(member.name, idx, total)

        return extracted_files, total_bytes

    def extract_archive(
        self,
        source: DataSource,
        archive_path: Path | None = None,
        dest_dir: Path | None = None,
        validate: bool | None = None,
        progress_callback: Callable[[str, int, int], None] | None = None,
    ) -> ExtractResult:
        """Extract an archive file.

        Args:
            source: Data source configuration
            archive_path: Path to archive (default: download_dir/filename)
            dest_dir: Destination directory (default: extract_dir/source_name)
            validate: Whether to validate before extraction (default from config)
            progress_callback: Optional callback(filename, current, total)

        Returns:
            ExtractResult with extraction status and metadata
        """
        archive_path = archive_path or self.get_archive_path(source)
        dest_dir = dest_dir or self._get_extract_path(source)
        validate = validate if validate is not None else self.extract_config.validate_archive

        self.logger.info(f"Extracting {source.name} from {archive_path}")

        try:
            # A missing archive is reported by validation, never by removing its extract.
            provenance = self._provenance(source, archive_path) if archive_path.is_file() else None
            unchanged = (
                None
                if provenance is None
                else self._reusable_extract_members(source, dest_dir, provenance)
            )
            if unchanged is not None:
                self.logger.info(f"{source.name} is already extracted from this archive")
                return ExtractResult(
                    source=source,
                    success=True,
                    extract_dir=dest_dir,
                    files_extracted=unchanged,
                    bytes_extracted=0,
                )

            # Validate if requested
            if validate:
                if not self.verify_archive(archive_path):
                    return ExtractResult(
                        source=source,
                        success=False,
                        error="Archive validation failed",
                    )
            elif not archive_path.is_file():
                return ExtractResult(
                    source=source,
                    success=False,
                    error=f"Archive not found: {archive_path}",
                )

            # An extraction stopped part way must never pass for the earlier one.
            (dest_dir / PROVENANCE_FILENAME).unlink(missing_ok=True)

            # Prepare destination directory
            if self.extract_config.overwrite_existing and dest_dir.exists():
                shutil.rmtree(dest_dir)
            dest_dir.mkdir(parents=True, exist_ok=True)

            # Determine extraction patterns
            patterns = source.extract_patterns or None

            # Extract based on format
            suffix = archive_path.suffix.lower()
            name_lower = archive_path.name.lower()

            if suffix == ".zip":
                files, bytes_extracted = self._extract_zip(
                    archive_path, dest_dir, patterns, progress_callback
                )
            elif suffix in [".tar", ".gz"] or name_lower.endswith(".tar.gz"):
                files, bytes_extracted = self._extract_tar(
                    archive_path, dest_dir, patterns, progress_callback
                )
            else:
                return ExtractResult(
                    source=source,
                    success=False,
                    error=f"Unsupported archive format: {suffix}",
                )

            self.logger.info(
                f"Extracted {len(files)} files ({bytes_extracted:,} bytes) " f"from {source.name}"
            )
            if provenance is not None:
                self._record_provenance(dest_dir, provenance, files)

            return ExtractResult(
                source=source,
                success=True,
                extract_dir=dest_dir,
                files_extracted=files,
                bytes_extracted=bytes_extracted,
            )

        except (OSError, ValueError, zipfile.BadZipFile, tarfile.TarError) as e:
            self.logger.exception(f"Error extracting {source.name}")
            # Cleanup on error
            if dest_dir.exists():
                shutil.rmtree(dest_dir, ignore_errors=True)
            return ExtractResult(
                source=source,
                success=False,
                error=str(e),
            )

    def extract_member(self, source: DataSource, label: str) -> None:
        """Add one declared member from the source's zip to its extracted files, if it is there."""
        (patterns,) = [member.patterns for member in source.members if member.label == label]
        self._extract_zip(
            self.get_archive_path(source), self._get_extract_path(source), list(patterns)
        )

    def _provenance(self, source: DataSource, archive_path: Path) -> dict:
        """Name the archive bytes and member selection an extract is made from."""
        return {
            "archive_sha256": file_digest(archive_path),
            "patterns": source.extract_patterns,
            "allowed_extensions": self.extract_config.allowed_extensions,
            "max_file_size": self.extract_config.max_file_size,
        }

    def _reusable_extract_members(
        self, source: DataSource, dest_dir: Path, provenance: dict
    ) -> list[str] | None:
        """Return the members of a complete extract made from the same archive, if any."""
        try:
            recorded = json.loads((dest_dir / PROVENANCE_FILENAME).read_text())
            files = recorded.pop("files")
        except (OSError, ValueError, KeyError, AttributeError):
            return None
        if recorded != provenance:
            return None
        for name, digest in files.items():
            path = dest_dir / name
            if not path.is_file() or file_digest(path) != digest:
                return None
        if DEFAULT_HCAD_SOURCE_CATALOG.missing_required_members(
            source.source_id, [dest_dir / name for name in files]
        ):
            return None
        return list(files)

    def _record_provenance(self, dest_dir: Path, provenance: dict, files: list[str]) -> None:
        paths = {name: dest_dir / name for name in files}
        if not all(path.is_file() for path in paths.values()):
            return  # a member name the archive library rewrote; extract it again next time
        recorded = {
            **provenance,
            "files": {name: file_digest(path) for name, path in paths.items()},
        }
        partial = dest_dir / f"{PROVENANCE_FILENAME}.partial"
        partial.write_text(json.dumps(recorded, sort_keys=True))
        os.replace(partial, dest_dir / PROVENANCE_FILENAME)

    def extract_batch(
        self,
        sources: list[DataSource],
        progress_callback: Callable[[str, int, int], None] | None = None,
    ) -> list[ExtractResult]:
        """Extract multiple archives.

        Args:
            sources: List of data sources to extract
            progress_callback: Optional callback(source_name, current, total)

        Returns:
            List of ExtractResult for each source
        """
        results: list[ExtractResult] = []

        self.logger.info(f"Starting batch extraction of {len(sources)} archives")

        for idx, source in enumerate(sources, 1):
            if progress_callback:
                progress_callback(source.name, idx, len(sources))

            archive_path = self.get_archive_path(source)
            if not archive_path.exists():
                self.logger.warning(f"Archive not found: {archive_path}")
                results.append(
                    ExtractResult(
                        source=source,
                        success=False,
                        error="Archive not found",
                    )
                )
                continue

            result = self.extract_archive(source)
            results.append(result)

        # Log summary
        success_count = sum(1 for r in results if r.success)
        total_bytes = sum(r.bytes_extracted for r in results)
        total_files = sum(len(r.files_extracted or []) for r in results)

        self.logger.info(
            f"Batch extraction complete: {success_count}/{len(sources)} succeeded, "
            f"{total_files} files, {total_bytes:,} bytes"
        )

        return results

    def stream_extract(
        self,
        archive_path: Path,
        file_pattern: str | None = None,
    ) -> Generator[tuple[str, bytes], None, None]:
        """Stream files from an archive without full extraction.

        Yields:
            Tuple of (filename, file_contents)
        """
        suffix = archive_path.suffix.lower()

        if suffix == ".zip":
            with zipfile.ZipFile(archive_path, "r") as zf:
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    if file_pattern and not fnmatch(member.filename, file_pattern):
                        continue
                    with zf.open(member) as f:
                        yield member.filename, f.read()

        elif suffix in [".tar", ".gz"]:
            with tarfile.open(archive_path, "r:*") as tf:
                for member in tf.getmembers():
                    if member.isdir():
                        continue
                    if file_pattern and not fnmatch(member.name, file_pattern):
                        continue
                    f = tf.extractfile(member)
                    if f:
                        yield member.name, f.read()

    def get_extract_path(self, source: DataSource) -> Path:
        """Get the extraction directory for a source."""
        return self._get_extract_path(source)

    def get_archive_path(self, source: DataSource) -> Path:
        """Get the downloaded archive a source extracts from."""
        return self.download_dir / source.filename

    def is_extracted(self, source: DataSource) -> bool:
        """Check if a source has been extracted."""
        extract_path = self._get_extract_path(source)
        return extract_path.exists() and any(extract_path.iterdir())

    def list_extracted_files(self, source: DataSource) -> list[Path]:
        """List all files in the extraction directory."""
        extract_path = self._get_extract_path(source)
        if not extract_path.exists():
            return []
        return list(extract_path.rglob("*"))

    def cleanup(
        self,
        sources: list[DataSource] | None = None,
    ) -> None:
        """Clean up extracted files, and what a killed ``replace_extract`` left of them.

        Args:
            sources: Specific sources to clean (default: all)
        """
        if sources:
            for source in sources:
                extract_path = self._get_extract_path(source)
                for folder in (extract_path, _partial_folder(extract_path)):
                    if folder.exists():
                        shutil.rmtree(folder)
                        self.logger.debug(f"Removed {folder}")
        else:
            # Clean entire extract directory
            if self.extract_dir.exists():
                for item in self.extract_dir.iterdir():
                    if item.is_dir():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
                self.logger.debug(f"Cleaned extract directory: {self.extract_dir}")
