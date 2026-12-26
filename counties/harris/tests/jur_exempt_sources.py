"""Whole versions of HCAD's jurisdiction files, told apart by every value and rate they hold."""

from __future__ import annotations

import zipfile
from collections import Counter
from decimal import Decimal
from pathlib import Path

from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate

TAX_YEAR = 2025
#: Enough rows for a damaged ``jur_value.txt`` to be written part way before it fails: extraction
#: writes nothing until it has read 256 KiB (``shutil.COPY_BUFSIZE``) or the whole file.
ROWS = 10_000
RATES = 300

VALUE_MEMBER = "jur_value.txt"
RATE_MEMBER = "jur_tax_dist_exempt_value_rate.txt"
DESCRIPTION_MEMBER = "jur_exemption_dscr.txt"

#: Each version's values start with its own digit (100,000s, 300,000s, 500,000s), and so do its
#: rates ($0.1, $0.3, $0.5 per $100).
_LEADING_DIGIT = {"loaded": 1, "older": 3, "newer": 5}
_VERSION = {digit: version for version, digit in _LEADING_DIGIT.items()}


def members(version: str) -> dict[str, str]:
    """Return a version's files by name, in the order HCAD's archive holds them."""
    digit = _LEADING_DIGIT[version]
    values = [digit * 100_000 + row * 7919 % 100_000 for row in range(ROWS)]
    return {
        "jur_exempt.txt": f"acct\ttax_district\texempt_cat\texempt_val\n{0:013}\t000\tRES\t10\n",
        DESCRIPTION_MEMBER: f"exempt_cat\texemption_dscr\nRES\tHomestead, {version}\n",
        VALUE_MEMBER: "acct\ttax_district\ttp_cd\tpct_district\tappraised_val\ttaxable_val\n"
        + "".join(
            f"{row:013}\t{row % RATES:03}\tI\t1.0000\t{value}\t{value - 10 * (row == 0)}\n"
            for row, value in enumerate(values)
        ),
        RATE_MEMBER: "RP_TYPE\ttax_dist\tname\texempt_cd\tprop\tcurr\texempt_val\texempt_rate\n"
        + "".join(
            f"Real\t{unit:03}\tUNIT {unit}\tRES\t0.1\t0.{digit}{unit:05}\t0\t0\n"
            for unit in range(RATES)
        ),
    }


def write_folder(folder: Path, version: str) -> Path:
    folder.mkdir(parents=True)
    for name, text in members(version).items():
        (folder / name).write_text(text, encoding="latin-1")
    return folder


def write_archive(archive: Path, version: str, *, without: str | None = None) -> Path:
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as contents:
        for name, text in members(version).items():
            if name != without:
                contents.writestr(name, text)
    return archive


def stored() -> dict[str, dict[str, int]]:
    """Count the stored base rows and rates by the version they came from."""
    values = PropertyJurisdictionExemption.objects.filter(
        county="harris", tax_year=TAX_YEAR, exemption_code=""
    ).values_list("taxable_value", flat=True)
    rates = TaxUnitRate.objects.filter(county="harris", tax_year=TAX_YEAR).values_list(
        "adopted_rate", flat=True
    )
    return {
        "rows": dict(Counter(_VERSION[int(value // 100_000)] for value in values)),
        "rates": dict(Counter(_VERSION[int(rate * 100 / Decimal("0.1"))] for rate in rates)),
    }


def whole(version: str) -> dict[str, dict[str, int]]:
    """What ``stored`` returns when exactly one version is loaded, completely."""
    return {"rows": {version: ROWS}, "rates": {version: RATES}}
