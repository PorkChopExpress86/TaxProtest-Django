"""Load everything that a county still lacks, until its first load is over (ADR-0030).

The runner reads from the database which parts of a county are there, runs the steps of the missing
ones in order, and stores how far it is in ``FirstLoad``. It knows nothing about sources, parsing or
readiness: ``settings.FIRST_LOAD_COUNTIES`` names each county's own steps.

A part counts as loaded only by what is in the database. How a step ended says at most why a part is
still missing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from enum import StrEnum
from time import sleep

from django.conf import settings
from django.core.management.base import CommandError, OutputWrapper
from django.db import Error, InterfaceError, OperationalError, connection
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.module_loading import import_string

from counties.common.county_registry import registration_for
from counties.common.import_audit import interruption_behind
from counties.common.import_source_selection import storable
from counties.common.import_states import CandidateState
from counties.common.import_writers import WriterConflict, ensure_writer_free
from counties.common.models import FirstLoad, ImportCandidate
from counties.common.tax_models import (
    COUNTY_CHOICES,
    AssessmentHistory,
    PropertyJurisdictionExemption,
    TaxUnitRate,
)

# A two-key advisory lock, apart from the one-key county writer locks (ADR-0022); its family key
# spells "TPFL", for TaxProtest first load.
RUNNER_LOCK = (0x5450464C, 0)

# Seconds between two looks at a lock that another runner holds, and at a county writer that
# another import holds.
LOCK_PAUSE = 5
WRITER_PAUSE = 10
# An import that is starting or ending also reads as one that stopped, for a moment. So that
# answer counts only when it stays the same for this many looks, a second apart.
STOPPED_WRITER_LOOKS = 5
# A database that restarts refuses sessions at first. The tries are a second apart.
RECONNECT_TRIES = 60

TAX_MODELS = (AssessmentHistory, TaxUnitRate, PropertyJurisdictionExemption)
#: A county's reason for a missing part that it knows nothing more about.
NOT_LOADED = "Not loaded yet"
NOT_IN_DATABASE = "The step ended without an error, but the data is not in the database"


class Origin(StrEnum):
    """Whether the county had published homes when its first load began."""

    BEGAN_FROM_EMPTY = "began_from_empty"
    ADOPTED = "adopted"


class PartState(StrEnum):
    LOADED = "loaded"
    MISSING = "missing"
    #: The source does not have it. It does not keep the first load open.
    NOT_OFFERED = "not_offered"


@dataclass(frozen=True)
class Part:
    """One part of a county's first load, as the database shows it or a step explains it."""

    key: str
    name: str
    #: The key of the step that loads it.
    step: str
    state: PartState
    reason: str = ""
    #: The tax year that it is judged for, once the county has published homes.
    year: int | None = None
    #: Nothing can load it before another part is there, so its step does not run for it.
    waits: bool = False
    tries: int = 0
    next_try_at: str | None = None

    def __str__(self) -> str:
        words = self.state.replace("_", " ")
        return f"{self.name}: {words}{f': {self.reason}' if self.reason else ''}"


#: Loads the missing parts that it gets. It can return some of them with a state and a reason, for
#: what the database does not show. Such a part, when it stays missing, does not fail the step.
RunStep = Callable[[Sequence[Part], OutputWrapper], Iterable[Part] | None]


@dataclass(frozen=True)
class Step:
    key: str
    name: str
    run: RunStep


@dataclass(frozen=True)
class FirstLoadCounty:
    """What the runner needs from a county, which owns all of it."""

    slug: str
    steps: tuple[Step, ...]
    #: Whether the county has any published home, ready for an outcome or not.
    has_published_homes: Callable[[], bool]
    #: Every part in the order of loading, judged by the database. Only an import that started at
    #: or after the given time can show that the source does not offer something; an earlier one can
    #: have asked before the source had it. With ``None`` no import can. A missing part that the
    #: county knows nothing more about has the reason ``NOT_LOADED``: only then does a stored "not
    #: offered", or the reason of an earlier try, stay.
    parts: Callable[[datetime | None], list[Part]]


class FirstLoadStopped(CommandError):
    """The first load is not finished. The command ends with one line and exit code 1."""


class _LockTakenAgain(Exception):
    """Another runner can have worked while the lock was lost, so what was read is out of date."""


def first_load_counties() -> list[FirstLoadCounty]:
    return [import_string(name) for name in settings.FIRST_LOAD_COUNTIES]


