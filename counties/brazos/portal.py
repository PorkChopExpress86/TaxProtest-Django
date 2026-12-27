"""Shared BCAD portal link/download/extract/resolve helpers.

load_brazos_cad, load_brazos_gis, and import_brazos_assessment_history each
stream-download one certified-export archive and extract it as a zip. This
module is the one place that does both, so a fix to the download or extract
logic (a timeout adjustment, a new failure mode) lands once instead of being
re-applied to three near-identical copies.

``open_archive`` turns the errors its docstring lists into messages that name the zip. The
extraction here and the check of the selected files in ``source_validation`` both
open a zip through it (#326).

``certified_export_links`` says which links of BCAD's certified-data page are
certified exports, so that load_brazos_cad, refresh_brazos_annual and
import_brazos_assessment_history agree on which file holds a year, and the BCAD
source check with them. The CAD stage and the history import still request the
page separately, because their tests patch ``requests.get`` in each module; only
this choice of links is shared. The
GIS stage scrapes another page, by a rule of its own (``newest_gis_archive`` in
``gis_refresh``).

``resolve_timestamped_file`` is also shared: locating the real, timestamp-
prefixed file for a known target filename after extraction is the same
lookup in ``load_brazos_cad`` and ``import_brazos_assessment_history``, with
the same rule for choosing between several copies (see its docstring).
``load_brazos_gis``'s ``_find_shapefile`` is a different, simpler idiom --
it refuses a folder with more than one shapefile, so there's no "newest of
several timestamped copies" question to answer -- and stays where it is.
"""

from __future__ import annotations

import logging
import lzma
import re
import shutil
import subprocess
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from compression.zstd import ZstdError
from django.core.management.base import CommandError

from counties.common.import_source_digests import PART_SUFFIX

logger = logging.getLogger("brazos_cad")

USER_AGENT = "TaxProtest-Django/1.0 (+brazos_cad loader)"
DOWNLOAD_TIMEOUT = 300  # seconds
SEVEN_ZIP_TIMEOUT = 300  # seconds
YEAR_RE = re.compile(r"(19|20)\d{2}")
ZIP_RE = re.compile(r"\.zip$", re.IGNORECASE)
#: The prefix BCAD gives an export file's name, "YYYY-MM-DD_HHMMSS_".
EXPORT_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}_")
#: Bit 0 of a zip member's general-purpose flags.
ZIP_ENCRYPTED_FLAG = 0x1

#: BCAD's certified-data-downloads page: a certified PACS archive for each tax year, beside
#: other zips such as a file layout (see ``certified_export_links``).
BCAD_PORTAL_URL = "https://brazoscad.org/certified-data-downloads/"
#: Name prefix of a retained certified archive, ``<prefix><year>.zip``.
CERTIFIED_ARCHIVE_PREFIX = "bcad_certified_"


def certified_archive_name(year: int) -> str:
    """File name a certified year's archive is retained under."""
    return f"{CERTIFIED_ARCHIVE_PREFIX}{year}.zip"


def certified_export_links(page: str, page_url: str) -> dict[int | None, list[str]]:
    """The certified exports BCAD's certified-data page lists: the addresses for each tax year.

    The page also lists zips that are not exports, such as the layout of the 2026 files (#325).
    A ``.zip`` link is a certified export when its text or file name contains "certif" and
    neither contains "layout", in any case. The part-word is on purpose: BCAD's file names also
    say "CERTIFICATION" and, for 2019, "CERTIFED".

    The year comes from the text, else from the file name, and is ``None`` when neither has one.
    The upload folder says nothing: ``/2023/08/`` holds the exports of 2016 to 2023. Addresses
    are absolute and in page order, each listed once. A year with several is for the caller to
    refuse, never to choose from.

    Raises ``CommandError`` when the page lists no certified export.
    """
    exports: dict[int | None, list[str]] = {}
    for anchor in BeautifulSoup(page, "lxml").find_all("a", href=True):
        # str(): bs4 types an attribute value as possibly a list (the
        # multi-valued-attribute case, e.g. `class`), which href never is.
        href = str(anchor["href"])
        if not ZIP_RE.search(href):
            continue
        text = anchor.get_text(" ", strip=True)
        # Decoded, because "%202026" would read as the year 2020.
        file_name = unquote(href.rsplit("/", 1)[-1])
        label = f"{text} {file_name}".lower()
        if "certif" not in label or "layout" in label:
            continue
        match = YEAR_RE.search(text) or YEAR_RE.search(file_name)
        addresses = exports.setdefault(int(match.group(0)) if match else None, [])
        address = urljoin(page_url, href)
        if address not in addresses:
            addresses.append(address)
    if not exports:
        raise CommandError(
            f"No certified export .zip links found at {page_url}. "
            "The portal layout may have changed."
        )
    return exports


def several_exports_message(year: int, addresses: list[str]) -> str:
    """Say that a year's certified export cannot be chosen, and between which files."""
    return f"BCAD lists more than one certified export for {year}: {' and '.join(addresses)}"


