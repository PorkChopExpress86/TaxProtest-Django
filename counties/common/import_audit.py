"""Audit/ownership primitives; county callers select and interpret their sources."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from counties.common.candidate_transitions import block_unfinished
from counties.common.county_registry import registration_for
from counties.common.import_logging import import_warnings
from counties.common.import_source_digests import digest_once, file_digest, is_source_file
from counties.common.import_source_selection import storable
from counties.common.import_states import CandidateState, OperationStatus
from counties.common.import_writers import (
    DEAD_OPERATION_ERROR,
    county_writer,
    ensure_writer_free,
    fail_operation,
    fenced_write,
    operation_alive,
    operation_is_alive,
)
from counties.common.map_layers import copied_once
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation


def record_sources(operation: ImportOperation, paths: list[Path], **identity) -> None:
    sources = operation.evidence.setdefault("sources", [])
    for path in paths:
        if not is_source_file(path):
            continue
        sources.append({"path": str(path), "sha256": file_digest(path), **identity})


def record_history_check(operation: ImportOperation, check: Callable[[], str | None]) -> str | None:
    """Store what ``check`` says about the assessment history as a warning, and return it.

    The rows it reads are already committed, so a check that fails never fails the
    operation: the failure is the warning. Its own transaction keeps a failed query from
    spoiling one around it.
    """
    try:
        with transaction.atomic():
            warning = check()
    except Exception as exc:
        warning = f"The assessment history check failed: {exc}"
    if warning:
        operation.warnings.append(warning)
    return warning


def interruption_behind(exc: BaseException) -> BaseException | None:
    """Find the interruption that ``exc`` is, or that a failed cleanup replaced with ``exc``.

    An interruption is an exception that is not an ``Exception``, such as Ctrl-C or the end of a
    stopped worker's task. ``None`` for an ordinary failure, also one of a closing generator.
    """
    if not isinstance(exc, Exception):
        return exc
    behind = exc.__context__
    while behind is not None and isinstance(behind, (Exception, GeneratorExit)):
        behind = behind.__context__
    return behind


def failure_text(exc: BaseException) -> str:
    """The text that the audit stores for ``exc``."""
    interruption = interruption_behind(exc)
    return str(exc) if interruption is None else f"Interrupted ({type(interruption).__name__})"


@contextmanager
def _raising_interruptions() -> Iterator[None]:
    """Raise an interruption again where cleaning up after it, or recording it, failed."""
    try:
        yield
    except Exception as exc:
        interruption = interruption_behind(exc)
        if interruption is None:
            raise
        raise interruption from exc


def _save_ending(operation: ImportOperation, logged: list[str]) -> None:
    """Save how ``operation`` ended, with what PostgreSQL cannot store in its texts escaped.

    A failed one keeps the errors that are already stored, before its own: another session can
    have recovered its county writer, or reconciled it, meanwhile.
    """
    warnings = [storable(text) for text in [*operation.warnings, *logged]]
    operation.warnings = list(dict.fromkeys(warnings))
    errors = [storable(text) for text in operation.errors]
    if operation.status == OperationStatus.FAILED:
        stored = ImportOperation.objects.values_list("errors", flat=True).get(pk=operation.pk)
        # Preparation can have saved the operation's own errors already.
        errors = [*stored, *(text for text in errors if text not in stored)]
    operation.errors = errors
    failure = operation.evidence.get("post_publication_failure")
    if failure is not None:
        operation.evidence["post_publication_failure"] = storable(failure)
    operation.finished_at = timezone.now()
    operation.save()


def _end_interrupted(operation: ImportOperation, text: str, logged: list[str]) -> None:
    """Save how an interrupted operation ended, as its stored status says.

    The status in memory can come from a transaction that was rolled back. When the stored one
    cannot be read, nothing is saved, and the entry stays like that of a killed worker.
    """
    evidence, errors = operation.evidence, operation.errors
    operation.refresh_from_db(
        fields=["status", "publication_before", "publication_after", "evidence", "errors"]
    )
    # The interruption can arrive as a publication commits. ``publish`` then took back evidence
    # in memory that is stored.
    operation.evidence = {**operation.evidence, **evidence}
    # A recovery of the county writer can have stored an error meanwhile.
    operation.errors += [error for error in errors if error not in operation.errors]
    if operation.status == OperationStatus.RUNNING:
        operation.status = OperationStatus.FAILED
        operation.errors.append(text)
    else:
        operation.warnings.append(text)
    _save_ending(operation, logged)


@contextmanager
def audited_operation(
    county: str,
    intent: str,
    *,
    actor: str = "",
    origin: str = "command",
    requested_year: int | None = None,
    evidence: dict | None = None,
    publication_before: dict | None = None,
) -> Iterator[ImportOperation]:
    """Run one Import operation under the county writer reservation.

    The caller may classify ``operation.status`` before the block ends; otherwise it
    completes. A failure after a committed publication is recorded as a warning and
    not raised, because the published dataset is live. Any other failure fails the
    operation and is raised.

    An interruption (``interruption_behind``) is always raised. It fails an operation whose
    stored status is still running. Any other stored status stays, with a warning: a candidate
    was saved, or a publication committed.
    """
    registration = registration_for(county)  # an unknown county records no operation
    operation = ImportOperation(
        county=county,
        intent=intent,
        actor=actor,
        origin=origin,
        requested_year=requested_year,
        evidence=evidence or {},
        publication_before=publication_before,
    )
    warnings: list[str] = []
    # In memory only: the failure that a committed publication suppressed, if any.
    operation.post_publication_failure = None
    # It is stored after this lock is taken, and its ending is saved before the lock goes. So no
    # writer mistakes it for dead, and a session lost before the lock leaves no unfinished entry.
    with _raising_interruptions(), operation_alive(operation):
        operation.save(force_insert=True)
        try:
            try:
                with (
                    import_warnings(
                        registration.warning_logger, operation_id=str(operation.pk)
                    ) as warnings,
                    digest_once(),
                    copied_once(),
                    county_writer(operation),
                ):
                    _reconcile_dead_operations(operation)
                    yield operation
                if operation.status == OperationStatus.RUNNING:
                    operation.status = (
                        OperationStatus.COMPLETED_WITH_WARNINGS
                        if operation.warnings
                        else OperationStatus.COMPLETED
                    )
                operation.status = OperationStatus(operation.status)
            except Exception as exc:
                if interruption_behind(exc) is not None:
                    raise
                if ImportOperation.objects.filter(
                    pk=operation.pk, status=OperationStatus.PUBLISHED
                ).exists():
                    operation.refresh_from_db(
                        fields=["status", "publication_before", "publication_after"]
                    )
                    operation.warnings.append(str(exc))
                    operation.evidence["post_publication_failure"] = str(exc)
                    operation.post_publication_failure = str(exc)
                    _save_ending(operation, warnings)
                    # Suppressed: the operation ends as published, with this failure as a warning.
                    return
                if operation.status == OperationStatus.COMPLETED_WITH_WARNINGS:
                    operation.warnings.append(str(exc))
                else:
                    # Publication values recorded by a rolled-back transaction were never observed.
                    operation.refresh_from_db(fields=["publication_before", "publication_after"])
                    operation.status = OperationStatus.FAILED
                    operation.errors.append(str(exc))
                _save_ending(operation, warnings)
                raise
            else:
                _save_ending(operation, warnings)
        except BaseException as exc:
            # Also one that arrives while an ordinary ending is recorded above.
            if interruption_behind(exc) is not None:
                _end_interrupted(operation, failure_text(exc), warnings)
            raise


def reconcile_dead_operations(county: str, *, actor: str) -> None:
    """Take ``county``'s writer when an operation may have died, so acquiring it reconciles.

    Raises ``WriterConflict``, and records no operation, while another operation still
    holds the writer.
    """
    if _dead_operations(county).exists() or _abandoned_candidates(county).exists():
        ensure_writer_free(county)
        with audited_operation(county, "operation_reconciliation", actor=actor):
            pass


def _dead_operations(county: str):
    # Unfinished operations that held the county writer: preparation creates a candidate
    # only inside that reservation and leaves it preparing or blocked only when it did
    # not record how it ended; any other operation records when it took the writer.
    return ImportOperation.objects.filter(county=county, finished_at__isnull=True).filter(
        Q(candidate__state__in=(CandidateState.PREPARING, CandidateState.BLOCKED))
        | Q(candidate__isnull=True, writer_held_at__isnull=False)
    )


def _abandoned_candidates(county: str):
    # A preparing candidate whose operation recorded an ending will never be prepared.
    return ImportCandidate.objects.filter(
        county=county, state=CandidateState.PREPARING, operation__finished_at__isnull=False
    )


def _reconcile_dead_operations(operation: ImportOperation) -> None:
    """Fail operations that held the county writer before ``operation`` and never finished.

    ``operation`` now holds the writer, so an earlier holder is fenced for good: its
    worker died before its own cleanup recorded how it ended.
    """
    unfinished = _dead_operations(operation.county).exclude(pk=operation.pk)
    for pk in unfinished.values_list("pk", flat=True):
        with fenced_write():
            dead = unfinished.select_for_update(of=("self",)).filter(pk=pk).first()
            if dead is None or operation_is_alive(dead.pk):
                continue  # its worker recorded, or is still recording, how it ended
            fail_operation(dead, DEAD_OPERATION_ERROR)
            evidence = {"reconciled_by": str(operation.pk)}
            candidate = ImportCandidate.objects.filter(operation=dead).first()
            if candidate is not None:
                evidence.update(
                    candidate_id=str(candidate.pk), candidate_state_before=candidate.state
                )
                # Its worker's session is gone, so no lock of it holds the staged tables.
                block_unfinished(candidate, DEAD_OPERATION_ERROR)
            ImportAuditEntry.objects.create(
                operation=dead,
                kind="operation_reconciliation",
                actor=operation.actor,
                reason=DEAD_OPERATION_ERROR,
                evidence=evidence,
                result=dead.status,
            )
    abandoned = _abandoned_candidates(operation.county).exclude(operation=operation)
    for pk in abandoned.values_list("pk", flat=True):
        with fenced_write():
            candidate = abandoned.select_for_update(of=("self",)).filter(pk=pk).first()
            if candidate is None:
                continue
            ImportAuditEntry.objects.create(
                operation=candidate.operation,
                kind="operation_reconciliation",
                actor=operation.actor,
                reason=DEAD_OPERATION_ERROR,
                evidence={
                    "reconciled_by": str(operation.pk),
                    "candidate_id": str(candidate.pk),
                    "candidate_state_before": candidate.state,
                },
                result=CandidateState.BLOCKED,
            )
            block_unfinished(candidate, DEAD_OPERATION_ERROR)
