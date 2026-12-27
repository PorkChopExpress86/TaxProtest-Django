"""Celery tasks for Brazos County."""

from __future__ import annotations

from typing import Any

from celery import shared_task


@shared_task
def check_bcad_sources() -> dict[str, Any]:
    """Warn the operator when BCAD offers other Brazos files than the published ones."""
    from .source_check import run_source_check

    operation = run_source_check(origin="celery")
    return {
        "operation_id": str(operation.pk),
        "status": operation.status.value,
        "warnings": operation.warnings,
    }
