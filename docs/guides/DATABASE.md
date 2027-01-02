# Database Configuration, Schema & ETL Guide

Comprehensive guide to database management, multi-county schemas, data imports, and ETL processes for TaxProtest-Django.

---

## Table of Contents

- [1. Architecture Overview](#1-architecture-overview)
- [2. Database Schemas](#2-database-schemas)
  - [Harris County (HCAD)](#harris-county-hcad)
  - [Brazos County (BCAD)](#brazos-county-bcad)
- [3. Data Sources](#3-data-sources)
- [4. Import Workflows](#4-import-workflows)
  - [Harris County Production Path](#harris-county-production-path)
    - [Individual Stage Commands (Harris)](#individual-stage-commands-harris)
  - [Brazos County Production Path](#brazos-county-production-path)
- [5. ETL Pipeline Architecture](#5-etl-pipeline-architecture)
  - [Row translation](#row-translation)
  - [Translated-row persistence](#translated-row-persistence)
  - [Extra Feature Detail Ingestion](#extra-feature-detail-ingestion)
- [6. Scheduled Background Imports (Celery Beat)](#6-scheduled-background-imports-celery-beat)
- [7. Verification & Diagnostic Commands](#7-verification--diagnostic-commands)

---

## 1. Architecture Overview

TaxProtest-Django supports multiple Texas appraisal districts. Each county brings its own distinct data schemas, source file layouts, and ETL pipelines, but maps into a shared web interface ([`counties/common/`](../../counties/common)):

```
counties/
├── harris/               # App label: 'data' (table prefix: data_*)
│   ├── models.py         # HCAD PropertyRecord, BuildingDetail, ExtraFeature
│   ├── etl_pipeline/     # HarrisPersistence, GISLoader, Readiness
│   ├── similarity.py     # Harris similarity scoring implementation
│   └── adapter.py        # Neutral Subject/Comp adapter
├── brazos/               # App label: 'brazos_cad' (table prefix: brazos_cad_*)
│   ├── models.py         # PACS PropertyAccount, PropertyImprovement, PropertyLand, etc.
│   ├── parsers/          # PACS fixed-width text parsers
│   ├── similarity.py     # Brazos similarity scoring implementation
│   └── adapter.py        # Neutral Subject/Comp adapter
└── common/               # Shared contracts, tax models, similarity math, analysis, charts, exports
```

---

## 2. Database Schemas

### Harris County (HCAD)

Database tables use the `data_` prefix (app label `data`):

#### `PropertyRecord` (`data_propertyrecord`)
- `account_number` (unique `CharField(20)`): 13-digit HCAD account identifier.
- `owner_name`, `address`, `city`, `zipcode`, `street_number`, `street_name`.
- `assessed_value`, `land_area`.
- `building_area`: Total area of all the home's buildings (sq ft).
- `state_class`: Property use classification (e.g. `A1` single-family residential).
- `is_residential` (`BooleanField`): Filtered flag derived from residential state classes.
- `is_data_ready` (`BooleanField`): `True` when residential building and room-count facts are populated. Coordinates are not required; a property without them is searchable, and its comparables and report say it lacks location data.
- `latitude`, `longitude` (`DecimalField`): GIS coordinates calculated from parcel centroids.
- `parcel_id` (`CharField(50)`): GIS parcel identifier.

#### `BuildingDetail` (`data_buildingdetail`)
- `property` (`ForeignKey(PropertyRecord)`): Associated property.
- `account_number`, `building_number`: Compound identifier.
- `building_type`: HCAD's improvement type (`impr_tp`), e.g. `1001` single family, `1006` condominium, `1007` townhome.
- `building_style`, `building_class`: empty, see below.
- `quality_code`: Ranked rating (`X`, `A`, `B`, `C`, `D`, `E`, `F`).
- `condition_code`: Physical condition, as HCAD's word: `Excellent`, `Very Good`, `Good`, `Average`, `Fair`, `Poor`, `Very Poor` or `Unsound`. It comes from the `PCR` rows of `structural_elem1.txt`; empty when a building has no such row, another word, or two different ones.
- `year_built`, `year_remodeled`, `effective_year` (empty, see below).
- `heat_area`: Heated living area of this one building (sq ft).
- `stories`: Story height from the `STY` rows of `fixtures.txt`; empty when HCAD has no row, gives 0, or gives two different values.
- `bedrooms`, `bathrooms`, `half_baths`, `fireplaces` (empty, see below).
- `is_active` (`BooleanField`): Active record flag.
- `import_date`, `import_batch_id`: Import metadata.

The importer looks for the style, class, effective-year and fireplace columns under names that HCAD's
current `building_res.txt` does not have, so these fields are empty for every building (checked
December 2026). Age in similarity therefore uses the remodel or build year.

An import that loads buildings, and whose load stage has no error, stores a warning when none of them
has stories, none has a building type, or none has a condition: HCAD may then have moved the field. An
import also loads without `structural_elem1.txt`, and its buildings then have no condition. An import
that skips extracting uses the files extracted before, which lack that file when an import from before
#478 extracted them. A recovery takes it from the kept zip. When the warnings are given is in
`_HarrisImportExecution.run` in [`orchestrator.py`](../../counties/harris/etl_pipeline/orchestrator.py).

#### `ExtraFeature` (`data_extrafeature`)
- `property` (`ForeignKey(PropertyRecord)`).
- `account_number`, `feature_code`, `feature_description`.
- `quantity`, `length`, `width`, `quality_code`, `condition_code`, `year_built`, `value`.
- `is_active`, `import_date`, `import_batch_id`.

#### `AssessmentHistory` (`data_assessmenthistory`)
Holds the rows of every county. Defined in [`counties/common/tax_models.py`](../../counties/common/tax_models.py), like the two tables below. One row per `(account_number, tax_year, county)`.
- `account_number`, `tax_year`, `county` (`harris`, `brazos` or `brazoria`).
- `market_value`, `appraised_value`, `assessed_value`.
- `prior_market_value`, `prior_appraised_value`, `new_construction_value`: from `real_acct.txt`; empty for Brazos and Brazoria.
- `cap_account`: whether a cap lowered the year's value, never which one. Harris stores HCAD's own `Y`, `N` or `Pending`; the Brazos and Brazoria imports set `Y` when `appraised_value` exceeds `assessed_value`, and otherwise leave it blank.

#### `TaxUnitRate` & `PropertyJurisdictionExemption`
- Taxing entity tax rates and property-specific jurisdiction exemptions for tax impact calculations. Both tables hold the rows of every county, told apart by `county`.

---

### Brazos County (BCAD)

Database tables use the `brazos_cad_` prefix (app label `brazos_cad`):

#### `PropertyAccount` (`brazos_cad_propertyaccount`)
One row per `(prop_id, tax_year)`.
- `prop_id` (`CharField(32)`): BCAD property identifier, 12 digits with leading zeros.
- `owner_name`, `mailing_address`, `mailing_city`, `mailing_state`, `mailing_zip`: from the certified `APPRAISAL_INFO.TXT`.
- `property_type`: BCAD's account type, from the same file: `R` real property, `MH` mobile home, `MN` mineral or `P` personal property. The search page and its CSV leave out `MN` and `P`. Their pages still open, and their history and taxes are still imported. An account that was imported before this column existed (December 2026) has an empty type, and is listed.
- `situs_address`: the property's street address, from `APPRAISAL_INFO.TXT`, or from the GIS parcel shapefile when that file has none for the property.
- `situs_city`, `situs_zip`: the property's own, from `APPRAISAL_INFO.TXT`. In the 2024 and 2025 exports nearly every real property has neither. A ZIP that BCAD writes as zeros or in any form but `77845` or `77845-0663` is stored empty.
- `total_value`, `land_value`, `improvement_value`: certified market value and its land and improvement parts, from `APPRAISAL_INFO.TXT`. `total_value` is before the agricultural deduction. Land valued for agriculture or timber is in `total_value` but not in `land_value`.
- `homestead_cap_amount`, `circuit_breaker_cap_amount`: dollars each cap took off this tax year's value, from `APPRAISAL_INFO.TXT`. Zero means that cap did not apply.
- `assessed_value`: from the certified `APPRAISAL_ENTITY_INFO.TXT`, after the agricultural deduction and any cap. That file has one row per taxing unit, and a unit that covers part of a property has only that part's value. The appraisal district's row is used, else the county's, else the largest.
- `state_class`, `class_code`, `living_area`, `year_built`, `latitude`, `longitude`: from the GIS parcel shapefile. For homes that it leaves out, `enrich_brazos_address_points` fills the position and the living area ([GIS.md](GIS.md#properties-that-bcads-parcel-layer-leaves-out)). No dollar value is taken from the shapefile.
- `is_residential`: not derived yet, always `False`.

#### `PropertyImprovement` & `PropertyBuildingCharacteristic`
- `PropertyImprovement`: improvement type, description, and year built.
- `PropertyBuildingCharacteristic`: bedrooms, bathrooms, half baths, room count, and material, heating and style codes. The export gives no building-wide quality or condition rating; `PropertyAccount.class_code` stands in for quality.

#### `PropertyExtraFeature` (`brazos_cad_propertyextrafeature`)
- Additional features from the attribute file (fireplaces, covered patios, some carports, and free-text entries such as storage buildings). Pools, garages and most carports are rows of `PropertyImprovementDetail`.

#### `BrazosHistoricalCoverage` & `PropertyEntity`
- `BrazosHistoricalCoverage`: whether each history year's certified source loaded, and the failure category when it did not. The history itself is in the shared `AssessmentHistory`, and tax rates are in `TaxUnitRate`, both with `county="brazos"`.
- `PropertyEntity`: taxing-unit id and code lookup. No import fills it.

---

## 3. Data Sources

### Harris County (HCAD)
- **Portal:** `https://download.hcad.org/data/CAMA/{year}/` & `https://download.hcad.org/data/GIS/`
- `Real_acct_owner.zip`: Accounts, owners, values (`real_acct.txt`).
- `Real_building_land.zip`: Building characteristics (`building_res.txt`), extra features (`extra_features_detail1.txt`, `extra_features_detail2.txt`, `extra_features.txt`), room counts and story heights (`fixtures.txt`), condition (`structural_elem1.txt`), land specs (`land.txt`).
- `Hearing_files.zip`: Final hearing values for the assessment history (`arb_hearings_real.txt`).
- `Real_jur_exempt.zip`: Taxable values, exemptions, and tax rates (`jur_value.txt`, `jur_exempt.txt`, `jur_tax_dist_exempt_value_rate.txt`).
- `Parcels.zip`: GIS parcel boundaries in a file geodatabase (`Parcels.gdb`), from HCAD's yearly `Parcels_{year}_Oct.zip` when posted (see [GIS.md](GIS.md)).

### Brazos County (BCAD)
- **Portal:** `https://brazoscad.org/certified-data-downloads/`, with a certified export for each tax year and also a file layout. The imports take the `.zip` link marked certified, by its text or file name, and never one marked as a layout. BCAD's archive names vary; the imports save each as `bcad_certified_<year>.zip`.
- **More than one certified export for a year:** no import chooses between them. A property import of that year stops before it downloads anything and names the addresses. The history import prints them, reports the year as `source_unavailable`, keeps any history already loaded for it, and loads the other years.
- PACS fixed-width files: `APPRAISAL_INFO.TXT`, `APPRAISAL_LAND_DETAIL.TXT`, `APPRAISAL_IMPROVEMENT_INFO.TXT`, `APPRAISAL_IMPROVEMENT_DETAIL.TXT`, `APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT`, `APPRAISAL_ENTITY_INFO.TXT`.
- GIS parcel shapefiles, named and foldered by release date (see [GIS.md](GIS.md)).

---

## 4. Import Workflows

### Harris County Production Path

The authoritative production ETL flow uses `import_all_data`, enforcing residential completeness before finishing:

```bash
# 1. Authoritative full import (downloads, extracts, persists translated rows, links GIS)
docker compose exec web python manage.py import_all_data

# 2. Strict dataset validation check
docker compose exec web python manage.py validate_data

# 3. Optional, for legacy databases only: preview the cleanup, which changes nothing.
#    With --apply it deletes the non-residential and incomplete rows.
docker compose exec web python manage.py reconcile_property_data
```

`import_all_data` publishes at once when its candidate qualifies. Any other candidate is held for
review, and the published data stays as it is.

In each county, a property import that publishes or holds a candidate prints how many of its homes are ready:
"Homes ready in this import: 9 for search, 9 for comparables, 9 for reports." Far fewer homes for comparables
than for search can mean thin map data. "Not supported" means that the import lacks what the outcome needs, for
example the map data. An Incomplete import, defined in [CONTEXT.md](../../CONTEXT.md), prints no such line.

The first import into an empty database has no homes to lose, so it needs no review. `web` starts it by
itself, so do not run command 1 for it. Wait until it has ended before you run `validate_data`, which checks
published rows only and until then fails with "PropertyRecord table is empty". If that first import failed, see [Import Issues](SETUP.md#import-issues).

To load everything that Harris still lacks with one command, run `run_first_load`:

```bash
docker compose exec web python manage.py run_first_load
```

It loads homes with buildings and map data, then exemptions and tax rates, then five years of history. It
skips what is there, names what is still missing, and exits with 1 until nothing is. Start it again to try
what is missing. When it names a candidate that awaits review, approve and apply that one first. Once the
first load is finished, the command changes nothing. When a run was killed during a step, its download
included, the next one removes nothing: it stores the first load as finished if everything is there, and
otherwise stops with advice. [What each Harris import does](import-facts/harris.md#run_first_load) has the
details.

`import_all_data` refuses `--skip-gis` when it would load both property values and buildings, because
loading property values replaces the rows that hold the coordinates. With `--skip-property` too, it
loads only buildings and keeps the published values and coordinates.

#### Review before publishing (Harris)

To look at an import before it is published, stop at the prepared candidate:

```bash
docker compose exec web python manage.py etl_pipeline run --year 2026 --prepare-only
```

Then open the candidate under Import candidates in Django admin and apply it, which publishes it. A
candidate that ends `awaiting_review` needs an approval first, and a `blocked` one cannot be
applied. The "Re-download and run ETL pipeline" page in Django admin has the same choice as its
"Prepare only" box.

Apply it before anything else changes the published Harris data. Any publication in between,
including a scheduled building or GIS import, makes the waiting candidate unusable, and so does a
command that changes the published rows in place, such as `load_gis_data`. The candidate is then
refused with "Published baseline changed" and must be prepared again. Prepare the new candidate first, and
only then reject the old one under Import candidates in Django admin. **The order matters:** the new import
can start from the files that the old candidate's import downloaded, but not once that candidate is
rejected. It can then load older files from the download folder, with only a warning. Only when
`show_import_sources` tells you to reject the candidate, because a file of it is lost, does the rejection
come first.

#### Which year an import loads (Harris)

An import that is given no year chooses one itself. It uses the first of these that is there:

- **An import that loads property values** (`import_all_data`, `etl_pipeline run`): `ETL_DATA_YEAR`,
  then the current calendar year.
- **A building or GIS import** (`import_building_data`, `import_all_data --skip-property`,
  `etl_pipeline run --scope building-only` or `gis-only`, the scheduled imports): the published
  source year, then `ETL_DATA_YEAR`, then the current calendar year. So buildings and coordinates
  stay with the year of the published property values, also when HCAD posts the next year's files
  early.

A new year's property values are therefore loaded only once the calendar year is reached or the year
is named. From January until HCAD posts the new year's files, an import that loads property values
fails, changes nothing, and names the files that are still of the year before. To load the published
year again in that time, name it:

```bash
docker compose exec web python manage.py etl_pipeline run --year 2026
```

`import_all_data` has no `--year`, so set the year for that one command:

```bash
docker compose exec -e ETL_DATA_YEAR=2026 web python manage.py import_all_data
```

On a new install in January, the import that `web` starts by itself fails for the same reason, and the
site starts without Harris homes. The last command above, with the year before, loads them.

Do not leave `ETL_DATA_YEAR` in `.env`: next year's imports would still ask for the old year. It does
not change a building or GIS import once a year is published. To load another year's buildings or
parcels on purpose, name both:

```bash
docker compose exec web python manage.py etl_pipeline run --scope building-only --year 2027
```

A recovery import can restore such a dataset. It checks each file against the year that the file was
imported as.

With `--skip-download`, an import uses the files on disk. Only an import records the year of a file it
downloads, and a later `--skip-download` import of another year then refuses that file. Any other
building or parcels file has no recorded year: one placed in the download folder by hand, by
`etl_pipeline download` or by `download_hcad`, or one that `load_gis_data` downloaded. The
import takes it as the year above and stores a warning that names the file. An undated
`Parcels.zip` that an import downloaded has no year to compare either, so it is only marked
([GIS.md](GIS.md#harris-county-hcad)).

When the recorded years and the rows of the property file show that the files on disk are of
different years, a full import with `--skip-download` is refused whatever year is named. Run it
without `--skip-download` or `--skip-extract`.

A download keeps a file on the disk that has the size and date of HCAD's. To fetch every file again, add
`--force-download` to `import_all_data`, `etl_pipeline run`, `etl_pipeline download` or
`import_assessment_history`.

`etl_pipeline download` uses `ETL_DATA_YEAR`, then the current calendar year: before a building or
GIS import with `--skip-download`, give it `--year` with the published source year.

`load_gis_data` is not part of this: it always asks for the current calendar year.

#### Individual Stage Commands (Harris)

Property values are loaded by a full import, not by a stage of their own. When updating specific
slices:

```bash
# Load GIS coordinates only
docker compose exec web python manage.py load_gis_data --skip-download

# Load building specs, room counts, and extra features
docker compose exec web python manage.py import_building_data

# Ingest tax jurisdictions and exemption rates from the downloaded Real_jur_exempt.zip.
# An extracted Real_jur_exempt folder is used only when that archive is absent;
# --path <folder> loads any other folder. --tax-year must be the year of the files.
docker compose exec web python manage.py import_hcad_jur_exempt --tax-year <year of the zip>

# Ingest multi-year historical assessment data
docker compose exec web python manage.py import_assessment_history
```

`import_assessment_history` reloads the current year and the four before it, or the range given by
`--start-year` and `--end-year`. When HCAD has not posted a requested year's file, the other Harris
downloads try a fallback, such as the year before's file. This command does not: it loads each year
only from that year's own files:

- **No hearing file posted:** the year loads its certified values. If an earlier download of the
  year's hearing file is on disk, it is used, with a warning.
- **Hearing file download fails any other way:** an earlier download is used, with a warning.
- **Hearing file is damaged, its zip does not hold `arb_hearings_real.txt` at the top level, or its
  download fails and no earlier one can be used:** a year that already has stored rows is skipped
  with a warning and keeps them. A year that has none loads its certified values with a warning, and the
  operation's evidence lists it in `years_with_lost_hearing_file`. Until the first load is finished,
  `run_first_load` loads such a year again, unless a later import has loaded it. A file in a subfolder of
  the zip or under another spelling, such as capitals, is not read.
- **No real-account file posted for the newest year:** the year is skipped with a warning and its
  stored rows stay. Without `--skip-years-not-offered`, the year fails when it is the only one requested,
  and so does an older year whose file is missing.
- **With `--skip-years-not-offered`:** any requested year whose real-account file HCAD does not have,
  older or newest, is skipped in the same way. The operation's evidence lists all of these years as
  `years_not_offered`. The command still fails when HCAD has none of the years.
- **Rows of another year in a file:** they are skipped, with a warning that counts them. A
  real-account file with no rows for its year fails that year; a hearing file with none leaves the
  year's certified values, with a warning.

The command settles one year after the other: it downloads and unpacks the year's files, replaces its rows
in one transaction, and removes the unpacked files. The zips stay. `--keep-extracted` keeps the unpacked
files too.

**A year that fails keeps the rows that it had, and the other years are loaded.** A year fails when its
real-account file cannot be downloaded or unpacked or has no rows for the year, when a file lacks a column
that the import needs or holds a row that cannot be stored, such as an account listed twice or a value that
is too large, or when its files bring fewer than half of the rows that they would replace. The command then
ends with an error that names every failed year with its reason, and its operation is `failed`, although the
other years are live: `rows_by_tax_year` in the operation's evidence lists those.

Mend the cause, then load only the failed year, with `--start-year` and `--end-year` both set to it. A year
whose real-account file HCAD does not post fails again when it is loaded alone: the operation's warnings say
that the file is not posted. To skip such a year, give the import of the whole range
`--skip-years-not-offered`.

A later import does not reuse the zips that the failed one downloaded. So an import with `--skip-download`,
or one that cannot download a year's hearing file, can replace newer values that the failed import loaded: by
those of an older zip or, when there is no older hearing zip, by the certified values. Do not rely on a
warning, because none comes in some of these cases. To get the newer values back, import the year again
without `--skip-download` when HCAD's files can be downloaded.

Any other error of the database, such as a lost connection, an error of the disk while rows are loaded, a
lost county writer, or Ctrl-C ends the command at once. The years before it are loaded completely, and the
year that was loading and the later ones are as they were.

Where a hearing has both final values, its final market value is stored as `assessed_value`, which
is market value for Harris, and its final appraised value as `appraised_value`. When its final market
value is above the market value in the real-account file (`tot_mkt_val`), HCAD has lowered the value
since the hearing, so the real-account file's values are stored instead. Both values always come from
one file.

Property values, the assessment history and the tax rows are loaded separately. After you publish
new Harris property values, load the history of the same year, with both options set to that year,
and then download the files for that year's tax rows:

```bash
docker compose exec web python manage.py import_assessment_history --start-year 2026 --end-year 2026
docker compose exec web python manage.py download_hcad
```

Check the `url` that `download_hcad` prints for `Real_jur_exempt.zip` before you go on.
`download_hcad` asks for the current calendar year and falls back to the year before, and the year in
the `url` must be the one you pass to `--tax-year`. A `url` of `null` means that this zip was not
downloaded, so one already in the download folder is from an earlier download. The command succeeds
then only when HCAD does not have the file for either year.

Go on only when the command printed a `url` of the right year for this zip, even if it then ended with
an error about another zip. When it printed `null`, or ended without printing its results,
`import_hcad_jur_exempt` could load the files of an earlier download.

Once HCAD has posted the next year's file, `download_hcad` fetches that one. Download the year you need
instead, and check the url that this command prints:

```bash
docker compose exec web python manage.py etl_pipeline download --source "Real Jur Exempt" --year 2026
```

It prints the url for an unchanged file too. Check its year here as well: when HCAD does not have the
file of the year you asked for, this command also falls back to the year before. Add `--exact-year` to
refuse that: when HCAD does not have the year's file, the command then fails, and removes any
`Real_jur_exempt.zip` and `Real_jur_exempt` folder on the disk, so that no import takes them for that year's.

Then load the tax rows:

```bash
docker compose exec web python manage.py import_hcad_jur_exempt --tax-year 2026
```

`import_hcad_jur_exempt` does not download, and cannot tell which year its files are for: it reads
`Real_jur_exempt.zip` from the download folder.

A report whose property value and history value for its year differ says so. When more than 1% of the
searchable homes do not match, the import that published the property values, or loaded the history,
stores a warning. It is in the Warnings column of Imports in Django admin and in the command's
output, and it says which side to replace:

- **The history was loaded first, or there is none for the year:** load it as above.
- **The property values were loaded first, or were restored from earlier files:** loading the
  history again changes nothing. Publish newer property values with `etl_pipeline run --year 2026`.

Neither the report nor the import compares the two while the published property values have no
recorded source year. Only values first published by an earlier release can be without one.

No import compares the tax rows with the published property values, but the report does. A home whose
value differs between the two shows no tax totals, and says why. Which side to replace:

- **The tax rows are older:** load them again, as above.
- **The property values are older, or were restored from earlier files:** loading the tax rows again
  changes nothing. Publish newer property values with `etl_pipeline run --year 2026`.
- **Both come from HCAD's newest files:** HCAD's tax file is behind its property file. Load it again,
  as above, when HCAD posts a newer one.

`download_hcad` and `etl_pipeline download`, `extract` and `cleanup` change the same files, so each of
them stops at once with an error while one of them is already running.

### Which source files an import uses

`import_hcad_jur_exempt`, `import_brazos_tax_rates` and `import_brazoria_tax_rates` supply nothing: the
next import starts as if they had not run. This section is about the other imports.

This holds for every county. An import keeps its downloads in its own copy,
`.imports/<operation id>/`, and never changes the download folder itself. The next import starts
from the newest successful import's copy, file by file:

- **A zip added, changed or removed in the download folder** since that import wins. To load another
  version of a zip, put it there. A Brazoria parcel layer put there is used only with
  `--skip-download`.
- **Any other zip** is the copy's version, so a newer download is kept.
- **Extracted files** are taken a whole folder at a time, from one side or the other.
- **A download still in progress**, `<name>.part`, is left out.
- **A name that is not valid UTF-8** stops the import with an error that names the file or folder. Rename
  or remove it, then import again.

A Brazos import that finds a zip for the year this way uses it, also after BCAD has replaced its own
file, unless you give `--force` without `--skip-download`. Without `--skip-download` it asks BCAD for
the size of the file it offers now, and stores a warning when that is another size or BCAD does not
give one. To load BCAD's file, import again with `--force` and without `--skip-download` or
`--skip-extract`. This holds for a Brazoria certified roll too, which is compared by BCAD's file number
and date as well as its size. A Brazoria import without `--skip-download` always takes BCAD's current
parcel layer, also without `--force`. Two cases need more:

- **A dry run of `import_brazos_assessment_history`, `import_brazoria_assessment_history` or
  `load_brazos_cad --skip-ingest`**
  downloads nothing and gives the same warning with `--force`, so leave out `--dry-run` too.
- **After `load_brazos_gis` has published**, it refuses to run again. Use `refresh_brazos_annual --force`.

Once a recovery import is applied, a later Brazos import can load the file of the replaced dataset
again, without a warning, when BCAD still offers that file and the import downloads it. It does so with
`--force`, and also without it when it finds no zip for the year. When it finds the restored dataset's
zip, it uses that one, and the warning above can be expected.

An import that ended `partial` does supply its files. An import that failed or ended `blocked`, or whose
candidate was rejected or superseded, supplies nothing. There are two exceptions:

- **`enrich_brazos_coordinates --apply` rejected only by its match-rate threshold:** the next import
  uses its download.
- **An import of which only the publication failed,** for example because a long report kept the tables
  busy. Its candidate can still be applied, unless the published data or its files changed since. The
  next import uses its files, before that and after it, unless the candidate is rejected. Once a
  recovery import is applied, the next import starts from the recovery's files instead, which can still
  include them.

When an import that supplies nothing, or one whose copy was since removed, had downloaded a newer zip,
the import that uses the older one records a warning with the path and SHA-256 of both. It does the
same for a later download that a recovery import applied since then does not use. Neither warning is
given for a zip that a recovery restored, when the other version was downloaded before the recovery was
applied.

A recovery import supplies its files once it is applied, and counts from then. Before that it supplies
nothing. It leaves out the files of the datasets published after the one it restores, and of those that
an earlier recovery replaced, also where they are in the download folder. To load another version of a
zip after a recovery, put it in the download folder after the recovery was made.

To get a replaced dataset back, restore it with a recovery import while its files are kept
([Old import files](#old-import-files)). Putting its zip in the download folder again is no change when
the folder still holds it. This second recovery also leaves out what the first one had restored. For
Brazos that can be the zip of an earlier year, also where it lies in the download folder, until an
import, such as the history import, downloads that year again.

The county can still offer a replaced file, and an import that downloads it brings it back. For Brazos,
an import without `--year` then takes the newest year on disk, so after you restore an earlier year,
name that year: `load_brazos_cad --skip-download --year 2025`.

`load_gis_data` loads the layer in its `Parcels.zip`, downloaded or on disk, and never an extracted
one while it has a zip. To load a parcel layer of your own, put it in a zip named `Parcels.zip` in the
download folder and run the command with `--skip-download`. If that zip was already there at the last
successful import, see [GIS.md](GIS.md#standalone-harris-gis-load).

**A rejection does not ban the files.** The rejected import supplies nothing itself, but another
import may have kept a copy of them, a zip may lie in the download folder, and the county may still
serve it. An import that uses a zip from disk which a rejected candidate had loaded records a warning
that names the candidate, unless that version of the zip is also in the published dataset, or was in
one published since. Rejecting a recovery import is no reason for the warning, because that only
declines to go back to a prior dataset. There is no such warning from a recovery import either, which
restores a prior dataset, nor for a zip that a Harris import downloads, or finds unchanged at HCAD and
so takes from disk. If you rejected the candidate because of the file, load another version of it:

- **Put the other version in the download folder**, then import again. For Harris use
  `etl_pipeline run` with `--skip-download`, because without it the import downloads the zip instead.
  For a Brazoria parcel layer add `--skip-download` and `--year` too, because without
  `--skip-download` the import takes BCAD's layer. `--skip-download` takes the certified roll from disk
  as well, so also put the roll of that year there, as `brazoria_certified_<year>.zip`, unless the
  newest successful import's copy has it.
  Putting the zip there that already lies there changes nothing. The Harris history import has a
  folder of its own: put its zip in `assessment_history/<year>/` inside the download folder, and run
  `import_assessment_history --skip-download` with `--start-year` and `--end-year` set to that year.
- **Or download it, once the county has posted a corrected one**, with an import that downloads. For
  Brazos add `--force`, because its imports do not download a zip that is already on disk. A Brazoria
  certified roll needs `--force` too. A Brazoria parcel layer is downloaded again while BCAD offers it,
  also the one of the rejected candidate, unless you give `--skip-download`.

**To move a source folder**, which is a county's download folder or its folder of extracted files, wait
until no import runs, and move all of it, including every `.imports/` in it. Then:

- **If its setting, such as `HCAD_DOWNLOAD_DIR`, names a link,** point the link at the new place, by its
  path inside the containers. If an import ran before the setting named this link, leave a link to the
  new place at the old place too.
- **If the setting names the folder itself,** leave such a link at the old place. The setting can then
  name either path.

**Do not point a link at a folder that lacks those `.imports/` copies.** Imports can then fail with
`Retained source unavailable: <file>; prepare fresh evidence`, or load older files from that folder,
sometimes without a warning. If it happened, point the link at the folder where it is to stay, and run
a full import that downloads: for Harris `etl_pipeline run --year <published year>`, for Brazos
`refresh_brazos_annual --year <published year> --force`, for Brazoria
`refresh_brazoria_annual --year <published year> --force`. Until it has published, do not use
`--skip-download`, except where the steps for Brazos or Brazoria say so. What [Old import
files](#old-import-files) says about the full import holds here too. For Brazos, follow [A lost file of a
Brazos import](#a-lost-file-of-a-brazos-import), and for Brazoria [A lost file of a Brazoria
import](#a-lost-file-of-a-brazoria-import), without deleting a folder. The zips for step 1 there are in the
`.imports/` of the download folder that was in use before the link was changed: copy them to the one that is in
use now.

The full import does not load the assessment history. Load its years again as well, without
`--skip-download`, and for Brazos and Brazoria with `--force`.

---

### Brazos County Production Path

```bash
# 1. Publish the current year-matched CAD and GIS property snapshot atomically
docker compose exec web python manage.py refresh_brazos_annual

# 2. Ingest current tax unit rates
docker compose exec web python manage.py import_brazos_tax_rates

# 3. Ingest multi-year certified assessment history: by default the five years up to the newest that
#    BCAD offers. --start-year and --end-year choose others.
docker compose exec web python manage.py import_brazos_assessment_history
```

Command 3 loads every account of each year's file and needs no published homes, so a home that is published
later has its older years already. If command 1 ends with a candidate that is held for review, approve and
apply it ([Data imports](../../README.md#data-imports)) before you run commands 2 and 3: new rates, and new
history of its year, can make a held candidate impossible to approve or apply.

Command 3 saves each year as soon as it has checked it. After a failed import, the good years before the
error are loaded, and later years are as they were. Until the import is run again without an error, the
site can show new and old years side by side. Running the same command again is safe: a good year's rows
replace its earlier ones. The Import operation in Django admin stores under `year_outcomes` in its evidence
whether each year was `loaded`, `not_offered` by BCAD, `offered_several_times` or `failed`. A dry run stores
none. The Brazoria history import does the same.

Both remove the files that they unpacked for a year before they unpack the next one. The zips stay.
`--keep-extracted` keeps the unpacked files too, which for Brazoria take several gigabytes a year.

BCAD can publish a rate of 0 for a unit that has not adopted its rate yet. `import_brazos_tax_rates` then
stores no rate for that unit, removes the one stored for the same year, and names the unit in a warning:
run it again once BCAD publishes the rate.

`validate_brazos_against_source` compares 50 properties with BCAD's 2025 values, and checks nothing
when only another year is loaded.

`load_brazos_cad` and `load_brazos_gis` remain available for targeted source
recovery. They do not publish a complete annual property snapshot on their own.

**Supported years.** BCAD offers certified exports from 2016 on:

- **Property data** (`refresh_brazos_annual`, `load_brazos_cad`): 2024 and later. Exports before 2024
  have no circuit-breaker cap amount and are refused with a message that says so. Only one year is
  active at a time (ADR-0005), so past years are not needed here.
- **Assessment history** (`import_brazos_assessment_history`): older years too. It reads another file
  and checks each year on its own.

**Unusual exports:**

- **DEFLATE64 compression**, as in the 2023 export: every Brazos import extracts such an archive with
  `7z`, because Python cannot.
- **A record split over several lines** by a line break inside a field, as in the 2024 export: the
  pieces are read as one record when they add up exactly to the length of the file's other records.
  Otherwise the file is refused and the message names the line.

---

## 5. ETL Pipeline Architecture

The modern Harris ETL uses a single-path, high-performance architecture:

```
Source Files (.txt / .gdb)
          │
          ▼
┌──────────────────┐
│    hcad_fast     │  Rust crate: column mappings, type coercion, and
└─────────┬────────┘  residential filters. Also validates the sources.
          │ (COPY byte stream)
          ▼
┌──────────────────┐
│ persistence.py   │  One Property / Building / Extra Feature contract;
└─────────┬────────┘  streams the rows into PostgreSQL with COPY.
          │
          ▼
┌──────────────────┐
│  readiness.py    │  Computes and indexes PropertyRecord.is_data_ready
└──────────────────┘
```

### Row translation
`crates/hcad_fast/` is the only translator of the Property, Building and Extra Feature files. Change a
mapping there and nowhere else
([ADR-0026](../adr/0026-harris-etl-rust-pyo3-boundary.md),
[ADR-0028](../adr/0028-harris-translator-is-single-authority-on-source-cells.md)).

The crate also has the reader of the PACS format, `PacsReader`, which knows no county. So far it reads all files of
the Brazos and Brazoria property imports. The layouts and rules are in the county's own Python code.

### Translated-row persistence
- Callers submit one immutable request naming the Property, Building, or Extra Feature dataset and either Replace or Add Missing intent.
- The rows stream from `hcad_fast` through `COPY` into a temporary table, and from there into the dataset's own table. The stream names its columns; persistence adds the timestamps and, for buildings and extra features, the batch id.
- One transaction covers a request. A row whose identity is already stored, or came earlier in the file, is counted as skipped and changes nothing.
- A replacement without a loadable row is refused, and the stored rows stay.
- Property replacement invalidates its Building and Extra Feature dependents. The Harris import rebuilds its account map before translating those datasets.

### Extra Feature Detail Ingestion
Detail files (`extra_features_detail1.txt`, `extra_features_detail2.txt`) take priority to capture human-readable descriptions (`Gunite Pool`, `Frame Detached Garage`, etc.), physical dimensions (`length`, `width`), and appraised feature values.

HCAD has no per-feature sequence: one lot can carry two `RRS1` sheds with the same `bld_num`. Each `ExtraFeature` therefore carries a `source_ordinal`, its 1-based position among rows with the same account, code, and `bld_num`, counted in file order across the detail files. The unique key is (account, code, `feature_number`, `source_ordinal`).

---

## 6. Scheduled Background Imports (Celery Beat)

Configured in [`taxprotest/celery.py`](../../taxprotest/celery.py):

| Task Name | Schedule | Target Scope |
|---|---|---|
| `download-and-import-building-data-monthly` | 2nd Tuesday of month @ 2:00 AM Central | `run_etl_pipeline(scope="building-only", strict=True)` |
| `download-and-import-gis-data-annually` | January 15th @ 3:00 AM Central | `run_etl_pipeline(scope="gis-only", strict=True)` |
| `check-hcad-sources-weekly` | Every Monday @ 6:00 AM Central | `check_hcad_sources()`, which loads nothing |
| `check-bcad-sources-weekly` | Every Monday @ 6:00 AM Central | `check_bcad_sources()`, which loads nothing |
| `check-brazoria-sources-weekly` | Every Monday @ 6:00 AM Central | `check_brazoria_sources()`, which loads nothing ([BRAZORIA.md](BRAZORIA.md#data-notes-and-limitations)) |
| `clean-up-harris-import-sources-monthly` | 1st of month @ 4:00 AM Central | `cleanup_import_sources(county="harris")`, which deletes [old import files](#old-import-files) |
| `clean-up-brazos-import-sources-monthly` | 1st of month @ 4:00 AM Central | `cleanup_import_sources(county="brazos")`, the same for Brazos |
| `clean-up-brazoria-import-sources-monthly` | 1st of month @ 4:00 AM Central | `cleanup_import_sources(county="brazoria")`, the same for Brazoria |

The two imports load the files of the published source year, not of the calendar year
([Which year an import loads](#which-year-an-import-loads-harris)).

Monitor worker and beat logs:
```bash
docker compose logs -f beat
docker compose logs -f worker
```

### When HCAD posts newer property values (Harris)

No schedule loads property values. Instead, `check_hcad_sources` compares HCAD's property file for the
published source year with the zip that was published. From April it also asks whether HCAD has posted
the property and building files of the next year. The result is an Import operation with the intent
`source_check`, in Imports in Django admin. Its Warnings column says that HCAD has something newer, or
why the check could not tell. The warning comes back every week until newer values are published.

A later date or another size is all the check sees, so the newer file can hold the same values.

To load what a warning names, run each step yourself:

1. Prepare a candidate with the command in the warning, then review and apply it in Django admin
   ([Review before publishing](#review-before-publishing-harris)). Apply it before the next scheduled
   building or GIS import, which makes a waiting candidate unusable.
2. Load the assessment history and then the tax rows of the same year. The commands, and the `url` to
   check in between, are under [Individual Stage Commands](#individual-stage-commands-harris).

After a new year is published, reports show no tax totals until that year's adopted rates are loaded.

### When BCAD posts other Brazos files

No schedule loads Brazos data either. `check_bcad_sources` compares the certified export and the GIS
archive that BCAD offers for the published year with the zips that were published. It also looks for a
newer year, and compares the rates on BCAD's tax-rate page with the stored ones of the published year. While
that page shows another year, the check says nothing about rates. The result is an Import operation with the
intent `source_check`, in Imports in Django admin. Its Warnings column says what BCAD has posted, or why the
check could not tell. A warning comes back every week for as long as it is true.

Another size or a later date is all the check sees of the two zips, so the other file can hold the same
values. The rates are compared by value. The check does not compare a GIS archive when the published dataset
was loaded without one.

**What to do** when a warning names `import_brazos_tax_rates`: run it. Nothing else is needed.

**What to do** when a warning names `refresh_brazos_annual`:

1. Run the command. It publishes at once, unless its candidate is held for review: then approve and apply
   it in Django admin. The first import that stores `property_type` is held, for the reason
   [below](#the-first-import-that-stores-property_type).
2. Once it is published, place the homes that BCAD's parcel layer leaves out and that have no position yet:
   [GIS.md](GIS.md#properties-that-bcads-parcel-layer-leaves-out). The refresh keeps the position of the
   others.
3. After a newer year, load its tax rates with `import_brazos_tax_rates`, without `--year`. It stores them
   under the year in the heading of BCAD's rates page, which its last line names. If that is an earlier year,
   BCAD has not posted the new rates yet. The weekly check names the command once the page shows the loaded
   year. Until the rates of the loaded year are there, reports show no tax totals.
4. Load the assessment history of the loaded year:

   ```bash
   docker compose exec web python manage.py import_brazos_assessment_history --start-year <year> --end-year <year>
   ```

**When a warning says that `refresh_brazos_annual` cannot load a file:** the command needs both files of one
year. The GIS archive can come long after the certified export: the one for 2025 is dated May 2026.
With `--year`, the command takes the two files that BCAD lists for that year. Without it, it takes BCAD's
newest certified export, and fails when BCAD's newest GIS archive is of another year.

**When an import or a warning says that BCAD lists more than one GIS archive for a year:** no import chooses
between them, so each import that takes the archive of that year stops until BCAD lists one. To load one now, download it
from BCAD, and the certified export of the same year too, because `--skip-download` takes both from disk. Put
them in the download folder:

```bash
docker compose exec -T web sh -c 'cat > "$BCAD_DOWNLOAD_DIR"/bcad_gis_<year>.zip' < <GIS zip>
docker compose exec -T web sh -c 'cat > "$BCAD_DOWNLOAD_DIR"/bcad_certified_<year>.zip' < <certified zip>
```

The refresh does not always take the zips that you put there. A zip that is the same as the one that already lay
there at the last import gives way to the one in the kept folder. So first check which version of each zip it will
take, as described in [Both Brazos zips from disk](#both-brazos-zips-from-disk). Then run the refresh:

```bash
docker compose exec web python manage.py refresh_brazos_annual --skip-download --year <year>
```

`load_brazos_gis` and `enrich_brazos_coordinates` need only the GIS zip. Put it in the download folder, and check
it in the same way before you run the first command of the section that you follow. The command for
`load_brazos_gis` is under [After `load_brazos_cad`](#after-load_brazos_cad), and the one for
`enrich_brazos_coordinates` is under [The Brazos roll with earlier
coordinates](#the-brazos-roll-with-earlier-coordinates).

#### The first import that stores `property_type`

While the published accounts have no type, because their roll was imported before the release that added this
column (December 2026), each Brazos import that loads the certified roll is held with `search: unexplained loss
exceeds 1%`: the mineral and personal property accounts (45,912 in the 2026 roll) count as lost from the search.
Once such an import is published, the next one shows no such loss.

This explains only the `search` reason. If the review page names another one, judge that loss too before you
approve.

- **The published roll loaded again:** the review page excludes as many accounts because the search does not
  list them as it shows as lost. Then approve the coverage exception.
- **Another roll** can have other accounts, so these two numbers can differ. Download the full evidence from the
  review page. Under `coverage.outcomes.search`, each account of `lost_identities` should have that reason in
  `exclusion_reasons`, or be absent there because it is not in the new roll. Approve when no lost account has
  another reason, and the number that left the roll is plausible.

### Old import files

To see each folder of kept import files, which one the next import starts from, and what to do when
files in it are lost or changed, run this with the county's name:

```bash
docker compose exec web python manage.py show_import_sources --county harris
```

It changes nothing, and also works while imports stop because of such a file, or while one runs. It
reads all the files that the next import would compare, which can take minutes. With `--no-hash` it
answers at once, and says what it did not check.

The files an import kept under `.imports/<operation id>/` go in the first cleanup at least 90 days
after its dataset was superseded or rejected, unless a newer dataset still uses them. That dataset can
then no longer be restored with a recovery import.

A candidate that is waiting or blocked keeps its files. Rejecting it under Import candidates in Django
admin starts the 90 days. That includes an `approved` one: rejecting it withdraws the approval.

An import without a candidate, such as `load_gis_data` or a dry run, has no dataset to retire. Each of
its folders goes in the first cleanup at least 90 days after it ended, except:

- **A folder with a source file that this import or another one recorded**, for as long as such a file
  is there. An example is the folder with the extracted files that `load_gis_data` loaded. What a dry
  run of a property, building or GIS import recorded does not count, because it loads nothing.
- **The newest copy of the download folder, and that of the extracted files**, which the next import
  [starts from](#which-source-files-an-import-uses). It can go once a newer import has a copy of its
  own. An import that supplies nothing to the next one does not count as newer, and neither does one
  whose candidate is not published yet.

**A cleanup removes a folder only if** an import on record noted it as its working copy, and it lies
directly in the `.imports/` of the county's download folder or folder of extracted files
(`cleanup_sources` in `counties/common/import_retention.py`). Under a folder that no cleanup will ever
remove, `show_import_sources` says so. While an import still holds the county writer, that line can be
missing and appear later. It is also missing under a folder that stays only because a recorded source
file is in it, as in the first exception above: a cleanup can take that folder once the file is gone.
The line alone is no reason to delete the folder. The recorded source files of a rejected or
superseded candidate still go after 90 days, also from a folder that itself stays. Examples:

- **A folder whose id no import of the county has.** Its import was recorded in another database: until
  #436, a test run in the live checkout left such folders. No import or recovery reads it, so you can
  delete it, unless you still mean to restore the database that has its import.
- **What an import left whose worker was killed.** Make sure that its worker no longer runs, and recover
  its county writer if it still holds it. Then delete the folder only if the command says that no
  cleanup removes it, and names no candidate for it or one that is `blocked` or `rejected`. Any other
  candidate can still need the files, for its review or for a recovery import. For a `preparing` one,
  wait: the next import marks it `blocked`.
- **The web page that `import_brazos_tax_rates` keeps, and the workbook that `import_brazoria_tax_rates`
  keeps**, under an import that the command calls `tax_rates`. It is the evidence of the rates, so leave
  it, also when that import was killed.
- **A folder of the Harris history import**, under `assessment_history/.imports/`. The next history
  import starts from the newest one whose import did not fail.

**Deleting folders can free far less than `du` says.** On a file system that can share the data of
copied files, such as XFS, a copy can take almost no space of its own, and `du` counts it in full.
Compare `df -h` before and after.

The cleanup also leaves the folders of a Harris assessment history import, which are under
`assessment_history/.imports/`.

`import_hcad_jur_exempt` leaves nothing for the cleanup. It deletes its extracted files when it ends,
also after a dry run or a failure, and warns when it cannot. With `--keep-extracted` they stay until
someone deletes their `.imports/<operation id>/` folder. `import_brazos_tax_rates` keeps only the web
page with the rates, and `import_brazoria_tax_rates` only the workbook, for good.

Each cleanup is an Import operation with the intent `source_cleanup`, in Imports in Django admin. Its
Warnings column names each candidate of the county that has been waiting, or blocked with files left,
for 30 days or more, and any file or folder it could not remove. The next cleanup tries that again,
unless the folder has become the newest copy since.
A cleanup that meets a running import of its county ends `failed` and removes nothing.

To run one by hand, which prints the same warnings:

```bash
docker compose exec web python manage.py cleanup_import_sources --county harris --reason "Free disk space"
```

**When an import stops** with `Retained source files changed or are unavailable: <operation id>`, run
`show_import_sources` for its county and do the step that it names. A missing extracted file is in its
zip, usually the one in the same import's copy of the download folder.

The command does not check a folder outside the county's own, given with `--download-root` or
`--extract-root`, and says so. For such a folder, put the files back that the error names. If nobody
has them, delete the folder that the error names, and run `import_assessment_history` again with the
same options for the years that were in it, without `--skip-download`.

The error does not stop a recovery import, unless a changed or deleted file belongs to the dataset it
restores. Otherwise it starts without that copy, and records a warning that begins with
`Retained sources of <operation id> are unavailable`.

An import, or approving or applying a candidate, can also stop with
`Retained source unavailable: <file>; prepare fresh evidence` or
`Retained source changed: <file>; prepare fresh evidence`. Put the same version of the file back, and
make sure that it can be read. If nobody has it any more, do the step that `show_import_sources` gives
under the file's folder. It does not list a folder that is gone. Then do the step that it names above
its list for the same import, whose id is in the path. If it names none, reject the candidate of that
import if it is `prepared`, `awaiting_review`, `approved` or `blocked`, and otherwise run a full import.

If the step is to reject a candidate, leave its folder alone. If it is to delete the folder and run a
full import, do this for Harris, with the year of the published dataset:

```bash
docker compose exec web rm -r <folder>
docker compose exec web python manage.py etl_pipeline run --year <published year>
```

The import can warn that the retained sources are unavailable, which is expected. Until it has
published, do not run a Harris import with `--skip-download`: it can load older files. Before you delete a
folder:

- The dataset that the lost file belonged to can no longer be restored with a recovery import.
- After a recovery import, the county can still offer the file that was replaced, and the full import
  then loads it.
- The full import also replaces buildings or parcels that were loaded from another year, or with
  `load_gis_data`. Afterwards, run the import that loaded them again, without `--skip-download`. If
  they came from a zip that you put in the download folder, move that zip away before the full import,
  put it back afterwards, and run their import with `--skip-download` instead.
- **The Harris history import** has folders of its own, under `assessment_history/.imports/`. For them
  the command names the years to load again in place of the full import. Run
  `import_assessment_history` for these years, without `--skip-download`. If it knows no step, take the
  years that the import loaded. If the folder is not under `assessment_history/`, give the same
  `--download-root` and `--extract-root` as before.

For a Brazos import, follow [A lost file of a Brazos import](#a-lost-file-of-a-brazos-import), and for a
Brazoria import [A lost file of a Brazoria import](#a-lost-file-of-a-brazoria-import).

#### A lost file of a Brazos import

If no file is lost and only the parcel data is missing, go to [After `load_brazos_cad`](#after-load_brazos_cad).

Do this when `show_import_sources`, or the text above, says to run a full import. Delete the folder in step 2
only if the step that you follow says so. If the folder is gone, skip step 1 too. Below, `<year>` is the
published year, and `<earlier year>` one before it. The first two points of the list above, about recovery
imports, hold here too.

1. Copy the zips of the folder that are not lost to the download folder. Leave out a zip of which a newer
   version is in the download folder, or in a newer folder that supplies its files to a later import.
   `show_import_sources` lists the zips of each folder.

   ```bash
   docker compose exec web sh -c 'cp <folder>/bcad_certified_<year>.zip "$BCAD_DOWNLOAD_DIR"/'
   docker compose exec web sh -c 'cp <folder>/bcad_gis_<year of the GIS zip>.zip "$BCAD_DOWNLOAD_DIR"/'
   ```

2. Delete the folder, if the step says so:

   ```bash
   docker compose exec web rm -r <folder>
   ```

   Then run the full import. It downloads both zips again. Until it has published, an import without
   `--force` can load older files.

   ```bash
   docker compose exec web python manage.py refresh_brazos_annual --year <year> --force
   ```

   It can warn `Retained sources of <operation id> are unavailable; copied the base root`, which is expected.
3. Once it has published, place the homes that have no position yet:
   [GIS.md](GIS.md#properties-that-bcads-parcel-layer-leaves-out). The refresh keeps the position of a home
   that was placed by its address, if that address is unchanged.
4. If the folder also had certified zips of other years, which a history import downloaded, run
   `import_brazos_assessment_history` with `--force` for these years.

**If the refresh is refused** with `BCAD lists no GIS archive for <year>`, the published data is as it was. What
to do depends on the GIS zips that you can get: from the download folder, from a kept
folder, or of an earlier year from [BCAD's GIS page](https://brazoscad.org/tax-information/gis/). The zips of
2020 to 2024 there hold several parcel layers, and every
import refuses them. Whichever row applies, do step 4 afterwards too.

| GIS zip that you can get | What to do | Result |
|---|---|---|
| Of the published year | [Load both zips from disk](#both-brazos-zips-from-disk) | Complete, and never without coordinates |
| None of the published year or an earlier one | Nothing. Do **not** run `load_brazos_cad`: no command could then load coordinates | The published data stays as it is |
| Of an earlier year only | [Load the roll, then the earlier coordinates](#the-brazos-roll-with-earlier-coordinates) | Without coordinates between the two commands. Then with the earlier ones, but without the living areas and other facts of the parcel data |

##### Both Brazos zips from disk

Put the certified zip and the GIS zip of the published year in the download folder, if they are not there yet.
For a zip in a kept folder, use the copy commands in step 1 of [the steps above](#a-lost-file-of-a-brazos-import).
For one that you downloaded from BCAD's pages, use its `cat` command at the end of [When BCAD posts other
Brazos files](#when-bcad-posts-other-brazos-files), but not yet the refresh after it.

Then check which version of each zip the refresh will take. This command says it in its part about the download
folder, with the size and date of each zip:

```bash
docker compose exec web python manage.py show_import_sources --county brazos
```

- **If the next import starts from the folder of an import**, a zip of the download folder is taken only when it
  has changed since that import, also when it is an older one. The command names such zips after
  `Changed in the download folder since then, which wins`. Of any other zip, the refresh takes the version in
  that kept folder. If that folder has none, because a recovery import left the zip out, the refresh fails.
- **If the next import starts from the download folder itself**, both zips are taken from there.

If a version is not the one that you want, put the right zip in the download folder with the same commands, and
check again. Putting the zip there that already lies there changes nothing. If that is the one that you want, and
it was published before, restore its dataset with a recovery import
([Which source files an import uses](#which-source-files-an-import-uses)). If it was never published, or a
recovery import can no longer restore its dataset, make it count as changed:

1. Save it outside the download folder, because step 2 overwrites or deletes it there. If the kept folder has no
   `bcad_gis_<year>.zip`, save the one in the download folder too, whichever zip you want:

   ```bash
   docker compose exec -T web sh -c 'cat "$BCAD_DOWNLOAD_DIR"/<name of the zip>' > <name of the zip>
   ```

2. Copy the zip of that name from the kept folder to the download folder. If the kept folder has no
   `bcad_gis_<year>.zip`, delete the one in the download folder. Then run this, whichever zip you want. It
   publishes nothing:

   ```bash
   docker compose exec web python manage.py load_brazos_cad --skip-download --year <year> --dry-run
   ```

   If you stop here, the next import starts from what the kept folder had, as before.
3. Put each zip that you saved in the download folder again with its `cat` command, and check again.

The refresh usually publishes at once. Do not rely on a warning such as `Using ..., not ..., which import ...
downloaded later`: it comes only for some zips.

```bash
docker compose exec web python manage.py refresh_brazos_annual --skip-download --year <year>
```

`--skip-download` reads only the download folder and the kept folder that `show_import_sources` says the next
import starts from, so a zip in another kept folder must be copied first. If one of the two zips is missing, the
command fails and changes nothing.

##### The Brazos roll with earlier coordinates

First put the GIS zip of the earlier year in the download folder, as above. If it is only in an older kept
folder, the first command publishes without coordinates and the second then fails. It can stay away only when
that year is BCAD's newest: then leave out `--skip-download`.

```bash
docker compose exec web python manage.py load_brazos_cad --year <year> --force
docker compose exec web python manage.py enrich_brazos_coordinates --year <year> \
  --source-year <earlier year> --skip-download --apply --minimum-match-rate <0 to 1>
```

Both write at once, unless the candidate of the first is held for review, as [the first import that stores
`property_type`](#the-first-import-that-stores-property_type) is. Then approve and apply it in Django admin before
you run the second. After both, place the homes that have no position:
[GIS.md](GIS.md#properties-that-bcads-parcel-layer-leaves-out).

##### After `load_brazos_cad`

When `load_brazos_cad` has published, no home has coordinates, so there are no comparables and reports. To load
the parcel layer of the published year, use the first of these that fits:

- With both zips of that year: [load both zips from disk](#both-brazos-zips-from-disk).
- When BCAD lists one GIS archive of that year:

  ```bash
  docker compose exec web python manage.py refresh_brazos_annual --year <year> --force
  ```

- With only the GIS zip of that year in the download folder:

  ```bash
  docker compose exec web python manage.py load_brazos_gis --skip-download --year <year>
  ```

  When BCAD lists one GIS archive of that year, this also works without `--skip-download` and without the zip.

Each ends with a candidate that is `awaiting_review`, with the reason `comparable: eligible comparison baseline
unavailable`: approve and apply it in Django admin. With only a GIS zip of an earlier year, run the second
command of [the roll with earlier coordinates](#the-brazos-roll-with-earlier-coordinates), which writes at once.

Then place all the homes that the parcel layer leaves out again:
[GIS.md](GIS.md#properties-that-bcads-parcel-layer-leaves-out). `load_brazos_cad` removed their positions.

#### A lost file of a Brazoria import

If no file is lost and only the parcel data is missing, go to [After `load_brazoria_cad`](#after-load_brazoria_cad).

Do this when `show_import_sources`, or the text above, says to run a full import. Delete the folder in step 2
only if the step that you follow says so. If the folder is gone, skip step 1 too. Below, `<year>` is the
published year. The first two points of the list for Harris above, about recovery imports, hold here too.

1. Copy the zips of the folder that are not lost or changed to the download folder. Leave out a zip of which a
   newer version is in the download folder, or in a newer folder that supplies its files to a later import.
   `show_import_sources` lists the zips of each folder, but not the `.source.json` file that lies beside a
   downloaded zip and says which of BCAD's files it is. The `*` in these commands copies that file too:

   ```bash
   docker compose exec web sh -c 'cp -p <folder>/brazoria_certified_<year>.zip* "${BRAZORIA_DOWNLOAD_DIR:-/app/counties/brazoria/var/downloads}"/'
   docker compose exec web sh -c 'cp -p <folder>/brazoria_parcels_w_owner.zip* "${BRAZORIA_DOWNLOAD_DIR:-/app/counties/brazoria/var/downloads}"/'
   ```

   Keep the path after `:-`. Compose does not set this variable, and without the path an unset one makes the
   target `/`. For a roll of another year, which a history import downloaded, use the first command with that
   year.

2. Delete the folder, if the step says so:

   ```bash
   docker compose exec web rm -r <folder>
   ```

   Then run the full import. It downloads the roll and the parcel layer that BCAD offers now. Until it has
   published, an import without `--force` can load an older roll.

   ```bash
   docker compose exec web python manage.py refresh_brazoria_annual --year <year> --force
   ```

   Its Warnings column in Django admin can say `Retained sources of <operation id> are unavailable; copied the
   base root`, which is expected. If its candidate is held for review, approve and apply it in Django admin.
   Unlike Brazos, Brazoria has no homes to place by their address afterwards.
3. Once it has published, and if the folder also had certified zips of other years, which a history import
   downloaded, load these years again:

   ```bash
   docker compose exec web python manage.py import_brazoria_assessment_history --force \
     --start-year <first year> --end-year <last year>
   ```

   A year that cannot be downloaded keeps the history that it has, with a warning such as
   `History <year>: source_unavailable (kept the earlier load)`.

**If the refresh is refused**, the published data is as it was. It is refused when BCAD's page, one of its folders
or a zip cannot be read or downloaded, or when BCAD does not list exactly one roll of the year and one current
parcel layer. For example:

- `Failed to fetch BCAD page ...` or `Failed to read BCAD pCloud folder ...`
- `Failed to get download URL for ...` or `Failed to download ...`
- `No full certified roll .zip found at ...`
- `BCAD portal has no full certified roll for <year> (offered: ...)`
- `BCAD lists more than one full certified roll for <year>: ...`
- `No parcel layer link found at ...` or `No parcel layer .zip found at ...`
- `BCAD lists more than one current parcel layer: ...`

In these cases, if you can get both zips, [load them from disk](#both-brazoria-zips-from-disk). If not, wait until
BCAD offers both again, and run the refresh again. Do **not** run `load_brazoria_cad`: the homes would then have no coordinates until a parcel layer is
loaded. Whichever you do, do step 3 afterwards too.

##### Both Brazoria zips from disk

Put the certified zip of the published year and a parcel layer in the download folder, if they are not there yet.
For a zip in a kept folder, use the copy commands in step 1 of [the steps
above](#a-lost-file-of-a-brazoria-import). For one that you downloaded from [BCAD's
page](https://brazoriacad.org/public-gis-and-property-data-downloads/), use:

```bash
docker compose exec -T web sh -c 'cat > "${BRAZORIA_DOWNLOAD_DIR:-/app/counties/brazoria/var/downloads}"/brazoria_certified_<year>.zip' < <certified zip>
docker compose exec -T web sh -c 'cat > "${BRAZORIA_DOWNLOAD_DIR:-/app/counties/brazoria/var/downloads}"/brazoria_parcels_w_owner.zip' < <parcel zip>
```

Then check that both zips are the versions that you want. The refresh publishes what lies there, usually at
once, also an older zip. Only a zip that has not changed since the last import that kept its files gives way to
the one in the newest kept folder: `show_import_sources --county brazoria` names that folder, and the zips of the
download folder that win. The parcel layer can be of any month. Without its `.source.json` file, its date is that
of the zip that the import takes. The `cat` command above dates the zip in the download folder to the day on which
you run it.

If an unchanged zip gives way to another version and you want the one in the download folder, do what
[Both Brazos zips from disk](#both-brazos-zips-from-disk) says about that. It holds here too, with the folder and
the zip names of Brazoria, and `load_brazoria_cad` in place of `load_brazos_cad`. If a `.source.json` file lies
beside the zip in the download folder, treat the two as one file: save both, and put both back. In between, copy
the kept zip with the `zip*` command in step 1 of [the steps above](#a-lost-file-of-a-brazoria-import), or, where
those steps say to delete the zip, delete both. Otherwise the import can lose which of BCAD's files the zip is, and
then dates the parcel layer on the day that you put it back.

If that kept folder has no `brazoria_parcels_w_owner.zip`, because a recovery import left it out, an unchanged one
in the download folder is not taken either, and the refresh fails. Putting the same zip there again changes
nothing. To use that zip, do one of these:

- **To go back to the dataset that it was published with**, restore that dataset with a recovery import, while its
  files are kept ([Which source files an import uses](#which-source-files-an-import-uses)). This brings its roll
  back too, and no refresh is needed.
- **To keep the published roll**, make the zip count as changed. Save it outside the download folder. If a
  `.source.json` file lies beside it, save that first, in the same way, because the second command deletes both.
  Then do a dry run, which publishes nothing:

  ```bash
  docker compose exec -T web sh -c 'cat "${BRAZORIA_DOWNLOAD_DIR:-/app/counties/brazoria/var/downloads}"/brazoria_parcels_w_owner.zip' > brazoria_parcels_w_owner.zip &&
    docker compose exec web sh -c 'rm "${BRAZORIA_DOWNLOAD_DIR:-/app/counties/brazoria/var/downloads}"/brazoria_parcels_w_owner.zip*'
  docker compose exec web python manage.py load_brazoria_cad --skip-download --dry-run --year <year>
  ```

  Put the zip back with its `cat` command above, and the `.source.json` file in the same way, and check again.
  Until the zip is back, a refresh from disk fails as before. The candidate of the refresh then waits for a review, as
  [after `load_brazoria_cad`](#after-load_brazoria_cad).

When both versions are right, run the refresh:

```bash
docker compose exec web python manage.py refresh_brazoria_annual --skip-download --year <year>
```

`--skip-download` reads only the download folder and the newest kept folder, so a zip in an older kept folder
must be copied first. If one of the two zips is missing, the command fails and changes nothing.

##### After `load_brazoria_cad`

When `load_brazoria_cad` has published, no home has coordinates or a state code, so there are no comparables and
reports. To load only the parcel layer, use the first of these commands. The second takes the parcel zip from
disk, for when BCAD's page cannot be used: put it in the download folder as [above](#both-brazoria-zips-from-disk),
if it is not there or in the newest kept folder. An unchanged zip gives way to that folder here too, and when the
folder has none, this command fails as the refresh does: check as [described there](#both-brazoria-zips-from-disk)
before you run it. The first command downloads BCAD's layer, so this does not affect it.

```bash
docker compose exec web python manage.py load_brazoria_gis --year <year>
docker compose exec web python manage.py load_brazoria_gis --skip-download --year <year>
```

Each ends with a candidate that is `awaiting_review`, with the reasons `comparable: eligible comparison baseline
unavailable` and `report: eligible comparison baseline unavailable`, and also `tax: eligible comparison baseline
unavailable` when the tax rates of that year are loaded: approve and apply it in Django admin.

If a file that `load_brazoria_cad` kept is lost, neither command can help: the approval needs the published roll
too, and is refused with `Retained source unavailable: <file>; prepare fresh evidence`. Follow [the steps for a
lost file](#a-lost-file-of-a-brazoria-import) instead. Their refresh ends with the same reasons.

---

## 7. Verification & Diagnostic Commands

### Query Database Health & Readiness

```bash
docker compose exec web python manage.py shell -c "
from counties.harris.models import PropertyRecord, BuildingDetail, ExtraFeature
from counties.brazos.models import PropertyAccount

print('=== HARRIS COUNTY ===')
print(f'Total Properties:     {PropertyRecord.objects.count():,}')
print(f'Residential:          {PropertyRecord.objects.filter(is_residential=True).count():,}')
print(f'Data-Ready (Queryable):{PropertyRecord.objects.filter(is_data_ready=True).count():,}')
print(f'Active Buildings:     {BuildingDetail.objects.filter(is_active=True).count():,}')
print(f'Active Features:      {ExtraFeature.objects.filter(is_active=True).count():,}')

print('\n=== BRAZOS COUNTY ===')
print(f'Total Accounts:       {PropertyAccount.objects.count():,}')
print(f'Residential Accounts: {PropertyAccount.objects.filter(is_residential=True).count():,}')
print(f'With GIS Coordinates: {PropertyAccount.objects.filter(latitude__isnull=False).count():,}')
"
```

### Validate Data Ready Integrity

```bash
docker compose exec web python manage.py validate_data
```
