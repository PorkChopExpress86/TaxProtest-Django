# Brazos assessed/total/market value + state_class

> **Status: dated research snapshot (2026-08). The Recommendation below is superseded.**
> The code does not take total, land or improvement value from the GIS shapefile. The shapefile is a
> rolling current/preliminary snapshot whose dollar values do not match the target tax year.
> `total_value`, `land_value` and `improvement_value` are loaded from the certified
> `APPRAISAL_INFO.TXT` instead, and `assessed_value` is rolled up from `APPRAISAL_ENTITY_INFO.TXT`
> (see the `counties/brazos/models.py` module docstring, `counties/brazos/gis_refresh.py`, and
> ADR-0003). `state_cd` is ingested as `state_class`, but
> `is_residential` is deliberately not derived from it. Record widths are for the 2025 export; the
> 2026 `APPRAISAL_INFO.TXT` record is 9,714 characters.
>
> **Correction, 2026-12-22 ([#292](https://github.com/PorkChopExpress86/TaxProtest-Django/issues/292)): Attempt 1 below is wrong.**
> `APPRAISAL_INFO.TXT` does hold the certified property-wide values, in whole dollars. Attempt 1
> rejected them because it read them at the wrong scale. They are loaded since
> [#300](https://github.com/PorkChopExpress86/TaxProtest-Django/issues/300), as the next section
> describes, and must still not be taken from the shapefile. Checked against BCAD's official file layout, version 8.0.34, and every row
> of the 2025 and 2026 certified exports. Positions in this note are 1-based and inclusive; the
> offsets in the dated body are 0-based and end-exclusive.
>
> - Positions 1856-1870 (offset `1855:1870`) are the agricultural use value and 1871-1885 (offset
>   `1870:1885`) are the agricultural market value. Both are property-wide whole dollars, not one
>   segment's acreage and land value.
> - The rejected total of 22,379.52 for property `000000010011` was its market value of $2,237,952
>   read at the wrong scale.
> - The land and improvement components are at 1796-1855, appraised value at 1916-1930 and assessed
>   value at 1946-1960. That assessed value is before the agricultural deduction. The one at 8618-8632
>   is after it, and matches `APPRAISAL_ENTITY_INFO.TXT` on about 99% of agricultural rows.
>
> `APPRAISAL_LAND_DETAIL.TXT` (199 characters per row) was also misread until then: land value was
> divided by 100, and acreage was read from the end of the agricultural value. The correct fields:
>
> | Field | Positions | Format | Loaded |
> |---|---|---|---|
> | size in acres | 70-83 | 4 implied decimals | yes |
> | size in square feet | 84-97 | whole number | no |
> | land market value | 141-154 | whole dollars | yes |
> | agricultural value | 171-184 | whole dollars | no |
>
> | Check | 2025 | 2026 |
> |---|---|---|
> | Land rows, all 199 characters long | 82,777 | 85,455 |
> | Acres × 43,560 agrees with the square-feet field | 82,657 of 82,704 (99.94%) | 85,442 of 85,450 (99.99%) |
> | Acres per property equal BCAD's own property total | 78,092 of 78,092 | 80,747 of 80,747 |
> | Land value per property equals BCAD's property-level land components, in whole dollars | 75,890 of 78,092 (97.2%) | 77,940 of 80,747 (96.5%) |
> | The same land value check, divided by 100 | 0 | 0 |
>
> - Acreage "agrees" when it is within 0.1%, or 2.5 square feet on tiny lots. The exceptions (47 rows
>   in 2025, 8 in 2026) are nearly all small lots where the county's two size figures differ by 2% or
>   less.
> - Most land value exceptions differ by a ratio of 1.04 to 1.5 and cluster in state codes O1 and O2. A
>   few differ by much more, often because the property-level value is a nominal $100. They are not a
>   general scale error, and their cause was not established.

## Certified values loaded from `APPRAISAL_INFO.TXT` (2026-12-22, #300)

Positions are 1-based and inclusive, from BCAD's official file layout, version 8.0.34. Values are
whole dollars, one per property.

| Layout field | Positions | `PropertyAccount` column |
|---|---|---|
| `land_hstd_val` + `land_non_hstd_val` | 1796-1810, 1811-1825 | `land_value` |
| `imprv_hstd_val` + `imprv_non_hstd_val` | 1826-1840, 1841-1855 | `improvement_value` |
| `ag_market`, `timber_market` | 1871-1885, 1901-1915 | not loaded |
| `appraised_val` | 1916-1930 | not loaded; equals market value on every row |
| `ten_percent_cap` | 1931-1945 | `homestead_cap_amount` |
| `assessed_val` | 1946-1960 | not loaded; before the agricultural deduction |
| `imprv_state_cd`, `land_state_cd`, `personal_state_cd` | 2732-2761, 10 characters each | not loaded; `state_class` comes from the shapefile |
| `market_value` | 4214-4227 | `total_value` |
| `nhs_cap_loss` (Tax Code 23.231) | 9068-9082 | `circuit_breaker_cap_amount` |

Every row of the 2025 and 2026 certified exports was checked:

| Check | 2025 | 2026 |
|---|---|---|
| Rows, one per property | 149,225 | 132,377 |
| Market = land + improvement + agricultural market + timber market, real property (`R`) | 79,143 of 79,143 | 81,812 of 81,812 |
| The same, mobile homes (`MH`) | 4,605 of 4,605 | 4,653 of 4,653 |
| The same, minerals (`MN`) | 23,123 of 56,257 | 11,701 of 36,115 |
| The same, personal property (`P`) | 462 of 9,220 | 492 of 9,797 |
| Assessed = appraised − homestead cap − circuit-breaker cap | 149,225 of 149,225 | 132,377 of 132,377 |
| Rows with a homestead cap amount | 14,153 | 10,037 |
| Rows with a circuit-breaker cap amount | 7,060 | 13,138 |
| Rows with both | 0 | 1 |

- Minerals and personal property have a market value but no land or improvement part, so the sum
  matches only where the market value is zero.
- `land_value` leaves out agricultural and timber market value, so on those properties
  `land_value + improvement_value` is less than `total_value`.
- The circuit-breaker cap began in tax year 2024, and older exports have no field for it: the 2022
  and 2023 records are 9,067 characters. CAD inspection refuses such an export and says that it
  predates the field (#314). Assessment history reads `APPRAISAL_ENTITY_INFO.TXT` and is not affected.

## Which entity row gives the assessed value (2026-12-22, #311)

`APPRAISAL_ENTITY_INFO.TXT` has one row per property and taxing unit. A unit that covers only part
of a property has only that part's market, appraised and assessed value. In 2025, property
`000000010040` has $6,659 for the City of Bryan and $30,269 for the appraisal district and the
county.

`PropertyAccount.assessed_value` and the assessment history take the values from the appraisal
district's row (`CAD`), else the county's (`G1`), else the row with the largest assessed value. The
result was compared with the assessed value after the agricultural deduction, at 8618-8632 of
`APPRAISAL_INFO.TXT`, on every property:

| Properties whose assessed value matches | 2025 | 2026 |
|---|---|---|
| Real property (`R`) | 79,125 of 79,143 (99.98%) | 81,791 of 81,812 (99.97%) |
| Mobile homes (`MH`) | 4,605 of 4,605 | 4,653 of 4,653 |
| Personal property (`P`) | 9,220 of 9,220 | 9,797 of 9,797 |
| Minerals (`MN`) | 53,410 of 56,257 (94.94%) | 33,211 of 36,115 (91.96%) |
| All | 146,360 of 149,225 (98.08%) | 129,452 of 132,377 (97.79%) |
| All, had the first row been used, as before | 142,314 (95.37%) | 126,659 (95.68%) |

- The appraisal district and county rows never differ in assessed value in either year. In 2025, 35
  personal property accounts have neither row; in 2026 every property has an appraisal district row.
- The remaining mismatches are not caused by the choice of row: no other row of those properties has
  a higher value.
- On the 18 and 21 real properties, the row used holds the assessed value before the agricultural
  deduction. On the minerals, the entity rows are lower than the property's own figure. The cause of
  neither was established, and the entity file's value is loaded.
- Some older exports have another unit's row above the appraisal district's: 147 properties in fire
  district 4 (`F4`) in 2020, and property `000000010584` in `MD2` in 2019 to 2022. The county row
  agrees with the appraisal district's on all of them, and the assessment history uses the latter.

## Original research note

Research for [wayfinder ticket #5](https://github.com/PorkChopExpress86/TaxProtest-Django/issues/5) on the [Brazos County tax-analysis parity map](https://github.com/PorkChopExpress86/TaxProtest-Django/issues/3).

## Question (as originally scoped)

Decode `total_value`, `land_value`, `improvement_value`, `assessed_value`, and `state_class` from `APPRAISAL_INFO.TXT`'s undecoded rollup region, ~byte offset 1745–2200 of the 9,247-char record.

## Finding: the original approach was a dead end — the GIS parcel shapefile answers this directly instead

### Attempt 1: decoding `APPRAISAL_INFO.TXT`'s rollup region — inconclusive, abandoned

The region from offset ~1795 onward is confirmed dense/structured — uniform 15-char zero-padded numeric slots, a flag character, two shorter numeric/comma-formatted fields (likely legal-description/plat references, not values — e.g. `873,1366`, `210,073`), an 8-digit `MMDDYYYY` date (likely a deed date), then more reserved zero fields.

Two candidate offsets were found with **high confidence but the wrong semantics**:
- Offset `1855:1870` (÷10000) matches a land segment's acreage.
- Offset `1870:1885` (÷100) matches a land segment's `land_value`.

But cross-checking against the already-ingested database (`PropertyLand` grouped by `prop_id`) showed these are **per-segment values, not property-wide totals** — a multi-parcel property (common in this rural county) has this offset holding only its *first* segment's value, not the sum. Not usable as "the property's land_value."

Two more candidate offsets (`1840:1855` for `improvement_value`; `1915:1930`/`1945:1960` for `total_value`/`assessed_value`) looked plausible on one anchor row, but the hypothesis `land + improvement = total` held for only 1,117 of 5,000 sampled rows (22%) — not reliable. Cross-checking a specific property (`prop_id=000000010011`) showed the candidate total (`22,379.52`) didn't reconcile with summed real data at all (off by orders of magnitude from a `PropertyImprovementDetail.detail_value` sum of `1,608,845.00`).

`state_class` was not located anywhere near this block — no alphanumeric 2-4 char code resembling Texas state-class codes turned up.

**Conclusion**: `APPRAISAL_INFO.TXT`'s 9,247-char record most likely encodes value data per-segment (per land parcel / per improvement), not as simple property-wide rollups — the record probably isn't "one row = one property with everything summed" the way the original ticket assumed. Confidently decoding this further would need figuring out the record's full repeating-segment structure, which is a much bigger undertaking than the rest of this file's decode.

### Attempt 2: the GIS parcel shapefile — answered directly, no further decoding needed

Full schema/CRS/join-key detail is in [docs/research/brazos-gis-parcel-shapefile.md](./brazos-gis-parcel-shapefile.md) (ticket #7's dedicated characterization). Source: `https://brazoscad.org/wp-content/uploads/2026/05/BrazosCADParcels_20260422.zip`.

The shapefile's `.dbf` attribute table has `market`, `Land_Val`, `Imprv_Val`, and `state_cd` as **clean, already-typed fields** — no byte-offset decoding required at all:

- `market` — total value
- `Land_Val` — land value
- `Imprv_Val` — improvement value
- `state_cd` — property class code (e.g. `A1`, `C1`, `F1`, `A7`, `E1`, `A2`, `B2`, `D1`, `A8`, `E4`)

**Rigorously validated**: `Land_Val + Imprv_Val == market` exactly, checked across a 2,000-row sample — **0 mismatches**. All value fields 100% populated; `state_cd` 99.65% populated. `state_cd` distribution looks like real Texas property-class codes, with `A1` dominant (48,195 of ~77,433 rows — plausibly residential).

Cross-validated against the test property used throughout this codebase's Brazos work (`prop_id=000000010002`, STASNY FAMILY RANCH LLC, a ranch property with `land_acres`=573.9): `market`=$5,501,797, `Land_Val`=$5,081,302, `Imprv_Val`=$420,495 — internally consistent and plausible for the property type.

## Recommendation

Use the GIS parcel shapefile's `market`/`Land_Val`/`Imprv_Val`/`state_cd` fields, not `APPRAISAL_INFO.TXT`'s undecoded region. This also means `is_residential` (currently unpopulated on `PropertyAccount`) becomes derivable once `state_cd` is ingested, the same way Harris derives it from `state_class`.

No `APPRAISAL_INFO.TXT` decoding work remains necessary for this ticket's original goal — the per-segment structure issue documented in Attempt 1 is noted for completeness but doesn't block anything now that the shapefile answers the question directly.
