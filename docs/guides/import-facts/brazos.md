# What each Brazos import does

Read from the code on 2026-12-31. [The overview](README.md) says how to use and update it.

## True of the whole county

- The property imports load neither tax rates nor assessment history. For a new year,
  import_brazos_tax_rates and import_brazos_assessment_history must be run too; the Brazos Celery schedule
  only checks BCAD for new sources and cleans up old files.
- Nothing refuses an older year: load_brazos_cad --year with an earlier year (2024 or later) makes that
  year the active snapshot at once if at most 1% of the searchable properties are lost. Rows of other
  years stay in the tables, but the site shows only the active snapshot's year.
- refresh_brazos_annual, load_brazos_cad and load_brazos_gis end normally (exit code 0) when their
  candidate awaits review, or is blocked because an outcome has no ready property. Read the message or
  Django admin to know whether data was published.
- While a candidate waits in Django admin, run no other Brazos command that changes data: both enrich
  commands with --apply, import_brazos_tax_rates when it adds or removes a rate, and
  import_brazos_assessment_history for the candidate's year, can make the candidate impossible to approve
  or apply. It must then be imported again.
- Every command here, also a dry run or a measurement, reserves the Brazos writer, so only one runs at a
  time. After a kill the next command can be refused with "Recovery required": try again first, and if it
  is refused again, recover the county writer in Django admin and run again.
- Each zip-based import works in its own copy under `.imports/<operation id>` of the download and extract
  folders. It starts from the last reusable import's copy plus files changed in the base folder. Which
  earlier import that is: [the overview](README.md#true-of-all-three). An enrich_brazos_coordinates run
  that was rejected only for its match rate counts too.
- import_brazos_assessment_history removes the extracted folder of each of its years from its own copy,
  unless --keep-extracted or --skip-extract is given. A later property import with --skip-extract can then
  find no files, because it starts from that copy; run it without --skip-extract.

## `refresh_brazos_annual`

- **Needs:** Nothing must be loaded first; it builds the whole snapshot from BCAD's certified export and
  parcel layer. It refuses if a required PACS file is missing or malformed, the export is older than 2024,
  or the parcel layer has an unusable PROP_ID, no usable coordinates or more than one shapefile.
- **Year:** --year; default is the newest year on BCAD's certified page (with --skip-download, the newest
  on disk). A year that is not on that page is refused before any download. The parcel layer must be of
  the same year. With --year, the layer that BCAD lists for that year is taken; without it, BCAD's newest.
  When that is of another year, or BCAD lists none or several for the year, the command fails after it has
  downloaded and checked the export.
- **Files:** Downloads both zips itself. A zip already on disk is reused, with a warning unless its size
  matches BCAD's; --force downloads again, --skip-download uses disk only (and then --force does nothing).
  It always extracts again from the zip unless --skip-extract is given; extracted files are then refused
  if they differ from the zip on disk, and used as they are if there is no zip. --dry-run still downloads
  and extracts, but loads nothing.
- **Replaces:** For the loaded year only: all rows of PropertyAccount, PropertyLand, PropertyImprovement,
  PropertyImprovementDetail, PropertyBuildingCharacteristic, PropertyExtraFeature, and the brazos rows of
  PropertyJurisdictionExemption. It makes a new active BrazosPropertySnapshot. Positions from
  enrich_brazos_address_points are carried over if the home is still residential, its address is unchanged
  and the new layer has no position for it; positions from enrich_brazos_coordinates are not carried.
  AssessmentHistory and TaxUnitRate are not touched.
- **Publishes:** Through a candidate, in one publication transaction. It publishes at once unless a
  supported outcome (search, comparables, reports, tax) has zero ready properties (blocked), or loses more
  than 1% of its ready properties or had none before (awaits review). A first import needs no review; one
  over a Partial snapshot normally does. A loss of tax readiness does not hold it when no property is
  tax-ready any more, as when the new year's rates are not loaded.
- **After a failure:** Published data is unchanged; the candidate of a failed load is blocked, and its
  files are not reused by the next import. Fix the cause and run again. For a candidate that awaits
  review, approve and apply it in Django admin; a blocked one cannot be approved.
