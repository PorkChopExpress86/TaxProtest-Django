"""County-scoped database ownership; this module does not execute ETL."""

import logging
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import sleep
from typing import NamedTuple
from uuid import UUID

from django.core.management.base import CommandError
from django.db import DatabaseError, Error, OperationalError, connection, transaction
from django.utils import timezone

from counties.common.county_registry import registration_for
from counties.common.import_source_digests import file_digest, tree_digests
from counties.common.import_source_selection import (
    SourceSelection,
    link_file,
    recorded_as,
    rejected_candidate_with,
    select_sources,
    working_root,
)
from counties.common.import_states import OperationStatus
from counties.common.models import CountyWriter, ImportAuditEntry, ImportCandidate, ImportOperation

logger = logging.getLogger(__name__)

_CURRENT_WRITER: ContextVar[ImportOperation | None] = ContextVar("county_writer", default=None)


DEAD_OPERATION_ERROR = (
    "Import operation never finished: its worker stopped, and another Import operation "
    "has since held the county writer"
)


RECOVERED_OPERATION_ERROR = (
    "Import operation never finished: its worker stopped, and its county writer was recovered"
)


LOST_SESSION_WARNING = (
    "The import lost its database session, so the county writer stays reserved until an operator "
    "recovers it"
)

LOST_SESSION_RECOVERED_WARNING = (
    "The import lost its database session, and its county writer was recovered before it ended"
)

# A database that restarts refuses sessions at first. The tries are a second apart.
_RECONNECT_TRIES = 60

# Two-key advisory locks live apart from the one-key county writer locks; the first
# key names this lock family, the second is drawn from the operation's id.
_OPERATION_LOCK_FAMILY = 0x54504F50


def _operation_lock_key(operation_id: UUID | str) -> list[int]:
    return [_OPERATION_LOCK_FAMILY, UUID(str(operation_id)).int % 2**31]


@contextmanager
def operation_alive(operation: ImportOperation) -> Iterator[None]:
    """Hold a session lock from before an operation is stored until its ending is recorded.

    Another session that can take the lock knows the operation's worker is gone. The lock needs
    only the operation's id, so the operation need not be stored yet.
    """
    if connection.vendor != "postgresql":
        yield
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s, %s)", _operation_lock_key(operation.pk))
    try:
        yield
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_unlock(%s, %s)", _operation_lock_key(operation.pk)
                )
        except Error:
            # A lost session already released it. Django can raise ``InterfaceError`` for one, which
            # is no ``DatabaseError``, and must not replace the error that the block raised.
            pass


def operation_is_alive(operation_id: UUID | str) -> bool:
    if connection.vendor != "postgresql":
        return False
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", _operation_lock_key(operation_id))
        if not cursor.fetchone()[0]:
            return True
        cursor.execute("SELECT pg_advisory_unlock(%s, %s)", _operation_lock_key(operation_id))
    return False


class FencedWriter(RuntimeError):
    """Execution no longer owns the reservation and cannot resume writing."""


class RecoveryRejected(RuntimeError):
    pass


def _active_writer() -> ImportOperation:
    operation = _CURRENT_WRITER.get()
    if operation is None:
        raise FencedWriter("No county writer reservation is active; mutation rejected")
    return operation


class ReusedSource(NamedTuple):
    base_root: Path
    prior: ImportOperation
    working: Path

    def supplied(self, path: Path) -> bool:
        """Say whether a file in the working root is still the version ``prior`` kept.

        A file the base root replaced, or the operation downloaded, is not. Nor is one that
        is there although ``prior`` had none.
        """
        copy = working_root(self.base_root, self.prior.pk)
        retained = self.prior.evidence.get("retained_source_digests", {})
        kept = retained.get(recorded_as(copy, retained), {})
        held = file_digest(path) if path.is_file() else None
        return kept.get(str(path.relative_to(self.working))) == held


def reused_source(operation: ImportOperation, working: Path) -> ReusedSource | None:
    """Name the base root and prior operation whose retained files ``working`` copied.

    ``working`` must be a working root of ``operation``, as ``working_source_root`` returns.
    Returns ``None`` when it copied only the base root. A file of ``working`` can come from the
    base root even so: see ``ReusedSource.supplied``.
    """
    base_root = working.parent.parent
    if working != working_root(base_root, operation.pk):
        raise ValueError(f"Not a working source root of {operation.pk}: {working}")
    prior_id = operation.evidence.get("reused_from", {}).get(str(base_root))
    if prior_id is None:
        return None
    return ReusedSource(base_root, ImportOperation.objects.get(pk=prior_id), working)


