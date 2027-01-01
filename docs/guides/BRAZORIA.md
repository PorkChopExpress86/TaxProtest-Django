# Brazoria County (BCAD)

Brazoria County is the third county on the shared search, comparables and protest-report surface,
mounted at `/brazoria/`. Its county-owned package is `counties/brazoria/` (Django app label
`brazoria_cad`, table prefix `brazoria_cad_`).

## Sources

BCAD's public downloads page, <https://brazoriacad.org/public-gis-and-property-data-downloads/>,
links to public pCloud folders. The Brazoria portal resolves those folders through the public
pCloud API (`https://api.pcloud.com/showpublink`, `getpublinkdownload`) and selects:

- the main certified appraisal roll for the requested year (PACS 8.0.34 fixed-width exports).
  Preliminary exports, supplements, the separate mineral roll and legacy CSV-only copies are
  ignored. When BCAD lists several full-roll variants for one year, the portal uses the full
  `CERTIFIED_ALL`/`BRAZORIA_COUNTY_CERTIFIED` archive and refuses an ambiguous choice. The tax
  year of a roll is the year in its file name after the export date, and the year of the export date
  only when the name has no other;
- the current owner-joined parcel layer (`PARCELS_W_OWNER.zip`, excluding the old-files folder);
- the annual adopted tax-rate workbook from BCAD's current tax-rate page and historical tax-rate
  page (<https://brazoriacad.org/historical-tax-rates/>). The current page is the one that BCAD's menu
  names `<year> Tax Rates`. Its address can change each year.

The parcel layer is a **monthly current layer**, not a tax-year-certified GIS archive. Its
parcel shapes, site-address and state-class fields are used for location and class evidence with
the snapshot's parcel as-of provenance; its rolling dollar values are never used as certified
values. A property's position is a point inside its parcel's shape, because the layer's own
coordinate columns are 0 for thousands of parcels. A property without a usable point is loaded
without coordinates. Living area, year built, quality/class, construction attributes and extra
features come from the certified roll's improvement detail and attribute files. What was checked in
these files is in [the record of the 2026 files](../research/brazoria-2026-source-files.md).

## Runtime configuration

Brazoria uses its own runtime directories under `counties/brazoria/var/`:

| Variable | Purpose |
| --- | --- |
| `BRAZORIA_DOWNLOAD_DIR` | Downloaded source archives and workbooks |
| `BRAZORIA_EXTRACT_DIR` | Extracted source files |
| `BRAZORIA_LOG_DIR` | County import logs |
| `BRAZORIA_REPORT_DIR` | Generated reports |

`BRAZORIA_*` is used instead of the district's common `BCAD` abbreviation so it never collides
with Brazos County's existing `BCAD_*` variables. The warning logger is `brazoria_cad`.

## Operator commands

Run commands inside the project environment (in Docker, use `docker compose exec web ...`):

```bash
# Annual certified roll + current parcel refresh
python manage.py refresh_brazoria_annual --year 2026

# CAD-only stage (publishes an explicit Partial snapshot while parcel evidence is absent)
python manage.py load_brazoria_cad --year 2026

# Parcel-layer recovery for an active Partial snapshot
python manage.py load_brazoria_gis --year 2026

# Preview validation without publishing
python manage.py refresh_brazoria_annual --year 2026 --dry-run

# Five-year assessment history (2022-2026 is available from BCAD today)
python manage.py import_brazoria_assessment_history --start-year 2022 --end-year 2026

# Adopted tax rates for one year
python manage.py import_brazoria_tax_rates --year 2026
```

Without `--skip-download`, a property import asks BCAD which files it offers now:

- **The parcel layer** is always BCAD's current one. A kept copy is used only when it is that file.
- **The certified roll** on disk is used, with a warning when BCAD offers another one. `--force` loads
  BCAD's. A roll that you put there yourself is compared by its size.
- **When BCAD's page, a folder or the file for the year cannot be read,** the import fails and the
  published data stays.

`--skip-download` makes no request and uses what is on disk: when BCAD's site is down, for an older
parcel layer, or for a parcel layer that you put there yourself. Add it too when `--skip-extract` is
refused because BCAD has a newer parcel layer than the extracted one. The assessment-history import
uses a year's roll from disk in the same way, with the same warning, and `--force` loads BCAD's.

The property-import commands accept `--skip-download`, `--skip-extract` and `--force`, and report
the shared Import disposition from `counties/common/import_disposition.py` (ADR-0023). The tax-rate
and assessment-history commands record their own Import operations and print their own summaries. A property import publishes at
once, also the first one into an empty database, unless its comparison with the published data holds or
blocks it. It is held for review when more than 1% of the homes that were ready for an outcome are lost, or
when it supports an outcome that no published home was ready for while homes were ready for another one: then
open Django admin, review the candidate, approve it, and apply it. It is blocked, and no approval releases it, when no home is ready for an
outcome that it supports. `compare_coverage` in `counties/common/import_coverage.py` is the rule, and
[ADR-0010](../adr/0010-property-publication-reviews-coverage-loss.md) has the policy behind it and the losses
that are only recorded.

A full import needs time and disk. On 2027-01-01 the real 2026 files took about 10 minutes on a development
computer, and the import's process used 1.1 GiB of memory at its peak. Each extracted copy takes about 10 GB
of disk.

When the parcel layer cannot be fetched, read or validated, `refresh_brazoria_annual` fails and
changes nothing, with or without `--dry-run`. To publish without the parcel layer, run
`load_brazoria_cad`: the Partial snapshot it publishes has no comparables, protest reports or tax
estimates. Over a Completed snapshot the coverage check does not hold the loss of those, so the
Partial snapshot can publish at once, without review. They return when a Completed snapshot is
published again. The candidate that `load_brazoria_gis` prepares for one is held for review: approve
and apply it in Django admin.

## Data notes and limitations

- **Exemption/jurisdiction rows** come from the certified `APPRAISAL_ENTITY_INFO.TXT`. Brazoria's
  whole-property rows rank the appraisal district (`CAD`) first and Brazoria County (`GBC`) second;
  partial units cover only their share. Only source-verified exemption amounts are stored.
- **Tax rates** are published as dollars per $100 and stored as fractions. Blank, unadopted and
  “Will not Collect” entries are not stored as zero and remove the unit's stale rate for that year. A year's
  rates are stored only when the heading of the rate column names that year, as in “2026 TAX RATE”, and at
  least one unit has an adopted rate. Otherwise the import fails and the stored rates stay. A row with a rate
  and no code is skipped with a warning. Without `--year` the import takes the newest
  workbook. It stops when the historical or a current rates page could not be read or lists no
  workbook, when no menu links to a current page, or when the address of a link to a workbook or a
  current page cannot be read, because a newer workbook can be missing. With `--year` that is only a
  warning if the workbook of that year was found. If it was not found, the import fails: pass `--url`
  with `--year` to name the workbook. The import reads `.xlsx` workbooks only. On 2026-12-29 BCAD had
  only `.xls` workbooks for 2006 to 2015 and 2019, and only a PDF for 2021, so the rates of those years
  cannot be imported. The evidence-backed non-levying list includes the appraisal district, TIF zones
  and units marked “Will not Collect” (reviewed against the published workbook).
- **Assessment history** is imported per certified year with a durable coverage row; unavailable
  older years do not block the active snapshot and a refused year removes earlier rows for that year.
- **Features** of a home are the attribute rows of the types `Fireplace`, `Generator`, `Elevator`,
  `Elevators Commercial`, `BALCONY`, `Dock` and `Built-ins`. Only they are stored as
  features and counted as a comparison fact. A pool, garage or carport comes from the improvement
  detail instead (`AMENITIES` in `counties/brazoria/similarity.py`): it is shown with the features, and
  scored with them except in a land-only comparison. Other known types, such as `Factor 1`, are not stored. An import that
  meets a type it does not know does not store it either, and its Import operation in Django admin
  warns with the type's name and number of rows (a dry run does not). Then decide for each new type
  whether it is a feature, and add its exact name to `FEATURE_ATTRIBUTE_TYPES` or
  `IGNORED_ATTRIBUTE_TYPES` in `counties/brazoria/cad_refresh.py`. A change to either list reaches
  the published features only when a property import that reads the certified roll after the change
  is published.
- **A property with several parcels** has the position of its largest one when all of them lie within
  500 metres of each other. Otherwise it has no coordinates, so no comparables and no report, and the
  import's warning names such properties (the first 100, then how many more). The address and state
  code of a property with several parcels are never taken from the parcel layer.
- **Bedroom and bathroom counts** are missing for practically every home. The 2026 roll has two bedroom
  rows for the whole county. Its "Plumbing" values are mostly numbers whose meaning BCAD does not state.
  About one improvement in nine also names baths, such as `2FB`, which the import does not read. So these
  two factors are left out of every comparison, and a residential score cannot be above 94.8
  ([Score assembly](SIMILARITY.md#4-score-assembly)).
- **State codes** come from the parcel layer. A code that does not fit its column is ignored, not cut:
  the rest of the property loads, and the import stores one warning that names such properties (the
  first 100, then how many more).
- **Mineral roll** and mineral/utility protest analysis are out of scope for this county intake.
- **Mineral and personal property accounts** (`MN` and `P`) are also in the certified roll. They
  are imported, but the search does not list them. Mobile homes (`MH`) are listed.
- The scheduled `counties.brazoria.tasks.check_brazoria_sources` task warns when BCAD offers a newer
  roll, changed parcel layer or changed tax-rate workbook, without loading data. It checks each source
  on its own: one that could not be read gives a warning that names it, and the others are still
  checked. The roll and the parcel layer are found through BCAD's downloads page: when that page cannot
  be read, the warning names the page, and neither of the two is checked. An incomplete list of rate
  workbooks gives a warning too, and those that were found are still checked. The workbook is compared
  with the one whose rates are stored for the published year. Shared source cleanup retains and removes
  files only under Brazoria's registered runtime roots.

## Review and release

The county uses the shared County registration (writer lock key `742103`), Candidate lifecycle,
Import operation audit, source retention and Django admin review/apply. A code change to stored
import evidence follows ADR-0024: inspect open candidates on the deployment host before merging.
