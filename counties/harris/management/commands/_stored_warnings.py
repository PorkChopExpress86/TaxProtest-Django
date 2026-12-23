"""Print the warnings an import stored. The leading underscore keeps this from being a command."""

from __future__ import annotations

from collections.abc import Collection
from uuid import UUID

from django.core.management.base import BaseCommand

from counties.common.models import ImportOperation


def write_stored_warnings(
    command: BaseCommand, operation_id: UUID | str, *, printed_errors: Collection[str]
) -> None:
    """Write the finished operation's stored warnings, or nothing when it has none.

    They are read from the operation because ``HarrisImportResult.warnings`` was built before
    the history check could add one. A best-effort import stores the same text as a warning and as
    an error; the command prints ``printed_errors`` itself.
    """
    operation = ImportOperation.objects.get(pk=operation_id)
    warnings = [text for text in operation.warnings if text not in printed_errors]
    if not warnings:
        return
    command.stdout.write("")
    command.stdout.write(command.style.WARNING("Warnings:"))
    for text in warnings:
        command.stdout.write(command.style.WARNING(f"  - {text}"))
