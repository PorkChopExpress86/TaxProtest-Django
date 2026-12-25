"""Choose the source files an Import operation starts from, and notice any newer it leaves behind.

It also names the copies that the next operation may start from, and finds the rejected candidate
that held a file in use.

An operation's downloads and extractions stay in its own working copy, so the base root an
operator fills can hold an older version of a file than an earlier operation's retained copy.
"""

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from uuid import UUID

from django.db.models import Q, QuerySet
from django.db.models.functions import Coalesce

from counties.common.import_source_digests import PART_SUFFIX, carry_digests, tree_digests
from counties.common.import_states import CandidateState, LegacyOperationStatus, OperationStatus
from counties.common.models import ImportCandidate, ImportOperation

SOURCES_REUSABLE = "sources_reusable"
"""Evidence key a county sets on an operation it rejects without any doubt about its files."""

_Copy = Callable[[str | os.PathLike[str], str | os.PathLike[str]], object]


def working_root(root: Path, operation_id: UUID | str) -> Path:
    return root / ".imports" / str(operation_id)


def link_file(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
    """Stand a link to ``source`` at ``target``, for a caller that only reads."""
    os.symlink(os.path.abspath(source), target)


def _reusable_operations(county: str) -> QuerySet[ImportOperation]:
    """The operations whose files a later one may start from, newest first."""
    return ImportOperation.objects.filter(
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


@dataclass(frozen=True)
class _RetainedCopy:
    """What one operation recorded about its working copy of a base root."""

    operation: ImportOperation
    path: Path
    base_digests: dict[str, str]
    #: ``None`` when the operation could not read its copy as it ended.
    digests: dict[str, str] | None
    reused_id: str | None

    @classmethod
    def of(cls, operation: ImportOperation, root: Path) -> "_RetainedCopy | None":
        """Return ``None`` when the operation started no working copy from ``root``."""
        path = working_root(root, operation.pk)
        base_digests = operation.evidence.get("base_sources", {}).get(str(root))
        # A replay records a working copy but no base root: it holds one dataset's own files.
        if str(path) not in operation.evidence.get("working_sources", []) or base_digests is None:
            return None
        return cls(
            operation,
            path,
            base_digests,
            operation.evidence.get("retained_source_digests", {}).get(str(path)),
            operation.evidence.get("reused_from", {}).get(str(root)),
        )


class SourceSelection:
    """The files an operation starts from: the base root's, a prior copy's, or some of each.

    A base file added, changed or removed since the prior operation wins, and every other file
    is the prior copy's. ``extracted`` says that each folder directly under the root holds what
    came out of archives, so its files are compared and taken together: files of two
    extractions are never mixed.
    """

    def __init__(self, county: str, root: Path, *, extracted: bool):
        self._county = county
        self.root = root
        self._extracted = extracted
        self.base_digests = tree_digests(root, self._is_whole)
        self.prior: _RetainedCopy | None = None
        self.unavailable: ImportOperation | None = None
        self._from_base: set[str] = set()

    def _is_whole(self, path: str) -> bool:
        """Say whether ``path`` can be a source: a download in progress is not one.

        The rule holds for a download folder, not for a folder of extracted files.
        """
        return self._extracted or not path.endswith(PART_SUFFIX)

    def _unit(self, path: str) -> str:
        """Name what ``path`` is compared as part of: its top folder, or the file alone."""
        return path.split(os.sep, 1)[0] if self._extracted else path

    def _changed_units(self, prior: _RetainedCopy) -> set[str]:
        now, then = self.base_digests, prior.base_digests
        return {self._unit(path) for path in now.keys() | then if now.get(path) != then.get(path)}

    def start_from(self, prior: _RetainedCopy) -> None:
        """Take what ``prior`` kept wherever the base root is as that operation found it."""
        changed = self._changed_units(prior)
        kept = prior.digests is None or any(
            self._unit(path) not in changed for path in prior.digests
        )
        if changed and not kept:
            return  # the base root replaces everything that copy held
        if prior.digests is None or not prior.path.exists():
            # A copy that was already empty when its operation ended has lost nothing.
            self.unavailable = prior.operation if kept else None
            return
        if tree_digests(prior.path) != prior.digests:
            raise RuntimeError(
                f"Retained source files changed or are unavailable: {prior.operation.pk}"
            )
        self.prior = prior
        self._from_base = changed

    @property
    def folder(self) -> Path | None:
        """The one folder that holds the selected files and no other source, if there is one."""
        if self.prior is None:
            return self.root
        return None if self._from_base else self.prior.path

    def digest(self, path: str) -> str | None:
        """The digest of the selected version of a file, by its path under the root."""
        if self.prior is None or self._unit(path) in self._from_base:
            return self.base_digests.get(path)
        return (self.prior.digests or {}).get(path)

    def copy_to(self, target: Path, copy: _Copy) -> None:
        if self.prior is None:
            self._copy(self.root, target, copy, lambda path: True)
            return
        changed = self._from_base
        self._copy(self.prior.path, target, copy, lambda path: self._unit(path) not in changed)
        if changed:
            self._copy(self.root, target, copy, lambda path: self._unit(path) in changed)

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
    def _retained_copies(self) -> list[_RetainedCopy]:
        """Every earlier operation's copy of the root, newest first."""
        operations = ImportOperation.objects.filter(county=self._county, finished_at__isnull=False)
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
            if held is None or held == self._started_with(copy, path):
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
    selection = SourceSelection(operation.county, root, extracted=extracted)
    evidence: dict[str, dict[str, object]] = operation.evidence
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


def newest_copies(county: str) -> set[Path]:
    """Return the working copies that the county's next import may start from, resolved.

    For each base root that is the copy ``select_sources`` would find first. If that import's
    candidate is not published, it is also the copy before it, and so on.
    """
    copies: set[Path] = set()
    settled: set[str] = set()
    operations = _reusable_operations(county).values_list(
        "pk",
        "candidate__state",
        # Not ``evidence`` itself, which can be large.
        "evidence__base_sources",
        "evidence__working_sources",
    )
    for pk, state, base_sources, working_sources in operations:
        for root in (base_sources or {}).keys() - settled:
            copy = working_root(Path(root), pk)
            if str(copy) not in (working_sources or []):
                continue  # the operation only read the files
            copies.add(copy.resolve())
            # A prepared, awaiting-review or blocked candidate can still be rejected, and then
            # no import starts from its copy.
            if state in (None, CandidateState.PUBLISHED):
                settled.add(root)
    return copies


def rejected_candidate_with(county: str, archive: str, digest: str) -> UUID | None:
    """Return the rejected candidate that loaded a zip, if no candidate has published it since.

    ``archive`` is the zip's file name. Of the rejected and superseded candidates that had this
    version of it, the newest decides, by when it was published or, if it never was, made. There
    is no result when that one is superseded, or when the published candidate has this version,
    even from before the rejection. A rejected candidate counts only for a zip that it loaded
    itself, any other also for one that it inherited.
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
        ).order_by(Coalesce("published_at", "created_at").desc())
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
