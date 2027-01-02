"""Show which kept files the next import starts from, and what to do when some are lost.

It changes nothing and takes no lock, so it also runs while an import runs, or while every import
stops because a kept file changed. ``import_source_selection`` decides, as it does for an import.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import NamedTuple

from django.core.management.base import BaseCommand

from counties.common.county_registry import registered_slugs, registration_for
from counties.common.import_source_digests import digest_once, files_under
from counties.common.import_source_selection import (
    CAN_BE_REJECTED,
    KeptFolder,
    RetainedCopy,
    SourceSelection,
    choose_sources,
    copy_to_start_from,
    kept_folders,
    name_files,
    recorded_as,
    storable,
)
from counties.common.import_states import CandidateState
from counties.common.import_writers import writer_status
from counties.common.models import ImportCandidate, ImportOperation

GUIDE = '"Old import files" in docs/guides/DATABASE.md'


class BaseRoot(NamedTuple):
    label: str
    path: Path
    #: Whether it holds extracted files, which are compared a whole folder at a time.
    extracted: bool
    #: Whether the county registers it. A full import uses only these.
    registered: bool


class Trouble(Enum):
    """What is wrong with the folder that an import kept."""

    FILE_LOST = "a file in it is missing, changed or unreadable"
    FOLDER_GONE = "it is not there"
    MAYBE_ELSEWHERE = "it is not there, and may be in another folder that its path led to"
    NOT_RECORDED = "its import did not record its files"


def base_roots(county: str) -> tuple[list[BaseRoot], list[Path]]:
    """Give the base roots of a county, and those outside its registered folders.

    The first are the registered ones, and each folder below one that an import of the county
    also started from, under the path that the newest such import used. Evidence does not say
    whether such a folder holds extracted files, so it counts as the registered folder above it
    does. That is wrong for extracted files that an option put below the download folder.
    """
    downloads, extracted = registration_for(county).source_roots()
    registered = [
        BaseRoot("download folder", downloads, False, True),
        BaseRoot("folder of extracted files", extracted, True, True),
    ]
    roots, outside = list(registered), []
    seen = {root.path.resolve() for root in registered}
    recorded = (
        ImportOperation.objects.filter(county=county, evidence__has_key="base_sources")
        .order_by("-started_at")
        .values_list("evidence__base_sources", flat=True)
    )
    for path in (Path(path) for base_sources in recorded for path in base_sources):
        folder = path.resolve()
        if folder in seen or not folder.is_dir():
            continue
        seen.add(folder)
        above = max(
            (root for root in registered if folder.is_relative_to(root.path.resolve())),
            key=lambda root: len(root.path.resolve().parts),
            default=None,
        )
        if above is None:
            outside.append(path)
        else:
            roots.append(above._replace(path=path, registered=False))
    return roots, outside


# Who reads the files of an import that no later one starts from: a review of its candidate, or an
# import that keeps published rows, whose sources can lie in the folder of a superseded dataset.
_READ_IN_STATES = (
    CandidateState.PREPARED,
    CandidateState.AWAITING_REVIEW,
    CandidateState.APPROVED,
    CandidateState.PUBLISHED,
    CandidateState.SUPERSEDED,
)


def step_for(
    root: BaseRoot,
    operation: ImportOperation,
    candidate: ImportCandidate | None,
    trouble: Trouble,
    held: Collection[str],
    *,
    supplies: bool,
    running: bool,
) -> str | None:
    """Name the step that repairs ``trouble`` when nobody has the lost files any more.

    ``held`` has the paths of the files that ``operation`` kept for ``root``, and ``supplies``
    says whether an import can start from them. ``None`` when nothing needs the files, or when no
    step is known to repair this: while an import is ``running``, for instance, because what it
    leaves decides.

    An import records the files of all its roots or of none. When it recorded none, a folder of it
    can be whole and hold the newest files, and no warning would name them. So its candidate is
    then not rejected and no folder of it is deleted, whichever root has the trouble.
    """
    state = candidate.state if candidate is not None else None
    if running:
        return None
    if not supplies and state not in _READ_IN_STATES:
        return None
    recorded = "retained_source_digests" in operation.evidence
    # A folder with a lost file would stop the next import again, if its files were recorded.
    delete = "delete this folder and " if recorded and trouble is Trouble.FILE_LOST else ""
    if not root.registered:
        if candidate is not None or not held:
            return None
        parts = storable(", ".join(sorted({Path(path).parts[0] for path in held})))
        return (
            f"{delete}run the {operation.intent} import again, with a download and the same "
            f"folder options, for all that the folder held ({parts})"
        )
    may_be_whole = not recorded or trouble is Trouble.MAYBE_ELSEWHERE
    if candidate is not None and state in CAN_BE_REJECTED and not may_be_whole:
        return f"reject candidate {candidate.pk} ({state}) under Import candidates in Django admin"
    return f"{delete}run a full import that downloads"


def _moment(when: datetime) -> str:
    return f"{when:%Y-%m-%d %H:%M %Z}"


class Writer(NamedTuple):
    """The import that holds the county writer, by its id, in one of two ways."""

    running: str | None = None
    #: Its worker stopped, so an operator has to recover the writer.
    stopped: str | None = None


def county_writer_of(county: str) -> Writer:
    """Read ``writer_status``, which words the state for display."""
    state, _, operation_id = writer_status(county).partition(": ")
    if state == "Active writer":
        return Writer(running=operation_id)
    return Writer(stopped=operation_id or None)


def _is_ending(operation: ImportOperation) -> bool:
    """Say whether ``operation`` was still to record its files when it was read.

    A worker that was stopped leaves ``finished_at`` empty for good, so that alone says nothing.
    """
    if operation.finished_at is not None:
        return False
    return (
        county_writer_of(operation.county).running == str(operation.pk)
        or ImportOperation.objects.filter(pk=operation.pk, finished_at__isnull=False).exists()
    )


def _is_never_removed(root: BaseRoot, kept: KeptFolder) -> bool:
    """Say whether no ``cleanup_sources`` will ever take the folder.

    It takes only what an import on record noted as a working source, directly in a registered
    folder. An import that runs can still note it, also when it lost its database session and so
    only holds the county writer. A folder that stays only for a recorded source file in it does
    not count: a cleanup can take it once the file is gone.
    """
    operation = kept.operation
    if operation is None or not root.registered:
        return True
    if operation.finished_at is None and (
        _is_ending(operation) or county_writer_of(operation.county).stopped == str(operation.pk)
    ):
        return False
    noted = operation.evidence.get("working_sources", [])
    return recorded_as(kept.path, noted) not in noted


class Command(BaseCommand):
    help = (
        "Show, for the download folder and the extracted files of a county, which folder the next "
        "import starts from, whether its files are intact, what to do if they are not, and every "
        "folder of kept import files. It changes nothing. It reads all files that the next import "
        "would compare, as an import does when it starts: about 10 GB for the larger county, which "
        "takes from half a minute to several minutes."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--county", choices=registered_slugs(), help="Default: every county, one by one."
        )
        parser.add_argument(
            "--no-hash",
            action="store_true",
            help="Answer at once, without reading the files. Lost and changed files then go "
            "unnoticed.",
        )

    def handle(self, *args, **options):
        counties = [options["county"]] if options["county"] else registered_slugs()
        with digest_once():
            for county in counties:
                self.show_county(county, hashing=not options["no_hash"])
        self.stdout.write(
            "This is about ordinary imports. A recovery import can start from other files. "
            f"Commands and warnings for each step: {GUIDE}."
        )

    def show_county(self, county: str, *, hashing: bool) -> None:
        writer = county_writer_of(county)
        if writer.running:
            self.stdout.write(
                f"Import {writer.running} of {county} is running. Its files do not count yet, so "
                "run this command again when it has ended.\n\n"
            )
        elif writer.stopped:
            self.stdout.write(
                f"No import of {county} can start until its county writer is recovered under "
                f"Imports in Django admin. Import {writer.stopped} still holds it.\n\n"
            )
        roots, outside = base_roots(county)
        for root in roots:
            self.stdout.write(f"{county} {root.label}: {root.path}")
            self.show_start(county, root, hashing=hashing)
            if not hashing:
                self.say(
                    f"Not checked: whether every file in the {root.label} can be read and has a "
                    "name in valid UTF-8. If not, the next import stops."
                )
            self.show_zips(root.path, {}, "    ", heading=f"  Zips in the {root.label} itself:")
            self.show_kept(county, root)
            self.stdout.write("")
        for path in outside:
            self.stdout.write(
                f"Not checked: {storable(str(path))}, which an import of {county} also started "
                "from. It is outside the folders of the county.\n\n"
            )

    def show_start(self, county: str, root: BaseRoot, *, hashing: bool) -> None:
        label = root.label
        selection = None
        if hashing:
            self.say("Reading the files...")
            self.stdout.flush()
            try:
                selection = choose_sources(county, root.path, extracted=root.extracted)
            except OSError as exc:
                self.show_unreadable(county, root, exc)
                return
            except RuntimeError as exc:  # a name in the root, which the error says to change
                self.say(f"The next import stops: {exc}")
                return
        copy = selection.found if selection else copy_to_start_from(county, root.path)
        if copy is None:
            reason = (
                "no kept folder supplies its files to a later import"
                if kept_folders(county, root.path)
                else "no import kept files for it"
            )
            self.say(f"The next import starts from the {label} itself: {reason}.")
            return
        if selection is None:
            # A folder that was empty when its import ended has lost nothing.
            is_lost = copy.is_lost and copy.digests != {}
            is_needed = not copy.is_lost
        else:
            is_lost = selection.unavailable is not None
            is_needed = selection.prior is not None or selection.damaged is not None
        if is_lost and _is_ending(copy.operation):
            self.say(
                "Not known until the running import has ended: the next import can then start "
                "from its folder.",
                f"  {copy.path}",
            )
        elif is_lost:
            self.show_lost(root, copy, hashing=hashing)
        elif not is_needed:
            self.say(
                f"The next import starts from the {label} itself, and needs nothing that import "
                f"{copy.operation.pk} kept."
            )
            self.show_removed(label, selection)
        elif selection is not None and selection.damaged is not None:
            self.say(
                "The next import stops: the folder that it would start from is not as import "
                f"{copy.operation.pk} left it.",
                f"  {copy.path}",
                f"  {selection.damage}",
            )
            if selection.only_added:
                self.say("Remove what was added. Then run this command again.")
                return
            self.say(
                "Put the files back as they were: remove what was added, and restore the same "
                "version of the others."
            )
            self.show_step("If nobody has that version any more", root, copy, Trouble.FILE_LOST)
        else:
            self.say(
                f"The next import starts from the folder of import {copy.operation.pk}:",
                f"  {copy.path}",
            )
            if selection is None:
                self.say(
                    "Not checked: whether files in that folder are missing, changed, added or "
                    f"unreadable, and which files changed in the {label} since. If all changed, "
                    f"the next import starts from the {label} itself."
                )
                return
            self.say("All its files are as that import left them.")
            changed = selection.from_base - selection.removed_from_base
            if changed:
                self.say(f"Changed in the {label} since then, which wins: {name_files(changed)}")
            self.show_removed(label, selection)

    def show_removed(self, label: str, selection: SourceSelection | None) -> None:
        """Name what was removed by hand. Without a ``selection`` nothing was compared."""
        if selection is not None and selection.removed_from_base:
            self.say(
                f"Removed from the {label} since then, so the next import starts without: "
                f"{name_files(selection.removed_from_base)}"
            )

    def show_unreadable(self, county: str, root: BaseRoot, exc: OSError) -> None:
        self.say(f"The next import stops: {storable(str(exc))}")
        copy = copy_to_start_from(county, root.path)
        file = Path(str(exc.filename))
        if copy is None or not file.is_relative_to(copy.path):
            self.say("Make that file readable.")
        elif copy.digests is not None and str(file.relative_to(copy.path)) not in copy.digests:
            self.say(
                f"Remove that file: import {copy.operation.pk} did not leave it there. Then run "
                "this command again."
            )
        else:
            self.say("Make that file readable.")
            self.show_step("If nobody can", root, copy, Trouble.FILE_LOST)

    def show_lost(self, root: BaseRoot, copy: RetainedCopy, *, hashing: bool) -> None:
        if copy.path.is_dir():
            trouble, what = Trouble.NOT_RECORDED, "were not recorded"
        elif copy.may_be_elsewhere:
            trouble = Trouble.MAYBE_ELSEWHERE
            what = "are gone, or lie in another folder that its path led to then"
        else:
            trouble, what = Trouble.FOLDER_GONE, "are gone"
        self.say(
            f"The next import starts from the {root.label} itself: the files of import "
            f"{copy.operation.pk} {what}.",
            f"  {copy.path}",
            "The files used instead can be older.",
        )
        when = (
            "To load newer ones"
            if trouble is Trouble.NOT_RECORDED
            else "If nobody can put that folder back"
        )
        self.show_step(when, root, copy, trouble)
        if not hashing:
            self.say(
                f"Not checked: whether the {root.label} now has another version of every file "
                "that import kept. If so, nothing is lost."
            )

    def show_step(self, when: str, root: BaseRoot, copy: RetainedCopy, trouble: Trouble) -> None:
        """Print the step for the copy that the next import would start from."""
        held: Collection[str] = copy.digests or {}
        if trouble is Trouble.NOT_RECORDED:
            held = [str(path.relative_to(copy.path)) for path in files_under(copy.path)]
        running = county_writer_of(copy.operation.county).running is not None
        step = step_for(
            root,
            copy.operation,
            ImportCandidate.objects.filter(operation=copy.operation).only("state").first(),
            trouble,
            held,
            supplies=True,
            running=running,
        )
        if step is not None:
            self.say(f"{when}: {step}. Then run this command again.")
        elif running:
            self.say(f"{when}: the step is not known until the running import has ended.")
        else:
            self.say(f"{when}: this command knows no step that repairs it.")

    def say(self, *lines: str) -> None:
        for line in lines:
            self.stdout.write(f"  {line}")

    def show_kept(self, county: str, root: BaseRoot) -> None:
        folders = kept_folders(county, root.path)
        if not folders:
            self.stdout.write("  No folder is kept.")
            return
        self.stdout.write("  Kept folders, newest first:")
        running = county_writer_of(county).running is not None
        for kept in folders:
            self.show_folder(root, kept, running=running)

    def show_folder(self, root: BaseRoot, kept: KeptFolder, *, running: bool) -> None:
        self.stdout.write(f"    {storable(str(kept.path))}")
        operation, candidate = kept.operation, kept.candidate
        if operation is not None:
            facts = (
                f"      Import {operation.pk}, {operation.intent}, started "
                f"{_moment(operation.started_at)}, {operation.status}"
            )
            if candidate is not None:
                facts += f"; candidate {candidate.pk} {candidate.state}"
                if candidate.published_at is not None:
                    facts += f", applied {_moment(candidate.published_at)}"
            self.stdout.write(facts)
        supplies = "yes" if kept.unused_because is None else f"no, because {kept.unused_because}"
        self.stdout.write(f"      Supplies its files to a later import: {supplies}")
        if _is_never_removed(root, kept):
            self.stdout.write("      No cleanup removes this folder.")
        if operation is not None:
            step = step_for(
                root,
                operation,
                candidate,
                Trouble.FILE_LOST,
                kept.digests,
                supplies=kept.unused_because is None,
                running=running,
            )
            if step is not None:
                self.stdout.write(
                    "      If an import or a review stops because a file in it is lost for good: "
                    f"{step}"
                )
        self.show_zips(kept.path, kept.digests, "      ")

    def show_zips(
        self, folder: Path, digests: Mapping[str, str], indent: str, *, heading: str = ""
    ) -> None:
        """List the zips below ``folder``, with the digest that its import recorded for each."""
        zips = [path for path in files_under(folder) if path.suffix.lower() == ".zip"]
        if zips and heading:
            self.stdout.write(heading)
        for path in zips:
            name = str(path.relative_to(folder))
            try:
                stat = path.stat()
            except OSError as exc:
                facts = f"cannot be read: {exc.strerror}"
            else:
                modified = datetime.fromtimestamp(stat.st_mtime, UTC)
                facts = f"{stat.st_size:,} bytes, modified {_moment(modified)}"
            if name in digests:
                facts += f", recorded SHA-256 {digests[name][:12]}"
            self.stdout.write(f"{indent}{storable(name)}: {facts}")
