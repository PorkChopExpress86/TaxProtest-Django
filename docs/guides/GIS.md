# GIS Features & Location Data

Guide to Geographic Information System (GIS) features, location data, coordinate handling, and distance calculations in TaxProtest-Django.

---

## Table of Contents

- [1. Overview](#1-overview)
- [2. Data Sources & Formats](#2-data-sources--formats)
- [3. Setup & Dependencies](#3-setup--dependencies)
- [4. Import Workflows](#4-import-workflows)
  - [Harris County GIS](#harris-county-gis)
  - [Brazos County GIS](#brazos-county-gis)
- [5. Location Queries & Distance Calculation](#5-location-queries--distance-calculation)
- [6. Scheduled Updates](#6-scheduled-updates)
- [7. Troubleshooting](#7-troubleshooting)

---

## 1. Overview

The TaxProtest-Django application uses GIS data to:
- Store property geographic coordinates (`latitude`, `longitude`).
- Enable radius bounding box candidate pre-filtering.
- Compute great-circle distances between a subject property and its comparables in the database.
- Score distance as a small similarity component that separates otherwise similar comparables.

---

## 2. Data Sources & Formats

### Harris County (HCAD)
- **Source:** Harris County Appraisal District GIS Data
- **URL:** `https://download.hcad.org/data/GIS/Parcels_{year}_Oct.zip`, the parcels as of October
  of the requested year (listed on HCAD's GIS downloads page). An import that loads parcels without
  property values, and is given no year, requests the published source year
  ([DATABASE.md](DATABASE.md#which-year-an-import-loads-harris)). HCAD posts the file late in its
  year; until then the import falls back to the current `Parcels.zip`. The layer has no tax-year
  column, so a full or GIS import marks such an undated file, when an import downloaded it,
  `source_year_unconfirmed` in its validation evidence. A `Parcels.zip` placed by hand gets no mark:
  the import stores a warning instead, that the year of the file is not recorded. `load_gis_data`
  marks its own operation `source_year_unconfirmed` for both.
- **Missing parcels:** a residential account without a parcel polygon stays searchable. Its
  comparables and report state that it has no location data.
- **Format:** a file geodatabase, `Parcels.gdb`, with one layer, `Parcels`, in HCAD's file of
  October 2026. The imports still read a zip with ESRI shapefiles, the older format, and prefer
  `ParcelsCity.shp` when it holds several.
- **Source Projection:** NAD83 / Texas South Central, in US survey feet (EPSG:2278)
- **Target Coordinate System:** WGS84 (EPSG:4326) for web compatibility
- **Key Join Field:** `HCAD_NUM_1` matches `PropertyRecord.account_number`. It was `HCAD_NUM` before
  October 2026, and the imports accept both.

### Brazos County (BCAD)
- **Source:** Brazos County Appraisal District certified GIS shapefiles. The shapefile's name and
  folder carry a date and change between releases, for example `20260422/Parcels_20260422.shp` and
  `20260811/Parcels20260811.shp`. The imports use whichever single shapefile the archive holds, and
  refuse an archive that holds several.
- **Target Coordinate System:** WGS84 (EPSG:4326)
- **Key Join Field:** `PROP_ID` matches `PropertyAccount.prop_id`.

---

## 3. Setup & Dependencies

### Python Packages
The core GIS libraries are `geopandas`, `pyogrio` and `shapely`. They are listed in
`requirements/runtime.in`, and `requirements/runtime.txt` holds the exact versions installed. Before
updating one, read "Updating Python packages" in `docs/guides/DEPLOYMENT.md`: a new version can
change import results.

### Database Design
- Standard PostgreSQL (no PostGIS extension required).
- Coordinates stored as `DecimalField(max_digits=10, decimal_places=7)` on `PropertyRecord` and `PropertyAccount`.
- Harris bounding-box queries use a composite `(latitude, longitude)` index that covers residential,
  data-ready rows with coordinates. Brazos has no index on coordinates.

---

## 4. Import Workflows

### Harris County GIS

The authoritative full import loads and validates GIS completeness automatically:

```bash
# Full authoritative pipeline (downloads, extracts, calculates centroids, updates DB)
docker compose exec web python manage.py import_all_data

# Validate GIS coverage and data readiness
docker compose exec web python manage.py validate_data
```

#### Standalone Harris GIS Load
```bash
# Load GIS parcel centroids (downloads Parcels.zip if needed)
docker compose exec web python manage.py load_gis_data

# Load the Parcels.zip already on disk instead of downloading one
docker compose exec web python manage.py load_gis_data --skip-download
```

`--skip-download` loads the `Parcels.zip` in `counties/harris/var/downloads/`, or one kept from an
earlier import's download ([which of the two](DATABASE.md#which-source-files-an-import-uses)). The
file must have exactly that name. Extracted files are used only when there is no zip there and none
kept from an earlier import's download. A zip that cannot be extracted stops the import, and the
stored coordinates stay.

A zip that holds no parcel layer changes no coordinates, and the import ends with a warning. Put a
good `Parcels.zip` in the download folder.

A zip equal to the one that was in the download folder at the last successful import gives way to
one kept from an earlier import's download, so putting it there again is not enough. Remove it and
import once with `--skip-download`. That import may find no shapefile and end with a warning, which
is enough. Unless it failed, put the zip back and import again.

### Brazos County GIS

The annual refresh loads the certified property data and the parcel shapefile together:

```bash
docker compose exec web python manage.py refresh_brazos_annual
```

A Brazos property's position is a point inside its parcel. It is the centre of the parcel, unless the shape
is such that the centre falls outside it, as for an L: then it is another point inside the parcel. A property
whose parcel shape has no point inside it, such as one drawn as a line, is loaded without coordinates, and
the import stores one warning that names these properties (the first 100, then how many more).

BCAD draws some properties as several parcels, such as an apartment complex on two tracts. Such a property
is loaded without coordinates, because nothing says which parcel is meant, so it has no comparables and no
report. A parcel with `PROP_ID` 0 belongs to no property and is skipped. If the file has properties with
several parcels, the import stores one warning that names them in the same way. If it
has parcels with `PROP_ID` 0, it stores one warning that counts them. A living area, year built, state code
or class code that cannot be right (such as one below 0) or does not fit its column is ignored: the import
loads the rest of the property, and stores one warning that names the properties in the same way. All four
appear in the Warnings column of Imports in Django admin. `enrich_brazos_coordinates --apply` refuses a file
in which a property has several parcels.

`load_brazos_gis` loads the shapefile alone. It is for recovery only, and refuses to run unless the
published snapshot is Partial, that is, was loaded without GIS data
([DATABASE.md](DATABASE.md#brazos-county-production-path)). If `enrich_brazos_coordinates` gave a
property coordinates from an earlier year's file and the new file does not have that property, the
command removes them. One warning counts these properties, which then have no comparables and no report.
Positions from the county's address points or the US Census geocoder (below) stay, unless the file has one
usable parcel for the property: that parcel's position then replaces them. The warnings above that name properties without
coordinates are about the file alone, so such a property can still have a position from one of these two.

#### Properties that BCAD's parcel layer leaves out

Some homes in BCAD's roll have no parcel in its layer, so they have no coordinates. The address
points of the county's 911 data can place most of them, and the US Census geocoder some of the others. First
measure how many:

```bash
docker compose exec web python manage.py enrich_brazos_address_points --year <published year>
```

This changes no property. The command reads every address point of the county from the
[StratMap Address Points service](https://feature.geographic.texas.gov/arcgis/rest/services/Address_Points/stratmap_address_points_48_most_recent/MapServer/0)
of the Texas Geographic Information Office, which takes some minutes (193 seconds on 2026-12-29). Then it sends the addresses that
the points do not place to the [US Census geocoder](https://geocoding.geo.census.gov/geocoder/), all in one
request (one for each 10,000). No file is kept. If a service fails, or does not send the whole county or an
answer for every address, the command fails and reports no measurement. With `--skip-geocoder`, also beside
`--apply`, the geocoder is not asked and no address is sent to it. The homes that the points leave then stay
without a position, and the line "Geocoder coverage" and the stored evidence say that it was not asked. The command holds the
Brazos import lock while it runs, so another Brazos import cannot run at the same time.

`eligible_accounts` counts the properties that own a residential improvement and have no coordinates.
Every other account is left out, such as bare land or a commercial building. The address of a business or
mobile-home account is also not the place of a parcel.

The report has a line of counts for each source and one for the total, whose `match_rate` is the share that
either source places.

On the line "Address-point coverage", `placed_accounts` counts the properties that a point answers. Each is
in one tier, which says what the match ignored:

| Count | The county has the same house number and street, and |
|---|---|
| `exact` | the same street type, spelled the same, and the same unit |
| `building` | the same street type, spelled the same, but another unit, or a unit on one side only |
| `no_street_type` | another spelling of the street type ("CIR" and "CR"), another type, or none on one side. Points of the same type win over the others, and points with another direction do not count. Among the points that are left, the unit is the same too, unless none has it |

Bryan and College Station have streets of the same name. So for a home that BCAD has in one of them, the
points in the other one are left out before anything in these two tables is decided, whatever their street
type, direction or unit. They count only when all points with that house number and street name are in the
other city: near the border the two sources often name different cities for one home.

The points do not place the others, for one of these reasons:

| Count | Meaning |
|---|---|
| `direction` | The two sources disagree about the direction, such as "E" and "W", or only one has a direction |
| `points_apart` | Several points answer, and two of them are more than 60 m apart |
| `no_address_point` | The county has no point with that house number and street |
| `no_house_number` | BCAD's address has no house number |

The geocoder is asked about `points_apart` and `no_address_point` only. It gets the house number and street,
the city and the ZIP, without the unit where the command can tell it from the street name. It places an
address whose direction it does not know, and does not say so, which is why a property counted under
`direction` is not sent and stays without a position. The line "Geocoder coverage" has these counts:

| Count | Meaning |
|---|---|
| `asked_accounts` | Properties that it was asked about |
| `exact`, `not_exact` | Properties that it placed, by what it calls its own match |
| `no_match` | It does not know the address |
| `tie` | Several places answer equally well |
| `outside_county` | It found a place that is not in or near Brazos County, which is not used |
| `shared_position_accounts` | Properties it placed at the same position as another one |

The geocoder works out a position along the street from the house number, so it is on the street and not at
the house. It ignores the unit, so the units of one building share a position.

`source_year` is the year in which the state acquired the points, and `points_without_position` counts points
that the service sent without a place, which are ignored. The `living_area_` counts on the line "Total
coverage" say where the living area of the placed properties comes from: `from_export` from the certified
export, `from_parcel_layer` from the parcel data, which has the property but gives it no position, and
`unknown` from neither. `from_parcel_layer` also counts a property that kept the export's living area from an
earlier run of this command and has lost its position since. Imports in Django admin lists the run as
`address_point_analysis`. Its evidence holds the same counts, the address of each service, the query and a
digest of the points that were read.

To place the properties, run it with `--apply` and the smallest `match_rate` that you accept:

```bash
docker compose exec web python manage.py enrich_brazos_address_points --year <published year> \
  --apply --minimum-match-rate <0 to 1>
```

It asks both services and measures again, and then writes at once, without a review. It gives each placed
property its coordinates and their source, and it adds one row to the audit table
`AddressPointEnrichmentAudit`. The source is `brazos-911-address-point` with the `source_year`, or
`us-census-geocoder` with the published year, because the geocoder names no year for its data. A placed
property without a living area also gets [the certified
export's](#where-a-brazos-propertys-living-area-comes-from). Properties that have coordinates keep them. It
refuses, and changes nothing, when `match_rate` is lower than the minimum, when no property can be placed,
when a living area is too large to be stored (the message names the property), when the year is not the
published one, or when the parcel layer is not loaded. Imports lists the run as `address_point_enrichment`,
and a refused one there keeps its counts too, except for the last two reasons, which are found before
anything is read.

What a later import does with these positions depends on what it loads:

- **An import with parcel data** (`refresh_brazos_annual`, or a [recovery
  import](DATABASE.md#which-source-files-an-import-uses) of a dataset that had it) keeps the position and its
  source year, also in another tax year, when the home is still in the roll with a residential improvement and
  the same street, city and ZIP. A parcel in the new layer replaces the position. A home whose living area
  in the new export is too large to be stored does not keep its position either: this command then names it,
  and places no home until that is corrected. The living area is [looked
  up again](#where-a-brazos-propertys-living-area-comes-from). The review page shows the counts as `carried_positions`, and
  `refresh_brazos_annual` prints them.
- **An import without parcel data** (`load_brazos_cad`, or a recovery of a dataset without it) loses all of
  them, and no later import or recovery brings them back.
- **`load_brazos_gis`** changes only the homes that its parcel data has.

Run this command again once an import is published, to place new homes and those that were not kept: an import
that is held for review publishes only when it is applied in Django admin. First measure without `--apply`. The
minimum is a share of the homes that are left, so a value that fitted the first run is refused when most homes
kept their position. "No property that owns a residential improvement is without coordinates" and "Neither the
county's address points nor the US Census geocoder places a property" then mean that there is nothing to add.
With `--skip-geocoder` the second one is "The county's address points place no property, and the US Census
geocoder was not asked", and the geocoder can then still have homes to add.

A home that keeps its position is not looked up again, so a newer address point or a later change of the
matching rules does not reach it.

If the import published no parcel data, load the parcel layer first: [After
`load_brazos_cad`](DATABASE.md#after-load_brazos_cad). Until then every home is without coordinates, so `--apply` is
refused: it would also place homes that have a parcel, by their address and with the export's living area.

Do not run it with `--apply` while a Brazos candidate waits to be approved or applied. It changes the
published rows that the candidate was compared with, so the candidate is then refused with "Published baseline
changed" and must be prepared again: [prepare the new candidate before you reject the old
one](DATABASE.md#review-before-publishing-harris).

The minimum is a share of the properties that still have no coordinates. So a second run on the same data
finds only those that the first could not place, and is refused.

##### How accurate the address points are

After a change to the matching rules, or with a new year of the parcel layer or the address points, measure
how far the points are from the parcels, for the homes that have both:

```bash
docker compose exec web python manage.py enrich_brazos_address_points --year <published year> --check-accuracy
```

It matches each home that has a residential improvement and a position from BCAD's parcel layer, of any source
year, as if it had no position. It changes no property and does not ask the geocoder. It cannot be combined
with `--apply` or `--minimum-match-rate`, and it is refused when no home has a position from the layer, as
after `load_brazos_cad`. On the line "Accuracy", `compared_accounts` counts these homes, and the others have
the meaning of the two tables above. Then each tier has a line of its own:

| Count | Meaning |
|---|---|
| `placed_accounts` | Homes that the tier placed. When there are none, the line has nothing else |
| `median_m` | Half of them are at most this many metres from their position in the parcel layer |
| `p95_m` | 95% of them are at most this many metres from it |
| `max_m` | The largest distance |
| `over_1_km` | Homes that are more than 1,000 m from it |

The distance is to a point inside the parcel and not to the house. So a home on a large parcel can have a
large distance although its address point is right. On 2026-12-29 the median was 4.6 m for `exact`, 6.7 m for
`building` and 4.9 m for `no_street_type`, and 9 of 51,768 homes were more than 1 km away. Imports in Django
admin lists the run as `address_point_accuracy`, and its evidence holds the same numbers under `accuracy`.

#### Where a Brazos property's living area comes from

- **BCAD's parcel data** (`living_are`), where it has the property. This is so for most homes.
- **The certified export**, for a home that the parcel data leaves out and that `enrich_brazos_address_points`
  placed. The living area is the sum of the `MAIN AREA` and `SECOND FLOOR` rows of all residential buildings
  and mobile homes of the property (improvement types `R` and `M`). Buildings of other types, such as a shop,
  do not count. This rule is for the living area only: [Data sources](SIMILARITY.md#data-sources) says where
  the age and the other building facts come from. A home without such rows gets no living area, so it can be
  compared only as land, and has no report.

An import with parcel data looks up again the living area of each home that keeps its position: in the new
parcel data, and in the new export for a home without one there. So a home with several parcels changes to the
export's area when a later layer drops it. `load_brazos_gis` changes no home from the parcel data to the export.
When it loads parcel data that has a home which was left out before, the parcel's living area replaces the
export's, even when it is 0 or empty.

The two sources nearly always agree. Of the 58,877 homes that had both in December 2026, 717 (1 in 82) differ
by a square foot or more. In nearly all of these the parcel data has the larger area, and in more than half of
them by a quarter or more. Mostly it then counts an enclosed garage (600 homes), and sometimes a building of
another type. So a home with the export's living area can look smaller, and its value per square foot
higher, than it would with parcel data. Keep that in mind when such a home is in a report.

---

## 5. Location Queries & Distance Calculation

### Bounding Box Lookup

```python
from decimal import Decimal
from counties.harris.models import PropertyRecord

# Find properties within bounding box around coordinates
southwest = (29.70, -95.45)
northeast = (29.80, -95.35)

properties = PropertyRecord.objects.filter(
    latitude__gte=southwest[0],
    latitude__lte=northeast[0],
    longitude__gte=southwest[1],
    longitude__lte=northeast[1],
    is_residential=True,
    is_data_ready=True,
)
```

### Distance Calculation

Exact distances are computed in the database by the shared `nearby_properties` search in
`counties/common/similarity_math.py`. After each county's `find_similar_properties` applies its own
pre-filters, the search adds a bounding box, annotates each candidate with a great-circle distance in
miles (spherical law of cosines), keeps those within the search radius, orders them nearest first,
and caps them at 2,000. It tries a small radius before the full one: see step 3 of
`docs/guides/SIMILARITY.md`. There is no Python-side distance helper.

---

## 6. Scheduled Updates

Configured in [`taxprotest/celery.py`](../../taxprotest/celery.py):

- **Schedule:** January 15th at 3:00 AM Central
- **Task:** `counties.harris.tasks_new.run_etl_pipeline` with `scope="gis-only"` and `strict=True`
- **Year:** the parcels of the published source year, so the January 2027 run loads
  `Parcels_2026_Oct.zip` while 2026 is published.
- **Reason:** Parcel boundaries and centroids are updated annually by appraisal districts.

---

## 7. Troubleshooting

### Check GIS Coverage

```bash
docker compose exec web python manage.py shell -c "
from counties.harris.models import PropertyRecord
from counties.brazos.models import PropertyAccount

total_hcad = PropertyRecord.objects.count()
hcad_coords = PropertyRecord.objects.filter(latitude__isnull=False, longitude__isnull=False).count()
print(f'Harris GIS Coverage: {hcad_coords:,} / {total_hcad:,} ({hcad_coords/total_hcad*100:.1f}%)')

total_bcad = PropertyAccount.objects.count()
bcad_coords = PropertyAccount.objects.filter(latitude__isnull=False, longitude__isnull=False).count()
print(f'Brazos GIS Coverage: {bcad_coords:,} / {total_bcad:,} ({bcad_coords/total_bcad*100:.1f}%)')
"
```
