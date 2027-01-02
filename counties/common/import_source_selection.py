"""Choose the source files an Import operation starts from, and notice any newer it leaves behind.

It gives the active operation those files, as a working copy or to read in place. It also names the
copies that the next operation may start from, describes every copy still on disk, and finds the
rejected candidate that held a file in use.

An operation's downloads and extractions stay in its own working copy, so the base root an
operator fills can hold an older version of a file than an earlier operation's retained copy.
"""

import os
import shutil
import tempfile
import zlib
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID
from zipfile import BadZipFile, ZipFile

from django.db.models import Case, Q, QuerySet, When
from django.db.models.functions import Coalesce

from counties.common.import_source_digests import (
    PART_SUFFIX,
    carry_digests,
    file_digest,
    tree_digests,
)
from counties.common.import_states import CandidateState, LegacyOperationStatus, OperationStatus
from counties.common.import_writers import active_operation
from counties.common.models import ImportCandidate, ImportOperation

SOURCES_REUSABLE = "sources_reusable"
"""Evidence key a county sets on an operation it rejects without any doubt about its files."""

_RECOVERY = "recovery"
"""The intent of an operation that prepares a recovery candidate."""

CAN_BE_REJECTED = (
    CandidateState.PREPARED,
    CandidateState.AWAITING_REVIEW,
    CandidateState.APPROVED,
    CandidateState.BLOCKED,
)
"""The states of a candidate that waits or is blocked. No import starts from its files once it is
rejected, so the import before it can count again."""

_NAMED_PATHS = 5
"""How many changed files of one kind an error names."""

_Copy = Callable[[str | os.PathLike[str], str | os.PathLike[str]], object]


def working_root(root: Path, operation_id: UUID | str) -> Path:
    return root / ".imports" / str(operation_id)


def recorded_as(folder: Path, recorded: Collection[str]) -> str:
    """The path under which ``recorded`` holds ``folder``: its own, or another that leads there.

    Import evidence names a folder by the path that its import used. When ``recorded`` does
    not hold the folder, this is the folder's own path.
    """
    own = str(folder)
    if own in recorded:
        return own
    place = folder.resolve()
    return next((path for path in recorded if Path(path).resolve() == place), own)