- **Decided in:** counties/brazos/property_import.py: BrazosPropertyImport._checked_sources, _load,
  outcome_populations; cad_refresh.py: CadRefreshStage.prepare, _choose_export, _ingest_all, inspect_cad,
  _inspect_file; gis_refresh.py: GisRefreshStage.prepare, _find_shapefile, inspect_gis; portal.py: choose_archive,
  download_archive, extract_zip; source_validation.py: retain_sources; carried_positions.py:
  carry_positions; counties/common/import_coverage.py: compare_coverage; candidate_lifecycle.py: prepare,
  publish

## `load_brazos_cad`

- **Needs:** Nothing must be loaded first. It loads the certified export without parcel data and refuses
  the same bad or pre-2024 exports as refresh_brazos_annual.
- **Year:** --year; default is the newest year on BCAD's certified page (with --skip-download, the newest
  on disk). A year that is not on the page is refused before any download, and the message lists the
  offered years.
- **Files:** Downloads the certified zip itself; reuse, --force, --skip-download and --skip-extract work
  as in refresh_brazos_annual. --skip-ingest stops after download and extraction, and the next import
  starts from those files. --dry-run still downloads and extracts, except together with --skip-ingest.
- **Replaces:** The same tables and year as refresh_brazos_annual. For that year it removes every
  coordinate, state_class, living_area, year_built and class_code on PropertyAccount, including what both
  enrich commands wrote; nothing is carried over. AssessmentHistory and TaxUnitRate stay.
- **Publishes:** Through a candidate, in one publication transaction, as a Partial snapshot. Only search
  is judged: it awaits review when more than 1% of searchable properties are lost and blocked when none
  are left. The loss of all comparables and reports does not hold it, so it normally publishes at once.
- **After a failure:** Published data is unchanged after a failure; run again. After a success the site
  has no comparables, reports or tax estimates: run load_brazos_gis for the same year and approve its
  candidate. If BCAD has only an earlier layer, enrich_brazos_coordinates --apply restores coordinates but
  not living areas, so reports do not come back for the homes it places. Then run
  enrich_brazos_address_points --apply again.
- **Decided in:** counties/brazos/management/commands/load_brazos_cad.py: Command.handle;
  property_import.py: BrazosPropertyImport._load, outcome_populations (deliberately_absent_gis);
  candidate.py: BrazosCandidatePort.outcomes; cad_refresh.py: CadRefreshStage, inspect_cad, _inspect_file;
  readiness.py:
  BrazosActiveSnapshotReadiness._projection, report_reason; counties/common/import_coverage.py:
  compare_coverage

## `load_brazos_gis`

- **Needs:** The active BrazosPropertySnapshot must be Partial, that is, published by load_brazos_cad.
  Otherwise it refuses before any download, so it cannot refresh a completed snapshot.
- **Year:** --year must be the year of the active Partial snapshot, which is also the default (the help
  text says the latest PropertyAccount year). With --year, the layer that BCAD lists for that year is
  taken; without it, BCAD's newest, which is refused when it is of another year.
- **Files:** Downloads the parcel zip itself; reuse, --force, --skip-download and --skip-extract work as
  in refresh_brazos_annual. When BCAD lists no layer of the year, or several, use --skip-download with
  that year's zip on disk. A zip must hold exactly one shapefile, which BCAD's 2020 to 2024 zips do not.
  --dry-run still downloads and extracts.
- **Replaces:** For accounts of that year that are in the layer: state_class, living_area, year_built,
  class_code and situs_state, also with an empty value, and situs_address only where it is empty.
  Coordinates are replaced by the layer's; an address-point or geocoder position stays if the layer has no
  single usable position. Coordinates from an earlier year's layer are cleared where the new layer has
  none. Certified values are not changed.
- **Publishes:** Through a candidate, in one publication transaction, as a Completed snapshot. It normally
  awaits review, because the Partial snapshot has no ready comparables or reports to compare with; if
  every supported outcome has a baseline and loses at most 1%, it publishes at once.
