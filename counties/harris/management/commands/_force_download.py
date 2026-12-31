"""The option that downloads HCAD's files again.

The leading underscore keeps this from being a command.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import CommandError, CommandParser

from counties.harris.etl_pipeline import HarrisAcquisitionMode


def add_force_download_argument(parser: CommandParser) -> None:
    parser.add_argument(
        "--force-download",
        action="store_true",
        help=(
            "Download each file again, also one on the disk with the size and date of HCAD's. "
            "Without it, such a file is kept."
        ),
    )


def refuse_force_without_download(options: dict[str, Any]) -> None:
    if options["skip_download"] and options["force_download"]:
        raise CommandError(
            "--force-download cannot be combined with --skip-download, which downloads nothing."
        )


def acquisition_mode(options: dict[str, Any]) -> HarrisAcquisitionMode:
    """The mode that ``--skip-download`` and ``--force-download`` ask for."""
    refuse_force_without_download(options)
    if options["skip_download"]:
        return HarrisAcquisitionMode.REUSE_DOWNLOADED
    if options["force_download"]:
        return HarrisAcquisitionMode.FETCH_FRESH
    return HarrisAcquisitionMode.FETCH
