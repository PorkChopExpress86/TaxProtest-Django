"""Synthetic sources and stored state for history-import.sh; run through ``manage.py shell``.

VERIFY_ACTION picks what to do. The BCAD directories come from history-import.sh and lie
inside the container, so nothing is written to the checkout's ``counties/brazos/var/``.
"""

import os
import zipfile
from pathlib import Path

from django.conf import settings

from counties.brazos.models import BrazosHistoricalCoverage
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.test_import_brazos_assessment_history import _entity_info_line
from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory

SUBJECT = "BT0000000001"
MEMBER = "APPRAISAL_ENTITY_INFO.TXT"

action = os.environ["VERIFY_ACTION"]
year = int(os.environ["VERIFY_YEAR"])
downloads = Path(settings.BCAD_DOWNLOAD_DIR)
extracted = Path(settings.BCAD_EXTRACT_DIR)
archive = downloads / certified_archive_name(year)

if action.startswith("stage"):
    downloads.mkdir(parents=True, exist_ok=True)
    extracted.mkdir(parents=True, exist_ok=True)
    member, assessed = MEMBER, "000000000242613"
    if action == "stage-dated":
        member = f"{year}-07-23_002022_{MEMBER}"
    elif action == "stage-new-layout":
        member = f"{year} CERTIFICATION EXPORT/{year}-09-01_101500_{MEMBER}"
        assessed = "000000000200000"
    elif action == "stage-no-entity-file":
        member = "README.TXT"
    row = _entity_info_line(
        SUBJECT,
        f"{year:05d}",
        "G1",
        assessed_raw=assessed,
        market_raw="000000000676378",
        appraised_raw="000000000243298",
    )
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as target:
        target.writestr(member, row + "\r\n")
    if action == "stage-bad-zip":
        archive.write_bytes(b"not a zip")
    elif action == "stage-bad-data":
        # A valid zip whose compressed data opens with a block type deflate does not have.
        content = bytearray(archive.read_bytes())
        content[30 + len(MEMBER)] = 0x07
        archive.write_bytes(content)
    print(f"{action}: {archive}")
elif action == "state":
    history = AssessmentHistory.objects.filter(county="brazos").order_by("tax_year")
    print("rows     ", list(history.values_list("account_number", "tax_year", "assessed_value")))
    coverage = BrazosHistoricalCoverage.objects.order_by("tax_year")
    print("coverage ", list(coverage.values_list("tax_year", "status", "failure_category")))
    operation = ImportOperation.objects.filter(intent="assessment_history").first()
    if operation is None:
        print("operation none")
    else:
        print("operation", str(operation.pk)[:8], operation.status)
        print("warnings ", operation.warnings)
        print("sources  ", [source["path"] for source in operation.evidence.get("sources", [])])
        print("retained ", operation.evidence.get("working_sources", []))
        print("reused   ", operation.evidence.get("reused_from", {}))
    files = [
        str(path)
        for root in (downloads, extracted)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    ]
    print("files    ", files)
else:
    raise SystemExit(f"unknown VERIFY_ACTION {action!r}")
