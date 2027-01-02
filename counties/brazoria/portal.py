"""Brazoria Central Appraisal District (BCAD) public download portal.

BCAD publishes its bulk files through a WordPress downloads page whose links point to
pCloud public folders, not directly to zip URLs. This module owns that one
interpretation: it reads the downloads page, resolves the linked pCloud folders through
the public pCloud API, selects the annual certified roll, the current parcel layer and
the annual tax-rate workbook, and downloads/extracts the selected files.

Every Brazoria import and the source check use this module; no other module scrapes
or chooses BCAD files.
"""

from __future__ import annotations

import json
import logging
import lzma
import re
import shutil
import subprocess
import zipfile
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from compression.zstd import ZstdError
from django.core.management.base import CommandError

from counties.common.import_source_digests import PART_SUFFIX, file_digest
from counties.common.import_source_selection import warn_of_newer_version

logger = logging.getLogger("brazoria_cad")

USER_AGENT = "TaxProtest-Django/1.0 (+brazoria_cad loader)"
DOWNLOAD_TIMEOUT = 300  # seconds
SEVEN_ZIP_TIMEOUT = 300  # seconds
YEAR_RE = re.compile(r"(19|20)\d{2}")
#: A year that stands alone in a roll's name, unlike the one in the time "002012" or "201530".
ROLL_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
#: The date of the export in a roll's name, such as "2026-07-23" or "2015-2-3".
EXPORT_DATE_RE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}")
ZIP_RE = re.compile(r"\.zip$", re.IGNORECASE)
#: The prefix BCAD gives an export file's name, "YYYY-MM-DD_HHMMSS_".
EXPORT_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}_")
#: Bit 0 of a zip member's general-purpose flags.
ZIP_ENCRYPTED_FLAG = 0x1

DOWNLOAD_PAGE_URL = "https://brazoriacad.org/public-gis-and-property-data-downloads/"
RATES_HISTORICAL_URL = "https://brazoriacad.org/historical-tax-rates/"
HOME_URL = "https://brazoriacad.org/"
PCLOUD_API = "https://api.pcloud.com"


@dataclass(frozen=True)
class PCloudFile:
    """One file listed in a BCAD public pCloud folder."""

    name: str
    fileid: int
    size: int
    modified: str
    folder_path: str
    pcloud_code: str

    @property
    def identity(self) -> str:
        return f"{self.folder_path}/{self.name}".strip("/")

    @property
    def depth(self) -> int:
        return len([part for part in self.folder_path.split("/") if part])