def scratch_root(root: Path) -> Path:
    """Name a folder under ``root`` for files that the active operation shares with no other.

    It is not recorded as a working source, so no later operation starts from it and source
    cleanup never removes it. The operation removes it itself, or leaves it for good.
    It is where ``working_source_root`` would put its copy, so an operation uses one or the
    other for a root, never both.

    Requires an active ``county_writer(operation)`` reservation; raises ``FencedWriter`` otherwise.
    """
    return working_root(root, _active_writer().pk)


def _hold(operation: ImportOperation, folder: Path, selection: SourceSelection) -> None:
    """Remember what ``folder`` was filled from, for ``warn_of_newer_version``."""
    operation.source_selections = {**(operation.source_selections or {}), folder: selection}


def read_only_source_root(root: Path, *, extracted: bool = False) -> AbstractContextManager[Path]:
    """Give the files ``working_source_root`` would copy, without copying them.

    They are in the base root, another operation's retained copy or, when neither holds exactly
    these files, a temporary folder of links to them, so the caller must not change them. The
    operation records no working source, so no later operation reuses it.

    Requires an active ``county_writer(operation)`` reservation; raises ``FencedWriter`` otherwise.
    """
    operation = _active_writer()
    selection = select_sources(operation, root, extracted=extracted, fallback="read the base root")
    return _read_in_place(operation, selection)


@contextmanager
def _read_in_place(operation: ImportOperation, selection: SourceSelection) -> Iterator[Path]:
    if selection.folder is not None:
        _hold(operation, selection.folder, selection)
        yield selection.folder
        return
    with tempfile.TemporaryDirectory() as links:
        selection.copy_to(Path(links), link_file)
        _hold(operation, Path(links), selection)
        yield Path(links)


def working_source_root(root: Path, *, extracted: bool = False) -> Path:
    """Isolate attempt-owned files, so a lost worker cannot overwrite another attempt.

    It starts from the newest reusable operation's copy of ``root``, except for what changed in
    ``root`` itself since then. For a recovery, the files of the datasets that it or an earlier
    applied recovery replaces are left out, and the caller fills in the restored ones. Pass
    ``extracted`` for a root whose folders hold what came out of archives, so that files of two
    extractions are never mixed.

    Requires an active ``county_writer(operation)`` reservation; raises ``FencedWriter`` otherwise.
    """
    operation = _active_writer()
    working = working_root(root, operation.pk)
    if not working.exists():
        selection = select_sources(
            operation, root, extracted=extracted, fallback="copied the base root"
        )
        working.mkdir(parents=True)
        try:
            selection.copy_to(working, shutil.copy2)
        except BaseException:
            shutil.rmtree(working, ignore_errors=True)
            raise
        _hold(operation, working, selection)
        operation.evidence.setdefault("working_sources", []).append(str(working))
    return working


def warn_of_newer_version(archive: Path) -> str | None:
    """Warn of a newer version of ``archive``, and of a rejected candidate that held it.

    Call it with the archive an import is about to use, once any download has ended. The
    warning is recorded on the operation and returned, so the caller can show it. One warning
    gives each reason that applies: the version that another import downloaded later, unless
    the file in the base root has changed since, and the candidate that
    ``rejected_candidate_with`` finds. There is none when ``archive`` is not the version the
    operation started from.

    Requires an active ``county_writer(operation)`` reservation; raises ``FencedWriter`` otherwise.
    """
    operation = _active_writer()
    for folder, selection in (operation.source_selections or {}).items():
        if not archive.is_file() or not archive.is_relative_to(folder):
            continue
        path = str(archive.relative_to(folder))
        digest = file_digest(archive)
        if digest != selection.digest(path):
            return None
        newer = selection.newer_version(path)
        rejected = rejected_candidate_with(operation.county, archive.name, digest)
        if newer is None and rejected is None:
            return None
        named = archive.resolve() if archive.is_symlink() else archive
        warning = f"Using {named} (SHA-256 {digest})"
        if newer is not None:
            warning += f", not {newer}"
        if rejected is not None:
            warning += (
                f". Rejected candidate {rejected} held this file, and no published candidate "
                "has since"
            )
        operation.warnings.append(warning)
        return warning
    return None


# The text also reaches Celery results, stored errors and Django admin, so it names no command.
_ACTIVE_WRITER_ADVICE = (
    "Another import, or other work on this county's data, is running, so this one did not start. "
    "Wait until it ends, then try again."
)

