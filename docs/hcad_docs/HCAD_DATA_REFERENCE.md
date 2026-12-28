# HCAD Data Documentation Reference

Summary of the Harris County Appraisal District (HCAD) data files, archives, codebooks, and GIS specifications.

---

## 1. GIS ReadMe

- **Format:** File geodatabase (`Parcels.gdb`), compatible with ArcGIS and GIS tools. The older format is ESRI shapefiles (`ParcelsCity.shp`), which the imports still read.
- **Coordinate System:** State Plane Texas South Central (Zone 4204), Datum NAD 1983, US survey feet (EPSG:2278), converted to WGS84 (EPSG:4326) during ingestion.
- **Parcels Layer (`Parcels`):**
  - Polygons for every parcel in Harris County.
  - Key field: `HCAD_NUM_1` (13-digit account number, joins with real property data). It was `HCAD_NUM` before October 2026.

---

## 2. HCAD Archives & Source Data Files

Data files are distributed by HCAD as self-extracting ZIP archives:

| Archive | Key Source Files | Description |
|---|---|---|
| `Real_acct_owner.zip` | `real_acct.txt`, `deeds.txt`, `owners.txt`, `permits.txt`, `real_neighborhood_code.txt` | Core property accounts, owner names, mailing and site addresses, market values. |
| `Real_building_land.zip` | `building_res.txt`, `building_other.txt`, `extra_features_detail1.txt`, `extra_features_detail2.txt`, `extra_features.txt`, `fixtures.txt`, `structural_elem1.txt`, `land.txt` | Residential improvements, square footage, room counts, physical condition, extra features (pools, garages, sheds), land use. |
| `Real_jur_exempt.zip` | `jur_exempt.txt`, `jur_tax_dist_exempt_value_rate.txt`, `jur_value.txt` | Jurisdictions, tax units, tax rates, and property exemptions. |
| `Real_acct_ownership_history.zip` | `ownership_history.txt` | Historical ownership records. |
| `Hearing_files.zip` | `arb_hearings_real.txt`, `arb_protest_real.txt` | Appraisal Review Board (ARB) hearings and protest records. |
| `Code_description_real.zip` | `desc_r_*.txt` | Lookup descriptions for quality codes, condition codes, building styles, land use, school districts. |
| `Parcels.zip` | `Parcels.gdb` (older format: `ParcelsCity.shp`, `.dbf`, `.shx`, `.prj`) | Parcel boundaries, for the centroid calculation. |

---

## 3. Key Table Schemas

### `real_acct.txt` (Property Accounts)
- `acct`: 13-digit HCAD account number (Primary Key).
- `str_num`, `str`, `str_sfx`, `site_addr_1`, `site_addr_2`, `site_addr_3`: Site address fields; `site_addr_2` is the city and `site_addr_3` the ZIP code.
- `mailto`: Owner name.
- `tot_mkt_val`, `tot_appr_val`, `assessed_val`: Valuation figures.
- `bld_ar`, `land_ar`: Building and land areas in square feet. `bld_ar` is the total of all the home's buildings.
- `state_class`: State property classification code (e.g. `A1` single family residential).

### `building_res.txt` (Residential Buildings)
- `acct`: Account number.
- `bld_num`: Building sequence number.
- `impr_tp`, `impr_mdl_cd`: Improvement type and model codes.
- `structure`, `structure_dscr`: Structure code and its description.
- `qa_cd`: Construction quality (`X`, `A`, `B`, `C`, `D`, `E`, `F`); `dscr` is its description (`Superior` to `Poor`).
- `date_erected`, `yr_remodel`, `eff`: Year built, remodel year, and effective year.
- `heat_ar`: Heated living area of this one building (sq ft).

### `fixtures.txt` (Room Counts, Story Height & Fixtures)
- `acct`, `bld_num`: Account and building number.
- `type`: Fixture code:
  - `RMB`: Bedrooms (units = room count).
  - `RMF`: Full Bathrooms (1.0 each).
  - `RMH`: Half Bathrooms (0.5 each).
  - `STY`: Story height (units = stories, e.g. `1.5`; `0` in a few rows means unknown).

### `structural_elem1.txt` (Physical Condition & Structural Elements)
- `acct`, `bld_num`: Account and building number.
- `type`: Element code, padded with spaces; `type_dscr` is its description. The importer reads one:
  - `PCR`: Physical Condition. `category_dscr` has it as a word: `Excellent`, `Very Good`, `Good`, `Average`, `Fair`, `Poor`, `Very Poor` or `Unsound`.
- `CDU` ("Cond / Desir / Util") uses similar words but mixes in desirability and utility, so it is not read.

### `extra_features_detail1.txt` & `extra_features_detail2.txt`
- `acct`: Account number.
- `dscr`: Human-readable description (`Gunite Pool`, `Frame Detached Garage`, etc.).
- `units`, `length`, `width`, `cond_cd`, `act_yr`, `asd_val`: Dimensions, quantity, condition, year built, and appraised value.

### `jur_value.txt`, `jur_exempt.txt` & `jur_tax_dist_exempt_value_rate.txt` (Jurisdictions)
- `appraised_val`, `taxable_val`: The value after any cap, and the value left after exemptions, per account and taxing unit. Where HCAD has not set the value, both read `Pending` or `Not Certified`, depending on the release.
- `pct_district`: The share of the property inside the taxing unit, as a fraction rounded to four decimals. `appraised_val` is that share of the whole property's value. A few units that cover the whole property read `0.0000`, and a property that crosses the county line has no unit at `1.0000`.
- `exempt_cat`, `exempt_val`: Each exemption's dollar amount. HCAD folds over-65 and disability amounts into `RES`.
- `prop`, `curr`: Proposed and adopted tax rates per $100 of value. `0.000000` means not adopted yet.
- `exempt_cd`, `exempt_rate`: A percentage exemption's rate for the unit, as a fraction (`0.200000` = 20%). `0.000000` means HCAD publishes no percentage for it. HCAD applies the rate to the homesite share of the capped value, so an itemised amount can be smaller than the rate times the whole value.

---

## 4. Definitions & Business Rules

- **Account Numbers:** 13-digit numeric string formatted as `XXXXXXXXXXXXX`. Stable unless a parcel is split or merged.
- **Living Area:** The pages and the similarity score both use `bld_ar`, because the value covers all the home's buildings. `heat_ar` of the first building stands in when `bld_ar` is empty or zero.
- **Land Use:** `1000` = Residential Vacant, `1001` = Residential Improved. Condominium land is valued proportionally (19% of total market value).
- **Quality Codes:** `X` (Superior) > `A` (Excellent) > `B` (Good) > `C` (Average) > `D` (Low) > `E` (Very Low) > `F` (Poor).