def _clean_label(text: str) -> str:
    text = re.sub(r"\(opens in a new tab\)", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip().lower()


def _fetch(url: str, *, timeout: int = 30) -> requests.Response:
    response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    response.raise_for_status()
    return response


def fetch_page(url: str) -> str:
    """Fetch a BCAD HTML page, naming it in a CommandError when it cannot be read."""
    try:
        return _fetch(url).text
    except requests.RequestException as exc:
        raise CommandError(f"Failed to fetch BCAD page {url}: {exc}") from exc


def fetch_bytes(url: str, *, timeout: int = 60) -> bytes:
    """Fetch one workbook or other file, naming it in a CommandError on failure."""
    try:
        return _fetch(url, timeout=timeout).content
    except requests.RequestException as exc:
        raise CommandError(f"Failed to fetch BCAD file {url}: {exc}") from exc


def fetch_pcloud_metadata(code: str) -> dict[str, Any]:
    """Fetch the public metadata tree for one BCAD pCloud folder link."""
    try:
        response = _fetch(f"{PCLOUD_API}/showpublink?code={code}")
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise CommandError(f"Failed to read BCAD pCloud folder {code}: {exc}") from exc
    if data.get("result") != 0:
        raise CommandError(
            f"BCAD pCloud folder {code} could not be listed: "
            f"{data.get('error') or data.get('result')}"
        )
    return data.get("metadata") or {}


def _absolute_address(page_url: str, href: str, text: str) -> str:
    """The absolute address of a link that a rule takes, or ``CommandError`` when it has none.

    Such a link is never left out without a word: it can be the newest year's (#667).
    """
    try:
        return urljoin(page_url, href)
    except ValueError as exc:
        raise CommandError(
            f'The address of the link "{text}" at {page_url} cannot be read: {href} ({exc})'
        ) from exc


def download_links(page: str, page_url: str, *words: str) -> dict[str, str]:
    """The pCloud folder links on BCAD's downloads page whose label has one of the ``words``.

    They are keyed by their cleaned label. A malformed one raises ``CommandError``, also when a
    good link has the same label.
    """
    links: dict[str, str] = {}
    for anchor in BeautifulSoup(page, "lxml").find_all("a", href=True):
        href = str(anchor["href"])
        if "u.pcloud.link/publink/show" not in href:
            continue
        text = anchor.get_text(" ", strip=True)
        label = _clean_label(text)
        if any(word in label for word in words):
            links[label] = _absolute_address(page_url, href, text)
    return links


def _link_code(url: str) -> str:
    code = ""
    for part in urlparse(url).query.split("&"):
        if part.startswith("code="):
            code = part.split("=", 1)[1]
            break
    if not code:
        raise CommandError(f"BCAD pCloud link has no code: {url}")
    return code


def _walk_files(metadata: dict[str, Any], code: str, path: str = "") -> Iterator[PCloudFile]:
    name = str(metadata.get("name", ""))
    here = f"{path}/{name}".strip("/")
    if metadata.get("isfolder"):
        for child in metadata.get("contents") or []:
            yield from _walk_files(child, code, here)
        return
    if metadata.get("isfile") or metadata.get("fileid") is not None:
        yield PCloudFile(
            name=name,
            fileid=int(metadata["fileid"]),
            size=int(metadata.get("size") or 0),
            modified=str(metadata.get("modified") or ""),
            folder_path=path,
            pcloud_code=code,
        )


def pcloud_files(
    code: str, *, fetch_metadata: Callable[[str], dict[str, Any]] = fetch_pcloud_metadata
) -> list[PCloudFile]:
    return list(_walk_files(fetch_metadata(code), code))


def _year_from_name(name: str) -> int | None:
    """The tax year of a roll, which BCAD can export in the next calendar year."""
    match = ROLL_YEAR_RE.search(EXPORT_DATE_RE.sub(" ", name)) or ROLL_YEAR_RE.search(name)
    return int(match.group(0)) if match else None


def _is_full_certified_roll_name(name: str) -> bool:
    lower = name.lower()
    if not lower.endswith(".zip"):
        return False
    if "certif" not in lower:
        return False
    if any(token in lower for token in ("mineral", "supp", "prelim", "layout", "csv")):
        return False
    if any(token in lower for token in ("_real", "r_&_mh", "r&mh", "r_mh")):
        return False
    return True


def preferred_certified_rolls(files: list[PCloudFile]) -> list[PCloudFile]:
    """Prefer a full CERTIFIED_ALL/all-property archive when BCAD offers variants."""
    all_property = [file for file in files if "certified_all" in file.name.lower()]
    return all_property or files


def offered_certified_rolls(
    page: str,
    page_url: str,
    *,
    fetch_metadata: Callable[[str], dict[str, Any]] = fetch_pcloud_metadata,
) -> dict[int, list[PCloudFile]]:
    """The full certified-roll archives BCAD lists, by tax year."""
    codes: list[str] = []
    for url in download_links(page, page_url, "certified roll", "historic years").values():
        code = _link_code(url)
        if code not in codes:
            codes.append(code)
    rolls: dict[int, list[PCloudFile]] = {}
    seen: set[int] = set()
    for code in codes:
        for file in pcloud_files(code, fetch_metadata=fetch_metadata):
            if file.fileid in seen or not _is_full_certified_roll_name(file.name):
                continue
            year = _year_from_name(file.name)
            if year is None:
                continue
            seen.add(file.fileid)
            rolls.setdefault(year, []).append(file)
    if not rolls:
        raise CommandError(
            f"No full certified roll .zip found at {page_url}. The portal layout may have changed."
        )
    return rolls


def select_certified_roll(
    offered: dict[int, list[PCloudFile]], year: int | None, *, log: Callable[[str], object]
) -> tuple[PCloudFile, int]:
    offered_years = sorted(offered)
    if year is not None and year not in offered:
        raise CommandError(
            f"BCAD portal has no full certified roll for {year} "
            f"(offered: {', '.join(map(str, offered_years)) or 'none'})."
        )
    chosen_year = max(offered_years) if year is None else year
    files = preferred_certified_rolls(offered[chosen_year])
    if len(files) > 1:
        names = ", ".join(file.identity for file in files)
        raise CommandError(
            f"BCAD lists more than one full certified roll for {chosen_year}: {names}"
        )
    wanted = "Latest" if year is None else "Requested"
    log(f"{wanted} certified roll: {files[0].identity} (year={chosen_year})")
    return files[0], chosen_year


def offered_parcel_layer(
    page: str,
    page_url: str,
    *,
    fetch_metadata: Callable[[str], dict[str, Any]] = fetch_pcloud_metadata,
) -> PCloudFile:
    """The current owner-joined parcel layer zip BCAD lists."""
    parcel_links = list(download_links(page, page_url, "parcels").values())
    if not parcel_links:
        raise CommandError(f"No parcel layer link found at {page_url}.")
    owner_candidates: list[PCloudFile] = []
    fallback_candidates: list[PCloudFile] = []
    seen: set[int] = set()
    for url in parcel_links:
        code = _link_code(url)
        for file in pcloud_files(code, fetch_metadata=fetch_metadata):
            if file.fileid in seen:
                continue
            if "old files" in file.folder_path.lower():
                continue
            name = file.name.lower()
            if name == "parcels_w_owner.zip":
                seen.add(file.fileid)
                owner_candidates.append(file)
            elif name == "parcels.zip":
                seen.add(file.fileid)
                fallback_candidates.append(file)
    candidates = owner_candidates or fallback_candidates
    if not candidates:
        raise CommandError(f"No parcel layer .zip found at {page_url}.")
    candidates.sort(key=lambda file: (file.depth, file.identity))
    if len(candidates) > 1 and candidates[0].depth == candidates[1].depth:
        names = ", ".join(file.identity for file in candidates)
        raise CommandError(f"BCAD lists more than one current parcel layer: {names}")
    return candidates[0]


def fetch_pcloud_download_url(file: PCloudFile) -> str:
    url = f"{PCLOUD_API}/getpublinkdownload?code={file.pcloud_code}&fileid={file.fileid}"
    try:
        data = _fetch(url).json()
    except (requests.RequestException, ValueError) as exc:
        raise CommandError(f"Failed to get download URL for {file.identity}: {exc}") from exc
    if data.get("result") != 0 or not data.get("path"):
        reason = data.get("error") or data.get("result")
        raise CommandError(f"Could not get download URL for {file.identity}: {reason}")
    host = (data.get("hosts") or ["def2.pcloud.com"])[0]
    return f"https://{host}{data['path']}?dwltag={data['dwltag']}"


def rate_workbook_links(page: str, page_url: str) -> tuple[dict[int, list[str]], list[str]]:
    """The annual tax-rate spreadsheet links on one BCAD page by year, and what is malformed."""
    links: dict[int, list[str]] = {}
    malformed: list[str] = []
    for anchor in BeautifulSoup(page, "lxml").find_all("a", href=True):
        href = str(anchor["href"]).strip()  # As a browser does (#772).
        lower = href.lower()
        if not lower.endswith((".xlsx", ".xls")):
            continue
        text = anchor.get_text(" ", strip=True)
        file_name = unquote(href.rsplit("/", 1)[-1])
        match = YEAR_RE.search(text) or YEAR_RE.search(file_name)
        if not match:
            continue
        year = int(match.group(0))
        try:
            address = _absolute_address(page_url, href, text)
        except CommandError as exc:
            malformed.append(str(exc))
            continue
        links.setdefault(year, [])
        if address not in links[year]:
            links[year].append(address)
    return links, list(dict.fromkeys(malformed))


def _current_rates_urls(page: str, page_url: str) -> tuple[list[str], list[str]]:
    """The pages with the current rates that this page's menu links to, and what is malformed."""
    urls: list[str] = []
    malformed: list[str] = []
    for anchor in BeautifulSoup(page, "lxml").find_all("a", href=True):
        href = str(anchor["href"]).strip()  # As a browser does (#739).
        text = anchor.get_text(" ", strip=True)
        # Only a matching address is parsed: another one on the page can be malformed. A matching
        # one that is malformed is named, because it can be the page with the newest rates.
        if not href.startswith(("http", "/")) or not (
            "tax rate" in text.lower() or "tax-rates" in href.lower()
        ):
            continue
        problem = ""
        try:
            address = _absolute_address(page_url, href, text)
            path = urlparse(address).path
        except CommandError as exc:
            # A malformed address has no parts, so it is judged as it is written.
            address, path, problem = href, re.split(r"[?#]", href)[0], str(exc)
        if path.lower().endswith((".pdf", ".xls", ".xlsx")) or "historical" in address:
            continue
        if problem:
            malformed.append(problem)
        elif address not in urls:
            urls.append(address)
    return urls, list(dict.fromkeys(malformed))


def offered_rate_workbooks(
    *, fetch_page_text: Callable[[str], str] = fetch_page
) -> tuple[dict[int, list[str]], list[str]]:
    """BCAD's tax-rate workbooks by year, and why this list can lack some of them.

    They are on the historical page and on the current one, whose address changes. The menu of the
    home page links to the current one, and so does the menu of the historical page.
    """
    workbooks: dict[int, list[str]] = {}
    gaps: list[str] = []

    def read(url: str) -> str:
        """The page, after adding its workbooks or its gap. It is empty when it failed."""
        try:
            page = fetch_page_text(url)
        except CommandError as exc:
            gaps.append(str(exc))
            return ""
        links, malformed = rate_workbook_links(page, url)
        gaps.extend(malformed)
        if not links and not malformed:
            gaps.append(f"BCAD page {url} lists no tax-rate spreadsheet with a year")
        for year, addresses in links.items():
            bucket = workbooks.setdefault(year, [])
            bucket.extend(address for address in addresses if address not in bucket)
        return page

    historical = read(RATES_HISTORICAL_URL)
    current: list[str] = []
    malformed: list[str] = []
    home_failure = []
    try:
        current, malformed = _current_rates_urls(fetch_page_text(HOME_URL), HOME_URL)
    except CommandError as exc:
        home_failure = [str(exc)]
    if not current:
        current, others = _current_rates_urls(historical, RATES_HISTORICAL_URL)
        malformed += others
    if not current:
        gaps += home_failure
        if not malformed:
            gaps.append("no page that was read links to the current tax rates")
    gaps += malformed
    for url in current:
        read(url)
    if not workbooks:
        raise CommandError("No BCAD tax-rate spreadsheets could be read: " + "; ".join(gaps))
    return workbooks, gaps


def incomplete_rate_workbooks(gaps: Sequence[str]) -> str:
    """The sentence for the ``gaps`` of ``offered_rate_workbooks``."""
    return f"BCAD's list of tax-rate workbooks is not complete: {'; '.join(gaps)}"


class RatesNotShown(CommandError):
    """BCAD's rate pages were read without a gap, and they list no workbook for the year asked for.

    A page or workbook that could not be fetched or read raises a plain ``CommandError``.
    """


def select_rate_workbook(
    workbooks: dict[int, list[str]], year: int | None, gaps: Sequence[str] = ()
) -> tuple[str, int]:
    """The workbook of ``year``, or of the newest one, which is known only without ``gaps``.

    Raises ``RatesNotShown`` for a year without a workbook, but a plain ``CommandError`` when there
    are ``gaps``, because the workbook can then be missing from the list alone.
    """
    offered_years = sorted(workbooks)
    found = f"(found: {', '.join(map(str, offered_years))}). {incomplete_rate_workbooks(gaps)}."
    if year is None and gaps:
        raise CommandError(
            f"The newest BCAD tax-rate workbook is not known {found} Pass --year YYYY, and --url "
            "too for a year that was not found."
        )
    if gaps and year not in workbooks:
        raise CommandError(
            f"No BCAD tax-rate workbook for {year} was found {found} Pass --year {year} and "
            "--url to name the workbook."
        )
    if year is None:
        if not offered_years:
            raise CommandError("BCAD lists no tax-rate workbook.")
        year = max(offered_years)
    if year not in workbooks:
        raise RatesNotShown(
            f"BCAD has no tax-rate workbook for {year} "
            f"(offered: {', '.join(map(str, offered_years)) or 'none'})."
        )
    addresses = workbooks[year]
    xlsx = [address for address in addresses if address.lower().endswith(".xlsx")]
    chosen = xlsx or addresses
    if len(chosen) > 1:
        raise CommandError(
            f"BCAD lists more than one tax-rate workbook for {year}: {', '.join(chosen)}"
        )
    return chosen[0], year


def certified_archive_name(year: int) -> str:
    return f"brazoria_certified_{year}.zip"


def parcel_archive_name() -> str:
    return "brazoria_parcels_w_owner.zip"


def tax_rate_workbook_name(year: int) -> str:
    return f"brazoria_tax_rates_{year}.xlsx"


def select_offline_source_year(
    requested_year: int | None,
    download_dir: Path,
    extract_root: Path,
) -> int | None:
    if requested_year is not None:
        archive = download_dir / f"brazoria_certified_{requested_year}.zip"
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
        for archive in download_dir.glob("brazoria_certified_*.zip"):
            label = archive.stem.removeprefix("brazoria_certified_")
            if label.isdigit():
                years.add(int(label))
    return max(years) if years else None


@dataclass(frozen=True)
class ChosenArchive:
    path: Path
    url: str
    warning: str | None


def _provenance_path(archive: Path) -> Path:
    return archive.with_name(archive.name + ".source.json")


def write_archive_provenance(archive: Path, file: PCloudFile) -> None:
    """Store beside a downloaded archive which of BCAD's files it is."""
    data = {
        "identity": file.identity,
        "modified": file.modified,
        "size": file.size,
        "fileid": file.fileid,
        "sha256": file_digest(archive),
    }
    _provenance_path(archive).write_text(json.dumps(data, sort_keys=True), encoding="utf-8")


def _provenance(archive: Path) -> dict[str, Any] | None:
    """What is stored beside ``archive``, or None unless it was stored for these very bytes.

    Another zip can take the place of a downloaded one, so a digest that is missing or differs says
    that nothing is known about where this zip came from.
    """
    try:
        data = json.loads(_provenance_path(archive).read_text(encoding="utf-8"))
        return data if data["sha256"] == file_digest(archive) else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def read_archive_provenance(archive: Path) -> tuple[str, str, int]:
    """Read cached pCloud provenance beside an archive as (identity, modified, size)."""
    data = _provenance(archive) or {}
    return (
        str(data.get("identity") or archive.name),
        str(data.get("modified") or ""),
        int(data.get("size") or 0),
    )


def fetch_pcloud_file(
    file: PCloudFile,
    destination: Path,
    *,
    force: bool,
    dry_run: bool,
    log: Callable[[str], None],
    replace_other: bool = False,
) -> ChosenArchive:
    """Use the archive on disk or download ``file``, which BCAD offers now.

    An archive on disk that is not ``file`` is used, with a warning, unless ``force`` or
    ``replace_other`` replaces it. ``replace_other`` also replaces one of unknown provenance, and
    ``force`` one that is ``file``. ``dry_run`` never downloads, whatever the others say.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and destination.stat().st_size > 0:
        offered = _is_offered_file(destination, file, size_is_enough=not replace_other)
        if dry_run or not (force or (replace_other and not offered)):
            log(f"Archive already on disk: {destination}")
            if not offered:
                _warn_of_offered_file(destination, file)
            url = fetch_pcloud_download_url(file) if offered else ""
            return ChosenArchive(destination, url, warn_of_newer_version(destination))
    if dry_run:
        log(f"[dry-run] would download {file.identity} -> {destination}")
        return ChosenArchive(destination, "", None)
    url = fetch_pcloud_download_url(file)
    download_archive(file, url, destination, log=log)
    write_archive_provenance(destination, file)
    return ChosenArchive(destination, url, warn_of_newer_version(destination))


def _is_offered_file(archive: Path, file: PCloudFile, *, size_is_enough: bool) -> bool:
    """Say whether the archive on disk is ``file``.

    ``size_is_enough`` lets the size alone decide for an archive of unknown provenance, such as one
    that an operator put there.
    """
    # The size on disk and not the stored one, because a download can hold something else.
    if archive.stat().st_size != file.size:
        return False
    kept = _provenance(archive)
    if kept is None:
        return size_is_enough
    return (kept.get("fileid"), kept.get("modified")) == (file.fileid, file.modified)


def _warn_of_offered_file(archive: Path, file: PCloudFile) -> None:
    logger.warning(
        "Using %s from disk (%s bytes), not the file BCAD offers now: %s (%s bytes, modified %s). "
        "To load BCAD's file, run this again without --dry-run or --skip-extract, adding --force.",
        archive.name,
        f"{archive.stat().st_size:,}",
        file.identity,
        f"{file.size:,}",
        file.modified or "unknown",
    )


def download_archive(
    file: PCloudFile, url: str, destination: Path, *, log: Callable[[str], None]
) -> None:
    """Stream-download ``file`` to ``destination``.

    Messages name the file and never ``url``, which is a pCloud address that expires.
    """
    log(f"Downloading {file.identity} -> {destination}")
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
            answer = exc.response
            reason = type(exc).__name__ if answer is None else f"HTTP {answer.status_code}"
            # Not chained: the text of ``exc`` holds the address.
            raise CommandError(f"Failed to download {file.identity}: {reason}") from None
        raise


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
    Brazos's 2023 certified export uses DEFLATE64, which ``zipfile`` has never supported, and one
    of Brazoria's could too.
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
    directory (of Brazos's exports, 2025 extracts flat and 2022 nests everything
    under "2022 CERTIFICATION EXPORT/"), so ``filename`` is matched by suffix via a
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