# An import that is starting or ending also reads as this state for a moment, and recovery is
# then rejected. So trying again comes before recovering.
_RECOVERY_REQUIRED_ADVICE = (
    "This one did not start. Try again first. If it is refused again with the same id, that "
    "operation's worker has stopped: open that operation in Django admin, recover the county "
    "writer, then try again."
)


class WriterConflict(CommandError):
    """The county is taken. A command that it ends prints one line, not a traceback, and exits 1."""

    def __init__(self, county: str, operation_id: UUID | None, *, uncertain: bool = False):
        self.operation_id = operation_id
        self.uncertain = uncertain
        state = "Recovery required" if uncertain else "Active writer"
        advice = _RECOVERY_REQUIRED_ADVICE if uncertain else _ACTIVE_WRITER_ADVICE
        super().__init__(f"{county}: {state}: {operation_id}; competing import rejected. {advice}")


def writer_status(county: str) -> str:
    writer = CountyWriter.objects.filter(county=county).first()
    if writer is None or writer.operation_id is None:
        return "Available"
    state = "Active writer" if _lock_held(county, writer.backend_pid) else "Recovery required"
    return f"{state}: {writer.operation_id}"


def _lock_held(county: str, pid: int | None) -> bool:
    if connection.vendor != "postgresql":
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
            "AND pid = %s AND classid = 0 AND objid = %s AND objsubid = 1 AND granted)",
            [pid, registration_for(county).writer_lock_key],
        )
        return bool(cursor.fetchone()[0])


def fail_operation(operation: ImportOperation, error: str) -> None:
    """Record that an unfinished operation's worker stopped before it could end it.

    One that had already committed a publication stays published, because its dataset is live.
    """
    if operation.status != OperationStatus.PUBLISHED:
        operation.status = OperationStatus.FAILED
    operation.errors.append(error)
    operation.finished_at = timezone.now()
    operation.save(update_fields=["status", "errors", "finished_at"])


def ensure_writer_free(county: str) -> None:
    """Raise ``WriterConflict`` while an operation holds or uncertainly holds ``county``."""
    writer = CountyWriter.objects.filter(county=county, operation__isnull=False).first()
    if writer is not None:
        raise WriterConflict(
            county, writer.operation_id, uncertain=not _lock_held(county, writer.backend_pid)
        )


def _reconnect() -> None:
    """Drop the connection, whose session may have ended, and wait for a new one.

    Outside a transaction, Django keeps such a connection, and every later query on it fails.
    """
    for tries_left in reversed(range(_RECONNECT_TRIES)):
        connection.close()
        try:
            connection.ensure_connection()
            return
        except OperationalError:
            if not tries_left:
                raise
            sleep(1)


def _lost_session_warning(operation: ImportOperation) -> str:
    """Say what became of the county writer that ``operation`` could not release.

    An operator can have recovered it while the import ran on without a query. A read that fails
    must not fail the import, so the writer then counts as reserved, which it nearly always is.
    """
    try:
        reserved = CountyWriter.objects.filter(
            county=operation.county, operation=operation
        ).exists()
    except Error:
        _reconnect()
        reserved = True
    return LOST_SESSION_WARNING if reserved else LOST_SESSION_RECOVERED_WARNING


