"""The shared Candidate lifecycle: prepare, qualify, review, publish, and recover.

Every entry point runs inside an Import operation: ``prepare`` and ``publish`` inside
the county runner's, ``apply`` and ``recover`` inside their own. County behaviour is
reached only through the county candidate port registered for the county (ADR-0018), and
through the registration's history check once a publication has committed (ADR-0022).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import Any
from uuid import UUID, uuid4

from django.core.exceptions import PermissionDenied
from django.db import connection, transaction

from counties.common.candidate_ports import (
    CandidateTables,
    dataset_identity,
    published_identity,
)
from counties.common.candidate_staging import cutover_staged_tables, staged_candidate_schema
from counties.common.candidate_transitions import (
    block_unsaved_preparation,
    end_preparation,
    publish_candidate,
    source_year_from_evidence,
)
from counties.common.county_registry import registration_for
from counties.common.import_audit import audited_operation, failure_text, record_history_check
from counties.common.import_coverage import compare_coverage
from counties.common.import_recovery import (
    ReplayRejected,
    ReplayRequest,
    requested_replay,
    verify_replay,
)
from counties.common.import_retention import baseline_sources, retain_baseline_sources
from counties.common.import_review import Measurement, authorize_publication
from counties.common.import_states import CandidateState, OperationStatus, operation_status_for
from counties.common.import_writers import fenced_write
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation


@dataclass(frozen=True)
class Loaded:
    """What a county load wrote into the staged candidate schema."""

    complete: bool
    identity: Mapping[str, Any] = field(default_factory=dict)  # added to candidate.request
    evidence: Mapping[str, Any] = field(default_factory=dict)
    audit: Mapping[str, Any] = field(default_factory=dict)  # county facts for publication audit
    errors: tuple[str, ...] = ()  # why an incomplete load stopped
    result: Any = None  # the county's own result, handed back to its runner


@dataclass(frozen=True)
class CandidateLoad:
    """One county load, handed to preparation by the county runner."""

    identity: Mapping[str, Any]  # recorded as candidate.request; opaque to common
    carries_published: bool  # the candidate keeps published rows, so inherits their sources
    run: Callable[[ImportCandidate, ImportOperation], Loaded]  # runs in the staged schema
    # The load replaces every staged table whole, so none is seeded with published rows.
    replaces_published: bool = False

    def __post_init__(self) -> None:
        if self.carries_published and self.replaces_published:
            raise ValueError("A load cannot both keep and replace the published rows")


@dataclass(frozen=True)
class Prepared:
    candidate: ImportCandidate
    result: Any  # Loaded.result


# Persisted evidence (ADR-0024): an operation that found its candidate already published
# stores that candidate's id under this key. Counties read it through ``was_already_applied``.
ALREADY_APPLIED_KEY = "already_applied"


@dataclass(frozen=True)
class Applied:
    """The typed result of applying a candidate inside its Import operation (ADR-0018).

    The lifecycle owns the mapping from "already applied" to what the operation wrote and
    the status it ends with; county boundaries only map this to their result shapes.
    """

    already_applied: bool

    @property
    def wrote_data(self) -> bool:
        return not self.already_applied

    @property
    def operation_status(self) -> OperationStatus:
        return (
            OperationStatus.ALREADY_APPLIED if self.already_applied else OperationStatus.PUBLISHED
        )


@dataclass(frozen=True)
class Ending:
    """How a candidate's Import operation ended, read once the operation is over.

    ``candidate_id`` comes from the candidate object the lifecycle held, so reading it
    queries nothing. ``warnings`` holds the failure after a committed publication:
    recorded on the operation and not raised.
    """

    candidate_id: UUID | None
    warnings: tuple[str, ...]


Shape = Callable[[Ending, ImportOperation], Any]


class CandidateOperation:
    """An Import operation that prepares or applies one candidate, and its result.

    The body sets ``result`` as its last step. When a failure after a committed
    publication was suppressed, the body never reaches that step, and the county's
    ``shape`` builds the result from the ending instead. The only warnings an ending
    carries come from such a suppressed failure, so they mark it.
    """

    def __init__(self, import_operation: ImportOperation) -> None:
        self.import_operation = import_operation
        self.result: Any = None
        self._ending: Ending | None = None

    @property
    def ending(self) -> Ending:
        """How the operation ended; raises while it runs or when it failed with an error."""
        if self._ending is None:
            raise RuntimeError("The Import operation has not ended normally")
        return self._ending


@contextmanager
def candidate_operation(
    county: str,
    intent: str,
    *,
    actor: str = "",
    origin: str = "command",
    requested_year: int | None = None,
    publication_before: dict | None = None,
    shape: Shape | None = None,
) -> Iterator[CandidateOperation]:
    """Run one Import operation that may prepare or apply a candidate, typed at its end.

    A failure after a committed publication is suppressed by ``audited_operation`` and
    recorded as an ending warning, so ``shape`` builds the result from the ending. Any
    other failure is raised and leaves no ending, and so is an interruption, also after a
    committed publication.
    """
    with audited_operation(
        county,
        intent,
        actor=actor,
        origin=origin,
        requested_year=requested_year,
        publication_before=publication_before,
    ) as import_operation:
        handle = CandidateOperation(import_operation)
        yield handle
    handle._ending = _ending(import_operation)
    suppressed = bool(handle._ending.warnings)
    if handle.result is None and suppressed and shape is not None:
        handle.result = shape(handle._ending, import_operation)


def apply_candidate(
    operation: ImportOperation, candidate_id, *, user=None, reason: str = ""
) -> Applied:
    """Publish a candidate inside ``operation`` and return its typed result."""
    publish(operation, candidate_id, user=user, reason=reason)
    return Applied(already_applied=was_already_applied(operation))


def was_already_applied(operation: ImportOperation) -> bool:
    """Whether ``operation`` found its candidate already published and wrote nothing."""
    return ALREADY_APPLIED_KEY in operation.evidence


def _ending(operation: ImportOperation) -> Ending:
    # Pure attribute reads only: this runs after a publication may have committed.
    candidate = operation.touched_candidate
    failure = operation.post_publication_failure
    return Ending(
        candidate_id=candidate.pk if candidate is not None else None,
        warnings=(failure,) if failure is not None else (),
    )


def _county_rows(tables: CandidateTables, county: str) -> dict:
    return {model: f" WHERE county = '{county}'" for model in tables.county_scoped}


def prepare(
    operation: ImportOperation,
    load: CandidateLoad,
    *,
    automatic_publication: bool = False,
    user=None,
    reason: str = "",
    baseline: dict | None = None,
) -> Prepared:
    """Prepare a candidate from ``load`` without changing published data.

    The candidate records the published baseline, the load's evidence, coverage
    against the published outcome populations, and its content identity, then ends
    prepared, awaiting review, or blocked. A failed or interrupted load blocks the
    candidate with its error and is raised. Baseline sources are retained and evidence
    saved either way. With ``automatic_publication``, a prepared candidate is published at
    once. A caller that has just observed the published identity passes it as ``baseline``.
    """
    if connection.vendor != "postgresql":
        raise ValueError("Durable candidate preparation requires PostgreSQL")
    county = operation.county
    port = registration_for(county).port
    inherited = baseline_sources(county) if load.carries_published else []
    published_content = None
    if baseline is None:
        published_content = dataset_identity(county)
        baseline = published_identity(county, published_content)
    candidate = ImportCandidate.objects.create(
        county=county,
        operation=operation,
        storage_schema=f"{county}_candidate_{uuid4().hex}",
        baseline=baseline,
        request=dict(load.identity),
        evidence={"publication": "Published data unchanged"},
    )
    operation.touched_candidate = candidate
    operation.evidence["candidate_id"] = str(candidate.pk)
    state = CandidateState.PREPARING  # until preparation decides how it ends
    error = None
    try:
        previous = port.outcomes(None)
        with staged_candidate_schema(
            county,
            candidate,
            port.tables.models,
            shared_models_scope=_county_rows(port.tables, county),
            foreign_keys=port.tables.deferred_keys,
            seed=not load.replaces_published,
        ):
            loaded = load.run(candidate, operation)
            candidate.request.update(loaded.identity)
            candidate.evidence.update(loaded.evidence, audit=dict(loaded.audit))
            candidate.property_source_year = source_year_from_evidence(candidate.evidence)
            coverage = None
            if loaded.complete:
                current = port.outcomes(candidate)
                coverage = compare_coverage(previous, current)
                candidate.evidence["coverage"] = coverage
        content = dataset_identity(county, candidate.storage_schema)
        candidate.evidence["content_identity"] = content
        if coverage is None or coverage["hard_failures"]:
            state = CandidateState.BLOCKED
        elif coverage["requires_review"]:
            state = CandidateState.AWAITING_REVIEW
        else:
            state = CandidateState.PREPARED
        if loaded.complete:
            operation.status = operation_status_for(state)
        else:
            operation.status = OperationStatus.FAILED
            operation.errors.extend(loaded.errors)
    except BaseException as exc:
        state = CandidateState.BLOCKED
        error = failure_text(exc)
        raise
    finally:
        retain_baseline_sources(operation, inherited)
        candidate.sources = operation.evidence.get("sources", [])
        try:
            with transaction.atomic():
                operation.save()
                end_preparation(candidate, state, error=error)
        except Exception as exc:
            # Never leave the candidate preparing behind an operation that records an
            # ending.
            block_unsaved_preparation(candidate, f"Candidate was not saved: {exc}")
            raise
    if automatic_publication and candidate.state == CandidateState.PREPARED:
        # Under this writer nothing has written the published or staged tables since
        # they were measured, so publication takes these measurements instead of
        # reading every table again.
        measured = Measurement(candidate.pk, published_content, dict(content), previous, current)
        candidate = publish(operation, candidate.pk, user=user, reason=reason, measured=measured)
    return Prepared(candidate, loaded.result)


def publish(
    operation: ImportOperation,
    candidate_id,
    *,
    user=None,
    reason: str = "",
    measured: Measurement | None = None,
) -> ImportCandidate:
    """Publish a qualified candidate atomically under the operation's writer reservation.

    Publication rechecks authorization and exact evidence first; any failure rolls the
    whole cutover and its audit back, leaving the previous dataset published. A
    candidate that is already published is reported as already applied.

    Only the preparation that just measured the candidate in this operation passes
    ``measured``; publication then reads the published county facts live but takes the
    content identities and outcome populations from it.

    When every table is exchanged whole, which keeps its rows and ids, the new published
    identity takes the staged content digest that authorization just verified. When any
    table has its rows replaced, that digest is read from the exact relations the cutover
    makes live, before the exchange locks out shared reads.

    The county's history check, if it has one, runs after the publication has committed. It
    can only add a warning to ``operation``.
    """
    county = operation.county
    registration = registration_for(county)
    tables = registration.port.tables
    operation.evidence["application_reason"] = reason
    try:
        with fenced_write():
            candidate = ImportCandidate.objects.select_for_update().get(
                pk=candidate_id, county=county
            )
            operation.touched_candidate = candidate
            if candidate.state in (CandidateState.PUBLISHED, CandidateState.SUPERSEDED):
                operation.publication_before = operation.publication_after = published_identity(
                    county
                )
                operation.evidence[ALREADY_APPLIED_KEY] = str(candidate.pk)
                operation.status = OperationStatus.ALREADY_APPLIED
                return candidate
            if measured is not None and candidate.operation_id != operation.pk:
                raise ValueError("Only the operation that measured a candidate may reuse it")
            review = authorize_publication(candidate, user=user, measured=measured)
            # Authorization verified under this lock that the baseline is still live.
            operation.publication_before = candidate.baseline

            def content_made_live(exchanged):
                # Exchanged tables keep their staged rows and ids, so when every table is
                # exchanged the published digest is the staged one just authorized.
                if exchanged.keys() == set(tables.models):
                    return candidate.evidence["content_identity"]
                return dataset_identity(county, schemas=exchanged)

            content = cutover_staged_tables(
                candidate,
                tables.models,
                identity=content_made_live,
                shared_models_scope=_county_rows(tables, county),
                shared_models_county={model: county for model in tables.county_scoped},
            )
            publish_candidate(candidate, operation)
            operation.publication_after = {
                **published_identity(county, content),
                "candidate_id": str(candidate.pk),
            }
            operation.status = OperationStatus.PUBLISHED
            operation.evidence.update(
                candidate_id=str(candidate.pk), qualified_publication="Observed atomic publication"
            )
            operation.save()
            ImportAuditEntry.objects.create(
                operation=candidate.operation,
                kind="publication",
                actor=operation.actor,
                reason=reason or "Qualified candidate applied",
                evidence={
                    "before": operation.publication_before,
                    "after": operation.publication_after,
                    "review_id": str(review.pk) if review else None,
                    "operation_id": str(operation.pk),
                    "source_years": candidate.sources,
                    "county": candidate.evidence.get("audit", {}),
                },
                result="published",
            )
    except BaseException:
        # The cutover and its audit rolled back, so no publication was observed. An interruption
        # can also come as they commit: ``audited_operation`` then restores the stored evidence.
        operation.evidence.pop("qualified_publication", None)
        raise
    if registration.history_check is not None:
        record_history_check(operation, partial(registration.history_check, candidate))
    return candidate


def apply(candidate: ImportCandidate, *, user, reason: str) -> ImportOperation:
    """Publish a qualified candidate in its own Import operation, at an operator's request."""
    with audited_operation(
        candidate.county,
        "apply",
        actor=user.get_username(),
        origin="admin",
        requested_year=candidate.operation.requested_year,
    ) as operation:
        publish(operation, candidate.pk, user=user, reason=reason)
    return operation