- **After a failure:** The Partial snapshot stays published. Fix the cause and run again. For a candidate
  that awaits review, approve and apply it in Django admin; the command exits normally when its candidate
  awaits review.
- **Decided in:** counties/brazos/property_import.py: BrazosPropertyImport._recoverable_snapshot,
  _checked_sources; gis_refresh.py: GisRefreshStage.prepare, _find_shapefile, _load, _update_accounts,
  _clear_older_coordinates, inspect_gis; portal.py: gis_archive_link, choose_archive,
  select_offline_source_year; counties/common/import_coverage.py: compare_coverage

## `import_brazos_tax_rates`

- **Needs:** Nothing must be loaded. It refuses when the page cannot be fetched, has no table, no readable
  unit rows, or a rate out of range; single unreadable rows are skipped with a warning.
- **Year:** --year must equal the year in the heading of BCAD's page, and the default is that year. If
  BCAD still shows an earlier year, --year with the new year is refused, and without --year the command
  stores the earlier year again. --year alone decides only when the heading names no year.
- **Files:** There is no zip and no offline option: it fetches the page on every run, also with --dry-run.
  A real run keeps the page as evidence and never reads it back.
- **Replaces:** Inserts or updates TaxUnitRate rows (tax_unit_name, adopted_rate, source) for county
  brazos and that year, one per unit with a rate above 0. It deletes that year's row of a unit published
  only as 0. Units no longer on the page, other years and other counties stay.
- **Publishes:** Directly on the live rows, in one transaction. There is no candidate and no review.
- **After a failure:** The transaction rolls back and the stored rates are unchanged. Run it again. Do not
  run it while a Brazos candidate with parcel data waits: adding or removing a rate of the candidate's or
  the published year can change the recorded tax readiness, and the candidate can then no longer be
  approved or applied.
- **Decided in:** counties/brazos/management/commands/import_brazos_tax_rates.py: Command._handle;
  portal.py: adopted_rates_page, AdoptedRatesPage.read; readiness.py:
  BrazosActiveSnapshotReadiness.tax_input_gaps; counties/common/import_review.py: checked_binding,
  current_coverage

## `import_brazos_assessment_history`

- **Needs:** Nothing must be loaded first. It loads every account in a year's file, also those without a
  published home, so it can run before or after a property import. Do not run it while a
  candidate waits: new history of the candidate's year can make it impossible to approve or apply.
- **Year:** --start-year and --end-year; the default is 5 years (--years) ending with the newest year on
  BCAD's certified page. --skip-download requires --end-year. A year BCAD has not posted, or lists more
  than one export for, is skipped with a warning and recorded in BrazosHistoricalCoverage as unavailable,
  unless an earlier load of it is available; the other years go on. If the page itself cannot be read, the
  command fails without --end-year, and with it treats every requested year that way and ends normally.
- **Files:** Downloads each year's certified zip itself, the same file name as the CAD import. A zip on
  disk is reused unless --force is given; --skip-download uses disk only. It extracts again from the zip
  unless --skip-extract is given; extracted files that are not from the zip on disk are not loaded.
  It removes a year's extracted folder before it extracts the next year, also when the year was refused
  or the command fails. --keep-extracted keeps it unless the extraction failed, and --skip-extract
  removes nothing. --dry-run downloads no zip and checks only years already on disk.
- **Replaces:** For each good year, all AssessmentHistory rows of county brazos and that year. A year whose
  file was read and refused loses its rows; a year whose source could not be obtained keeps them. It also
  writes BrazosHistoricalCoverage. PropertyAccount is not changed.
- **Publishes:** Directly on the live rows, one transaction for each year. There is no candidate and no
  review.
- **After a failure:** Years already finished stay loaded, and the year in progress keeps its earlier
  rows. Run it again for the remaining years. A refused year does not make the command fail: it can end
  normally with 0 years loaded, so read the warnings, or year_outcomes in the evidence of the operation:
  loaded, not_offered, offered_several_times or failed.
