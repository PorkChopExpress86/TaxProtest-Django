"""Synthetic sources and stored state for harris-history-import.sh; run through ``manage.py shell``.

VERIFY_ARGS holds the action and its arguments, already checked by the script. The HCAD
directories come from it too and lie inside the container, so nothing is written to the
checkout's ``counties/harris/var/``.
"""

import os
import zipfile
from pathlib import Path

from django.conf import settings

from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId

SUBJECT = "HT0000000001"

action, *arguments = os.environ["VERIFY_ARGS"].split()
year = int(os.environ["VERIFY_YEAR"])
downloads = Path(settings.HCAD_DOWNLOAD_DIR) / "assessment_history"
extracted = Path(settings.HCAD_EXTRACT_DIR) / "assessment_history"
rows = AssessmentHistory.objects.filter(county="harris", tax_year=year)


def write_zip(source_id: HcadSourceId, member: str, text: str) -> Path:
    archive = downloads / str(year) / DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).filename
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as target:
        target.writestr(member, text)
    return archive


if action == "stage":
    value, hearing, fault = [*arguments, ""][:3]
    write_zip(
        HcadSourceId.REAL_ACCOUNT_OWNER,
        "real_acct.txt",
        "acct\tyr\ttot_mkt_val\tassessed_val\ttot_appr_val\n"
        f"{SUBJECT}\t{year}\t{value}\t{value}\t{value}\n",
    )
    member = "arb_hearings_real.txt"
    archive = write_zip(
        HcadSourceId.HEARING_FILES,
        {
            "subfolder": f"{year}/{member}",
            "capitals": member.upper(),
            "missing": "readme.txt",
        }.get(fault, member),
        "acct\tTax_Year\tFinal_Appraised_Value\tFinal_Market_Value\n"
        f"{SUBJECT}\t{year}\t{hearing}\t{hearing}\n",
    )
    if hearing == "none":
        archive.unlink()
    elif fault == "damaged":
        archive.write_bytes(b"not a zip")
    print("staged   ", *arguments)
elif action == "forget":
    print("forgot   ", rows.delete()[0], "row(s)")
elif action == "state":
    print("rows     ", list(rows.values_list("account_number", "assessed_value", "market_value")))
    operation = ImportOperation.objects.filter(county="harris", intent="assessment_history").first()
    if operation is None:
        print("operation none")
    else:
        print("operation", str(operation.pk)[:8], operation.status)
        print("warnings ", operation.warnings)
        print("errors   ", operation.errors)
        print("sources  ", [source["path"] for source in operation.evidence.get("sources", [])])
        print("reused   ", operation.evidence.get("reused_from", {}))
    files = [
        str(path)
        for root in (downloads, extracted)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    ]
    print("files    ", files)
else:
    raise SystemExit(f"unknown action {action!r}")
