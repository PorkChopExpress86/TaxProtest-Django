# What each Harris import does

Read from the code on 2026-12-31. [The overview](README.md) says how to use and update it.

## True of the whole county

- Only property, building and parcel imports through run_harris_import use a candidate. load_gis_data,
  import_hcad_jur_exempt and import_assessment_history change the live rows at once: the first two each in
  one transaction, the history in one for each year. The cleanup command reconcile_property_data --apply
  also changes them at once, in one transaction: it deletes live properties that are not residential or not
  ready.
- The default year differs: imports with property values use ETL_DATA_YEAR, then the current year;
  building-only and gis-only use the published source year first; load_gis_data always uses the current
  calendar year; import_hcad_jur_exempt requires --tax-year.
- When HCAD has not posted a year, the candidate imports download the CAMA zip of the year before and then
  fail validation; they never load it as the year asked for. Only import_assessment_history can skip a
  missing year: the last one of a longer range, or any with --skip-years-not-offered.
- With --skip-download or --skip-extract, only the property file's rows prove their year. Building or
  parcel files with no recorded download year are taken as the year asked for, with only a warning.
- No candidate import loads tax rates, exemptions or history. Publishing property values of a new year
  makes the tax section unavailable until import_hcad_jur_exempt has run for that year, and that loss
  never holds the candidate.
