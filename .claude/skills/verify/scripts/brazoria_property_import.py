"""Synthetic sources and stored state for brazoria-property-import.sh, run in ``manage.py shell``.

VERIFY_ARGS holds the action and its arguments, already checked by the script. The BRAZORIA
directories come from compose.verify.yml and lie inside the container, so nothing is written to the
checkout's ``counties/brazoria/var/``.
"""

import os
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model

from counties.brazoria.models import BrazoriaPropertySnapshot, PropertyAccount
from counties.brazoria.portal import certified_archive_name, parcel_archive_name
from counties.brazoria.tests.helpers import write_cad_archive, write_parcel_zip
from counties.brazoria.tests.test_pages import NEIGHBOURHOOD, SUBJECT
from counties.common import candidate_lifecycle
from counties.common.import_review import (
    ImportReviewRejected,
    captured_binding,
    review_candidate,
)
from counties.common.import_writers import writer_status
from counties.common.models import ImportCandidate, ImportOperation

action, *arguments = os.environ["VERIFY_ARGS"].split()


def stage(year: str, value: str, area: str, *sources: str) -> None:
    # The homes of the seed, not the published rows: after load_brazoria_cad those have no
    # coordinates. Leaving out a home that search shows would hold the import for a review.
    downloads = Path(settings.BRAZORIA_DOWNLOAD_DIR)
    downloads.mkdir(parents=True, exist_ok=True)
    if "cad" in sources:
        write_cad_archive(
            downloads / certified_archive_name(int(year)),
            year=int(year),
            identities=tuple(NEIGHBOURHOOD),
            prefix=f"{year}-07-23_003457_",
            assessed_values={SUBJECT: int(value)},
            living_areas={SUBJECT: int(area)},
        )
    if "gis" in sources:
        write_parcel_zip(
            downloads / parcel_archive_name(),
            [
                {"prop_id": prop_id, "latitude": float(place[0]), "longitude": float(place[1])}
                for prop_id, place in NEIGHBOURHOOD.items()
                if place is not None
            ],
        )
    print(f"staged    {year} {' '.join(sources)}: {len(NEIGHBOURHOOD)} homes, ", end="")
    print(f"{SUBJECT} {value} {area}")


def apply(start: str = "") -> None:
    """Apply the newest candidate whose id begins with ``start``, as the admin pages do.

    One that waits for a review is approved first.
    """
    candidate = ImportCandidate.objects.filter(county="brazoria", pk__startswith=start).first()
    if candidate is None:
        raise SystemExit(f"no Brazoria candidate {start}")
    operator = get_user_model().objects.get(username="verify-admin")
    print("apply    ", str(candidate.pk)[:8], candidate.state)
    try:
        if candidate.state == "awaiting_review":
            review_candidate(
                candidate,
                user=operator,
                reason="Verification: made-up homes, loss and first import expected",
                decision="approved",
                expected_binding=captured_binding(candidate),
            )
            candidate.refresh_from_db()
            print("review   ", candidate.state)
        candidate_lifecycle.apply(candidate, user=operator, reason="Verification")
    except ImportReviewRejected as exc:
        raise SystemExit(f"refused   {exc}") from None


def state() -> None:
    snapshot = BrazoriaPropertySnapshot.objects.filter(is_active=True).first()
    subject = PropertyAccount.objects.filter(
        prop_id=SUBJECT, tax_year=snapshot.tax_year if snapshot else None
    ).first()
    if subject is None:
        print("subject   none")
    else:
        place = "no coordinates" if subject.latitude is None else "with coordinates"
        print(f"subject   value {subject.assessed_value}, ", end="")
        print(f"living area {subject.living_area}, {place}")
    print("published", snapshot and f"year {snapshot.tax_year}, {snapshot.outcome}")
    operation = ImportOperation.objects.filter(county="brazoria").first()
    if operation is None:
        print("operation none")
        return
    candidate = ImportCandidate.objects.filter(operation=operation).first()
    print("operation", str(operation.pk)[:8], operation.intent, operation.status, end="")
    print(f", requested {operation.requested_year}, candidate {candidate and candidate.state}")
    print("warnings ", operation.warnings)
    print("errors   ", operation.errors)
    if candidate and (coverage := candidate.evidence.get("coverage")):
        print("review   ", coverage["review_reasons"])
    print("writer   ", writer_status("brazoria"))


if action == "stage":
    year, value, area, *chosen = arguments
    stage(year, value, area, *(chosen or ("cad", "gis")))
elif action == "apply":
    apply(*arguments)
elif action == "state":
    state()
else:
    raise SystemExit(f"unknown action {action!r}")
