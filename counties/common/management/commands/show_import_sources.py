"""Show which kept files the next import starts from, and what to do when some are lost.

It changes nothing and takes no lock, so it also runs while an import runs, or while every import
stops because a kept file changed. ``import_source_selection`` decides, as it does for an import.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path

from django.core.management.base import BaseCommand

from counties.common.county_registry import registered_slugs, registration_for
from counties.common.import_source_digests import digest_once, files_under
from counties.common.import_source_selection import (
    KeptFolder,
    RetainedCopy,
    choose_sources,
    copy_to_start_from,
    kept_folders,
    name_files,
    storable,
)
from counties.common.import_states import CandidateState
from counties.common.import_writers import writer_status
from counties.common.models import ImportCandidate, ImportOperation

GUIDE = '"Old import files" in docs/guides/DATABASE.md'

# A candidate in one of these states can no longer be rejected.
_DECIDED = (
    CandidateState.APPROVED,
    CandidateState.REJECTED,
    CandidateState.PUBLISHED,
    CandidateState.SUPERSEDED,
)


_LABELS = ("download folder", "folder of extracted files")


def _moment(when: datetime) -> str:
    return f"{when:%Y-%m-%d %H:%M %Z}"


def _labelled_roots(county: str) -> Iterator[tuple[str, Path, bool]]:
    """Give each base root with its label, and whether it holds extracted files.

    These are the registered ones, and each folder below one that an import of the county also
    used as a base root, under the path that the newest such import used.
    """
    registered = registration_for(county).source_roots()
    seen = set()
    for place, root in enumerate(registered):
        seen.add(root.resolve())
        yield _LABELS[place > 0], root, place > 0
    recorded = (
        ImportOperation.objects.filter(county=county, evidence__has_key="base_sources")
        .order_by("-started_at")
        .values_list("evidence__base_sources", flat=True)
    )
    for root in (Path(path) for base_sources in recorded for path in base_sources):
        folder = root.resolve()
        if folder in seen or not folder.is_dir():
            continue
        seen.add(folder)
        above = [
            (len(parent.resolve().parts), place)
            for place, parent in enumerate(registered)
            if folder.is_relative_to(parent.resolve())
        ]
        if above:
            _, place = max(above)
            yield _LABELS[place > 0], root, place > 0


def _way_out(candidate: ImportCandidate | None, *, deleting: bool = True) -> str:
    """Say what to do when nobody has a lost file of an import's folder any more.

    With ``deleting`` the folder is still there, and it would stop the next import again.
    """
    if candidate is not None and candidate.state not in _DECIDED:
        return (
            f"reject candidate {candidate.pk} ({candidate.state}) under Import candidates in "
            "Django admin"
        )
    return f"{'delete this folder and ' if deleting else ''}run a full import that downloads"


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
        status = writer_status(county)
        if status.startswith("Active writer"):
            self.stdout.write(
                f"An import of {county} is running ({status}). Its files do not count yet, so run "
                "this command again when it has ended.\n\n"
            )
        elif status.startswith("Recovery required"):
            self.stdout.write(
                f"No import of {county} can start until its county writer is recovered under "
                f"Imports in Django admin ({status}).\n\n"
            )
        for label, root, extracted in _labelled_roots(county):
            self.stdout.write(f"{county} {label}: {root}")
            self.show_start(county, label, root, extracted=extracted, hashing=hashing)
            self.show_zips(root, {}, "    ", heading=f"  Zips in the {label} itself:")
            self.show_kept(county, root)
            self.stdout.write("")

    def show_start(
        self, county: str, label: str, root: Path, *, extracted: bool, hashing: bool
    ) -> None:
        copy = copy_to_start_from(county, root)
        if copy is None:
            self.say(
                f"The next import starts from the {label} itself: no import kept files for it."
            )
            return
        candidate = ImportCandidate.objects.filter(operation=copy.operation).only("state").first()
        if not hashing:
            if copy.is_lost and copy.digests == {}:
                self.show_nothing_needed(copy, label)
                return
            if copy.is_lost:
                self.show_lost(copy, label, candidate)
                self.say(
                    f"Not checked: whether the {label} now has another version of every file that "
                    "import kept. If so, nothing is lost."
                )
                return
            self.show_folder_to_start_from(copy)
            self.say(
                "Not checked: whether files in that folder are missing, changed or added, and "
                f"which files changed in the {label} since. If all did, the next import starts "
                f"from the {label} itself."
            )
            return

        self.say("Reading the files...")
        self.stdout.flush()
        try:
            selection = choose_sources(county, root, extracted=extracted)
        except OSError as exc:
            self.say(f"The next import stops: {storable(str(exc))}", "Make that file readable.")
            if Path(str(exc.filename)).is_relative_to(copy.path):
                self.say(f"If nobody can: {_way_out(candidate)}. Then run this command again.")
            return
        if selection.damaged is not None:
            self.say(
                "The next import stops: the folder that it would start from is not as import "
                f"{copy.operation.pk} left it.",
                f"  {copy.path}",
                f"  {selection.damage}",
                "Put the files back as they were: remove what was added, and restore the same "
                "version of the others.",
                f"If nobody has that version any more: {_way_out(candidate)}. Then run this "
                "command again.",
            )
        elif selection.unavailable is not None:
            self.show_lost(copy, label, candidate)
        elif selection.prior is None:
            self.show_nothing_needed(copy, label)
        else:
            self.show_folder_to_start_from(copy)
            self.say("All its files are as that import left them.")
            if selection.from_base:
                self.say(
                    f"Changed in the {label} since then, which wins: "
                    f"{name_files(selection.from_base)}"
                )

    def say(self, *lines: str) -> None:
        for line in lines:
            self.stdout.write(f"  {line}")

    def show_folder_to_start_from(self, copy: RetainedCopy) -> None:
        self.say(
            f"The next import starts from the folder of import {copy.operation.pk}:",
            f"  {copy.path}",
        )

    def show_nothing_needed(self, copy: RetainedCopy, label: str) -> None:
        self.say(
            f"The next import starts from the {label} itself, and needs nothing that import "
            f"{copy.operation.pk} kept."
        )

    def show_lost(self, copy: RetainedCopy, label: str, candidate: ImportCandidate | None) -> None:
        is_there = copy.path.is_dir()
        self.say(
            f"The next import starts from the {label} itself: the files of import "
            f"{copy.operation.pk} {'were not recorded when it ended' if is_there else 'are gone'}.",
            f"  {copy.path}",
            "The files used instead can be older.",
            ("To load newer ones: " if is_there else "If nobody can put that folder back: ")
            + f"{_way_out(candidate, deleting=False)}. Then run this command again.",
        )

    def show_kept(self, county: str, root: Path) -> None:
        folders = kept_folders(county, root)
        if not folders:
            self.stdout.write("  No folder is kept.")
            return
        self.stdout.write("  Kept folders, newest first:")
        for kept in folders:
            self.show_folder(kept)

    def show_folder(self, kept: KeptFolder) -> None:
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
        if operation is not None and operation.finished_at is not None:
            self.stdout.write(f"      If a file in it is lost for good: {_way_out(candidate)}")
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
