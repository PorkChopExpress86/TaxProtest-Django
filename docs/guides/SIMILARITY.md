# Property Similarity Scoring Guide

The similarity search finds and ranks comparable properties for protest research and evidence
reports. Decisions behind its shape are recorded in
[ADR-0021](../adr/0021-similarity-math-is-shared.md).

It has two layers:

1. **Shared math** ([`counties/common/similarity_math.py`](../../counties/common/similarity_math.py)):
   numeric helpers, curve interpolation, the per-factor similarity functions (percentage
   difference, absolute difference, categorical code, ranked code, distance), the tuning curves as
   named constants, the label bands, score assembly, and `nearby_properties`, the one
   nearest-properties search. It names no county model.
2. **County scorers** ([`counties/harris/similarity.py`](../../counties/harris/similarity.py),
   [`counties/brazos/similarity.py`](../../counties/brazos/similarity.py),
   [`counties/brazoria/similarity.py`](../../counties/brazoria/similarity.py)): each county owns its
   factor list and weights, quality and condition semantics, feature overlap, candidate
   pre-filters, and pair scorer, and exposes `find_similar_properties`.

The tuning curves are shared. A county that needs a different curve defines and justifies its own
constant ([ADR-0003](../adr/0003-county-etl-parity-is-source-aware.md)) instead of editing the
shared one.

---

## 1. Search workflow

1. **Subject lookup.** The county loads the subject and returns no results when it is missing or
   has no coordinates. Harris requires `is_residential=True` and `is_data_ready=True`; Brazos
   and Brazoria look the `prop_id` up in the requested tax year.
2. **County pre-filters.** The county builds the candidate queryset and excludes the subject:
   - Harris: residential, data-ready records. When the subject has an active building and an area,
     candidates must have an active building and an area of 50%-150% of the subject's (the Harris
     living-area window). The area is the total of the home's buildings, see "Data sources". The
     query compares the totals and keeps the candidates without one for step 5.
   - Brazos and Brazoria: properties in the same tax year. There is no living-area window.
3. **Nearest properties.** `nearby_properties` adds a latitude/longitude bounding box, annotates a
   great-circle `distance` in miles computed in the database (spherical law of cosines, earth
   radius 3,959 miles), keeps candidates within `max_distance_miles`, orders them nearest first
   (then by primary key, so homes that share a point are always taken in the same order), and
   keeps at most `NEARBY_PROPERTIES_CAP` (2,000). This is the only distance calculation; there is
   no Python-side distance helper.

   It searches `NEARBY_FIRST_SEARCH_MILES` (2 miles) first. When that fills the cap, those homes are
   the nearest 2,000 in any wider radius too, and they are the result. Otherwise, as in rural areas,
   it searches the full radius, so a search costs at most two of these queries. A radius of 2 miles
   or less is searched once.
4. **Facts.** Harris bulk-loads candidates' active buildings and active extra features. Brazos
   and Brazoria load the subject's and every candidate's scoring facts (primary improvement, characteristics,
   features, amenities, acreage, stories) with a fixed number of queries, keyed by property and
   improvement identifier together because Brazos's BCAD repeats `imp_id` across properties. No county
   queries per pair.
5. **Scoring.** With a window, Harris first drops each candidate that has no active building or no
   area, and each one without a total whose first active building is outside the window. These have used
   a place in the cap. Each remaining pair is scored in Python. Results below `min_score` are dropped.
6. **Selection.** Results are sorted by score descending, then distance ascending, then the
   county key (Harris `account_number`, Brazos and Brazoria `prop_id`), and truncated to `max_results`. The
   shared web layer owns display order. The Brazos and Brazoria adapters ask for every match
   (`max_results=None`), drop the homes that are not comparable-ready or not in the subject's
   comparison mode, and truncate after that.

**No match on the comparables page.** When `find_comps` returns nothing, the page asks the adapter for
`find_closest_comps`: the best matches at any score.

- Harris (`find_closest_properties`) searches the window again, and searches without it only when the
  window holds no home at all. A candidate still needs an active building and an area.
- Brazos and Brazoria have no window, so it is the same search at a minimum score of 0.

The page shows the best three, or fewer when its own maximum is lower, with their real scores and a
notice, and gives no recommendation and no percentile. That holds whatever they score: a home of
another size can score above the page's minimum and still is no comparable. The protest report, its CSV and its PDF never ask for closest matches: they
state the comparable shortfall.

Each result is a dictionary with `property`, `building`, `features`, `distance` (rounded to two
decimals), `similarity_score` and `score_breakdown`. Brazos and Brazoria results also
carry `acreage` and `amenities`.

---

## 2. Residential components

Points are the maximum each component contributes.

