"""Tie extracted Brazos inputs to the archive they came from, without publishing data.

The CAD and GIS stage adapters own their inspections; this module owns only the shared
step that records each selected file as an import source and checks it against the
retained archive it came from (``retain_sources``), and the cheaper check behind
``--skip-extract`` in the imports that do not use it (``came_from_archive``).
"""

import hashlib
import zlib
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from django.core.management.base import CommandError

from counties.brazos.stage_contract import StagePreparation
from counties.common.import_audit import record_sources
from counties.common.models import ImportOperation


def retain_sources(
    operation: ImportOperation, preparation: StagePreparation, paths: list[Path]
) -> None:
    payload = preparation.payload
    archive = payload.archive
    if archive and archive.is_file():
        paths = [archive, *paths]
    record_sources(
        operation,
        paths,
        stage=preparation.name,
        source_year=preparation.source_year,
        target_year=preparation.target_year,
        source_url=payload.source_url or None,
    )
    if not archive or not archive.is_file():
        return
    try:
        with ZipFile(archive) as zipped:
            if zipped.testzip():
                raise CommandError(f"Invalid archive integrity: {archive.name}")
            for path in paths:
                if path == archive:
                    continue
                # CAD names may carry a timestamp prefix; consume the exact selected basename.
                names = [
                    name
                    for name in zipped.namelist()
                    if Path(name.replace("\\", "/")).name == path.name
                ]
                if len(names) != 1:
                    raise CommandError(
                        f"Cannot attribute selected input {path.name} to retained archive."
                    )
                digest = hashlib.sha256()
                with zipped.open(names[0]) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                expected = next(
                    source["sha256"]
                    for source in operation.evidence["sources"]
                    if source["path"] == str(path)
                )
                if digest.hexdigest() != expected:
                    raise CommandError(f"Selected input {path.name} differs from retained archive.")
    except BadZipFile as exc:
        raise CommandError(f"Invalid source archive: {archive.name}") from exc


def came_from_archive(path: Path, archive: Path) -> bool:
    """Say whether ``archive`` holds a file with the size and CRC-32 of ``path``.

    Only the archive's directory is read. ``retain_sources`` decompresses, which fails on a
    DEFLATE64 archive such as BCAD's 2023 export. Names are not compared, because a file
    placed by hand may have lost its timestamp prefix. An archive that cannot be read holds
    nothing.
    """
    try:
        with ZipFile(archive) as zipped:
            members = {
                (info.file_size, info.CRC) for info in zipped.infolist() if not info.is_dir()
            }
    except (BadZipFile, NotImplementedError, OSError, ValueError):
        # ValueError covers a member name that cannot be decoded.
        return False
    size = checksum = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            checksum = zlib.crc32(chunk, checksum)
    return (size, checksum) in members
