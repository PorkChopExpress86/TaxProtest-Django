"""Real certified value fields of ``APPRAISAL_INFO.TXT`` rows from BCAD's 2025 export.

Each block is copied whole at the positions BCAD's official layout gives (version 8.0.34), so a
test that reads them does not repeat the parser's own field boundaries. The rest of a row, which
names its owner, is left out.
"""

from __future__ import annotations

from typing import NamedTuple

#: 0-based slices of a row: land_hstd_val to assessed_val, market_value, and nhs_cap_loss.
VALUE_BLOCK = (1795, 1960)
MARKET_VALUE = (4213, 4227)
CIRCUIT_BREAKER_CAP = (9067, 9082)


class RealInfoValues(NamedTuple):
    prop_id: str
    tax_year: int
    value_block: str
    market_value: str
    circuit_breaker_cap: str

    def slices(self) -> dict[tuple[int, int], str]:
        return {
            VALUE_BLOCK: self.value_block,
            MARKET_VALUE: self.market_value,
            CIRCUIT_BREAKER_CAP: self.circuit_breaker_cap,
        }


#: Agricultural land and a $685 homestead cap. Its row in APPRAISAL_ENTITY_INFO.TXT has the
#: same market value, and an assessed value of $242,613 after the agricultural deduction.
HOMESTEAD_CAPPED_2025 = RealInfoValues(
    "000000010013",
    2025,
    "000000000032376000000000000000000000000071255000000000135671000000000003996"
    "000000000437076000000000000000000000000000000000000000676378000000000000685"
    "000000000675693",
    "00000000676378",
    "000000000000000",
)

#: Land only, all of it in the non-homestead component, held by the circuit-breaker cap.
CIRCUIT_BREAKER_CAPPED_2025 = RealInfoValues(
    "000000010037",
    2025,
    "000000000000000000000001625000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000001625000000000000000000"
    "000000001008331",
    "00000001625000",
    "000000000616669",
)

#: Both improvement components above zero, agricultural land, and no cap.
UNCAPPED_2025 = RealInfoValues(
    "000000010011",
    2025,
    "000000000007542000000000000000000000000441581000000001328149000000000011179"
    "000000000460680000000000000000000000000000000000000002237952000000000000000"
    "000000002237952",
    "00000002237952",
    "000000000000000",
)