def select_offline_source_year(
    requested_year: int | None,
    download_dir: Path,
    extract_root: Path,
    *,
    archive_prefix: str,
) -> int | None:
    """Prefer a retained requested source; otherwise expose the newest on disk."""
    if requested_year is not None:
        archive = download_dir / f"{archive_prefix}{requested_year}.zip"
        extracted = extract_root / str(requested_year)
        if archive.exists() or extracted.is_dir():
            return requested_year

    years: set[int] = set()
    if extract_root.is_dir():
        years.update(
            int(child.name)
            for child in extract_root.iterdir()
            if child.is_dir() and child.name.isdigit()
        )
    if download_dir.is_dir():
        for archive in download_dir.glob(f"{archive_prefix}*.zip"):
            label = archive.stem.removeprefix(archive_prefix)
            if label.isdigit():
                years.add(int(label))
    return max(years) if years else None


def _offered_size(url: str) -> int | None:
    """Ask BCAD how many bytes the file at ``url`` has. ``None`` when it does not say."""
    try:
        # The download follows redirects, and a HEAD request does so only when told to.
        response = requests.head(
            url, headers={"User-Agent": USER_AGENT}, timeout=30, allow_redirects=True
        )
        response.raise_for_status()
        return int(response.headers.get("Content-Length", 0)) or None
    except (OSError, ValueError):  # ``requests.RequestException`` is an OSError.
        return None


def _is_offered_file(archive: Path, url: str) -> bool:
    """Compare the zip on disk with the file BCAD offers, by size, and warn unless they match."""
    size, offered = archive.stat().st_size, _offered_size(url)
    if offered == size:
        return True
    using = f"Using {archive.name} from disk ({size:,} bytes)"
    if offered is None:
        using += f". BCAD did not give the size of {url}, so it can be another file."
    else:
        using += f", not the file BCAD offers now: {url} ({offered:,} bytes)."
    logger.warning(
        "%s To load BCAD's, run this again with --force and without --skip-extract.", using
    )
    return False