@contextmanager
def county_writer(operation: ImportOperation) -> Iterator[None]:
    """Reserve the operation's county for it, and release the county as the block ends.

    When the database session ended before the release, the county stays reserved until an
    operator recovers its writer. That is a warning and not a failure: the work can be committed.
    The connection is then a new one, so the caller can save how the operation ended.
    """
    county = operation.county
    key = registration_for(county).writer_lock_key
    locked = False
    pid = None
    reserved = False
    token = None
    try:
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid = cursor.fetchone()[0]
        writer, _ = CountyWriter.objects.get_or_create(county=county)
        ensure_writer_free(county)
        while not reserved:
            reserved = bool(
                CountyWriter.objects.filter(county=county, operation__isnull=True).update(
                    operation=operation, backend_pid=pid
                )
            )
            if not reserved:
                writer.refresh_from_db()
                if writer.operation_id is not None:
                    raise WriterConflict(county, writer.operation_id)
                # The winner already ended; a currently free county may be acquired.
        operation.writer_held_at = timezone.now()
        ImportOperation.objects.filter(pk=operation.pk).update(
            writer_held_at=operation.writer_held_at
        )
        # Publish the owner before taking the session lock, so even acquisition
        # contention has a durable identity. Never clear ownership before unlock.
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
                locked = cursor.fetchone()[0]
            if not locked:
                # Holding no lock, this attempt fenced nobody, so its reservation goes too.
                CountyWriter.objects.filter(county=county, operation=operation).update(
                    operation=None, backend_pid=None
                )
                reserved = False
                operation.writer_held_at = None
                ImportOperation.objects.filter(pk=operation.pk).update(writer_held_at=None)
                raise WriterConflict(county, operation.pk, uncertain=True)
        token = _CURRENT_WRITER.set(operation)
        yield
    finally:
        try:
            operation.evidence["retained_source_digests"] = {
                path: tree_digests(Path(path))
                for path in operation.evidence.get("working_sources", [])
            }
        except OSError as exc:
            operation.warnings.append(f"Retained source verification unavailable: {exc}")
        finally:
            # Also when Ctrl-C stops the reading, which can take seconds: a county left
            # reserved refuses every import until an operator recovers its writer.
            if token is not None:
                _CURRENT_WRITER.reset(token)
            released = False
            try:
                # Always the lock of the first session. A new one, which Django may have opened
                # since, does not prove that no other import held the lock in between.
                if connection.vendor != "postgresql" or _lock_held(county, pid):
                    if locked:
                        with connection.cursor() as cursor:
                            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])
                    if reserved:
                        CountyWriter.objects.filter(county=county, operation=operation).update(
                            operation=None, backend_pid=None
                        )
                    released = True
            except Error:
                _reconnect()
            if reserved and not released:
                warning = _lost_session_warning(operation)
                operation.warnings.append(warning)
                logger.warning(warning)


@contextmanager
def fenced_write() -> Iterator[None]:
    """Hold the exact reservation while mutating, including nested persistence."""
    operation = _active_writer()
    with transaction.atomic():
        writer = CountyWriter.objects.select_for_update().get(county=operation.county)
        if writer.operation_id != operation.pk:
            raise FencedWriter(f"Writer {operation.pk} has been fenced; mutation rejected")
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid = cursor.fetchone()[0]
            if pid != writer.backend_pid or not _lock_held(operation.county, pid):
                raise FencedWriter(f"Writer {operation.pk} lost its database session")
        yield


def recover_writer(operation: ImportOperation, *, actor: str, reason: str) -> None:
    """Prove the session ended, then invalidate its token under database fencing."""
    if not reason.strip():
        raise RecoveryRejected("A recovery reason is required")
    if connection.vendor != "postgresql":
        raise RecoveryRejected("Unable to verify writer ownership without PostgreSQL")
    key = registration_for(operation.county).writer_lock_key
    evidence: dict = {}
    locked = False
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
            locked = cursor.fetchone()[0]
        if not locked:
            raise RecoveryRejected("Unable to verify release: writer session still owns the lock")
        with transaction.atomic():
            writer = (
                CountyWriter.objects.select_for_update(nowait=True)
                .filter(county=operation.county)
                .first()
            )
            if writer is None or writer.operation_id != operation.pk:
                raise RecoveryRejected("Stale recovery: this operation no longer owns the county")
            if writer.backend_pid is None:
                raise RecoveryRejected(
                    "Unable to verify release: database session was not recorded"
                )
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = %s)",
                    [writer.backend_pid],
                )
                if cursor.fetchone()[0]:
                    raise RecoveryRejected(
                        "Unable to verify release: original database session is still present"
                    )
            evidence = {
                "database session ended": True,
                "backend_pid": writer.backend_pid,
                "fenced_operation": str(operation.pk),
            }
            writer.operation = None
            writer.backend_pid = None
            writer.save()
            fenced = ImportOperation.objects.select_for_update().get(pk=operation.pk)
            # A preparation's candidate and schema are retired by the next writer's
            # reconciliation, which needs its operation still unfinished.
            if (
                fenced.finished_at is None
                and not ImportCandidate.objects.filter(operation=fenced).exists()
            ):
                fail_operation(fenced, RECOVERED_OPERATION_ERROR)
            ImportAuditEntry.objects.create(
                operation=operation,
                kind="writer_recovery",
                actor=actor,
                reason=reason,
                evidence=evidence,
                result="released",
            )
    except (RecoveryRejected, DatabaseError) as exc:
        explanation = (
            str(exc)
            if isinstance(exc, RecoveryRejected)
            else "Unable to verify release: writer reservation is busy or unavailable"
        )
        ImportAuditEntry.objects.create(
            operation=operation,
            kind="writer_recovery",
            actor=actor,
            reason=reason,
            evidence={**evidence, "explanation": explanation},
            result="rejected",
        )
        raise RecoveryRejected(explanation) from exc
    finally:
        if locked:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [key])