| Component | Harris | Brazos and Brazoria | Shared function and curve |
|---|---:|---:|---|
| Living area | 24 | 24 | percentage difference, `LIVING_AREA_CURVE` |
| Bedrooms | 14 | 14 | absolute difference, `BEDROOMS_CURVE` |
| Bathrooms | 12 | 12 | absolute difference, `BATHROOMS_CURVE` |
| Land size | 10 | 10 | percentage difference, `LAND_SIZE_CURVE` |
| Quality | 10 | 16 | rank difference, `RANK_DIFFERENCE_CURVE` |
| Condition | 6 | - | rank difference, `RANK_DIFFERENCE_CURVE` |
| Age | 8 | 8 | absolute difference, `AGE_CURVE` |
| Stories | 4 | 4 | absolute difference, `STORIES_CURVE` |
| Building character | 4 | 4 | categorical code |
| Features | 4 | 4 | county-owned set overlap |
| Distance | 4 | 4 | fraction of the radius, `DISTANCE_CURVE` |

Both weight sets total 100. Brazos and Brazoria have no whole-building condition rating separate from
quality, so each folds Harris's quality and condition weights into one 16-point quality component.

### Data sources

| Component | Harris | Brazos | Brazoria |
|---|---|---|---|
| Living area | `PropertyRecord.building_area`, the total of all the home's buildings; when it is empty or 0, the first active building's `heat_area` | `PropertyAccount.living_area`, which has [two sources](GIS.md#where-a-brazos-propertys-living-area-comes-from) | `PropertyAccount.living_area`: the sum of the certified roll's detail rows whose description starts with `MAIN AREA`, of all the property's improvements |
| Bedrooms, bathrooms | `BuildingDetail.bedrooms`, `.bathrooms` | `PropertyBuildingCharacteristic.bedrooms`, `.bathrooms` | the same two fields, which are empty for practically every home ([BRAZORIA.md](BRAZORIA.md#data-notes-and-limitations)) |
| Land size | `PropertyRecord.land_area` | sum of `PropertyLand.acreage` | sum of `PropertyLand.acreage` |
| Quality | `BuildingDetail.quality_code`, ranked `X=7, A=6, B=5, C=4, D=3, E=2, F=1` | first digit of `PropertyAccount.class_code` | first digit of `PropertyAccount.class_code`, which comes from the most valuable of these main-area rows |
| Condition | `BuildingDetail.condition_code`, from the `PCR` rows of `structural_elem1.txt`, ranked `Excellent=8, Very Good=7, Good=6, Average=5, Fair=4, Poor=3, Very Poor=2, Unsound=1`; any other word is unknown | - | - |
| Age | first of `effective_year`, `year_remodeled`, `year_built` | primary improvement `year_built`, else `PropertyAccount.year_built` | primary improvement `year_built`, else `PropertyAccount.year_built`, both from the certified roll |
| Stories | `BuildingDetail.stories`, from the `STY` rows of `fixtures.txt` | 2 when the primary improvement has a `SECOND FLOOR` detail row, else 1 | the highest storey that a main-area row of the primary improvement names (`MAIN_AREA_STOREYS`); unknown without such a row |
| Building character | first comparable of `building_style`, `building_type`, `building_class`; only the type has data, from `impr_tp` in `building_res.txt` | first comparable of `exterior_wall`, `construction_style`, `foundation` | as Brazos |
| Features | active `ExtraFeature.feature_code` | `PropertyExtraFeature.feature_type`, and a pool, garage or carport among the `PropertyImprovementDetail` rows of any improvement (`AMENITIES`) | as Brazos, with other names for a pool, garage or carport (its own `AMENITIES`) |

Feature overlap is the number of shared codes divided by the number of distinct codes on either
side; it is unavailable when neither side has any. In Brazos and Brazoria, a pool, a garage and a
carport count once each, whatever their kind and number, and only when the pair is scored with the
residential weights (section 2). With the land-only weights only the feature types count. Section 3
says when each county uses those.

The Harris primary building is the account's active building with the lowest id, for the subject and
the candidates alike (ADR-0021, amended by #477). It gives every building fact except the area. The
window, the score and the pages all use the area of all the home's buildings, because HCAD's value
covers all of them (#547, #558). `home_area` in `counties/harris/similarity.py` holds that rule.

The primary improvement of Brazos and Brazoria is the first residential (`improvement_type='R'`) improvement, by
`imp_id`, that has a characteristics row, else the first residential improvement.
`primary_improvement` in each scorer is the public helper for it. Their readiness keeps its own
primary-improvement rule (ADR-0020).

---

## 3. Building-free scoring

Some pairs are scored on three components only, with land-only weights:

- **Harris:** when neither property has an active building.
- **Brazos:** when neither primary improvement has a characteristics row.
- **Brazoria:** unless **both** homes have a living area and at least two of these facts: a class code, a year
  built, bedrooms or bathrooms, land, and a feature. A pool, garage or carport is no such fact.

| Component | Points |
|---|---:|
| Land size | 80 |
| Features | 10 |
| Distance | 10 |

---

## 4. Score assembly

Each available component has a similarity `s` in `[0, 1]` and earns `weight x s` points. An
unavailable component (missing data on either side) earns nothing and is left out of the base
score:

```
base_score   = sum(weight x s over available) / sum(weight over available)
coverage     = sum(weight over available) / sum(weight over all components)
multiplier   = 0.8 + 0.2 x coverage      (1.0 for building-free scoring)
final_score  = base_score x multiplier x 100, clamped to 0-100, rounded to one decimal
```

Missing data therefore lowers a score by up to 20% instead of inflating confidence. In Brazoria bedrooms and
bathrooms are missing for practically every home. They are 26 of the 100 points, so a residential score there
is at most 94.8.

---

## 5. Labels

`get_similarity_label` applies one set of bands to every county:

| Score | Label |
|---|---|
| 84 and above | Best match |
| 70 to below 84 | Highly similar |
| 52 to below 70 | Good match |
| 36 to below 52 | OK match |
| below 36 | Broad match |

The comparables page defaults to `min_score=30`, so Broad matches from 30 up are shown. The
protest report defaults to a minimum score of 70. The page shows a lower score than its minimum only
under the notice that these are the closest matches. Each of those has the label "Closest match" in
place of its band, whatever it scores (`build_comparables_dossier`). With closest matches the page
advises a lower minimum only when a search at the form's lowest one, 10, gives a recommendation. Only
such a page with a higher minimum makes that extra search.

A visitor can lower the minimum score until weak comparables support a recommendation. When the average
score of those with a $/sqft is below 50, the page warns next to the verdict that it is weak evidence
(`ProtestRecommendation.is_weak_evidence`). The verdict stays.

---

## 6. Recorded county differences

These differences are recorded in ADR-0021 as unclassified rather than source-justified. Each
needs its own approved change.

- **Building-free scoring.** Brazos switches to land-only weights whenever neither side has a
  characteristics row, even for improved properties. Brazoria switches whenever one side lacks the facts of
  section 3.
- **Harris half-building rule.** When only one side has an active building, Harris keeps the
  residential weights but skips every residential component, so only land size, features and
  distance score, at their residential weights.
- **Harris living-area window.** Only Harris pre-filters candidates to 50%-150% of the subject's
  area.

---

## 7. Using the search

```python
from counties.harris.similarity import find_similar_properties

results = find_similar_properties(
    "0123456789012",
    max_distance_miles=10.0,
    max_results=50,
    min_score=30.0,
)

# Brazos and Brazoria also take the tax year:
# from counties.brazos.similarity import find_similar_properties
# results = find_similar_properties("123456", tax_year=2025)

for result in results:
    print(result["similarity_score"], result["distance"])
    for component in result["score_breakdown"]:
        if component["available"]:
            print(component["label"], component["points"], component["weight"])
```

The shared web surface reaches the search through each county's `CountyAdapter`:

- Comparables page: `/similar/<key>/` (Harris), `/brazos/similar/<key>/` (Brazos),
  `/brazoria/similar/<key>/` (Brazoria).
- Protest report: `/protest/<key>/`, `/brazos/protest/<key>/` and `/brazoria/protest/<key>/`, with CSV and PDF exports under
  `export/` and `pdf/`.
- Search CSV export: `/export/` for counties whose profile supports it.

---

## Tests

- `counties/common/tests/test_similarity_math.py`: the shared math through its public functions.
- `counties/common/tests/test_nearby_properties.py`: the 2-mile first search returns what one search
  of the full radius does, for Harris and Brazos.
- `counties/common/tests/test_similarity_golden.py`: golden results for the searches and
  comparables lookups of all three counties; every refactor must keep them unchanged.
- `counties/harris/tests/test_similarity_scoring.py`, `counties/brazos/tests/test_similarity.py`:
  county scoring through each county's public search.
- `counties/brazoria/tests/test_similarity.py`: which Brazoria homes are scored with the land-only
  weights, without a search.
- `counties/harris/tests/test_total_home_area.py`: homes with several buildings, in the Harris search
  and on the pages.
- `counties/brazos/tests/test_comparables_lookup.py`, `counties/brazoria/tests/test_pages.py`: homes
  that cannot be compared take no place among the comparables.
- `counties/common/tests/test_closest_comparables.py`: every county's page for a home without
  matches, the report that stays empty, and the warning when a recommendation rests on weak
  comparables.
- `counties/common/tests/test_similarity_boundary.py`: no module imports a private similarity name.
