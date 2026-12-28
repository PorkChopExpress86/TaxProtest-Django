"""
ETL Pipeline Download Manager

Provides robust file downloading with retry logic, checksum validation,
progress tracking, and parallel download support.
"""

import email.utils
import hashlib
import os
import random
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter

from counties.common.import_source_digests import PART_SUFFIX
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG

from .config import DataSource, ETLConfig
from .logging import ETLLogger


@dataclass
class DownloadResult:
    """Result of a download operation."""

    source: DataSource
    success: bool
    local_path: Path | None = None
    error: str | None = None
    bytes_downloaded: int = 0
    duration: float = 0.0
    checksum_verified: bool = False
    # Counts the attempts at ``source_url`` only.
    attempts: int = 1
    source_url: str | None = None
    # The download failed because the server answered 404 at every address: it holds no such file.
    not_found: bool = False

    def __str__(self) -> str:
        status = "SUCCESS" if self.success else "FAILED"
        return f"DownloadResult({self.source.name}: {status})"


class DownloadError(Exception):
    """Exception raised for download failures."""

    pass


class ChecksumError(DownloadError):
    """Exception raised for checksum verification failures."""

    pass


class DownloadManager:
    """Manages file downloads with retry logic and validation.

    Features:
    - Configurable retry with exponential backoff
    - SHA256 checksum validation
    - Parallel downloads for multiple files
    - Progress tracking and ETA calculation
    - Bandwidth throttling support
    - Resume partial downloads (when supported)
    """

    def __init__(
        self,
        config: ETLConfig,
        logger: ETLLogger | None = None,
        *,
        data_year: int | None = None,
        exact_year: bool = False,
    ):
        """Create a manager for ``data_year``'s archives.

        By default a yearly archive the server does not hold is replaced by the catalog's
        fallback, such as the year before's. ``exact_year`` requests only ``data_year``'s own
        file, and takes a 404 as the answer: nothing else is tried and no warning is logged.
        """
        self.config = config
        self.download_config = config.download
        self.download_dir = config.download_dir
        self.logger = logger or ETLLogger(name="download_manager")
        self.data_year = data_year
        self.exact_year = exact_year

        # Create session with retry logic
        self.session = self._create_session()

    def _create_session(self) -> requests.Session:
        session = requests.Session()
        adapter = HTTPAdapter(max_retries=0)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def _calculate_delay(self, attempt: int) -> float:
        """Calculate delay for retry with exponential backoff and jitter."""
        delay = self.download_config.retry.initial_delay * (
            self.download_config.retry.exponential_base**attempt
        )
        delay = min(delay, self.download_config.retry.max_delay)

        if self.download_config.retry.jitter:
            delay = delay * (0.5 + random.random())

        return delay

    def _get_file_hash(self, filepath: Path) -> str:
        """Calculate SHA256 hash of a file."""
        sha256_hash = hashlib.sha256()
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                sha256_hash.update(chunk)
        return sha256_hash.hexdigest()

    def verify_checksum(
        self,
        filepath: Path,
        expected_hash: str,
    ) -> bool:
        """Verify file checksum matches expected hash."""
        actual_hash = self._get_file_hash(filepath)
        return actual_hash.lower() == expected_hash.lower()

    @staticmethod
    def parse_last_modified(value: str | None) -> float | None:
        """Parse an HTTP Last-Modified header into a POSIX timestamp."""
        if not value:
            return None
        try:
            dt = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        return dt.timestamp() if dt is not None else None

    @staticmethod
    def parse_content_length(value: str | None) -> int:
        if not value:
            return 0
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return 0
        return parsed if parsed > 0 else 0

    def _cached_result_if_unchanged(
        self,
        url: str,
        dest_path: Path,
        source: DataSource,
        start_time: float,
    ) -> DownloadResult | None:
        """Return a cached DownloadResult when the remote file matches the local copy.

        Uses a HEAD request and compares the remote Content-Length and
        Last-Modified against the local file's size and mtime (stamped from the
        previous download's Last-Modified). Returns None — meaning "download" —
        whenever anything is missing or does not match, so this is always safe.
        """
        try:
            head = self.session.head(
                url,
                timeout=15,
                allow_redirects=True,
                verify=self.download_config.verify_ssl,
            )
        except requests.RequestException as exc:
            self.logger.debug(f"HEAD check failed for {source.name}, will download: {exc}")
            return None

        if head.status_code != 200:
            return None

        remote_len = self.parse_content_length(head.headers.get("content-length"))
        remote_mtime = self.parse_last_modified(head.headers.get("last-modified"))
        if not remote_len or remote_mtime is None:
            return None

        stat = dest_path.stat()
        if stat.st_size != remote_len:
            return None
        if abs(stat.st_mtime - remote_mtime) > 1.0:
            return None

        self.logger.info(
            f"{source.name} unchanged (size + Last-Modified match local copy); skipping download"
        )
        return DownloadResult(
            source=source,
            success=True,
            local_path=dest_path,
            bytes_downloaded=stat.st_size,
            duration=time.time() - start_time,
            checksum_verified=False,
            attempts=0,
        )

    def download_file(
        self,
        source: DataSource,
        dest_path: Path | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> DownloadResult:
        """Download a single file with retry logic.

        A 404 leads to the catalog's next address at once. Any other failure is retried at the
        same address and never leads to the next one.

        Args:
            source: Data source configuration
            dest_path: Destination path (default: download_dir/filename)
            progress_callback: Optional callback(bytes_downloaded, total_bytes)

        Returns:
            DownloadResult with download status and metadata
        """
        candidate_urls = self._resolve_download_urls(source)
        dest_path = dest_path or self.get_local_path(source)
        start_time = time.time()

        for url, next_url in pairwise(candidate_urls):
            result = self._download_from(
                url, source, dest_path, progress_callback, start_time, retry_not_found=False
            )
            if not result.not_found:
                return result
            self._warn_of_fallback(url, next_url)

        return self._download_from(
            candidate_urls[-1],
            source,
            dest_path,
            progress_callback,
            start_time,
            retry_not_found=not self.exact_year,
        )

    def _download_from(
        self,
        url: str,
        source: DataSource,
        dest_path: Path,
        progress_callback: Callable[[int, int], None] | None,
        start_time: float,
        *,
        retry_not_found: bool,
    ) -> DownloadResult:
        """Download ``source`` from ``url``, or keep the local copy when it is unchanged there."""
        # Skip the transfer entirely when the local copy already matches the
        # remote (same size + Last-Modified). Big speed/bandwidth win for the
        # large archives that rarely change between scheduled runs.
        if self.download_config.skip_if_unchanged and dest_path.exists():
            cached = self._cached_result_if_unchanged(url, dest_path, source, start_time)
            if cached is not None:
                return replace(cached, source_url=url)

        self.logger.info(f"Downloading {source.name} from {url}")

        last_error: str | None = None
        not_found = False
        attempts = 0

        for attempt in range(self.download_config.retry.max_retries + 1):
            attempts += 1
            not_found = False
            try:
                return replace(
                    self._download_with_progress(
                        url=url,
                        dest_path=dest_path,
                        source=source,
                        progress_callback=progress_callback,
                        start_time=start_time,
                        attempts=attempts,
                    ),
                    source_url=url,
                )
            except requests.exceptions.RequestException as e:
                last_error = str(e)
                not_found = e.response is not None and e.response.status_code == 404
                if not_found and not retry_not_found:
                    self.logger.info(f"{source.name} is not at {url}")
                    break
                self.logger.warning(f"Download attempt {attempt + 1} failed for {source.name}: {e}")

                if attempt < self.download_config.retry.max_retries:
                    delay = self._calculate_delay(attempt)
                    self.logger.info(f"Retrying in {delay:.1f} seconds...")
                    time.sleep(delay)
            except ChecksumError as e:
                last_error = str(e)
                self.logger.error(f"Checksum verification failed for {source.name}")
                break  # Don't retry checksum failures
            except OSError as e:
                last_error = str(e)
                self.logger.error(f"Filesystem error downloading {source.name}: {e}")
                break

        # All retries exhausted
        return DownloadResult(
            source=source,
            success=False,
            error=last_error,
            duration=time.time() - start_time,
            attempts=attempts,
            source_url=url,
            not_found=not_found,
        )

    def _warn_of_fallback(self, url: str, next_url: str) -> None:
        self.logger.warning(f"URL {url} returned 404. Falling back to {next_url}")

    def _resolve_download_urls(self, source: DataSource) -> list[str]:
        """Return the catalog's URLs in order, without the leading ones that answer 404.

        The last URL is always kept, also when it answers 404.
        """
        if self.exact_year:
            return [source.get_url(self.data_year)]

        candidate_urls = DEFAULT_HCAD_SOURCE_CATALOG.candidate_urls(source, self.data_year)

        for index, candidate_url in enumerate(candidate_urls):
            try:
                head_response = self.session.head(
                    candidate_url,
                    timeout=10,
                    allow_redirects=True,
                    verify=self.download_config.verify_ssl,
                )
            # This is only an optimization for selecting the current versus
            # prior-year archive.  If the probe itself is unavailable for any
            # reason, let the real download request decide whether the current
            # URL works.
            except requests.RequestException as exc:
                self.logger.debug(f"Pre-download check failed for {candidate_url}: {exc}")
                return candidate_urls[index:]

            if head_response.status_code != 404:
                return candidate_urls[index:]
            if index + 1 < len(candidate_urls):
                self._warn_of_fallback(candidate_url, candidate_urls[index + 1])

        return candidate_urls[-1:]

    def _download_with_progress(
        self,
        url: str,
        dest_path: Path,
        source: DataSource,
        progress_callback: Callable[[int, int], None] | None,
        start_time: float,
        attempts: int,
    ) -> DownloadResult:
        """Download file with progress tracking."""
        # Ensure parent directory exists
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        part_path = dest_path.with_name(dest_path.name + PART_SUFFIX)
        try:
            with self.session.get(
                url,
                stream=True,
                timeout=self.download_config.timeout,
                verify=self.download_config.verify_ssl,
            ) as response:
                response.raise_for_status()

                total_size = self.parse_content_length(response.headers.get("content-length"))
                last_modified = response.headers.get("last-modified")
                bytes_downloaded = 0

                with open(part_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=self.download_config.chunk_size):
                        if chunk:
                            f.write(chunk)
                            bytes_downloaded += len(chunk)

                            if progress_callback:
                                progress_callback(bytes_downloaded, total_size)

                            # Bandwidth throttling
                            if self.download_config.bandwidth_limit:
                                elapsed = time.time() - start_time
                                expected_time = (
                                    bytes_downloaded / self.download_config.bandwidth_limit
                                )
                                if expected_time > elapsed:
                                    time.sleep(expected_time - elapsed)

            # Stamp the file mtime with the server's Last-Modified so a later run can
            # detect "unchanged" and skip re-downloading (see _cached_result_if_unchanged).
            remote_mtime = self.parse_last_modified(last_modified)
            if remote_mtime is not None:
                try:
                    os.utime(part_path, (remote_mtime, remote_mtime))
                except OSError:
                    pass

            # Verify checksum if provided
            checksum_verified = False
            if source.checksum:
                if not self.verify_checksum(part_path, source.checksum):
                    raise ChecksumError(
                        f"Checksum mismatch for {source.name}. " f"Expected: {source.checksum}"
                    )
                checksum_verified = True

            part_path.replace(dest_path)
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise

        duration = time.time() - start_time
        self.logger.info(f"Downloaded {source.name}: {bytes_downloaded:,} bytes in {duration:.1f}s")

        return DownloadResult(
            source=source,
            success=True,
            local_path=dest_path,
            bytes_downloaded=bytes_downloaded,
            duration=duration,
            checksum_verified=checksum_verified,
            attempts=attempts,
            source_url=url,
        )

    def download_batch(
        self,
        sources: list[DataSource],
        max_parallel: int | None = None,
        progress_callback: Callable[[str, int, int], None] | None = None,
    ) -> list[DownloadResult]:
        """Download multiple files, optionally in parallel.

        An exception, Ctrl-C included, ends the batch: no further download starts. Parallel ones
        in progress still finish.

        Args:
            sources: List of data sources to download
            max_parallel: Maximum concurrent downloads (default from config)
            progress_callback: Optional callback(source_name, current, total)

        Returns:
            List of DownloadResult for each source
        """
        max_parallel = max_parallel or self.download_config.max_parallel
        results: list[DownloadResult] = []

        self.logger.info(f"Starting batch download of {len(sources)} files")

        if max_parallel == 1:
            # Sequential download
            for idx, source in enumerate(sources, 1):
                if progress_callback:
                    progress_callback(source.name, idx, len(sources))
                result = self.download_file(source)
                results.append(result)
        else:
            with ThreadPoolExecutor(max_workers=max_parallel) as executor:
                try:
                    future_to_index = {
                        executor.submit(self.download_file, source): idx
                        for idx, source in enumerate(sources)
                    }
                    ordered_results: list[DownloadResult | None] = [None] * len(sources)

                    for completed_count, future in enumerate(as_completed(future_to_index), 1):
                        idx = future_to_index[future]
                        source = sources[idx]
                        if progress_callback:
                            progress_callback(source.name, completed_count, len(sources))

                        ordered_results[idx] = future.result()
                except BaseException:
                    # Leaving the pool then waits only for the downloads in progress.
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise

                results = [r for r in ordered_results if r is not None]

        # Log summary
        success_count = sum(1 for r in results if r.success)
        total_bytes = sum(r.bytes_downloaded for r in results)
        self.logger.info(
            f"Batch download complete: {success_count}/{len(sources)} succeeded, "
            f"{total_bytes:,} bytes total"
        )

        return results

    def download_all(
        self,
        include_optional: bool = False,
    ) -> list[DownloadResult]:
        """Download all configured data sources.

        Args:
            include_optional: Include non-required sources

        Returns:
            List of DownloadResult for each source
        """
        sources = (
            DEFAULT_HCAD_SOURCE_CATALOG.ordered_sources()
            if include_optional
            else DEFAULT_HCAD_SOURCE_CATALOG.required_sources()
        )

        return self.download_batch(sources)

    def get_local_path(self, source: DataSource) -> Path:
        """Get the local path for a data source."""
        return self.download_dir / source.filename

    def is_downloaded(self, source: DataSource) -> bool:
        """Check if a data source has been downloaded."""
        local_path = self.get_local_path(source)
        return local_path.exists() and local_path.stat().st_size > 0

    def cleanup(
        self,
        sources: list[DataSource] | None = None,
        keep_archives: bool = False,
    ) -> None:
        """Clean up downloaded files, and what a killed download left of one.

        Args:
            sources: Specific sources to clean (default: all)
            keep_archives: Whether to keep finished ZIP/archive files
        """
        sources = sources or DEFAULT_HCAD_SOURCE_CATALOG.ordered_sources()

        for source in sources:
            local_path = self.get_local_path(source)
            unwanted = [local_path.with_name(local_path.name + PART_SUFFIX)]
            if not (keep_archives and source.file_format.value in ["zip", "tar", "tar.gz"]):
                unwanted.append(local_path)
            for path in unwanted:
                if path.exists():
                    path.unlink()
                    self.logger.debug(f"Removed {path}")