def run_first_loads(counties: Iterable[FirstLoadCounty], out: OutputWrapper) -> None:
    """Load each county in turn. Raises ``FirstLoadStopped`` at the first that is not finished."""
    with _runner_lock(out) as lock:
        for county in counties:
            _CountyRun(county, lock, out).finish()


class _RunnerLock:
    """The lock of the one runner, on a database session of its own.

    The steps use the ordinary connection, which an import can lose and open again.
    """

    def __init__(self, out: OutputWrapper) -> None:
        self._out = out
        self._session = connection.copy()

    def wait(self) -> None:
        waiting = False
        while not self._take():
            if not waiting:
                self._out.write("Another first load is running. Waiting for it to end...")
                waiting = True
            sleep(LOCK_PAUSE)

    def ensure(self) -> bool:
        """Return False when the lock was lost and has been taken again.

        Raises ``FirstLoadStopped`` when another runner has it.
        """
        if self.still_held():
            return True
        if not self._take():
            raise FirstLoadStopped(
                "This first load lost its database session, and another one has started since. "
                "This one stops. If the other one stops too, start the command again."
            )
        # What ended this session, such as a restart of the database, can have ended that one too.
        connection.close()
        self._out.write("The first load lost its database session, and goes on with a new one.")
        return False

    def close(self) -> None:
        self._session.close()

    def still_held(self) -> bool:
        try:
            with self._session.cursor() as cursor:
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                    "AND pid = pg_backend_pid() AND classid = %s AND objid = %s "
                    "AND objsubid = 2 AND granted)",
                    RUNNER_LOCK,
                )
                return bool(cursor.fetchone()[0])
        except Error:
            return False

    def _take(self) -> bool:
        # There is none at first, and a restart of the database ends it, also during a long wait.
        if not self._session.is_usable():
            self._connect()
        # A wait inside ``pg_advisory_lock`` would be an open query, as in ``migrate_in_turn``.
        with self._session.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", RUNNER_LOCK)
            return bool(cursor.fetchone()[0])

    def _connect(self) -> None:
        for tries_left in reversed(range(RECONNECT_TRIES)):
            self._session.close()
            try:
                self._session.ensure_connection()
                return
            except OperationalError:
                if not tries_left:
                    raise
                sleep(1)


@contextmanager
def _runner_lock(out: OutputWrapper) -> Iterator[_RunnerLock]:
    """Hold the runner's lock, once no other runner does. It ends with the process too."""
    lock = _RunnerLock(out)
    try:
        lock.wait()
        yield lock
    finally:
        lock.close()


