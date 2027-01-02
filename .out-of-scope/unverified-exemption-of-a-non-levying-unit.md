# Tax impact for a home whose only unverified exemption is of a non-levying unit

A home gets no tax impact when one of its taxing units has an unverified exemption: a row in
`PropertyJurisdictionExemption` with an exemption code but no amount and no percentage. That also holds when
the unit is a non-levying unit, which adds no tax whatever its exemptions are.

It was reproduced in Brazoria with NAV (Port Freeport), which collects no tax in 2025. The home had its tax
impact until NAV got an `UNVERIFIED` row. Then it had none, with the reason "2025 exemption amounts are
unverified for taxing unit NAV (Port Freeport)". A non-levying unit without a base row blocks it in the same
way, but the property imports of both counties store a base row for every unit of a property.

ADR-0019 frees non-levying units from the adopted rate, and from nothing else. `_tax_input_gap` in
`counties/brazoria/readiness.py` and in `counties/brazos/readiness.py` follows it: it leaves these units out of
the rate check only. `calculate_tax_impact` in `counties/common/tax_impact.py` also looks at the exemptions and
the base row of a unit before it asks whether the unit levies tax.

## Why this is out of scope

The repository owner decided on 2026-12-29 to leave ADR-0019 as it is.

No home is affected:

- **Brazos:** on the live 2026 data, 17,738 homes have an unverified exemption. None of them is blocked only by
  non-levying units.
- **Brazoria:** in BCAD's certified roll of 2026, 5 of 252,098 properties have an unverified exemption only for
  non-levying units. None of the 5 has a residential improvement, or any other, so none has the living area
  that a report needs, and without a report there is no tax impact to show.

The change would alter a readiness rule in two counties. ADR-0024 allows its release only when no candidate of
these counties is awaiting review or approved, and candidates that are held back must be prepared again after
it. That is much to ask for a change that no home would notice.

A trial of the change, in the readiness of both counties and in `calculate_tax_impact`, worked and broke no
existing test.

What would change this decision: a home that has a report and lacks tax impact only because of such a unit, or
a change of the same rule for another reason that can include this one.

Homes whose levying units have an unverified exemption are another matter: they rightly have no tax impact.

## Prior requests

- #616: "A taxing unit that levies nothing blocks the tax estimate when its exemption is unverified"
