"""BCAD's site: its pages, and helpers to download, extract and find its files.

load_brazos_cad, load_brazos_gis, and import_brazos_assessment_history each
stream-download one certified-export archive and extract it as a zip. This
module is the one place that does both, so a fix to the download or extract
logic (a timeout adjustment, a new failure mode) lands once instead of being
re-applied to three near-identical copies.

``open_archive`` turns the errors its docstring lists into messages that name the zip. The
extraction here and the check of the selected files in ``source_validation`` both
open a zip through it (#326).

``offered_files`` requests BCAD's certified-data page (``CERTIFIED_PAGE``) or its GIS
page (``GIS_PAGE``) for every import of their files, and returns each year's addresses.
An import decides itself what several addresses for one year of a certified export mean.
``gis_archive_link`` refuses them for the GIS archive of the year that is taken.

``choose_archive`` decides for the certified and the GIS import which zip of a year is used, the
one on disk or a download. ``select_offline_source_year`` finds the year when no page is read.

Both link rules are here too: ``certified_export_links`` says which links of the
certified-data page are certified exports, and ``gis_archive_links`` which links of the GIS
page are certified parcel layers. They read the text of a page, because the BCAD source
check makes its own, shorter requests and shares only the rules.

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
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Generic, TypeVar
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from compression.zstd import ZstdError
from django.core.management.base import CommandError

from counties.common.import_source_digests import PART_SUFFIX
from counties.common.import_source_selection import warn_of_newer_version

logger = logging.getLogger("brazos_cad")

BCAD_RATES_URL = "https://brazoscad.org/tax-information/adopted-tax-rates/"
NO_UNIT_ROWS = "No jurisdiction rows parsed; the page layout may have changed."
# "G1 – Brazos County" -> code="G1", name="Brazos County"
JURISDICTION_RE = re.compile(r"^(?P<code>\S+)\s*–\s*(?P<name>.+)$")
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
#: BCAD's GIS page: a certified parcel layer for each tax year, beside a monthly layer and map
#: books (see ``gis_archive_links``).
GIS_PORTAL_URL = "https://brazoscad.org/tax-information/gis/"
# Matches "2025 Certified Shapefiles Download" but not "Brazos County Monthly
# Shapefiles Download" or "Brazos County Map Book Download" -- both real
# links on the same page that aren't parcel-boundary data for a specific year.
CERTIFIED_LINK_RE = re.compile(r"certified\s+shapefiles", re.IGNORECASE)


def _decoded_file_name(href: str) -> str:
    # Decoded, because "%202026" would read as the year 2020.
    return unquote(href.rsplit("/", 1)[-1])


def _link_year(text: str, file_name: str) -> int | None:
    """The tax year of a link: the one in its text, else in its decoded file name.

    The upload folder says nothing: ``/2023/08/`` holds the exports of 2016 to 2023.
    """
    match = YEAR_RE.search(text) or YEAR_RE.search(file_name)
    return int(match.group(0)) if match else None


def _absolute_address(page_url: str, href: str, text: str) -> str:
    """The absolute address of a link that a rule takes, or ``CommandError`` when it has none.

    Such a link is never left out: it can be the newest year's, and an import would then take an
    older one without a word (#587).
    """
    try:
        return urljoin(page_url, href)
    except ValueError as exc:
        raise CommandError(
            f'The address of the link "{text}" at {page_url} cannot be read: {href} ({exc})'
        ) from exc


def certified_export_links(page: str, page_url: str) -> dict[int | None, list[str]]:
    """The certified exports BCAD's certified-data page lists: the addresses for each tax year.

    The page also lists zips that are not exports, such as the layout of the 2026 files (#325).
    A ``.zip`` link is a certified export when its text or file name contains "certif" and
    neither contains "layout", in any case. The part-word is on purpose: BCAD's file names also
    say "CERTIFICATION" and, for 2019, "CERTIFED".

    A link without a year (``_link_year``) is listed under ``None``. Addresses are absolute and in
    page order, each listed once. A year with several is for the caller to refuse, never to choose
    from.

    Raises ``CommandError`` when the page lists no certified export, or one whose address cannot
    be parsed.
    """
    exports: dict[int | None, list[str]] = {}
    for anchor in BeautifulSoup(page, "lxml").find_all("a", href=True):
        # str(): bs4 types an attribute value as possibly a list (the
        # multi-valued-attribute case, e.g. `class`), which href never is.
        href = str(anchor["href"]).strip()  # As a browser does (#795).
        if not ZIP_RE.search(href):
            continue
        text = anchor.get_text(" ", strip=True)
        file_name = _decoded_file_name(href)
        label = f"{text} {file_name}".lower()
        if "certif" not in label or "layout" in label:
            continue
        addresses = exports.setdefault(_link_year(text, file_name), [])
        address = _absolute_address(page_url, href, text)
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


def gis_archive_links(page: str, page_url: str) -> dict[int, list[str]]:
    """The certified parcel layers BCAD's GIS page lists: the addresses for each tax year.

    A link without a year (``_link_year``) is not one. Addresses are absolute and in page order,
    each listed once. ``gis_archive_link`` refuses a year with several.

    Raises ``CommandError`` when the page lists none, or one whose address cannot be parsed.
    """
    archives: dict[int, list[str]] = {}
    for anchor in BeautifulSoup(page, "lxml").find_all("a", href=True):
        href = str(anchor["href"]).strip()  # As a browser does (#795).
        text = anchor.get_text(" ", strip=True)
        if not ZIP_RE.search(href) or not CERTIFIED_LINK_RE.search(text):
            continue
        year = _link_year(text, _decoded_file_name(href))
        if year is None:
            continue
        addresses = archives.setdefault(year, [])
        address = _absolute_address(page_url, href, text)
        if address not in addresses:
            addresses.append(address)
    if not archives:
        raise CommandError(
            f"No 'Certified Shapefiles Download' .zip link found at {page_url}. "
            "The portal layout may have changed."
        )
    return archives


def gis_archive_link(archives: dict[int, list[str]], year: int) -> str:
    """The address of the one GIS archive that ``gis_archive_links`` found for ``year``.

    Raises ``CommandError`` when the year has none, or several: no import chooses between them
    (#536).
    """
    addresses = archives.get(year, [])
    if not addresses:
        raise CommandError(
            f"BCAD lists no GIS archive for {year} "
            f"(offered: {', '.join(map(str, sorted(archives)))})."
        )
    if len(addresses) > 1:
        raise CommandError(
            f"BCAD lists more than one GIS archive for {year}: {' and '.join(addresses)}"
        )
    return addresses[0]


_Year = TypeVar("_Year")


@dataclass(frozen=True)
class PortalPage(Generic[_Year]):
    """A page of BCAD's site that lists files for tax years."""

    url: str
    #: What messages call the page.
    name: str
    #: The addresses for each year in the text of a page, given the page's own address too.
    links: Callable[[str, str], dict[_Year, list[str]]]
    #: What the name of a retained archive starts with, before its year.
    archive_prefix: str

    def archive_name(self, year: int) -> str:
        return f"{self.archive_prefix}{year}.zip"


CERTIFIED_PAGE = PortalPage(
    BCAD_PORTAL_URL, "BCAD portal", certified_export_links, "bcad_certified_"
)
GIS_PAGE = PortalPage(GIS_PORTAL_URL, "BCAD GIS portal", gis_archive_links, "bcad_gis_")


class RatesNotShown(CommandError):
    """BCAD's tax-rate page was read, and it shows the rates of another year than the one asked for.

    A page that could not be fetched or read raises a plain ``CommandError``.
    """


@dataclass(frozen=True)
class AdoptedRates:
    """What the rows of BCAD's tax-rate page say."""

    #: Code, name and rate of each row with a rate above 0, in the order of the page. The last row
    #: of a unit counts.
    rates: list[tuple[str, str, Decimal]]
    #: Names by code of the units with a row that publishes 0. A unit that is not also in ``rates``
    #: has not adopted a rate yet.
    at_zero: dict[str, str]
    #: The first text of each row that could not be read.
    unread: list[str]


@dataclass(frozen=True)
class AdoptedRatesPage:
    """BCAD's tax-rate page: its heading, and its rows, which ``read`` interprets."""

    heading: str
    #: The first year in the heading.
    year: int | None
    rows: list[list[str]]

    def read(self) -> AdoptedRates:
        """Read the rows. A rate out of range is an error."""
        rates: list[tuple[str, str, Decimal]] = []
        at_zero: dict[str, str] = {}
        unread: list[str] = []
        for cells in self.rows:
            text = next(filter(None, cells), "")
            match = JURISDICTION_RE.match(cells[0]) if len(cells) >= 4 else None
            if not match:
                if text:
                    unread.append(text)
                continue
            # BCAD publishes dollars per $100 of value, such as "$0.419700", and rates are stored
            # as fractions: 0.004197.
            try:
                rate = Decimal(cells[3].lstrip("$").strip()) / 100
            except InvalidOperation:
                unread.append(text)
                continue
            code, name = match["code"].strip(), match["name"].strip()
            if not rate.is_finite() or not 0 <= rate < 1:
                raise CommandError(f"Out-of-range tax rate {cells[3]!r} for {code}")
            if rate:
                rates.append((code, name, rate))
            else:
                at_zero[code] = name
        return AdoptedRates(rates, at_zero, unread)


def adopted_rates_page(page: str, page_url: str) -> AdoptedRatesPage:
    """The table of BCAD's tax-rate ``page``: a heading, the column names, and a row per unit."""
    tables = BeautifulSoup(page, "lxml").find_all("table")
    if not tables:
        raise CommandError(f"No <table> found at {page_url}. The page layout may have changed.")
    rows = tables[0].find_all("tr")
    if len(rows) < 3:
        raise CommandError(
            f"Expected a heading row + header row + data rows at {page_url}, "
            f"found only {len(rows)} <tr> elements."
        )
    heading = rows[0].get_text(strip=True)
    year = YEAR_RE.search(heading)
    return AdoptedRatesPage(
        heading=heading,
        year=int(year.group(0)) if year else None,
        rows=[
            [cell.get_text(strip=True) for cell in row.find_all(["th", "td"])] for row in rows[2:]
        ],
    )


def quoted(texts: Iterable[str]) -> str:
    """The texts for a message, each in quotes."""
    return ", ".join(f"'{text}'" for text in texts)


def certified_archive_name(year: int) -> str:
    """File name a certified year's archive is retained under."""
    return CERTIFIED_PAGE.archive_name(year)


def gis_archive_name(year: int) -> str:
    """File name the archive of a year's certified parcel layer is retained under."""
    return GIS_PAGE.archive_name(year)


def offered_files(
    page: PortalPage[_Year], *, log: Callable[[str], object]
) -> dict[_Year, list[str]]:
    """Request ``page`` for an import and return the addresses it lists for each year.

    Raises ``CommandError`` when the request fails, and for a page that ``page.links`` refuses.
    """
    log(f"Scraping {page.name}: {page.url}")
    try:
        response = requests.get(page.url, headers={"User-Agent": USER_AGENT}, timeout=30)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise CommandError(f"Failed to fetch {page.name}: {exc}") from exc
    return page.links(response.text, page.url)


def select_offline_source_year(
    page: PortalPage[_Year],
    requested_year: int | None,
    download_dir: Path,
    extract_root: Path,
) -> int | None:
    """Prefer a retained requested source of ``page``; otherwise expose the newest on disk."""
    if requested_year is not None:
        archive = download_dir / page.archive_name(requested_year)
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
        for archive in download_dir.glob(f"{page.archive_prefix}*.zip"):
            label = archive.stem.removeprefix(page.archive_prefix)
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


@dataclass(frozen=True)
class ChosenArchive:
    """The zip that an import uses for a year."""

    #: Where the zip is. Nothing is there after a dry run without one, or when one that was not to
    #: be downloaded is not on disk.
    path: Path
    #: The address the zip came from, or ``""`` when it is not known to be BCAD's file.
    url: str
    #: The stored warning of a newer version or of a rejected candidate, for the caller to print.
    warning: str | None


def choose_archive(
    page: PortalPage[_Year],
    year: int,
    download_dir: Path,
    *,
    url: str | None,
    force: bool,
    dry_run: bool,
    log: Callable[[str], None],
) -> ChosenArchive:
    """Choose the zip of ``year`` for an import of ``page``'s files, downloading it if need be.

    ``url`` is the address that the page lists, for ``download_archive``. ``None`` means that
    nothing may be requested, and then a zip that is not on disk is for the caller to refuse.

    A zip is checked for a newer version after a forced download too, because BCAD can deliver the
    bytes that a rejected candidate held.

    Requires an active ``county_writer(operation)`` reservation, as ``warn_of_newer_version`` does.
    """
    path = download_dir / page.archive_name(year)
    source_url = ""
    if url is not None:
        source_url = download_archive(url, path, force=force, dry_run=dry_run, log=log)
    return ChosenArchive(path, source_url, warn_of_newer_version(path))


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

    An encrypted member is refused on opening the zip, and so is one that does not start before the
    zip's directory (#738) or has a negative position, which ``zipfile`` works out when bytes are
    missing there. These errors are translated on opening the zip or in the ``with`` block:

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
                if not 0 <= info.header_offset < zf.start_dir:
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