class _CountyRun:
    """One county's turn in a run."""

    def __init__(self, county: FirstLoadCounty, lock: _RunnerLock, out: OutputWrapper) -> None:
        self._county = county
        self._lock = lock
        self._out = out
        self._title = f"{dict(COUNTY_CHOICES).get(county.slug, county.slug)} first load"
        self._ended: set[str] = set()  # the steps of this run that are not run again in it
        self._awaited: object = None  # the operation whose end this run has said it waits for

    def finish(self) -> None:
        """Load what is missing. Returns only when nothing is."""
        while not self._advance():
            pass

    def _advance(self) -> bool:
        """Read the state afresh and do the next thing. True when the first load is finished."""
        self._lock.ensure()
        # Asked before anything is read: what has the writer now can be about to load a part, or be
        # the step of a runner that lost its lock and then stores that the step ended.
        conflict = _writer_conflict(self._county.slug)
        load = FirstLoad.objects.filter(county=self._county.slug).first()
        if load is not None and load.finished_at is not None:
            self._out.write(
                f"{self._title}: finished on {load.finished_at:%Y-%m-%d}. Nothing to do."
            )
            return True
        parts = _judged(self._county.parts(load.started_at if load else None), load)
        try:
            # First of all, also for a step that is still marked as running: the process can have
            # been killed after the last commit.
            if not _missing(parts):
                self._store_finish(load, parts)
                return True
            if self._waits_for_writer(conflict, load, parts):
                return False
            if load is None:
                load = self._begin(parts)
            step = self._next_step(parts)
            if step is None:
                raise FirstLoadStopped(
                    f"{self._title}: not finished. {_described(_missing(parts))}. "
                    "Start the command again to try what is missing."
                )
            self._run(step, load, parts)
        except _LockTakenAgain:
            pass
        return False

    def _store(self, load: FirstLoad, parts: Sequence[Part]) -> None:
        load.parts = [asdict(part) for part in parts]
        if not self._lock.ensure():
            raise _LockTakenAgain
        load.save()

    def _store_end(self, step: Step, parts: Sequence[Part]) -> None:
        """Store what a step left, and that it ended by itself.

        When the lock was lost, another runner can have found every part and finished. It changes
        nothing else while a step is marked, so a mark that is still there is this runner's.
        """
        self._ensure_after(step)
        if not self._marked(step).update(running_step="", parts=[asdict(part) for part in parts]):
            raise _LockTakenAgain

    def _ensure_after(self, step: Step) -> None:
        """Check the lock once a step has ended by itself.

        A runner that has to stop here clears its mark first, or the step would count as cut off.
        """
        try:
            self._lock.ensure()
        except FirstLoadStopped:
            connection.close()  # what ended the lock's session can have ended this one too
            self._marked(step).update(running_step="")
            raise

    def _marked(self, step: Step) -> QuerySet[FirstLoad]:
        return FirstLoad.objects.filter(county=self._county.slug, running_step=step.key)

    def _store_finish(self, load: FirstLoad | None, parts: Sequence[Part]) -> None:
        load = load or self._new_load()
        load.running_step = ""
        load.finished_at = timezone.now()
        self._store(load, parts)
        self._write_parts("finished", parts)

    def _write_parts(self, state: str, parts: Sequence[Part]) -> None:
        self._out.write(f"{self._title}: {state}.")
        for part in parts:
            self._out.write(f"  {part}")

    def _new_load(self) -> FirstLoad:
        adopted = self._county.has_published_homes()
        return FirstLoad(
            county=self._county.slug,
            origin=Origin.ADOPTED if adopted else Origin.BEGAN_FROM_EMPTY,
        )

    def _begin(self, parts: Sequence[Part]) -> FirstLoad:
        load = self._new_load()
        if load.origin == Origin.ADOPTED:
            state = "the county has published homes, which stay; loading what is missing"
        elif leftovers := _leftovers(self._county.slug):
            raise FirstLoadStopped(
                f"{self._title}: the county has no published homes, but it has "
                f"{', '.join(leftovers)}. Nothing was removed and nothing was loaded, because this "
                "command cannot clear a county yet. Import its homes with its own command, then "
                "start this one again: it keeps what is there and loads the rest."
            )
        else:
            state = "the county is empty; loading everything"
        self._store(load, parts)
        self._write_parts(state, parts)
        return load

    def _waits_for_writer(
        self, conflict: WriterConflict | None, load: FirstLoad | None, parts: Sequence[Part]
    ) -> bool:
        """Wait a moment while another import of the county runs, and say so once.

        Raises ``FirstLoadStopped`` when a step of this first load was cut off, or when another
        import stopped without giving the county back.
        """
        if conflict is not None and not conflict.uncertain:
            if self._awaited != conflict.operation_id:
                self._awaited = conflict.operation_id
                self._out.write(
                    f"{self._title}: waiting for import {conflict.operation_id} of this county."
                )
            sleep(WRITER_PAUSE)
            return True
        if load is not None and load.running_step:
            raise FirstLoadStopped(
                f"{self._title}: the {self._step(load.running_step).name} was cut off. Nothing was "
                "removed and nothing was loaded, because this command cannot start a county over "
                f"yet. {_described(_missing(parts))}. Load what is missing with the county's own "
                "commands, as the section on this command in "
                f"docs/guides/import-facts/{self._county.slug}.md says. When they are refused "
                "with 'Recovery required', recover the county writer in Django admin first. Once "
                "nothing is missing, this command stores the first load as finished."
            )
        if conflict is not None:
            raise FirstLoadStopped(f"{self._title}: {conflict} Nothing was removed.")
        return False

    def _step(self, key: str) -> Step:
        return next(step for step in self._county.steps if step.key == key)

    def _next_step(self, parts: Sequence[Part]) -> Step | None:
        wanted = {part.step for part in _missing(parts) if not part.waits} - self._ended
        return next((step for step in self._county.steps if step.key in wanted), None)

    def _run(self, step: Step, load: FirstLoad, parts: Sequence[Part]) -> None:
        """Run one step and store what it left. Raises ``FirstLoadStopped`` when it failed.

        An interruption leaves the mark of the running step, as a kill does.
        """
        tried = [part for part in _missing(parts) if part.step == step.key and not part.waits]
        load.running_step = step.key
        self._store(load, parts)
        self._out.write(f"{self._title}: {step.name}...")
        explained: Iterable[Part] | None = None
        failure = ""
        refused = False
        try:
            explained = step.run(tried, self._out)
        except Exception as exc:
            if interruption_behind(exc) is not None:
                raise
            refused = isinstance(exc, WriterConflict) and not exc.uncertain
            failure = storable(str(exc)) or type(exc).__name__
        # The step can have lost the session. The next query then opens a new one.
        connection.close()
        self._ensure_after(step)  # which waits for a database that restarts
        if refused:
            # Another import came first. That is no try, and the next turn waits for it.
            self._store_end(step, parts)
            return
        self._ended.add(step.key)
        try:
            found = self._county.parts(load.started_at)
        except (OperationalError, InterfaceError):  # a lost session, which is no cut-off step
            connection.close()
            self._ensure_after(step)
            found = self._county.parts(load.started_at)
        parts = _judged(
            found,
            load,
            tried={part.key for part in tried},
            explained=explained or (),
            failure=failure or NOT_IN_DATABASE,
        )
        self._store_end(step, parts)
        left = [part for part in _missing(parts) if part.step == step.key and not part.waits]
        unexplained = {part.key for part in left} - {part.key for part in explained or ()}
        if _missing(parts):
            self._write_parts(f"{step.name} ended", parts)
        if not left and failure:
            self._out.write(
                f"  None of its parts is missing, although it ended with an error: {failure}"
            )
        if unexplained:
            raise FirstLoadStopped(
                f"{self._title}: the {step.name} failed. {_described(left)}. "
                "Start the command again to try what is missing."
            )


