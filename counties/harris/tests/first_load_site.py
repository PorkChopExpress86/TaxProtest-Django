"""Everything that HCAD offers for a whole Harris first load, for a few made-up homes.

``first_load_process`` serves the same files to a first load that runs as a process of its own.
"""

from __future__ import annotations

from collections.abc import Sequence

from counties.harris.assessment_history import HEARING_MEMBER
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tests.hcad_imports import (
    BUILDINGS,
    FOUR_HOMES,
    OWNERS,
    PARCELS,
    building_texts,
    parcels_zip,
    zipped,
)
from counties.harris.tests.test_import_hcad_jur_exempt import (
    DSCR_HEADER,
    EXEMPT_HEADER,
    RATE_HEADER,
    VALUE_HEADER,
)

RATES = HcadSourceId.REAL_JUR_EXEMPT
HEARINGS = HcadSourceId.HEARING_FILES
ZIP_CODE = "77002"
#: The rate of each taxing unit for $100 of value.
UNIT_RATES = {"001": "0.878300", "040": "0.380960"}
EXEMPTION = 10_000


def url(year: int, source_id: HcadSourceId) -> str:
    return DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).get_url(year)


def market_value(year: int) -> int:
    return 200_000 + (year - 2020) * 10_000


def owners_file(year: int, accounts: Sequence[str] = FOUR_HOMES) -> bytes:
    """The property file, with every column that the property import and the history read."""
    value = market_value(year)
    rows = "".join(
        f"{account}\t{year}\tA1\t{value}\t{value}\t{value}\t{number} MAIN ST\tHOUSTON\t{ZIP_CODE}"
        f"\t{number}\tMAIN\n"
        for number, account in enumerate(accounts, 101)
    )
    header = (
        "acct\tyr\tstate_class\ttot_appr_val\ttot_mkt_val\tassessed_val\tsite_addr_1\tsite_addr_2"
        "\tsite_addr_3\tstr_num\tstr\n"
    )
    return zipped({"real_acct.txt": header + rows})


def hearings_file(year: int, account: str, value: int) -> bytes:
    """The hearing file, in which ``account`` won ``value``."""
    header = "acct\tTax_Year\tFinal_Appraised_Value\tFinal_Market_Value\n"
    return zipped({HEARING_MEMBER.name: f"{header}{account}\t{year}\t{value}\t{value}\n"})


def rates_file(year: int, accounts: Sequence[str] = FOUR_HOMES, *, adopted: bool = True) -> bytes:
    """The jurisdiction file. Before the units adopt their rates, HCAD gives each as 0."""
    value = market_value(year)
    texts = {
        "jur_value.txt": [
            VALUE_HEADER,
            *(
                f"{account}\t{unit}\tI\t1.0000\t{value}\t{value - EXEMPTION}"
                for account in accounts
                for unit in UNIT_RATES
            ),
        ],
        "jur_exempt.txt": [
            EXEMPT_HEADER,
            *(
                f"{account}\t{unit}\tRES\t{EXEMPTION}"
                for account in accounts
                for unit in UNIT_RATES
            ),
        ],
        "jur_exemption_dscr.txt": [DSCR_HEADER, "RES\tResidential Homestead"],
        "jur_tax_dist_exempt_value_rate.txt": [
            RATE_HEADER,
            *(
                f"Real\t{unit}\tUNIT {unit}\tRES\t{rate}\t{rate if adopted else '0.000000'}"
                f"\t{EXEMPTION}\t0.000000"
                for unit, rate in UNIT_RATES.items()
            ),
        ],
    }
    return zipped({name: "\n".join(lines) + "\n" for name, lines in texts.items()})


def everything(year: int, accounts: Sequence[str] = FOUR_HOMES) -> dict[str, bytes | int]:
    """What HCAD serves at each address: ``year``'s files, and the property files of five years."""
    return {
        **{url(past, OWNERS): owners_file(past, accounts) for past in range(year - 4, year + 1)},
        url(year, BUILDINGS): zipped(building_texts(accounts)),
        url(year, PARCELS): parcels_zip(*accounts),
        url(year, RATES): rates_file(year, accounts),
    }
