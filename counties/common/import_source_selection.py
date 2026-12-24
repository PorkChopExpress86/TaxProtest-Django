"""Choose the source files an Import operation starts from, and notice any newer it leaves behind.

An operation's downloads and extractions stay in its own working copy, so the base root an
operator fills can hold an older version of a file than an earlier operation's retained copy.
"""

import os
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any
from uuid import UUID

from django.db.models import Case, Q, QuerySet, When
from django.db.models.functions import Coalesce

from counties.common.import_source_digests import carry_digests, tree_digests
from counties.common.import_states import CandidateState, LegacyOperationStatus, OperationStatus
from counties.common.models import ImportCandidate, ImportOperation

SOURCES_REUSABLE = "sources_reusable"
"""Evidence key a county sets on an operation it rejects without any doubt about its files."""

_RECOVERY = "recovery"
"""The intent of an operation that prepares a recovery candidate."""

_Copy = Callable[[str | os.PathLike[str], str | os.PathLike[str]], object]


def working_root(root: Path, operation_id: UUID | str) -> Path:
    return root / ".imports" / str(operation_id)


def link_file(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
    """Stand a link to ``source`` at ``target``, for a caller that only reads."""
    os.symlink(os.path.abspath(source), target)


def _last_effective_first(operations: QuerySet[ImportOperation]) -> QuerySet[ImportOperation]:
    """Order operations by when they took effect, newest first.

    A recovery takes effect when its candidate is published, and is left out until then. Any
    other operation counts from its start.
    """
    effective = Case(When(intent=_RECOVERY, then="candidate__published_at"), default="started_at")
    return (
        operations.alias(effective_at=effective)
        .filter(effective_at__isnull=False)
        .order_by("-effective_at")
    )


def _reusable_operations(county: str) -> QuerySet[ImportOperation]:
    """The operations whose files a later one may start from, the last to take effect first."""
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
        | Q(**{"status": OperationStatus.FAILED, f"evidence__{SOURCES_REUSABLE}": True}),
        county=county,
    ).exclude(candidate__state__in=(CandidateState.REJECTED, CandidateState.SUPERSEDED))
    return _last_effective_first(reusable)


@dataclass(frozen=True)
class _RetainedCopy:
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
    def of(cls, operation: ImportOperation, root: Path) -> "_RetainedCopy | None":
        """Return ``None`` when the operation started no working copy from ``root``."""
        path = working_root(root, operation.pk)
        base_digests = operation.evidence.get("base_sources", {}).get(str(root))
        # A recovery prepared before #357 recorded a working copy without its base root.
        if str(path) not in operation.evidence.get("working_sources", []) or base_digests is None:
            return None
        recovery = operation.evidence.get("recovery")
        return cls(
            operation,
            path,
            base_digests,
            operation.evidence.get("retained_source_digests", {}).get(str(path)),
            operation.evidence.get("reused_from", {}).get(str(root)),
            frozenset(item["sha256"] for item in recovery["sources"]) if recovery else None,
        )


def _files_published_since(county: str, recovery: Mapping[str, Any]) -> frozenset[str]:
    """The digests of the files of each dataset published after the one ``recovery`` restores.

    A file that the restored dataset has too is not among them.
    """
    datasets = ImportCandidate.objects.filter(
        county=county, state__in=(CandidateState.PUBLISHED, CandidateState.SUPERSEDED)
    ).annotate(
        # Datasets published before ``published_at`` was added have none, and are the oldest.
        dated=Coalesce("published_at", "created_at")
    )
    # A recovery's candidate holds the dataset that it restored, so follow it to that one.
    restored = recovery["source_candidate_id"]
    sources = datasets.values_list("operation__evidence__recovery__source_candidate_id", flat=True)
    while source := sources.get(pk=restored):
        restored = source
    later = datasets.filter(dated__gt=datasets.filter(pk=restored).values("dated"))
    since = {item["sha256"] for files in later.values_list("sources", flat=True) for item in files}
    return frozenset(since - {item["sha256"] for item in recovery["sources"]})


