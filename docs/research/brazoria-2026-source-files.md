# What Brazoria's 2026 source files hold

> **Status: dated research record (2026-12-29).** It describes two files of the Brazoria Central Appraisal
> District (BCAD): the certified roll dated 2026-07-23 and the owner-joined parcel layer dated 2026-09-09.
> Older years were not measured. It has no names, addresses or property numbers.

The roll has the same fixed-width format as the one of Brazos County (PACS 8.0.34), but not always the same
kind of values. A rule that was found in Brazos's files was not checked here unless this record says so.
[BRAZORIA.md](../guides/BRAZORIA.md) says what the import does with these files.

## The certified roll

| File | What was measured |
|---|---|
| `APPRAISAL_INFO.TXT` | 9,714 characters in each record |
| `APPRAISAL_ENTITY_INFO.TXT` | 3,005 characters in each record |
| `APPRAISAL_IMPROVEMENT_INFO.TXT` | None of the 260,921 improvement ids occurs twice |
| `APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT` | 1,135,870 rows, of which 2,584 repeat another one byte for byte. The unlabelled field at 41-52 has 1,056,065 distinct values, so it is no id of a row |

**Property types:** 184,819 `R` (real), 40,203 `MN` (mineral), 18,309 `P` (personal property) and 8,767 `MH`
(mobile home).

**Improvement types,** the most common: 171,185 `R`, 49,608 `I`, 23,687 `C` and 16,379 `M`.

**Bedrooms and bathrooms:** two bedroom rows for the whole county. Of the 136,869 "Plumbing" rows, the import's
patterns for a bath count read one. Most values are numbers whose meaning BCAD does not state. About one
improvement in nine also names baths, such as `2FB`.

**Storeys** (#614): a home has a detail row of its own for the main area of each storey. The
residential (`R`) improvements have 129,919 rows `MAIN AREA`, 40,842 rows `MAIN AREA 2 STORY` and 99 rows
`MAIN AREA 3 STORY`. `SECOND FLOOR`, as Brazos writes it, never occurs. With the improvement
that the similarity score uses, 77,963 properties have one storey, 38,619 have two, 90 have three, and 1,849
have no such row.

## The parcel layer

The layer has 280,818 rows, in the coordinate system EPSG:2278 (#613).

- 146,142 properties have exactly one row, and 29,493 have several.
- For 18,431 of the properties with one row, the layer's own X and Y columns give a place outside the county:
  18,339 at 0,0 and 89 more at latitude 0. About 9,800 properties with a residential improvement are affected.
- Every row has a shape, and every shape gives a point inside the county. For the 127,596 properties whose X and
  Y are in the county, half of these points are within 1 m of them, 99% within 41 m, and 19 are more than 500 m
  away.
- The centre of the shape is outside the parcel for 3,777 rows, and 45 shapes are invalid.

## The import

On the same day an import of these files took 27 minutes and 5.3 GB of memory, and about 10 GB of disk for each
extracted copy.