def _missing(parts: Iterable[Part]) -> list[Part]:
    return [part for part in parts if part.state is PartState.MISSING]


def _described(parts: Iterable[Part]) -> str:
    """Name the parts, those with one reason together."""
    names: dict[str, list[str]] = {}
    for part in parts:
        names.setdefault(part.reason, []).append(part.name)
    return "; ".join(f"Missing: {', '.join(named)} ({why})" for why, named in names.items())


def _judged(
    found: Iterable[Part],
    load: FirstLoad | None,
    *,
    tried: Iterable[str] = (),
    explained: Iterable[Part] = (),
    failure: str = "",
) -> list[Part]:
    """Add to what the county found what only the stored state or the step that just ran knows.

    Both can only explain a missing part, and only for the year that is published now. A reason of
    the county's own is newer than the stored state.
    """
    stored = {
        (part["key"], part["year"]): Part(**{**part, "state": PartState(part["state"])})
        for part in (load.parts if load else ())
    }
    reports = {(part.key, part.year): part for part in explained}
    judged = []
    for part in found:
        before = stored.get((part.key, part.year), part)
        part = replace(part, tries=before.tries, next_try_at=before.next_try_at)
        if part.state is PartState.MISSING and not part.waits:
            if part.key in tried:
                report = reports.get((part.key, part.year), replace(part, reason=failure))
                part = replace(
                    part, state=report.state, reason=report.reason, tries=before.tries + 1
                )
            elif part.reason == NOT_LOADED and (
                before.state is PartState.NOT_OFFERED
                or (before.state is PartState.MISSING and before.tries)
            ):
                part = replace(part, state=before.state, reason=before.reason)
        judged.append(part)
    return judged


def _leftovers(county: str) -> list[str]:
    """Name what a county without published homes still has."""
    tables = registration_for(county).port.tables
    found = [
        str(model._meta.verbose_name_plural)
        for model in dict.fromkeys((*tables.models, *TAX_MODELS))
        if model._default_manager.filter(
            **({"county": county} if model in TAX_MODELS else {})
        ).exists()
    ]
    if (
        ImportCandidate.objects.filter(county=county)
        .exclude(
            state__in=(
                CandidateState.REJECTED,
                CandidateState.PUBLISHED,
                CandidateState.SUPERSEDED,
            )
        )
        .exists()
    ):
        found.append("an unpublished import candidate")
    return found


def _writer_conflict(county: str) -> WriterConflict | None:
    """Who holds the county writer now, if anyone.

    An import that stopped without giving the county back is named only when several looks in a row
    find the same one.
    """
    stopped: WriterConflict | None = None
    looks = 0
    while looks < STOPPED_WRITER_LOOKS:
        if stopped is not None:
            sleep(1)
        try:
            ensure_writer_free(county)
            return None
        except WriterConflict as conflict:
            if not conflict.uncertain:
                return conflict
            same = stopped is not None and stopped.operation_id == conflict.operation_id
            looks = looks + 1 if same else 1
            stopped = conflict
    return stopped