class SourceSelection:
    """The files an operation starts from: the base root's, a prior copy's, or some of each.

    A base file added, changed or removed since the prior operation wins, and every other file
    is the prior copy's. ``extracted`` says that each folder directly under the root holds what
    came out of archives, so its files are compared and taken together: files of two
    extractions are never mixed.

    A ``recovery``, given as its operation's evidence, starts from the same files less those of
    the datasets published after the one it restores, on either side.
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
        self.base_digests = tree_digests(root)
        self._extracted = extracted
        self.prior: _RetainedCopy | None = None
        self.unavailable: ImportOperation | None = None
        self._from_base: set[str] = set()
        self._left_out = _files_published_since(county, recovery) if recovery else frozenset()
        self._base_left_out = self._units_left_out(self.base_digests)

    def _unit(self, path: str) -> str:
        """Name what ``path`` is compared as part of: its top folder, or the file alone."""
        return path.split(os.sep, 1)[0] if self._extracted else path

    def _units_left_out(self, digests: dict[str, str]) -> set[str]:
        return {self._unit(path) for path, digest in digests.items() if digest in self._left_out}

    def _changed_units(self, prior: _RetainedCopy) -> set[str]:
        now, then = self.base_digests, prior.base_digests
        return {self._unit(path) for path in now.keys() | then if now.get(path) != then.get(path)}

    def start_from(self, prior: _RetainedCopy) -> None:
        """Take what ``prior`` kept wherever the base root is as that operation found it."""
        changed = self._changed_units(prior)
        held = prior.digests
        if (
            changed
            and held is not None
            and changed.issuperset(self._unit(path) for path in held.keys() | self.base_digests)
        ):
            return  # the base root replaces everything that copy held or left out
        lost = held is None or not prior.path.exists()
        if not lost and tree_digests(prior.path) != held:
            if self._recovery is None:
                raise RuntimeError(
                    f"Retained source files changed or are unavailable: {prior.operation.pk}"
                )
            lost = True  # a recovery replays files of its own, so it needs no intact copy
        if lost:
            # A copy that was already empty when its operation ended has lost nothing.
            self.unavailable = prior.operation if held != {} else None
            return
        self.prior = prior
        # The base root's version stands in for one that is left out of the copy.
        self._from_base = changed | self._units_left_out(held or {})

    def _is_from_copy(self, path: str) -> bool:
        return self.prior is not None and self._unit(path) not in self._from_base

    def _is_from_base(self, path: str) -> bool:
        return not self._is_from_copy(path) and self._unit(path) not in self._base_left_out

    @property
    def folder(self) -> Path | None:
        """The one folder that holds exactly the selected files, if there is one."""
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
        def unwanted(directory: str, names: list[str]) -> set[str]:
            # A folder below can be another command's base root, with working copies of its own.
            folder = Path(directory)
            return {
                name
                for name in names
                if name == ".imports"
                or not (folder / name).is_dir()
                and not wanted(str((folder / name).relative_to(source_root)))
            }

        for source in source_root.iterdir():
            if source.name == ".imports":
                continue
            if source.is_dir():
                if self._extracted and not wanted(source.name):
                    continue
                shutil.copytree(
                    source,
                    target / source.name,
                    ignore=unwanted,
                    copy_function=copy,
                    dirs_exist_ok=True,
                )
            elif wanted(source.name):
                copy(source, target / source.name)
        carry_digests(source_root, target, wanted)

    @cached_property
    def _retained_copies(self) -> list[_RetainedCopy]:
        """Every earlier operation's copy of the root, the last to take effect first."""
        operations = _last_effective_first(
            ImportOperation.objects.filter(county=self._county, finished_at__isnull=False)
        )
        copies = (_RetainedCopy.of(operation, self.root) for operation in operations)
        return [copy for copy in copies if copy is not None]

    def _started_with(self, copy: _RetainedCopy, path: str) -> str | None:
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

        ``None`` when the base file changed since that download: an operator chose it.
        """
        for copy in self._retained_copies:
            if copy.base_digests.get(path) != self.base_digests.get(path):
                return None
            held = (copy.digests or {}).get(path)
            # A recovery chose the files it replayed, even one that it had started with.
            carried_over = (
                held == self._started_with(copy, path)
                if copy.replayed is None
                else held not in copy.replayed
            )
            if held is None or carried_over:
                continue
            if held == self.digest(path):
                return None
            operation = copy.operation
            if _reusable_operations(self._county).filter(pk=operation.pk).exists():
                reason = "a retained copy that held it was unavailable"
            else:
                candidate = ImportCandidate.objects.filter(operation=operation).first()
                ended = candidate.state if candidate else operation.status
                reason = f"the files of an import that ended {ended} are not reused"
            return (
                f"{copy.path / path} (SHA-256 {held}), which import {operation.pk} downloaded "
                f"later: {reason}"
            )
        return None


def select_sources(
    operation: ImportOperation, root: Path, *, extracted: bool, fallback: str
) -> SourceSelection:
    """Choose what ``operation`` starts from for ``root``, recording it in the evidence.

    ``fallback`` ends the warning given when the prior copy is unavailable, saying what the
    caller does instead.
    """
    evidence: dict[str, dict[str, Any]] = operation.evidence
    selection = SourceSelection(
        operation.county, root, extracted=extracted, recovery=evidence.get("recovery")
    )
    for prior in _reusable_operations(operation.county).exclude(pk=operation.pk):
        copy = _RetainedCopy.of(prior, root)
        if copy is not None:
            selection.start_from(copy)
            break
    if selection.unavailable is not None:
        operation.warnings.append(
            f"Retained sources of {selection.unavailable.pk} are unavailable; {fallback}"
        )
    if selection.prior is not None:
        evidence.setdefault("reused_from", {})[str(root)] = str(selection.prior.operation.pk)
    evidence.setdefault("base_sources", {})[str(root)] = selection.base_digests
    return selection
