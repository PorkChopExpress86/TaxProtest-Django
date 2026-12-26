"""Protect exact import references and audit bounded source retirement."""

import shutil
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from django.db import connection
from django.db.models import Q
from django.utils import timezone

from counties.common.candidate_staging import drop_candidate_schema
from counties.common.county_registry import registration_for
from counties.common.import_audit import audited_operation
from counties.common.import_disposition import PREVIEW_INTENT
from counties.common.import_source_selection import newest_copies, working_root
from counties.common.import_states import (
    RETIRED_CANDIDATE_STATES,
    CandidateState,
    OperationStatus,
)
from counties.common.import_writers import fenced_write, operation_is_alive
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation

# A candidate in one of these states waits for an operator.
_WAITING_STATES = (
    CandidateState.PREPARED,
    CandidateState.AWAITING_REVIEW,
    CandidateState.APPROVED,
    CandidateState.BLOCKED,
)


def source_availability(sources):
    """Display existence without silently asserting a digest verification."""
    return [
        {
            **source,
            "availability": (
                "Retained (digest recorded)" if Path(source["path"]).is_file() else "Unavailable"
            ),
        }
        for source in sources
    ]


def baseline_sources(county):
    """Keep recorded provenance when a county operation retains baseline facts."""
    return [
        {
            **source,
            "reference": "inherited",
            "source_operation_id": source.get("source_operation_id") or str(candidate.operation_id),
        }
        for candidate in ImportCandidate.objects.filter(
            county=county, state=CandidateState.PUBLISHED
        )
        for source in candidate.sources
    ]


def retain_baseline_sources(operation, inherited):
    sources = operation.evidence.setdefault("sources", [])
    existing = {(source["path"], source["sha256"]) for source in sources}
    sources.extend(
        source for source in inherited if (source["path"], source["sha256"]) not in existing
    )


def _eligible(candidate, now):
    retired_at = (
        candidate.superseded_at
        if candidate.state == CandidateState.SUPERSEDED
        else candidate.rejected_at if candidate.state == CandidateState.REJECTED else None
    )
    return retired_at is not None and retired_at + timedelta(days=90) <= now


def _owns_no_retained_candidate(operation, owned, now):
    candidate = owned.get(operation.pk)
    return candidate is None or _eligible(candidate, now)


def _managed_path(candidate, path):
    for source_root in registration_for(candidate.county).source_roots():
        root = source_root.resolve()
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        if len(relative.parts) > 2 and relative.parts[:2] == (
            ".imports",
            str(candidate.operation_id),
        ):
            return True
    return False


def _history_roots(county):
    folders = registration_for(county).history_folders
    return [] if folders is None else [root.resolve() for root in folders.roots()]


def cleaned_roots(county):
    """The base roots, resolved, whose kept folders a cleanup of ``county`` may remove."""
    source_roots = registration_for(county).source_roots()
    return {*(root.resolve() for root in source_roots), *_history_roots(county)}


def _working_directory(operation, path):
    return path in {working_root(root, operation.pk) for root in cleaned_roots(operation.county)}


def _last_good_history_files(operation, newest):
    """The files in the history folders of ``operation`` that its county still needs.

    ``newest`` has the copies that the next import may start from.
    """
    roots = _history_roots(operation.county)
    old = tuple(working_root(root, operation.pk) for root in roots)
    if not any(folder.is_dir() and folder not in newest for folder in old):
        return set()
    copies = tuple(
        next((copy for copy in newest if copy.parent == folder.parent), None) for folder in old
    )
    needed = registration_for(operation.county).history_folders.last_good_files(old, copies)
    return {path.resolve() for path in needed}


def _file_state(candidate, path, protected):
    """Say what a cleanup may do with a file ``candidate`` lists; only a "removable" one goes."""
    if path in protected:
        return "protected"
    if not _managed_path(candidate, path):
        return "unmanaged"
    return "removable" if path.is_file() else "unavailable"