- Imports other than import_hcad_jur_exempt download and extract into their own copy, `.imports/<operation
  id>` below the source folder, not into the base folder. A later import starts from the last usable copy,
  unless the base file changed since. Which earlier import that is: [the
  overview](README.md#true-of-all-three).
- A direct change to the live data can make a waiting candidate unpublishable: load_gis_data changes the
  published rows it was compared with, and import_hcad_jur_exempt can change its tax coverage. Prepare a
  new candidate then.
- A candidate that awaits review or is blocked of a complete load ends the command with exit code 0, so a
  script must read the output or Django admin to know whether data was published.
- A killed import (not Ctrl-C) leaves the county writer reserved, and every other Harris import is refused
  with 'Recovery required' until an operator recovers it in Django admin.

## `import_all_data`

- **Needs:** A full run needs nothing loaded; with --skip-property it needs published PropertyRecord rows
  and fails without them. It refuses --skip-gis when property and buildings are both loaded, and refuses
  when all stages are skipped; loading property values with --skip-building ends blocked, because no home
  is ready.
- **Year:** It has no year option: with property values it takes ETL_DATA_YEAR, then the current calendar
  year; with --skip-property the published source year comes first. If HCAD answers 404 for a CAMA zip,
  the download falls back to the year before, but validation then fails the import and publishes nothing;
  name the earlier year with ETL_DATA_YEAR (with --skip-property it is ignored once a source year is
  published). Parcels_{year}_Oct.zip falls back to the yearless Parcels.zip, which is accepted with its
  year unconfirmed.
- **Files:** It downloads Real_acct_owner.zip, Real_building_land.zip and Parcels.zip, and keeps a local
  zip whose size and Last-Modified match HCAD's. --skip-download uses the zips on disk and fails if one is
  missing (unless --skip-extract is given too); --force-download, or ETL_FORCE_DOWNLOAD=1 in the
  environment, downloads every file again. The zip wins: an extracted folder is reused only if it was made
  from that same zip, unless --skip-extract is given, and then files that differ from a zip on disk fail
  validation.
- **Replaces:** A full run replaces all rows of PropertyRecord, BuildingDetail and ExtraFeature, whatever
  their year, so coordinates written by load_gis_data are replaced by those of this run's parcels, and a
  home missing from them has none. With --skip-property the property rows stay: only buildings, extra
  features and readiness, and the coordinates of homes in the layer, change, according to the stages left
  in. TaxUnitRate, PropertyJurisdictionExemption and AssessmentHistory are not touched, but the tax
  section needs rates and exemptions of the new source year.
- **Publishes:** Through a candidate, published at once in one transaction when the load is complete, the
  completeness check passes (--skip-contract-validation skips it) and coverage has no hard failure and no
  review reason. It awaits review when more than 1% of the homes ready for search, comparables or reports
  (or for tax, if the candidate still supports tax) are lost, or a supported outcome had no ready homes
  before; a first import needs no review. It is blocked when a supported outcome has zero ready homes. A
  candidate that awaits review or is blocked of a complete load still exits with code 0, so read the
  output.
- **After a failure:** Published data stays as it was. A failed or Ctrl-C-interrupted load leaves a
  blocked candidate, and the files that run downloaded are not reused; fix the cause and run again. A
  killed run leaves its candidate 'preparing' and the county writer reserved: recover the writer in Django
  admin, and the next import then blocks that candidate. If only the publication step failed, the prepared
  candidate remains and can be applied in admin.
- **Decided in:** needs and options: counties/harris/management/commands/import_all_data.py
  Command.handle; needs of --skip-property: etl_pipeline/source_pipeline.py
  HarrisSourcePipeline.get_account_to_property_map, etl_pipeline/completeness.py
  check_harris_completeness; year: etl_pipeline/orchestrator.py resolve_data_year, source_catalog.py
  HcadSourceCatalog.candidate_urls, etl_pipeline/source_validation.py validate_harris_sources; files:
  etl_pipeline/download.py DownloadManager._cached_result_if_unchanged, etl_pipeline/config.py
  ETLConfig.from_env, etl_pipeline/extract.py ExtractManager.extract_archive; replaces:
  etl_pipeline/persistence.py _copy_rows, etl_pipeline/gis_loader.py load_gis_parcels,
  counties/common/candidate_staging.py cutover_staged_tables; publishes:
  counties/common/candidate_lifecycle.py prepare and publish, counties/common/import_coverage.py
  compare_coverage, etl_pipeline/completeness.py check_harris_completeness,
  counties/common/import_disposition.py import_disposition; failure:
  counties/common/candidate_transitions.py end_preparation, counties/common/import_audit.py
  audited_operation and _reconcile_dead_operations, counties/common/import_writers.py recover_writer

## `etl_pipeline`

Run is the only subcommand that loads data.

- **Needs:** --scope full (default) needs nothing loaded. building-only and gis-only need published
  PropertyRecord rows and fail without them (no loadable rows, or an empty property table); property-only
  normally ends blocked, because replacing the properties leaves no buildings.
- **Year:** run --year; default for full and property-only is ETL_DATA_YEAR, then the current year, and
  for building-only and gis-only the published source year comes first. If the CAMA zip of that year is
  not posted, the year before is downloaded and validation fails the import; run again with --year for the
  earlier year. Parcels fall back to the yearless Parcels.zip, which is accepted as unconfirmed.
- **Files:** run downloads the zips of its scope (also with --dry-run) and keeps unchanged ones;
  --skip-download uses the zips on disk, and --force-download, or ETL_FORCE_DOWNLOAD=1 in the environment,
  downloads every file again. The zip wins over an extracted folder unless --skip-extract is given. The
  download and extract subcommands only fill the base folders; plain download leaves out optional sources
  such as Real_jur_exempt.zip (use --source or --all), and accepts the year before's file with only a
  warning, unless --exact-year is given with --source: it then fails when HCAD has no file of that year,
  and removes the zip and extracted folder of that source from the disk.
- **Replaces:** full replaces all PropertyRecord, BuildingDetail and ExtraFeature rows. building-only
  replaces all buildings and extra features and recomputes is_data_ready, and keeps properties and
  coordinates. gis-only overwrites latitude, longitude and non-blank parcel_id of residential homes found
  in the layer, leaves the others as they were, and recomputes is_data_ready too. Rates, exemptions and
  history are not touched.
- **Publishes:** Through a candidate, published at once in one transaction when it qualifies, by the same
  completeness and coverage rules as import_all_data. --prepare-only always stops at the candidate;
  --dry-run and --skip-load prepare none; an incomplete load under --allow-partial is blocked. A candidate
  that awaits review or is blocked of a complete load, or a partial one under --allow-partial, exits with
  code 0.
- **After a failure:** Published data stays as it was and a failed load leaves a blocked candidate, which
  cannot be applied. Fix the cause and run again; after a kill the candidate stays 'preparing' and the
  county writer reserved, so recover the writer in Django admin when the next run says 'Recovery
  required'. If only the publication step failed, the prepared candidate can be applied in admin.
- **Decided in:** subcommands and options: counties/harris/management/commands/etl_pipeline.py
  Command.handle_run, handle_download, handle_extract; scope: etl_pipeline/import_plan.py
  HarrisImportPlan; needs: etl_pipeline/persistence.py UnsafeReplacementError,
  etl_pipeline/completeness.py check_harris_completeness; year: etl_pipeline/orchestrator.py
  resolve_data_year, _HarrisImportExecution._earlier_year_advice, etl_pipeline/source_validation.py
  validate_harris_sources; files: etl_pipeline/download.py DownloadManager, etl_pipeline/extract.py
  ExtractManager.extract_archive; replaces: etl_pipeline/source_pipeline.py
  HarrisSourcePipeline.process_tabular_source, etl_pipeline/persistence.py _copy_rows,
  etl_pipeline/gis_loader.py load_gis_parcels, etl_pipeline/readiness.py refresh_property_readiness;
  publishes and failure: counties/common/candidate_lifecycle.py prepare and publish,
  counties/common/import_coverage.py compare_coverage, counties/common/import_audit.py
  _reconcile_dead_operations

## `run_first_load`

- **Needs:** Nothing. It loads whatever Harris still lacks, and does nothing once the first load is
  finished. What is there is read from the database: homes when one is ready for search; map data when
  enough homes have coordinates, value and living area for a protest report; exemptions and an adopted tax
  rate of the published year; and a history row for each of the five years up to it, unless the import that
  stored the year's rows lost its hearing file (years_with_lost_hearing_file). While something is missing,
  the command stops, and removes nothing, in three cases: a step of an earlier run was cut off; the first
  load has not begun yet and there is no published home but there are other rows, or a candidate that is not
  published, rejected or superseded; or an import stopped without giving the county writer back. Nothing
  starts the command by itself yet (#690).
- **Year:** The homes import takes ETL_DATA_YEAR, then the current calendar year. Everything else takes the
  published year, map data loaded alone included. When that year is not known, the command stops and says to
  run import_all_data.
- **Files:** It downloads every file, also one that is unchanged on the disk.
- **Replaces:** It runs only the imports of the missing parts, and each replaces what it always replaces: a
  full property import when no home is ready, a gis-only import when only map data is missing,
  import_hcad_jur_exempt when exemptions or rates are missing, which loads both of that year again, and
  import_assessment_history for the missing years.
- **Publishes:** As each of those imports does. An import that is held for review does not count as loaded,
  and ends the command with an error. Approve and apply its candidate in Django admin, then start the
  command again: a new start without that prepares another candidate. Rates that the command loads can make
  a candidate that already waits unpublishable, as [above](#true-of-the-whole-county).
- **After a failure:** It names what is missing and exits with 1; the next start tries only that. A failed
  step ends the run. A history year whose hearing file could not be downloaded or read loads without
  hearing values and stays missing. The next start loads it again, and its rows stay until the file can be
  read. When HCAD has withdrawn a damaged hearing file, load the year's certified values with
  `import_assessment_history --start-year <year> --end-year <year> --download-root <new empty folder>`. A
  history year that HCAD does not have, and rates that are not adopted or whose file HCAD does not have,
  are stored as not offered and do not keep the first load open. Exemptions whose file HCAD does not have
  are missing, and the history is loaded all the same. A second start at the same time waits for the first,
  and an import of Harris that runs is waited for. After a kill during a step, the next start stores the
  first load as finished if everything is there, and otherwise stops. After a kill at any other moment it
  goes on with what is missing.
- **After a cut-off step:** When the next command is refused with 'Recovery required', recover the county
  writer in Django admin. Then load by hand the parts that the message names as missing, in this order. For
  homes, or when their tax year is not known: `import_all_data`. For map data alone: `import_all_data
  --skip-property --skip-building`, which takes the published year. When the candidate awaits review,
  approve and apply it. For exemptions or rates of the published year: `etl_pipeline download --source
  "Real Jur Exempt" --year <year> --exact-year`, then `import_hcad_jur_exempt --tax-year <year>`. For
  history: `import_assessment_history --start-year <first> --end-year <last> --skip-years-not-offered`, for
  the missing years among the five that end with the published one. Without that option, a year that HCAD
  does not have stays missing. When HCAD has none of the years asked for, that command ends with an error,
  and they count as not offered all the same. Once nothing is missing, `run_first_load` stores the first
  load as finished.
- **Decided in:** counties/common/first_load.py run_first_loads, _CountyRun and _judged;
  counties/harris/first_load.py _parts, _hearings_lost, _load_homes, _load_rates and _load_history; state:
  counties/common/models.py FirstLoad; which counties: taxprotest/settings.py FIRST_LOAD_COUNTIES

## `check_and_import_data`

- **Needs:** Nothing. It imports only when PropertyRecord or BuildingDetail is empty, or fewer than 10% of
  the properties have coordinates; otherwise it prints the counts and does nothing. It also does nothing
  while a Harris candidate is preparing, prepared, awaiting_review or approved, even one that is out of
  date and cannot be published (it then says to run import_all_data); a blocked candidate does not stop
  it.
- **Year:** It has no year option and does not check the year of the data. The import it starts takes
  ETL_DATA_YEAR, then the current calendar year, and fails if HCAD has posted only the year before, or if
  the extracted property file on disk is of another year.
- **Files:** If the extracted folders Real_acct_owner, Real_building_land and Parcels all exist in
  HCAD_EXTRACT_DIR, it runs import_all_data with --skip-download and --skip-extract, so extracted files
  are read and nothing is downloaded. It checks only that the folders exist, not their contents or year;
  if one is missing, it runs the import with downloads, which keeps unchanged zips.
- **Replaces:** Nothing when the data is present. Otherwise the same as a full import_all_data: all
  PropertyRecord, BuildingDetail and ExtraFeature rows, coordinates included.
- **Publishes:** Through the candidate of import_all_data, by the same rule. A candidate that awaits
  review or is blocked of a complete load counts as success (exit code 0), and so does not importing
  because a candidate waits.
- **After a failure:** It prints 'Automatic import failed' and exits 1, and published data stays as it
  was. When the web container starts, scripts/entrypoint.sh only warns and starts the site anyway; the
  check runs again at the next web start, or an operator runs import_all_data. After a kill, no start can
  import until the county writer is recovered in Django admin.
- **Decided in:** counties/harris/management/commands/check_and_import_data.py Command.handle,
  _LOCAL_SOURCES, _NEXT_STEP_FOR_PENDING and _operation_to_recover; out of date:
  counties/common/candidate_ports.py out_of_date; year: etl_pipeline/orchestrator.py resolve_data_year,
  etl_pipeline/source_validation.py validate_harris_sources; container start: scripts/entrypoint.sh
  warn_import_failed; publication: counties/common/candidate_lifecycle.py prepare; kill:
  counties/common/import_writers.py ensure_writer_free, counties/common/import_audit.py
  reconcile_dead_operations

## `import_building_data`

- **Needs:** Published residential PropertyRecord rows: buildings of any other account are skipped. With
  no property rows it fails, because no building row can be loaded.
- **Year:** It has no year option: it takes the published source year, then ETL_DATA_YEAR, then the
  current year. If the zip of that year is gone from HCAD, the year before is downloaded and validation
  fails the import.
- **Files:** It downloads Real_building_land.zip, and Parcels.zip with --with-gis, and keeps unchanged
  zips. --skip-download skips extraction too, so it reads the extracted folder on disk, and files that
  differ from a zip on disk fail validation; only ETL_FORCE_DOWNLOAD=1 forces a download.
- **Replaces:** All BuildingDetail and ExtraFeature rows, and is_data_ready where it changes (not with
  --no-refresh-readiness, which is refused without --skip-contract-validation). Property values and
  coordinates stay; with --with-gis, latitude, longitude and non-blank parcel_id of the homes in the layer
  are overwritten. Rates, exemptions and history are not touched.
- **Publishes:** Through a candidate, published at once in one transaction when it qualifies, otherwise
  awaiting review or blocked with exit code 0, by the same rules as import_all_data. It has no
  --prepare-only; use etl_pipeline run --prepare-only --scope building-only. --async only queues the same
  import in Celery, so its success message says nothing about the result.
- **After a failure:** Published data stays as it was, a blocked candidate remains and the command raises
  an error (with --async, only the Celery task fails). Fix the cause and run again; after a kill, recover
  the county writer in Django admin first. If only the publication step failed, the prepared candidate can
  be applied in admin.
- **Decided in:** counties/harris/management/commands/import_building_data.py Command.handle; run:
  counties/harris/tasks_new.py _run_authoritative_import and run_etl_pipeline; year:
  etl_pipeline/orchestrator.py resolve_data_year; needs and replaces: etl_pipeline/source_pipeline.py
  HarrisSourcePipeline.get_account_to_property_map, etl_pipeline/persistence.py _copy_rows and
  UnsafeReplacementError, etl_pipeline/gis_loader.py load_gis_parcels, etl_pipeline/readiness.py
  refresh_property_readiness; publishes and failure: counties/common/candidate_lifecycle.py prepare and
  publish

## `load_gis_data`

- **Needs:** Published PropertyRecord rows; without them it updates 0 rows and still reports success.
  Without a shapefile or geodatabase in the source it prints an error and records a warning, changes
  nothing, and does not exit with an error; a failed download or an unreadable zip does.
- **Year:** It has no year option and always asks for the current calendar year, not the published or
  ETL_DATA_YEAR one. If Parcels_{year}_Oct.zip is not posted, it loads the yearless Parcels.zip and
  records source_year_unconfirmed, as it does for every --skip-download run.
- **Files:** It downloads by itself (--url names another address) and keeps an unchanged zip;
  ETL_FORCE_DOWNLOAD=1 forces a download. --skip-download uses Parcels.zip on disk, or one that an earlier
  import kept, before any extracted folder; the folder is read only when there is no such zip.
- **Replaces:** Overwrites latitude, longitude and non-blank parcel_id of residential PropertyRecord rows
  whose account is in the layer, and recomputes is_data_ready unless --no-refresh-readiness. Homes missing
  from the layer keep their old coordinates; nothing is deleted, and buildings, rates, exemptions and
  history are not touched.
- **Publishes:** Directly on the live rows, in one transaction, with no candidate, coverage check or
  completeness check.
- **After a failure:** The transaction rolls back, so the stored coordinates stay. Fix the zip or the
  cause and run again; after a kill, recover the county writer in Django admin first.
- **Decided in:** counties/harris/management/commands/load_gis_data.py Command._handle and _extract_only;
  year and address: source_catalog.py HcadSourceCatalog.candidate_urls; replaces:
  etl_pipeline/gis_loader.py load_gis_parcels and select_preferred_gis_shapefile,
  etl_pipeline/readiness.py refresh_property_readiness; transaction: load_gis_data.py Command.handle,
  counties/common/import_writers.py fenced_write

## `import_hcad_jur_exempt`

- **Needs:** Real_jur_exempt.zip in HCAD_DOWNLOAD_DIR, or else the extracted Real_jur_exempt folder; it
  refuses when neither exists or a required `jur_*.txt` file is missing (without jur_exemption_dscr.txt it
  only warns and leaves descriptions blank). It also refuses when there are no PropertyRecord rows, unless
  --all-accounts is given, and otherwise loads exemptions only for accounts in PropertyRecord.
- **Year:** --tax-year is required and has no default. The files carry no year and nothing checks them, so
  a zip of another year is stored under the year given. etl_pipeline download --source "Real Jur Exempt"
  --year falls back to the year before with only a warning, so add --exact-year, which refuses that and
  removes the local zip and folder when HCAD has no file of that year.
- **Files:** It never downloads. It extracts the zip into a scratch folder on each run, and reads the
  extracted folder only when there is no zip; --path names another folder and overrides both.
- **Replaces:** Deletes and reloads all Harris rows of that tax year in TaxUnitRate and
  PropertyJurisdictionExemption, including rows an earlier --all-accounts run stored. It stores the
  adopted rate, or with --rate-column prop the proposed one; a unit whose chosen rate is 0 or blank ends
  with no rate row, even if it had one. Other years, other counties, properties, coordinates and history
  are not touched.
- **Publishes:** Directly on the live rows, rates and exemptions in one transaction, with no candidate. It
  refuses to load when the files bring no (account, unit) pairs or fewer than half of the stored ones, and
  rolls back if the result does not reproduce HCAD's taxable values; the number of rates has no such
  guard. --dry-run writes no rows.
- **After a failure:** Everything rolls back, so the old rates and exemptions of that year stay. Replace
  the bad zip or name the right year, and run again; a kill can leave the scratch folder
  `HCAD_EXTRACT_DIR/.imports/<operation id>`, which no source cleanup removes, and a county writer to
  recover in Django admin.
- **Decided in:** counties/harris/management/commands/import_hcad_jur_exempt.py: needs and files
  Command._resolve_dir, _working_extract, _load_descriptions and _account_filter; year
  Command.add_arguments; rates Command._load_rates; exemptions, delete and transaction Command._handle;
  checks Command._verify_applied and counties/harris/replacement_guard.py check_replacement; cleanup
  Command._remove_scratch

## `import_assessment_history`

- **Needs:** No loaded rows are needed, and it loads every account in the real-account file and any that
  only the hearing file has, not only those in PropertyRecord. The real-account file of each year is
  required; without a hearing file (404) the year loads with its certified values and a note.
- **Year:** --start-year and --end-year, by default the current year minus 4 through the current year; it
  asks only for each year's own file and never falls back. If the last year of a longer range is not
  posted, it is skipped with a warning and its stored rows stay; a 404 for any other year, or for a
  single-year run, fails that year. With --skip-years-not-offered every year that is not posted is
  skipped in that way and stored in the operation as years_not_offered, and the command still fails when
  HCAD has none of the years. A year whose real-account file cannot be extracted, or cannot be downloaded
  for any reason but a 404, fails. Rows that name another year are skipped, and a real-account file with
  only such rows fails its year.
- **Files:** It downloads Real_acct_owner.zip and Hearing_files.zip per year under
  HCAD_DOWNLOAD_DIR/assessment_history (--download-root), not the zips that the property import uses, and
  keeps unchanged ones. --skip-download uses the zips on disk; --force-download, or ETL_FORCE_DOWNLOAD=1
  in the environment, downloads every file again. The zip wins over extracted files; --skip-extract reads
  the extracted files, but fails a year whose files differ from the zip beside them. Each year's extracted
  files are deleted before the next year's are extracted, also when the year was skipped or failed, unless
  --keep-extracted or --skip-extract is given. With --keep-extracted, those of an archive that could not
  be extracted still go.
- **Replaces:** Deletes and reloads all Harris AssessmentHistory rows of each year it loads. A year with
  stored rows whose hearing file is lost to a failed download or a bad zip is skipped and keeps its rows;
  with no stored rows it loads without hearing values, and the operation's evidence lists it in
  years_with_lost_hearing_file. Other years, other counties, properties, rates and exemptions are not
  touched.
- **Publishes:** Directly on the live rows, one transaction for each year, with no candidate. It
  refuses a year that brings no rows or fewer than half of the stored ones. Afterwards, if the published
  source year was among the loaded years, it only warns when more than 1% of the searchable homes do not
  match the published property values.
- **After a failure:** A failed year keeps its old rows and the other years are loaded. The command then
  ends with an error that names every failed year, and its operation is failed, with the loaded years in
  rows_by_tax_year. A row that cannot be stored, such as an account listed twice or a value that is too
  large, fails only its year. Any other database error, a disk error while rows are loaded, a lost county
  writer or Ctrl-C ends the command at once: the years before are complete, that year and the later ones as
  they were. Fix the cause and run again for the years that failed. A year that is not posted fails again,
  unless an import of a range that has posted years skips it with --skip-years-not-offered. A failed run's
  downloads are not reused, and after a kill the county writer needs recovery in Django admin.
- **Decided in:** counties/harris/management/commands/import_assessment_history.py Command.add_arguments,
  _handle, _load_year, _prepare_year_data and _require_file_from_archive; what fails only its year: there
  too, YEAR_FAILURES; exact year: etl_pipeline/download.py DownloadManager (exact_year); replaces, row
  years and transaction: counties/harris/assessment_history.py AssessmentHistoryImporter.replace_year and
  import_year; guard: counties/harris/replacement_guard.py check_replacement; warning:
  counties/harris/history_check.py check_imported_history