def recover(source: ImportCandidate, *, user, reason: str, binding: str) -> ImportOperation:
    """Prepare a new candidate by replaying a published candidate's retained sources.

    Recovery follows the ordinary source, readiness and coverage rules and never
    publishes; its candidate is reviewed and applied like any other (ADR-0016). The
    attempt is audited on both operations, and a failed recovery raises ReplayRejected.
    """
    if not (
        user.is_authenticated
        and user.is_active
        and user.is_staff
        and user.has_perm("data.recover_import_dataset")
    ):
        raise PermissionDenied("Dataset recovery permission is required")
    if not reason.strip():
        raise ReplayRejected("A recovery reason is required")
    request = ReplayRequest(source.pk, binding, reason.strip())
    county = source.county
    try:
        with audited_operation(
            county,
            "recovery",
            actor=user.get_username(),
            origin="admin_recovery",
            requested_year=source.operation.requested_year,
            evidence=requested_replay(request),
        ) as operation:
            before = published_identity(county)
            verified = verify_replay(request, operation, before)
            prepare(
                operation,
                registration_for(county).port.replay(verified, operation),
                baseline=before,
            )
    except Exception:
        operation = ImportOperation.objects.filter(
            county=county, evidence__recovery__request_id=str(request.id)
        ).first()
        if operation is None:
            raise
    # Recovery never publishes, so the dataset it observed is still the published one.
    operation.publication_after = operation.publication_before
    operation.save(update_fields=["publication_after"])
    evidence = {
        **operation.evidence["recovery"],
        "new_operation_id": str(operation.pk),
        "candidate_id": operation.evidence.get("candidate_id"),
        "before": operation.publication_before,
        "after": operation.publication_after,
    }
    for target, kind in (
        (operation, "dataset_recovery"),
        (source.operation, "recovery_request"),
    ):
        ImportAuditEntry.objects.create(
            operation=target,
            kind=kind,
            actor=user.get_username(),
            reason=reason.strip(),
            result=operation.status,
            evidence=evidence,
        )
    if operation.status == OperationStatus.FAILED:
        raise ReplayRejected(
            f"Recovery import {operation.pk} failed: {'; '.join(operation.errors)}"
        )
    return operation