- **Decided in:** counties/brazos/management/commands/import_brazos_assessment_history.py:
  Command._handle, _list_archives, _unpacked; history_year.py: examine, settle, _store,
  _refuse, ACQUISITION_FAILURE_CATEGORIES; portal.py: download_archive, extract_zip

## `enrich_brazos_address_points`

- **Needs:** A published snapshot of --year; otherwise it refuses. --apply also needs at least one
  property of that year with a parcel_layer position, and --minimum-match-rate. Without --apply it only
  measures; --check-accuracy instead compares the address points with BCAD's parcels.
- **Year:** --year is required and must be the year of the published snapshot. The sources have no posted
  year to wait for: it uses the state's current address points and the current US Census geocoder.
- **Files:** It reads the address points on every run, and asks the geocoder about the homes they do not
  place (never with --check-accuracy or --skip-geocoder, and then no address is sent). It keeps no file,
  so there is no download or skip option. It stops if a service it asks does not answer in full.
- **Replaces:** Only homes of that year that own a residential improvement and have no coordinates:
  latitude, longitude, coordinate_source and coordinate_source_year, and living_area where it is empty
  (taken from the loaded certified export). It never replaces an existing position. It adds an
  AddressPointEnrichmentAudit row.
- **Publishes:** Directly on the live PropertyAccount rows, in one transaction, only when the match rate
  reaches --minimum-match-rate. There is no candidate.
- **After a failure:** Nothing is written to a property before the last transaction, so a failure or kill
  leaves every property unchanged. Run it again. Do not use --apply while a Brazos candidate waits: that
  candidate can then no longer be applied.
- **Decided in:** counties/brazos/address_point_enrichment.py: BrazosAddressPointEnrichment.apply,
  check_accuracy, _measure, _published_snapshot, _require_parcel_layer, _eligible_accounts, _rejection,
  _place; address_points.py: read_address_points; census_geocoder.py: geocode;
  counties/common/import_review.py: checked_binding

## `enrich_brazos_coordinates`

- **Needs:** --apply needs the active snapshot to be Partial and of --year, and --minimum-match-rate;
  otherwise it rejects. Without --apply it only measures. --apply is also rejected when the layer repeats
  a PROP_ID. A zip with more than one shapefile, such as BCAD's 2020 to 2024 zips, is refused even when
  only measuring.
- **Year:** --year is the property year to fill, and is required. --source-year names the parcel layer;
  the default is BCAD's newest (with --skip-download, --year's own layer if it is on disk, which is then
  refused, else the newest on disk). The layer must be of an earlier year than --year, and a --source-year
  other than BCAD's newest is refused unless that layer is on disk and --skip-download is given.
- **Files:** Downloads the parcel zip itself, also when only measuring. A zip on disk is reused unless
  --force is given; --force with --skip-download is refused. It extracts again from the zip unless
  --skip-extract is given; extracted files that are not from the zip on disk are refused, and used as they
  are if there is no zip. A successful --apply removes the extracted layer unless --keep-extracted or
  --skip-extract is given.
- **Replaces:** latitude, longitude, coordinate_source and coordinate_source_year of every account of
  --year that has a usable position in the layer, including positions from enrich_brazos_address_points.
  It fills no living_area, year_built, state_class or class_code, and the snapshot stays Partial. It adds
  a CoordinateEnrichmentAudit row.
- **Publishes:** Directly on the live PropertyAccount rows, in one transaction, only when the match rate
  reaches --minimum-match-rate. There is no candidate.
- **After a failure:** A rejection or failure before the commit changes no property; run it again. If only
  the later removal of extracted files fails, the coordinates are already applied and the command prints a
  warning. --apply also makes a waiting Brazos candidate impossible to apply.
- **Decided in:** counties/brazos/coordinate_enrichment.py: BrazosCoordinateEnrichment._prepare_source,
  _rejection_violations, _apply_measured_population, _finalize_cleanup, _validate_request; gis_refresh.py:
  GisRefreshStage.prepare, _find_shapefile; portal.py: download_archive, select_offline_source_year;
  counties/common/import_review.py: checked_binding
