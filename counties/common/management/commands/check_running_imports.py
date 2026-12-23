"""Say whether an import is running, so a deploy does not cut one off.

``scripts/deploy.sh`` asks the running site, which still has the revision before the deploy, so
keep the command's name and exit codes stable.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from counties.common.county_registry import registered_slugs, registration_for
from counties.common.import_states import CandidateState
from counties.common.import_writers import writer_status
from counties.common.models import CountyWriter, ImportCandidate

IMPORT_RUNNING_EXIT_CODE = 3

# Blocked candidates are held too, but each failed import leaves one and none can be published.
PUBLISHABLE_STATES = (
    CandidateState.APPROVED,
    CandidateState.AWAITING_REVIEW,
    CandidateState.PREPARED,
)


def out_of_date(candidate: ImportCandidate) -> bool:
    """Whether other data was published since ``candidate`` was compared with the live dataset.

    It compares only the county's cheap facts. Publication also compares the live rows, so it can
    still refuse a candidate that is not out of date here, after a command changed them in place.
    """
    live = registration_for(candidate.county).port.published()
    return any(candidate.baseline.get(fact) != value for fact, value in live.items())


class Command(BaseCommand):
    help = (
        "List the prepared, awaiting-review and approved candidates, marking those that are out of "
        "date because other data was published since. Then exit "
        f"{IMPORT_RUNNING_EXIT_CODE} when an import is running and 0 when none is."
    )

    def handle(self, *args, **options):
        # The list is for information: a failure in it must not change the answer about imports.
        try:
            self.list_candidates()
        except Exception as exc:
            self.stdout.write(f"Candidates could not be listed: {exc}")

        running = [
            f"{writer.county} {writer.operation.intent} {writer.operation_id}, "
            f"started {writer.operation.started_at:%Y-%m-%d %H:%M %Z}"
            for writer in CountyWriter.objects.filter(
                county__in=registered_slugs(), operation__isnull=False
            ).select_related("operation")
            if writer_status(writer.county).startswith("Active writer")
        ]
        if running:
            raise CommandError(
                f"An import is running: {'; '.join(running)}", returncode=IMPORT_RUNNING_EXIT_CODE
            )
        self.stdout.write("No import is running.")

    def list_candidates(self) -> None:
        for candidate in (
            ImportCandidate.objects.filter(state__in=PUBLISHABLE_STATES)
            .only("county", "state", "created_at", "baseline")
            .order_by("county", "state", "created_at")
        ):
            mark = ", out of date: cannot be published" if out_of_date(candidate) else ""
            self.stdout.write(
                f"{candidate.county} candidate {candidate.state} {candidate.pk}, "
                f"prepared {candidate.created_at:%Y-%m-%d}{mark}"
            )
