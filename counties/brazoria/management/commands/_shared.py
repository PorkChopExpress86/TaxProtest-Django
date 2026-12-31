"""Shared CLI argument and disposition reporting for Brazoria commands."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from counties.common.import_disposition import ImportDispositionKind


def add_keep_extracted_argument(parser) -> None:
    parser.add_argument(
        "--keep-extracted",
        action="store_true",
        help="Accepted for compatibility; has no effect (a successful apply keeps its sources).",
    )


def warn_keep_extracted(command: BaseCommand, options: dict[str, Any]) -> None:
    if options.get("keep_extracted"):
        command.stderr.write(
            command.style.WARNING(
                "--keep-extracted has no effect: a successful apply always keeps its "
                "extracted sources, and source retention decides when they are removed."
            )
        )


def report_preview_or_held(command: BaseCommand, disposition, preview_message: str) -> bool:
    """Report a preview or a held import, and say whether it was one of them.

    The homes that are ready are printed for a published import too, before the caller's own text.
    """
    if disposition.kind is ImportDispositionKind.PREVIEWED:
        command.stdout.write(command.style.SUCCESS(preview_message))
        return True
    if disposition.ready_homes:
        command.stdout.write(disposition.ready_homes)
    if disposition.kind is ImportDispositionKind.HELD:
        command.stdout.write(command.style.WARNING(disposition.notice))
        return True
    return False