def download_archive(
    url: str,
    destination: Path,
    *,
    force: bool,
    dry_run: bool,
    log: Callable[[str], None],
) -> str:
    """Stream-download ``url`` to ``destination``, unless a zip is there to use.

    A zip on disk is used unless ``force`` is given. With ``dry_run``, which downloads nothing, it
    is used even then. Returns the address the zip came from: ``url``, or ``""`` when there is no
    zip or the one on disk is not known to be BCAD's file (#369).
    """
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise CommandError(f"Unsupported download URL: {url}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    on_disk = destination.exists() and destination.stat().st_size > 0
    if on_disk and (dry_run or not force):
        log(f"Archive already on disk: {destination}")
        return url if _is_offered_file(destination, url) else ""

    if dry_run:
        log(f"[dry-run] would download {url} -> {destination}")
        return ""

    log(f"Downloading {url} -> {destination}")
    part = destination.with_name(destination.name + PART_SUFFIX)
    try:
        with requests.get(
            url, headers={"User-Agent": USER_AGENT}, timeout=DOWNLOAD_TIMEOUT, stream=True
        ) as response:
            response.raise_for_status()
            with part.open("wb") as fh:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    fh.write(chunk)
        part.replace(destination)
    except BaseException as exc:
        part.unlink(missing_ok=True)
        if isinstance(exc, requests.RequestException):
            raise CommandError(f"Failed to download {url}: {exc}") from exc
        raise
    return url


def _run_7z(action: str, archive: Path, *arguments: str) -> None:
    """Run ``7z`` on an archive, raising ``CommandError`` that names it if that fails."""
    if shutil.which("7z") is None:
        raise CommandError(
            f"{archive} needs `7z` to {action} (zipfile doesn't support its "
            "compression method) but `7z` isn't installed. Install p7zip-full."
        )
    try:
        result = subprocess.run(
            ["7z", *arguments, str(archive)],
            stdin=subprocess.DEVNULL,  # A password prompt then fails instead of waiting.
            capture_output=True,
            text=True,
            errors="replace",  # 7z prints member names, which can be undecodable.
            timeout=SEVEN_ZIP_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandError(f"7z timed out trying to {action} {archive}") from exc
    if result.returncode != 0:
        raise CommandError(
            f"7z failed to {action} {archive} (exit {result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )


def verify_with_7z(archive: Path) -> None:
    """Read every member of an archive ``zipfile`` can't decompress, checking its checksum."""
    _run_7z("verify", archive, "t")


@contextmanager
def open_archive(archive: Path) -> Iterator[zipfile.ZipFile]:
    """Open a zip to read its members, naming it in a ``CommandError`` for the errors listed here.

    An encrypted member is refused on opening the zip, and so is a zip with bytes missing before
    its directory: ``zipfile`` then works out a negative position for a member. These errors are
    translated on opening the zip or in the ``with`` block:

    - ``BadZipFile``, and ``UnicodeDecodeError`` for a file name that cannot be decoded.
    - ``zlib.error``, ``LZMAError`` and ``ZstdError``, for corrupt DEFLATE, LZMA or Zstandard data.
    - ``OSError``, in words that blame neither the zip nor the disk (#372). Corrupt BZIP2 data
      raises it, and a disk fault or a full disk can, also on another file used in the block.

    Every other error passes through unchanged. One matters: ``NotImplementedError``, where the
    zip uses something ``zipfile`` lacks and ``7z`` may support.
    """
    try:
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                if info.header_offset < 0:
                    raise zipfile.BadZipFile("some of its bytes are missing or wrong")
                if info.flag_bits & ZIP_ENCRYPTED_FLAG:
                    raise CommandError(f"Archive is encrypted: {archive} ({info.filename})")
            yield zf
    except zipfile.BadZipFile as exc:
        raise CommandError(f"Archive is not a valid zip: {archive} ({exc})") from exc
    except (zlib.error, lzma.LZMAError, ZstdError) as exc:
        raise CommandError(f"Archive has corrupt compressed data: {archive} ({exc})") from exc
    except OSError as exc:
        raise CommandError(f"Archive cannot be read or extracted: {archive} ({exc})") from exc
    except UnicodeDecodeError as exc:
        raise CommandError(
            f"Archive holds a file name that cannot be decoded: {archive} ({exc})"
        ) from exc


def extract_zip(
    archive: Path,
    extract_dir: Path,
    *,
    dry_run: bool,
    log: Callable[[str], None],
) -> None:
    """Replace ``extract_dir`` with the contents of a zip archive.

    Whatever the folder held is removed first, so a file from an earlier archive is never
    read as if this one held it (#283). That happens before the archive is opened, so the
    ``7z`` fallback finds nothing of an earlier archive there either. So pass
    only a folder the calling operation owns. A dry run, or a missing archive, leaves the
    folder alone.

    Raises ``CommandError`` for a missing, corrupt or encrypted archive, or one with a file
    name that cannot be decoded, names no file (#399) or leads out of the folder. An archive
    ``zipfile`` can't decompress is extracted with the system ``7z`` binary instead (#314):
    BCAD's 2023 certified export uses DEFLATE64, which ``zipfile`` has never supported, and a
    later export could too.
    """
    if not archive.exists():
        raise CommandError(f"Archive not found: {archive}")
    if not dry_run:
        if extract_dir.exists():
            shutil.rmtree(extract_dir)
        extract_dir.mkdir(parents=True)

    try:
        extract_root = extract_dir.resolve()
        with open_archive(archive) as zf:
            infos = zf.infolist()
            for info in infos:
                normalized = info.filename.replace("\\", "/")
                if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
                    raise CommandError(f"Unsafe zip member path in {archive}: {info.filename}")
                target = (extract_root / normalized).resolve()
                if target != extract_root and extract_root not in target.parents:
                    raise CommandError(f"Unsafe zip member path in {archive}: {info.filename}")
                if target == extract_root and not info.is_dir():
                    # The name leads to the folder itself. For "" or ".", ``zipfile`` raises
                    # ValueError, but only on extracting it.
                    raise CommandError(
                        f"Archive holds a file without a usable name: {archive} ({info.filename!r})"
                    )
            if dry_run:
                log(f"[dry-run] would extract {len(infos)} files into {extract_dir}")
                return
            zf.extractall(extract_dir)
    except NotImplementedError:
        log("zipfile can't decompress this archive (likely DEFLATE64) -- falling back to 7z")
        if dry_run:
            return
        _run_7z("extract", archive, "x", f"-o{extract_dir}", "-y")

    log(f"Extracted into {extract_dir}")


def resolve_timestamped_file(
    extract_dir: Path, filename: str, *, warn_on_missing: bool = True
) -> Path | None:
    """Find the newest on-disk copy of a timestamp-prefixed BCAD export file.

    Real BCAD export filenames carry a "YYYY-MM-DD_HHMMSS_" timestamp prefix
    (e.g. "2025-07-23_002022_APPRAISAL_INFO.TXT") and may sit in a nested
    directory (confirmed: 2025 extracts flat, 2022 nests everything under
    "2022 CERTIFICATION EXPORT/"), so ``filename`` is matched by suffix via a
    recursive search rather than an exact name/path.

    Several copies of the same target file are compared by that timestamp,
    whichever folders they are in: ISO-formatted prefixes sort correctly as
    strings. A copy without one counts as the oldest, and copies that tie are
    compared by path, the last one winning.

    Set ``warn_on_missing=False`` when the caller already turns a ``None``
    result into its own error or warning, to avoid logging the same missing
    file twice.
    """

    def timestamp_then_path(path: Path) -> tuple[str, Path]:
        prefix = EXPORT_TIMESTAMP_RE.match(path.name)
        return (prefix.group() if prefix else "", path)

    matches = sorted(extract_dir.rglob(f"*{filename}"), key=timestamp_then_path, reverse=True)
    if not matches:
        if warn_on_missing:
            logger.warning("Missing expected file: %s", filename)
        return None
    if len(matches) > 1:
        logger.warning(
            "Multiple candidates for %s under %s; using the newest: %s",
            filename,
            extract_dir,
            matches[0].name,
        )
    return matches[0]
