# Texas cap selection is gated on tax year and value

HCAD's cap flag says whether a cap was applied to a year's value, not which one. Since 2024 it covers both the 10% homestead cap (Tax Code 23.23) and the 20% circuit-breaker cap (23.231), so `counties/common/cap_status.py` chooses the cap from the row's tax year and value.

The circuit breaker was added by Acts 2023, 88th Leg., 2nd C.S., Ch. 1 (S.B. 2) effective January 1, 2024, and expires December 31, 2026. For those tax years a flagged row's cap is the one whose limit its appraised value sits on. The limit is the prior value plus 10% or 20%, plus new construction. HCAD rounds it down to a whole dollar, so a value sits on a limit when it is at or below it by less than $1. A value on neither limit, or on both, names no cap: HCAD says a cap holds the value, so the limit it used is not one we can identify. In other years a flagged row is judged at 10%, because the 20% cap exists only for 2024 to 2026.

An unflagged row reports `cap_type="none"`: no cap was applied that year, whatever the rise. It is not measured against 20%, because most unflagged homes have a homestead exemption and none of them is held down by a cap. A pending or unrecognised flag reports `cap_type="unknown"`.

The 23.231(j) value ceiling ($5,000,000 for 2024, adjusted each year) is no longer tested, because flagged properties above it are held at 20%.

Choosing by value has a known cost: a homestead wrongly raised by exactly 20% reads as within the 20% cap. Exemption records could tell the two apart, but they are loaded for 2026 only.
