"""Synthetic sources and stored state for harris-jurisdiction-import.sh, run in ``manage.py shell``.

VERIFY_ARGS holds the action and its arguments, already checked by the script. The HCAD
directories come from it too and lie inside the container, so nothing is written to the
checkout's ``counties/harris/var/``.
"""

import os
import zipfile
from pathlib import Path

from django.conf import settings

from counties.common.models import ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId

SUBJECT = "HT0000000001"
VALUE_FILE = "jur_value.txt"

action, *arguments = os.environ["VERIFY_ARGS"].split()
year = int(os.environ["VERIFY_YEAR"])
source = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(HcadSourceId.REAL_JUR_EXEMPT)
archive = Path(settings.HCAD_DOWNLOAD_DIR) / source.filename


def stage(value: str, taxable: str, fault: str = "") -> None:
    exempt = int(value) - int(taxable)
    values = (
        "acct\ttax_district\ttp_cd\tpct_district\tappraised_val\ttaxable_val\n"
        f"{SUBJECT}\t040\tI\t1.0000\t{value}\t{taxable}\n"
    )
    files: dict[str, str | bytes] = {
        "jur_exempt.txt": "acct\ttax_district\texempt_cat\texempt_val\n"
        f"{SUBJECT}\t040\tRES\t{exempt}\n",
        "jur_exemption_dscr.txt": "exempt_cat\texemption_dscr\nRES\tResidential Homestead\n",
        "jur_tax_dist_exempt_value_rate.txt": "RP_TYPE\ttax_dist\tname\texempt_cd\tprop\tcurr\t"
        "exempt_val\texempt_rate\nReal\t040\tHARRIS COUNTY\tRES\t0.4\t0.5\t0\t0\n",
    }
    if fault != "missing":
        files[VALUE_FILE] = values.encode("utf-16") if fault == "utf-16" else values
    if fault == "clash":
        files[f"{VALUE_FILE}/x"] = ""
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as target:
        for name, content in files.items():
            target.writestr(name, content)
    if fault == "damaged":
        archive.write_bytes(b"not a zip")
    print("staged   ", value, taxable, fault)


def state() -> None:
    chosen = {"county": "harris", "tax_year": year}
    rows = PropertyJurisdictionExemption.objects.filter(**chosen)
    shown = ("account_number", "tax_unit_code", "exemption_code", "taxable_value")
    print("rows     ", list(rows.values_list(*shown, "exemption_amount")))
    rates = TaxUnitRate.objects.filter(**chosen)
    print("rates    ", list(rates.values_list("tax_unit_code", "adopted_rate")))
    operation = ImportOperation.objects.filter(county="harris").first()
    if operation is None:
        print("operation none")
    else:
        print("operation", str(operation.pk)[:8], operation.intent, operation.status)
        print("ended    ", operation.finished_at is not None)
        print("warnings ", operation.warnings)
        print("errors   ", operation.errors)
    roots = Path(settings.HCAD_DOWNLOAD_DIR), Path(settings.HCAD_EXTRACT_DIR)
    print("files    ", [str(p) for root in roots for p in sorted(root.rglob("*")) if p.is_file()])


if action == "stage":
    stage(*arguments)
elif action == "state":
    state()
else:
    raise SystemExit(f"unknown action {action!r}")