def _link_file(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
    """Stand a link to ``source`` at ``target``, for a caller that only reads."""
    os.symlink(os.path.abspath(source), target)


def size_and_checksum(path: Path) -> tuple[int, int]:
    """The size and CRC-32 of a file, as a zip's directory records them for its members."""
    size = checksum = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            checksum = zlib.crc32(chunk, checksum)
    return size, checksum


def zip_members(archive: Path) -> set[tuple[int, int]]:
    """The size and CRC-32 of each file in a zip, from its directory alone.

    A zip that cannot be read holds nothing.
    """
    try:
        with ZipFile(archive) as zipped:
            return {(info.file_size, info.CRC) for info in zipped.infolist() if not info.is_dir()}
    except (BadZipFile, NotImplementedError, OSError, ValueError):
        # ValueError covers a member name that cannot be decoded.
        return set()


def storable(text: str) -> str:
    """Escape what PostgreSQL cannot store: a NUL byte, and what is not valid UTF-8.

    A terminal refuses the second too. It comes from a file name.
    """
    return text.encode("utf-8", "backslashreplace").decode().replace("\0", r"\x00")


def name_files(paths: Collection[str]) -> str:
    """Name the first few of ``paths``, and count the others."""
    first = storable(", ".join(sorted(paths)[:_NAMED_PATHS]))
    others = len(paths) - _NAMED_PATHS
    return f"{first} and {others} more" if others > 0 else first


def _refuse_undecodable_names(root: Path, paths: Collection[str]) -> None:
    """Raise for a path below ``root`` that is not valid UTF-8, naming the file or folder to blame.

    PostgreSQL cannot store such a name in the evidence, nor in an error unless it is escaped.
    """
    for path in sorted(paths):
        for place in (Path(path), *Path(path).parents):
            try:
                place.name.encode()
            except UnicodeEncodeError:
                named = os.fsencode(root / place).decode("utf-8", "backslashreplace")
                kind = "file" if place == Path(path) else "folder"
                raise RuntimeError(
                    f"The name of {named} is not valid UTF-8. "
                    f"Rename or remove the {kind}, then import again."
                ) from None


_EFFECTIVE_AT = Case(When(intent=_RECOVERY, then="candidate__published_at"), default="started_at")
"""When an operation took effect: a recovery when its candidate is published, and any other as it
starts. It is null for a recovery that is not applied yet."""


def _last_effective_first(operations: QuerySet[ImportOperation]) -> QuerySet[ImportOperation]:
    """Order operations by when they took effect, newest first, without those that have not yet."""
    return (
        operations.alias(effective_at=_EFFECTIVE_AT)
        .filter(effective_at__isnull=False)
        .order_by("-effective_at")
    )


def _reusable_operations(county: str) -> QuerySet[ImportOperation]:
    """The operations whose files a later one may start from, the last to take effect first.

    A candidate gets one of the states listed for a failed operation only when all its files were
    loaded, so what failed came after: usually its publication.
    """
    reusable = ImportOperation.objects.filter(
        Q(
            status__in=(
                OperationStatus.COMPLETED,
                OperationStatus.COMPLETED_WITH_WARNINGS,
                OperationStatus.PARTIAL,
                OperationStatus.PUBLISHED,
                LegacyOperationStatus.VALIDATED,
                OperationStatus.PREPARED,
                OperationStatus.AWAITING_REVIEW,
            )
        )
        | Q(**{"status": OperationStatus.FAILED, f"evidence__{SOURCES_REUSABLE}": True})
        | Q(
            status=OperationStatus.FAILED,
            candidate__state__in=(
                CandidateState.PREPARED,
                CandidateState.AWAITING_REVIEW,
                CandidateState.APPROVED,
                CandidateState.PUBLISHED,
            ),
        ),
        county=county,
    ).exclude(candidate__state__in=(CandidateState.REJECTED, CandidateState.SUPERSEDED))
    return _last_effective_first(reusable)


@dataclass(frozen=True)
class RetainedCopy:
    """What one operation recorded about its working copy of a base root."""

    operation: ImportOperation
    path: Path
    base_digests: dict[str, str]
    #: ``None`` when the operation could not read its copy as it ended.
    digests: dict[str, str] | None
    reused_id: str | None
    #: The digests of the files that a recovery replayed. ``None`` for any other operation.
    replayed: frozenset[str] | None

    @classmethod
    def of(cls, operation: ImportOperation, root: Path) -> "RetainedCopy | None":
        """Return ``None`` when the operation started no working copy from ``root``."""
        path = working_root(root, operation.pk)
        base_sources = operation.evidence.get("base_sources", {})
        base_digests = base_sources.get(recorded_as(root, base_sources))
        working_sources = operation.evidence.get("working_sources", [])
        # A recovery prepared before #357 recorded a working copy without its base root.
        if recorded_as(path, working_sources) not in working_sources or base_digests is None:
            return None
        retained = operation.evidence.get("retained_source_digests", {})
        reused_from = operation.evidence.get("reused_from", {})
        recovery = operation.evidence.get("recovery")
        return cls(
            operation,
            path,
            base_digests,
            retained.get(recorded_as(path, retained)),
            reused_from.get(recorded_as(root, reused_from)),
            frozenset(item["sha256"] for item in recovery["sources"]) if recovery else None,
        )

    @property
    def is_lost(self) -> bool:
        """Say whether its files are gone, or were not recorded as its operation ended."""
        return self.digests is None or not self.path.exists()

    @property
    def may_be_elsewhere(self) -> bool:
        """Say whether the operation may have started from another folder than this base root.

        When true, it recorded the base root under another path that leads here today, and its
        copy is not here: the copy was removed since, or that path led to another folder then. A
        copy recorded under this very path never counts, though a link in it can have moved too.
        """
        recorded = self.operation.evidence["working_sources"]
        return str(self.path) not in recorded and not self.path.is_dir()


def _replaced_files(county: str, recovery: Mapping[str, Any]) -> dict[str, Path]:
    """The recorded files of the datasets that a recovery replaced, by digest.

    ``recovery``, and each one applied before it, replaces the datasets published after the one
    it restores. A file that the restored dataset has too, or that was published again since, is
    not among them.
    """
    restored_by_a_recovery = Case(
        When(operation__intent=_RECOVERY, then="operation__evidence__recovery__source_candidate_id")
    )
    datasets = ImportCandidate.objects.filter(
        county=county, state__in=(CandidateState.PUBLISHED, CandidateState.SUPERSEDED)
    ).order_by(
        # Datasets published before ``published_at`` was added have none, and are the oldest.
        Coalesce("published_at", "created_at")
    )
    history: list[tuple[Any, list[dict[str, Any]], str | None]] = [
        *datasets.values_list("pk", "sources", restored_by_a_recovery),
        (None, recovery["sources"], recovery["source_candidate_id"]),
    ]
    places = {str(pk): place for place, (pk, _, _) in enumerate(history)}
    replaced: dict[str, Path] = {}
    for place, (_, sources, restored) in enumerate(history):
        if restored is not None:
            for _, later, _ in history[places[restored] + 1 : place]:
                replaced |= {item["sha256"]: Path(item["path"]) for item in later}
        for item in sources:
            replaced.pop(item["sha256"], None)
    return replaced


class SourceSelection:
    """The files an operation starts from: the base root's, a prior copy's, or some of each.

    A base file added, changed or removed since the prior operation wins, and every other file
    is the prior copy's. ``extracted`` says that each folder directly under the root holds what
    came out of archives, so its files are compared and taken together: files of two
    extractions are never mixed.

    A ``recovery``, the entry of that name in its operation's evidence, starts from the same
    files less the units that ``_units_left_out`` names, on either side.
    """

    def __init__(
        self,
        county: str,
        root: Path,
        *,
        extracted: bool,
        recovery: Mapping[str, Any] | None = None,
    ):
        self._county = county
        self._recovery = recovery
        self.root = root
        self._extracted = extracted
        self.base_digests = tree_digests(root, self._is_whole)
        _refuse_undecodable_names(root, self.base_digests)
        #: The copy that ``choose_sources`` found for it, whatever became of that copy.
        self.found: RetainedCopy | None = None
        self.prior: RetainedCopy | None = None
        self.unavailable: ImportOperation | None = None
        #: How the copy to start from differs from what its operation left. An import then stops.
        self.damage = ""
        self.damaged: RetainedCopy | None = None
        self._from_base: set[str] = set()
        self._left_out = _replaced_files(county, recovery) if recovery else {}
        self._base_left_out = self._units_left_out(root, self.base_digests)

    def _is_whole(self, path: str) -> bool:
        """Say whether ``path`` can be a source: a download in progress is not one.

        The rule holds for a download folder, not for a folder of extracted files.
        """
        return self._extracted or not path.endswith(PART_SUFFIX)

    def _unit(self, path: str) -> str:
        """Name what ``path`` is compared as part of: its top folder, or the file alone."""
        return path.split(os.sep, 1)[0] if self._extracted else path

    @cached_property
    def _folders_left_out(self) -> list[dict[Path, int]]:
        """The size of each extracted file left out, by the folder that it was loaded from.

        A file whose size cannot be read counts as gone.
        """
        folders: defaultdict[Path, dict[Path, int]] = defaultdict(dict)
        for path in self._left_out.values():
            if path.suffix.lower() == ".zip":
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            folders[path.parent][path] = size
        return list(folders.values())

    def _zips_a_folder_left_out(self, path: Path) -> bool:
        """Say whether ``path`` is a zip of the extracted files that a dataset was loaded from.

        An import that loaded extracted files without their zip recorded no digest of it. The
        comparison needs those files still to be on disk and unchanged. One that is there but
        cannot be read counts as held by a zip with a member of its size: leaving out a zip too
        many is safe, and keeping one too many can load the replaced dataset.
        """
        if path.suffix.lower() != ".zip" or not self._folders_left_out:
            return False
        members = zip_members(path)
        sizes = {size for size, _ in members}

        def holds(file: Path) -> bool:
            try:
                return size_and_checksum(file) in members
            except OSError:
                return True

        return any(
            all(size in sizes and holds(file) for file, size in files.items())
            for files in self._folders_left_out
        )

    def _units_left_out(self, folder: Path, digests: dict[str, str]) -> set[str]:
        """Name the units of ``folder`` that hold a file of a dataset the recovery leaves out."""
        return {
            self._unit(path)
            for path, digest in digests.items()
            if digest in self._left_out or self._zips_a_folder_left_out(folder / path)
        }

    def _changed_units(self, prior: RetainedCopy) -> set[str]:
        now, then = self.base_digests, prior.base_digests
        return {self._unit(path) for path in now.keys() | then if now.get(path) != then.get(path)}

    def _follows_a_recovery(self, copy: RetainedCopy | None) -> bool:
        """Say whether ``copy`` goes back to a recovery's, which can leave out base files."""
        copies = {str(each.operation.pk): each for each in self._retained_copies}
        while copy is not None and copy.replayed is None:
            copy = copies.get(copy.reused_id or "")
        return copy is not None

    def _damage(self, prior: RetainedCopy, held: dict[str, str]) -> str:
        """Name the files in which ``prior``'s copy differs from the ``held`` ones it was left with.

        Empty when it holds them still. A recovery, which goes on without a damaged copy, also
        counts one with a file that cannot be read.
        """
        try:
            now = tree_digests(prior.path)
        except OSError:
            if self._recovery is None:
                raise
            return "a file cannot be read"
        kinds = {
            "missing": held.keys() - now,
            "changed": {path for path in held.keys() & now if held[path] != now[path]},
            "added": now.keys() - held,
        }
        return "; ".join(f"{kind}: {name_files(paths)}" for kind, paths in kinds.items() if paths)

    def start_from(self, prior: RetainedCopy) -> None:
        """Take what ``prior`` kept wherever the base root is as that operation found it.

        It takes nothing, and says so in ``unavailable`` or ``damage``, when that copy is lost
        or differs from what its operation left.
        """
        changed = self._changed_units(prior)
        held = prior.digests
        if (
            changed
            and held is not None
            and changed.issuperset(map(self._unit, held))
            and (
                changed.issuperset(map(self._unit, self.base_digests))
                or not self._follows_a_recovery(prior)
            )
        ):
            return  # the base root replaces everything that copy held or left out
        lost = prior.is_lost
        if held is not None and not lost and (damage := self._damage(prior, held)):
            if self._recovery is None:
                self.damaged, self.damage = prior, damage
                return
            lost = True  # a recovery replays files of its own, so it needs no intact copy
        if lost:
            # A copy that was already empty when its operation ended has lost nothing.
            self.unavailable = prior.operation if held != {} else None
            return
        self.prior = prior
        # The base root's version stands in for one that is left out of the copy.
        self._from_base = changed | self._units_left_out(prior.path, held or {})

    def _is_from_copy(self, path: str) -> bool:
        return self.prior is not None and self._unit(path) not in self._from_base

    def _is_from_base(self, path: str) -> bool:
        return not self._is_from_copy(path) and self._unit(path) not in self._base_left_out

    @property
    def only_added(self) -> bool:
        """Say whether ``damage`` is nothing but added files, so that none is lost."""
        return self.damage.startswith("added: ")

    @property
    def from_base(self) -> frozenset[str]:
        """The files, or folders of extracted files, that differ in the base root since ``prior``.

        For a recovery they include those that it leaves out of ``prior``'s copy.
        """
        return frozenset(self._from_base)

    @property
    def removed_from_base(self) -> frozenset[str]:
        """The files, or whole folders of extracted files, that the base root held for ``found``.

        None of them is there now, and neither side supplies them.
        """
        if self.found is None:
            return frozenset()
        now, then = (
            frozenset(map(self._unit, paths))
            for paths in (self.base_digests, self.found.base_digests)
        )
        return then - now

    @property
    def folder(self) -> Path | None:
        """The one folder that holds the selected files and no other source, if there is one."""
        if self.prior is None:
            return None if self._base_left_out else self.root
        return None if self._from_base else self.prior.path

    def digest(self, path: str) -> str | None:
        """The digest of the selected version of a file, by its path under the root."""
        if self.prior is None or self._unit(path) in self._from_base:
            return self.base_digests.get(path)
        return (self.prior.digests or {}).get(path)

    def copy_to(self, target: Path, copy: _Copy) -> None:
        if self.prior is not None:
            self._copy(self.prior.path, target, copy, self._is_from_copy)
        if self.prior is None or self._from_base:
            self._copy(self.root, target, copy, self._is_from_base)

    def _copy(
        self, source_root: Path, target: Path, copy: _Copy, wanted: Callable[[str], bool]
    ) -> None:
        def taken(path: str) -> bool:
            return self._is_whole(path) and wanted(path)

        def unwanted(directory: str, names: list[str]) -> set[str]:
            # A folder below can be another command's base root, with working copies of its own.
            folder = Path(directory)
            return {
                name
                for name in names
                if name == ".imports"
                or not (folder / name).is_dir()
                and not taken(str((folder / name).relative_to(source_root)))
            }

        for source in source_root.iterdir():
            if source.name == ".imports":
                continue
            if source.is_dir():
                if self._extracted and not taken(source.name):
                    continue
                shutil.copytree(
                    source,
                    target / source.name,
                    ignore=unwanted,
                    copy_function=copy,
                    dirs_exist_ok=True,
                )
            elif taken(source.name):
                copy(source, target / source.name)
        carry_digests(source_root, target, taken)

    @cached_property
    def _retained_copies(self) -> list[RetainedCopy]:
        """Every earlier operation's copy of the root, the last to take effect first."""
        operations = _last_effective_first(
            ImportOperation.objects.filter(county=self._county, finished_at__isnull=False)
        )
        copies = (RetainedCopy.of(operation, self.root) for operation in operations)
        return [copy for copy in copies if copy is not None]

    @cached_property
    def _known_here(self) -> set[str]:
        """The ids of operations that count as from here, because one that counts reused their copy.

        An operation reuses only a copy that is on disk in its own base root. So a copy that is
        gone, as after a source cleanup, still counts when a chain of reuse leads to it.
        """
        known: set[str] = set()
        for copy in self._retained_copies:
            if copy.reused_id and not self._may_be_elsewhere(copy, known):
                known.add(copy.reused_id)
        return known

    @staticmethod
    def _may_be_elsewhere(copy: RetainedCopy, known_here: set[str]) -> bool:
        return copy.may_be_elsewhere and str(copy.operation.pk) not in known_here

    def _started_with(self, copy: RetainedCopy, path: str) -> str | None:
        """The digest of the version of a file that ``copy``'s operation started from."""
        base = copy.base_digests.get(path)
        prior = next(
            (other for other in self._retained_copies if str(other.operation.pk) == copy.reused_id),
            None,
        )
        if prior is None or prior.base_digests.get(path) != base:
            return base
        return (prior.digests or {}).get(path)

    def newer_version(self, path: str) -> str | None:
        """Describe the version of a file downloaded after the selected one, if there is one.

        ``None`` when the base file changed since that download: an operator chose it. An
        operation that may have started from another folder is no proof of such a change, nor of
        when the selected version was downloaded, so this can then name an older version.
        """
        # The recoveries applied after the operation that the loop has reached. One is the reason
        # only if it was prepared before that operation, or is known to have left the download out.
        recoveries: list[RetainedCopy] = []
        for copy in self._retained_copies:
            if copy.base_digests.get(path) != self.base_digests.get(path):
                if self._may_be_elsewhere(copy, self._known_here):
                    continue  # it can be another folder's file that differs
                return None
            held = (copy.digests or {}).get(path)
            # A recovery chose the files it replayed, even one that it had started with.
            carried_over = (
                held == self._started_with(copy, path)
                if copy.replayed is None
                else held not in copy.replayed
            )
            if held is None or carried_over:
                if copy.replayed is not None:
                    recoveries.append(copy)
                continue
            if held == self.digest(path):
                if self._may_be_elsewhere(copy, self._known_here):
                    continue  # it can have been downloaded into another folder
                return None
            operation = copy.operation
            if not _reusable_operations(self._county).filter(pk=operation.pk).exists():
                candidate = ImportCandidate.objects.filter(operation=operation).first()
                ended = candidate.state if candidate else operation.status
                reason = f"the files of an import that ended {ended} are not reused"
            elif any(
                (later.digests or {}).get(path) != held
                and (
                    later.operation.started_at < operation.started_at
                    or (later.digests is not None and self._started_with(later, path) == held)
                )
                for later in recoveries
            ):
                reason = "a recovery import applied since then does not use it"
            else:
                reason = "a retained copy that held it was unavailable"
            return (
                f"{copy.path / path} (SHA-256 {held}), which import {operation.pk} downloaded "
                f"later: {reason}"
            )
        return None


def _copies_in_reach(county: str, root: Path) -> set[Path]:
    """Name the copies of ``root`` that an import can start from, now or after a rejection.

    That is the one that ``copy_to_start_from`` finds and, while its import's candidate can still
    be rejected, the one before it, and so on. A lost one counts, because an import does not go
    on to the copy before it.
    """
    states = dict(
        ImportCandidate.objects.filter(county=county).values_list("operation_id", "state")
    )
    reached: set[Path] = set()
    for operation in _reusable_operations(county):
        copy = RetainedCopy.of(operation, root)
        if copy is None or copy.may_be_elsewhere:
            continue
        reached.add(copy.path)
        if states.get(operation.pk) not in CAN_BE_REJECTED:
            break
    return reached


def copy_to_start_from(
    county: str, root: Path, *, besides: UUID | None = None
) -> RetainedCopy | None:
    """Find the copy of ``root`` that an import starts from, unless ``root`` replaced it all.

    ``besides`` is the operation that asks, if there is one.

    A missing copy that was recorded under another path may belong to another folder, so it is
    passed over. When every copy found is such a one, the newest is the result after all, and can
    then be reported as unavailable.
    """
    doubtful: RetainedCopy | None = None
    operations = _reusable_operations(county)
    if besides is not None:
        operations = operations.exclude(pk=besides)
    for operation in operations:
        copy = RetainedCopy.of(operation, root)
        if copy is None:
            continue
        if not copy.may_be_elsewhere:
            return copy
        doubtful = doubtful or copy
    return doubtful


def choose_sources(
    county: str,
    root: Path,
    *,
    extracted: bool,
    recovery: Mapping[str, Any] | None = None,
    besides: UUID | None = None,
) -> SourceSelection:
    """Choose what an import starts from for ``root``, and record nothing.

    It reads every file in ``root`` and in the copy found, and raises ``OSError`` for one that
    cannot be read. A name in ``root`` that is not valid UTF-8 is a ``RuntimeError``.
    See ``SourceSelection`` and ``copy_to_start_from`` for the arguments.
    """
    selection = SourceSelection(county, root, extracted=extracted, recovery=recovery)
    # Reading the base root can take minutes, so another import can have ended since.
    selection.found = copy_to_start_from(county, root, besides=besides)
    if selection.found is not None:
        selection.start_from(selection.found)
    return selection


def _select_sources(
    operation: ImportOperation, root: Path, *, extracted: bool, fallback: str
) -> SourceSelection:
    """Choose what ``operation`` starts from for ``root``, recording it in the evidence.

    ``fallback`` ends the warning given when the prior copy is unavailable, saying what the
    caller does instead. There is none for a copy that ``copy_to_start_from`` passed over.
    ``newer_version`` can still report a later download that it held, but it is asked only about
    archives in a download folder, not about extracted files.
    """
    evidence: dict[str, dict[str, Any]] = operation.evidence
    selection = choose_sources(
        operation.county,
        root,
        extracted=extracted,
        recovery=evidence.get("recovery"),
        besides=operation.pk,
    )
    if selection.damaged is not None:
        raise RuntimeError(
            f"Retained source files changed or are unavailable: {selection.damaged.operation.pk}. "
            f"In {selection.damaged.path}, {selection.damage}. "
            'See "Old import files" in docs/guides/DATABASE.md'
        )
    if selection.unavailable is not None:
        operation.warnings.append(
            f"Retained sources of {selection.unavailable.pk} are unavailable; {fallback}"
        )
    if selection.prior is not None:
        evidence.setdefault("reused_from", {})[str(root)] = str(selection.prior.operation.pk)
    evidence.setdefault("base_sources", {})[str(root)] = selection.base_digests
    return selection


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
    return working_root(root, active_operation().pk)


def _hold(operation: ImportOperation, folder: Path, selection: SourceSelection) -> None:
    """Remember what ``folder`` was filled from.

    ``put_back_folder`` and ``warn_of_newer_version`` ask for it.
    """
    operation.source_selections = {**(operation.source_selections or {}), folder: selection}


def read_only_source_root(root: Path, *, extracted: bool = False) -> AbstractContextManager[Path]:
    """Give the files ``working_source_root`` would copy, without copying them.

    They are in the base root, another operation's retained copy or, when neither holds exactly
    these files, a temporary folder of links to them, so the caller must not change them. The
    operation records no working source, so no later operation reuses it.

    Requires an active ``county_writer(operation)`` reservation; raises ``FencedWriter`` otherwise.
    """
    operation = active_operation()
    selection = _select_sources(operation, root, extracted=extracted, fallback="read the base root")
    return _read_in_place(operation, selection)


@contextmanager
def _read_in_place(operation: ImportOperation, selection: SourceSelection) -> Iterator[Path]:
    if selection.folder is not None:
        _hold(operation, selection.folder, selection)
        yield selection.folder
        return
    with tempfile.TemporaryDirectory() as links:
        selection.copy_to(Path(links), _link_file)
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
    operation = active_operation()
    working = working_root(root, operation.pk)
    if not working.exists():
        selection = _select_sources(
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


def put_back_folder(folder: Path) -> None:
    """Fill ``folder`` again with the files that the active operation started from there.

    ``folder`` is directly below a working copy of that operation, which has removed it. The next
    import starts from this copy.

    The files come from where ``working_source_root`` took them, and nothing is selected or recorded
    again. One that came from the base root is therefore put back as it is there now, and the next
    import still sees that it changed. The folder stays absent when there is none in that place.

    Requires an active ``county_writer(operation)`` reservation; raises ``FencedWriter`` otherwise.
    """
    selection = (active_operation().source_selections or {}).get(folder.parent)
    if selection is None:
        raise ValueError(f"No source files were selected for {folder.parent}")
    if folder.exists():
        raise FileExistsError(f"Still exists: {folder}")
    with tempfile.TemporaryDirectory() as links:
        selection.copy_to(Path(links), _link_file)
        started_from = Path(links) / folder.name
        if started_from.exists():
            shutil.copytree(started_from, folder)


def warn_of_newer_version(archive: Path) -> str | None:
    """Warn of a newer version of ``archive``, and of a rejected candidate that held it.

    Call it with the archive an import is about to use, once any download has ended. The
    warning is recorded on the operation and returned, so the caller can show it. One warning
    gives each reason that applies: the version that another import downloaded later, unless
    the file in the base root has changed since, and the candidate that
    ``_rejected_candidate_with`` finds. There is none when ``archive`` is not the version the
    operation started from.

    Requires an active ``county_writer(operation)`` reservation; raises ``FencedWriter`` otherwise.
    """
    operation = active_operation()
    for folder, selection in (operation.source_selections or {}).items():
        if not archive.is_file() or not archive.is_relative_to(folder):
            continue
        path = str(archive.relative_to(folder))
        digest = file_digest(archive)
        if digest != selection.digest(path):
            return None
        newer = selection.newer_version(path)
        rejected = _rejected_candidate_with(operation.county, archive.name, digest)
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


@dataclass(frozen=True)
class KeptFolder:
    """A working copy that is still on disk, and what is known about the import that made it."""

    path: Path
    #: ``None`` when no import of the county has the folder's name as its id.
    operation: ImportOperation | None = None
    candidate: ImportCandidate | None = None
    #: The digests of its files as its import ended.
    digests: Mapping[str, str] = field(default_factory=dict)
    #: Why no later import can start from it. ``None`` when one can.
    unused_because: str | None = "no import of the county has this id"


def kept_folders(county: str, root: Path) -> list[KeptFolder]:
    """Describe each working copy of ``root`` on disk, the last to take effect first.

    A recovery that is not applied is placed by its start. A folder of no known import comes last.
    """
    parent = root / ".imports"
    paths = [path for path in parent.iterdir() if path.is_dir()] if parent.is_dir() else []
    ids = [path.name for path in paths if _is_id(path.name)]
    known = {
        str(operation.pk): operation
        for operation in ImportOperation.objects.filter(county=county, pk__in=ids)
        .annotate(effective_at=_EFFECTIVE_AT)
        .order_by(Coalesce("effective_at", "started_at").desc())
    }
    # Not their evidence and sources: they can be tens of megabytes a candidate.
    candidates = {
        str(candidate.operation_id): candidate
        for candidate in ImportCandidate.objects.filter(operation__in=known).only(
            "operation", "state", "published_at"
        )
    }
    reusable = {
        str(pk)
        for pk in _reusable_operations(county).filter(pk__in=known).values_list("pk", flat=True)
    }

    reached = _copies_in_reach(county, root)

    def describe(name: str, operation: ImportOperation) -> KeptFolder:
        copy = RetainedCopy.of(operation, root)
        candidate = candidates.get(name)
        if name in reusable:
            if copy is None:
                reason = "it recorded no copy of this folder to start from"
            elif copy.is_lost:
                reason = "it has not recorded its files"
            elif copy.path not in reached:
                reason = "an import that took effect later counts instead"
            else:
                reason = None
        elif operation.finished_at is None:
            reason = "it has not recorded how it ended"
        elif operation.effective_at is None:
            reason = "it is a recovery import that is not applied"
        else:
            reason = f"it ended {operation.status}"
            if candidate is not None:
                reason += f" and its candidate is {candidate.state}"
        return KeptFolder(
            working_root(root, name),
            operation,
            candidate,
            (copy.digests if copy else None) or {},
            reason,
        )

    return [
        *(describe(name, operation) for name, operation in known.items()),
        *(KeptFolder(path) for path in sorted(paths) if path.name not in known),
    ]


def _is_id(name: str) -> bool:
    try:
        return str(UUID(name)) == name
    except ValueError:
        return False


def newest_copies(county: str) -> set[Path]:
    """Return the working copies that the county's next import may start from, resolved.

    For each base root that is the copy ``_select_sources`` would find first. If that import's
    candidate is not published, it is also the copy before it, and so on. A copy that is not on
    disk is passed over, so the copy before it is kept, even where ``_select_sources`` would
    stop at the lost one and use the base root.
    """
    copies: set[Path] = set()
    settled: set[Path] = set()
    operations = _reusable_operations(county).values_list(
        "pk",
        "candidate__state",
        # Not ``evidence`` itself, which can be large.
        "evidence__base_sources",
        "evidence__working_sources",
    )
    for pk, state, base_sources, working_sources in operations:
        for root in map(Path, base_sources or {}):
            folder = root.resolve()  # imports can have named it by different paths
            copy = working_root(root, pk)
            if folder in settled or str(copy) not in (working_sources or []):
                continue  # a later import settled it, or this one only read the files
            if not copy.is_dir():
                continue  # removed, or made in another folder that ``root`` led to then
            copies.add(copy.resolve())
            # A prepared, awaiting-review, approved or blocked candidate can still be rejected,
            # and then no import starts from its copy.
            if state in (None, CandidateState.PUBLISHED):
                settled.add(folder)
    return copies


def _rejected_candidate_with(county: str, archive: str, digest: str) -> UUID | None:
    """Return the rejected candidate that loaded a zip, if no candidate has published it since.

    ``archive`` is the zip's file name. Of the rejected and superseded candidates that had this
    version of it, the newest decides, by when it was published or, if it never was, made. There
    is no result when that one is superseded, or when the published candidate has this version,
    even from before the rejection. A rejected candidate counts only for a zip that it loaded
    itself, any other also for one that it inherited. A rejected recovery does not count:
    rejecting it only declines to go back to a prior dataset, and says nothing against that
    dataset's files.
    """
    earlier = (
        ImportCandidate.objects.filter(
            county=county,
            sources__contains=[{"sha256": digest}],
            state__in=(
                CandidateState.REJECTED,
                CandidateState.SUPERSEDED,
                CandidateState.PUBLISHED,
            ),
        )
        .exclude(state=CandidateState.REJECTED, operation__intent=_RECOVERY)
        .order_by(Coalesce("published_at", "created_at").desc())
        # Not ``evidence``: it can be tens of megabytes a candidate.
        .values_list("pk", "state", "sources")
    )
    had_it: list[tuple[UUID, str]] = []
    for pk, state, sources in earlier:
        # A candidate's own records come before the inherited ones, so its version is the first
        # with this name. A later record can be of a version that it replaced.
        record = next((item for item in sources if Path(item["path"]).name == archive), None)
        if record is None or record["sha256"] != digest:
            continue
        if state == CandidateState.REJECTED and record.get("reference") == "inherited":
            continue
        had_it.append((pk, state))
    if not had_it or any(state == CandidateState.PUBLISHED for _, state in had_it):
        return None
    newest, state = had_it[0]
    return newest if state == CandidateState.REJECTED else None
