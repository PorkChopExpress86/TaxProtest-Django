"""Candidate transitions: the only code that writes Candidate state.

Each transition sets the new state, the timestamp that belongs to it, and, when the new
state retires the candidate, drops its staged schema. Each joins the transaction its
caller already holds, so a rollback undoes all of them together; the caller keeps that
transaction and whatever commits with it: the Import operation's ending, its own audit
entry, the table exchange. The exception is the best-effort ``block_unsaved_preparation``:
it runs after the caller's transaction failed, as its own autocommitted update and drop.
Which transitions are allowed stays with the callers' guards.

This module sits underneath the Candidate lifecycle, review, source retention and the
Import operation wrapper and imports none of them. It reaches no county code (ADR-0018).
"""

from __future__ import annotations

from django.db import DatabaseError
from django.utils import timezone

from counties.common.candidate_staging import drop_candidate_schema
from counties.common.import_states import CandidateState
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation

_PG_INT32_MIN = -2_147_483_648
_PG_INT32_MAX = 2_147_483_647


def source_year_from_evidence(evidence: object) -> int | None:
    """Extract a signed 32-bit integer property_source_year from candidate evidence."""
    if not isinstance(evidence, dict):
        return None
    value = evidence.get("property_source_year")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not (_PG_INT32_MIN <= value <= _PG_INT32_MAX):
        return None
    return value


def end_preparation(
    candidate: ImportCandidate, state: CandidateState, *, error: str | None = None
) -> None:
    """Save how preparation ended: prepared, awaiting review, or blocked.

    The caller saves its Import operation first, in the same transaction. A blocked
    candidate stores ``error`` when given and loses its staged schema. An interrupted
    preparation is blocked too. When this save is itself interrupted, or the database session
    is lost, the candidate stays preparing until a later writer's reconciliation blocks it.
    """
    candidate.state = state
    if error is not None:
        candidate.evidence["error"] = error
    candidate.property_source_year = source_year_from_evidence(candidate.evidence)
    candidate.save()
    if state == CandidateState.BLOCKED:
        # Dropped with the blocked state, so a rollback undoes both.
        drop_candidate_schema(candidate)


def block_unsaved_preparation(candidate: ImportCandidate, error: str) -> None:
    """Best effort after preparation's ending could not be saved: block with ``error`` only.

    Its evidence may be what could not be saved, so only the error is kept. A database
    failure here is ignored: source retention's sweep or the next writer's reconciliation
    reclaims any leftover schema.
    """
    candidate.state = CandidateState.BLOCKED
    candidate.evidence = {"error": error}
    candidate.property_source_year = None
    try:
        ImportCandidate.objects.filter(pk=candidate.pk).update(
            state=candidate.state,
            evidence=candidate.evidence,
            property_source_year=None,
        )
        drop_candidate_schema(candidate)
    except DatabaseError:
        pass


def block_unfinished(candidate: ImportCandidate, error: str) -> None:
    """Block a candidate whose preparation will never finish, and drop its staged schema.

    Only a preparing candidate is blocked, with ``error``; one already blocked keeps its
    own error. The schema is dropped either way.
    """
    if candidate.state == CandidateState.PREPARING:
        candidate.state = CandidateState.BLOCKED
        candidate.evidence["error"] = error
        candidate.save(update_fields=["state", "evidence"])
    drop_candidate_schema(candidate)


def decide_review(candidate: ImportCandidate, decision: CandidateState) -> None:
    """Record a reviewer's decision, approved or rejected; a rejection is dated and dropped."""
    candidate.state = decision
    if decision == CandidateState.REJECTED:
        candidate.rejected_at = timezone.now()
    candidate.save(update_fields=["state", "rejected_at"])
    if decision == CandidateState.REJECTED:
        drop_candidate_schema(candidate)


def publish_candidate(candidate: ImportCandidate, operation: ImportOperation) -> None:
    """Supersede the county's previously published candidates, then publish ``candidate``.

    Called inside the county's observed publication transaction, after the cutover.
    """
    now = timezone.now()
    for previous in (
        ImportCandidate.objects.select_for_update()
        .filter(county=candidate.county, state=CandidateState.PUBLISHED)
        .exclude(pk=candidate.pk)
    ):
        previous.state = CandidateState.SUPERSEDED
        previous.superseded_at = now
        previous.save(update_fields=["state", "superseded_at"])
        drop_candidate_schema(previous)
        ImportAuditEntry.objects.create(
            operation=previous.operation,
            kind="supersession",
            actor=operation.actor,
            reason="A newer qualified dataset was published",
            evidence={
                "replacement_candidate_id": str(candidate.pk),
                "operation_id": str(operation.pk),
            },
            result="superseded",
        )
    candidate.state = CandidateState.PUBLISHED
    candidate.published_at = now
    candidate.property_source_year = source_year_from_evidence(candidate.evidence)
    candidate.save(update_fields=["state", "published_at", "property_source_year"])
    drop_candidate_schema(candidate)  # cut over, so published data no longer needs it