def _is_gone(path):
    """Say whether nothing is at ``path``. A file that cannot be read is not gone."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _folder_state(operation, path, protected):
    """Say what a cleanup may do with a folder of ``operation``; only a "removable" one goes."""
    if not _working_directory(operation, path):
        return "unmanaged"
    if any(item.is_relative_to(path) and not _is_gone(item) for item in protected):
        return "protected"
    return "removable" if path.is_dir() else "unavailable"


def _waiting_candidates(county, now):
    """Describe the county's candidates left waiting for 30 days or more, oldest first.

    A blocked one counts only while a folder of its import is there. Its recorded sources do not
    show that: a failed download records none, and some can be another import's files.
    """
    waiting = (
        ImportCandidate.objects.filter(
            county=county, state__in=_WAITING_STATES, created_at__lte=now - timedelta(days=30)
        )
        .order_by("created_at")
        .values_list("pk", "state", "created_at", "operation__evidence__working_sources")
    )
    return [
        f"{pk} ({state}, {created_at:%Y-%m-%d})"
        for pk, state, created_at, folders in waiting
        if state != CandidateState.BLOCKED or any(Path(folder).is_dir() for folder in folders or [])
    ]


@contextmanager
def _audited_removal(owner, kind, key, *, cleanup, actor, reason):
    """Persist intent before any irreversible filesystem action, then record how it ended."""
    with fenced_write():
        audit = ImportAuditEntry.objects.create(
            operation=owner,
            kind=kind,
            actor=actor,
            reason=reason,
            result="running",
            evidence={"cleanup_operation_id": str(cleanup.pk), key: []},
        )
    results = []
    yield audit, results
    with fenced_write():
        audit.result = (
            "completed_with_warnings"
            if any(item["result"] == "failed" for item in results)
            else "completed"
        )
        audit.save(update_fields=["result"])


def cleanup_sources(county, *, actor, reason, origin="command"):
    if not reason.strip():
        raise ValueError("A source cleanup reason is required")
    with audited_operation(county, "source_cleanup", actor=actor, origin=origin) as operation:
        with fenced_write():
            now = timezone.now()
            # Evidence can be tens of megabytes a candidate, and nothing here reads it.
            without_evidence = ImportCandidate.objects.defer("evidence")
            candidates = list(without_evidence.select_for_update().filter(county=county))
            eligible = [candidate for candidate in candidates if _eligible(candidate, now)]
            # Candidates retired by earlier releases left their staged schemas behind.
            retired = {
                candidate.storage_schema: candidate
                for candidate in candidates
                if candidate.state in RETIRED_CANDIDATE_STATES
            }
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT nspname FROM pg_namespace WHERE nspname = ANY(%s) ORDER BY nspname",
                    [list(retired)],
                )
                dropped_schemas = [schema for (schema,) in cursor.fetchall()]
            for schema in dropped_schemas:
                drop_candidate_schema(retired[schema])
            protected = {
                Path(source["path"]).resolve()
                for candidate in without_evidence
                if not _eligible(candidate, now)
                for source in candidate.sources
            }
            # Unknown lifecycle and independent tax inputs remain retained. A dry run loads
            # nothing, so the files it recorded are the source of no published row.
            newest = newest_copies(county)
            others = ImportOperation.objects.filter(candidate__isnull=True).exclude(
                intent=PREVIEW_INTENT
            )
            history_roots = _history_roots(county)
            for other in others:
                # The next history import starts from the newest copy, so what an older one
                # recorded in its own folder is needed only if that copy cannot replace it.
                own = [working_root(root, other.pk) for root in history_roots]
                recorded = {
                    Path(source["path"]).resolve() for source in other.evidence.get("sources", [])
                }
                protected.update(
                    path
                    for path in recorded
                    if not any(path.is_relative_to(folder) for folder in own)
                )
            # Without these, the next import could load an older file from the base root.
            protected |= newest
            owned = {candidate.operation_id: candidate for candidate in candidates}
            stale = [
                finished
                for finished in ImportOperation.objects.filter(
                    # An import whose worker died after it had saved its candidate records no
                    # end. When the candidate was superseded or rejected counts instead, for
                    # which ``_owns_no_retained_candidate`` looks.
                    Q(finished_at__lte=now - timedelta(days=90))
                    | Q(finished_at__isnull=True, candidate__isnull=False),
                    county=county,
                ).exclude(status=OperationStatus.RUNNING)
                if finished.evidence.get("working_sources")
                and _owns_no_retained_candidate(finished, owned, now)
                and (finished.finished_at is not None or not operation_is_alive(finished.pk))
            ]
        # Outside the transaction, because it can read gigabytes.
        for finished in stale:
            protected |= _last_good_history_files(finished, newest)
        # Only one that still has something to remove gets an audit entry.
        eligible = [
            candidate
            for candidate in eligible
            if any(
                _file_state(candidate, Path(source["path"]).resolve(), protected) == "removable"
                for source in candidate.sources
            )
        ]
        stale = [
            finished
            for finished in stale
            if any(
                _folder_state(finished, Path(recorded).resolve(), protected) == "removable"
                for recorded in finished.evidence["working_sources"]
            )
        ]
        operation.evidence["retired_candidates"] = [str(item.pk) for item in eligible]
        operation.evidence["stale_operations"] = [str(item.pk) for item in stale]
        operation.evidence["dropped_schemas"] = dropped_schemas
        operation.evidence["reason"] = reason.strip()
        if waiting := _waiting_candidates(county, now):
            operation.warnings.append(
                f"Import candidates waiting for 30 days or more: {'; '.join(waiting)}. Each keeps "
                "its import files. Apply the ones you need and reject the others under Import "
                "candidates in Django admin."
            )
        operation.save(update_fields=["evidence", "warnings"])
        audited = {"cleanup": operation, "actor": actor, "reason": reason.strip()}
        for candidate in eligible:
            with _audited_removal(candidate.operation, "source_cleanup", "sources", **audited) as (
                audit,
                results,
            ):
                for source in candidate.sources:
                    with fenced_write():
                        path = Path(source["path"]).resolve()
                        state = _file_state(candidate, path, protected)
                        if state == "removable":
                            try:
                                path.unlink()
                                state = "removed"
                            except OSError as exc:
                                state = "failed"
                                operation.warnings.append(
                                    f"Source cleanup failed for {path}: {exc}"
                                )
                        results.append({**source, "result": state})
                        audit.evidence["sources"] = results
                        audit.save(update_fields=["evidence"])
                        operation.save(update_fields=["warnings"])
        for finished in stale:
            with _audited_removal(
                finished, "working_source_cleanup", "working_sources", **audited
            ) as (audit, results):
                for recorded in finished.evidence["working_sources"]:
                    with fenced_write():
                        path = Path(recorded).resolve()
                        state = _folder_state(finished, path, protected)
                        if state == "removable":
                            try:
                                shutil.rmtree(path)
                                state = "removed"
                            except OSError as exc:
                                state = "failed"
                                operation.warnings.append(
                                    f"Source cleanup failed for {path}: {exc}"
                                )
                        results.append({"path": recorded, "result": state})
                        audit.evidence["working_sources"] = results
                        audit.save(update_fields=["evidence"])
                        operation.save(update_fields=["warnings"])
    return operation
