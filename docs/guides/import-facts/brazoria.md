# What each Brazoria import does

Read from the code on 2026-12-31. [The overview](README.md) says how to use and update it.

## True of the whole county

- The site reads the tax_year of the one active BrazoriaPropertySnapshot, not the newest year in
  PropertyAccount. Loading an older year with --year makes that older year the live one.
- load_brazoria_cad normally publishes at once and removes coordinates and state codes from the live year,
  while the load_brazoria_gis run that restores them normally awaits review. Use refresh_brazoria_annual
  for a normal yearly load.
- A property import whose candidate awaits review, or is blocked because a supported outcome has zero
  ready homes, still exits normally and leaves published data unchanged, so read its output. A source that
  is missing or fails a check ends the command with an error. A candidate that awaits review cannot be
  applied if the published property data changes first, or if a rates or history import changes which
  homes are ready for tax or the recorded reason why one is not.
- "On disk" for the property and history commands means the Brazoria downloads and extracted folders
  together with the copy kept by the last import that may be reused; a file that changed in the base
  folder since then wins. Which earlier import that is: [the overview](README.md#true-of-all-three). If
  someone changed files in the kept copy, the next import normally stops with "Retained source files
  changed or are unavailable".
- No schedule loads Brazoria data. The weekly task check_brazoria_sources only warns when BCAD offers
  other files; a monthly task cleans up old import sources.
- The property imports never write TaxUnitRate or AssessmentHistory, so a new tax year needs
  import_brazoria_tax_rates and import_brazoria_assessment_history run for that year. Without the rates,
  the new year publishes without tax estimates. Rates are per tax_year and stored as fractions.
- --dry-run differs by command: the three property commands still download and extract (load_brazoria_cad
  does not with --skip-ingest), the rates command still downloads, and the history command reads BCAD's
  list but downloads no zip and checks only zips already on disk.
- Only one Brazoria import runs at a time: while another holds the county writer, a command stops with
  "Active writer" and changes nothing.

## `refresh_brazoria_annual`

- **Needs:** No earlier import is needed. It needs both BCAD's full certified roll and its current parcel
  layer, and refuses the whole import if either is missing or fails its checks. Rates and history are not
  required, but without rates of the same year it still publishes and the site then has no tax estimates.
- **Year:** --year; the default is the newest year with a full certified roll on BCAD's portal (with
  --skip-download, the newest year on disk). For a year not posted it stops with "BCAD portal has no full
  certified roll for YEAR" and changes nothing; it also refuses a year for which BCAD lists more than one
  full roll. The parcel layer has no tax year; whatever BCAD offers now is used. Rolls in the layout from
  before the 2024 export are refused.
- **Files:** Downloads by itself, and needs BCAD's portal even when the zips are on disk, unless
  --skip-download is given. A roll zip on disk is reused, with a warning if BCAD now offers another file;
  --force downloads both again. A parcel zip on disk is replaced without --force when it is not known to
  be BCAD's current file. A zip is always extracted again, replacing the extracted folder; only
  --skip-extract reads an existing folder, and its files must match the zip if one is present. --dry-run
  still downloads and extracts, but writes no property rows.
- **Replaces:** All rows of the target tax_year in PropertyAccount, PropertyLand, PropertyImprovement,
  PropertyImprovementDetail, PropertyBuildingCharacteristic and PropertyExtraFeature, and the
  county="brazoria" rows of that year in PropertyJurisdictionExemption. Coordinates, situs_state and
  state_class of that year are lost with the accounts and filled again from the parcel layer. It adds a
  new active BrazoriaPropertySnapshot (Completed) and deactivates the old one. Other years,
  AssessmentHistory, BrazoriaHistoricalCoverage and TaxUnitRate are untouched.
- **Publishes:** Through a candidate, cut over in one transaction. It publishes at once unless coverage
  needs review: an outcome (search, comparable, report, tax) loses more than 1% of its ready homes, or a
  supported outcome had none before. The first import needs no review. A loss of tax is only recorded and
  needs no review when the candidate has no home ready for tax. After load_brazoria_cad it normally awaits
  review, because comparables had no ready homes. A supported outcome with zero ready homes blocks the
  candidate.
- **After a failure:** Published data is unchanged and any candidate is blocked; a blocked one cannot be
  approved. Fix the cause and run it again; downloads of a failed import are normally not reused. After a
  hard kill the next import is refused with "Recovery required": recover the county writer on that
  operation in Django admin, then run again. A candidate that awaits review is approved and then applied
  in Django admin.
- **Decided in:** counties/brazoria/property_import.py: BrazoriaPropertyImport._run_annual, _preview,
  _publish, outcome_populations; counties/brazoria/cad_refresh.py: CadRefreshStage.prepare,
  _load_entity_info, inspect_cad; counties/common/copy_text.py: replace_year, replace_year_with_text;
  counties/brazoria/parcel_layer.py: ParcelLayerStage.prepare, _load;
  counties/brazoria/portal.py: select_certified_roll, select_offline_source_year, fetch_pcloud_file,
  extract_zip; counties/brazoria/source_validation.py: retain_sources;
  counties/common/import_source_selection.py: working_source_root; counties/common/import_coverage.py:
  compare_coverage; counties/common/candidate_lifecycle.py: prepare, publish;
  counties/common/import_writers.py: county_writer, recover_writer

## `load_brazoria_cad`

- **Needs:** No earlier import is needed. It needs only the certified roll, with all six required
  `APPRAISAL_*.TXT` files, and refuses if one is missing or fails a check. It never loads the parcel
  layer.
- **Year:** --year; the default is the newest year with a full certified roll on BCAD's portal (with
  --skip-download, the newest year on disk). A year not posted, or with more than one full roll, is
  refused and nothing changes. Rolls in the layout from before the 2024 export are refused.
- **Files:** Downloads by itself. A zip on disk is reused, with a warning if BCAD now offers another file;
  --force downloads again and --skip-download uses the zip on disk. The zip is always extracted again;
  only --skip-extract reads an existing extracted folder. --skip-ingest downloads and extracts without
  checking or loading the files. --dry-run still downloads and extracts, except together with
  --skip-ingest, when it does neither.
- **Replaces:** The same tables and tax_year as refresh_brazoria_annual, including the county="brazoria"
  PropertyJurisdictionExemption rows of that year. Coordinates, coordinate_source, situs_state and
  state_class of that year are erased and not refilled, so comparables, reports and tax estimates stop
  working. It adds a new active BrazoriaPropertySnapshot marked Partial and deactivates the old one. Other
  years, AssessmentHistory and TaxUnitRate are untouched.
- **Publishes:** Through a candidate, cut over in one transaction. The loss of comparables, reports and
  tax is deliberate and only recorded, so it normally publishes at once. It awaits review when search
  loses more than 1% of its ready homes.
- **After a failure:** Published data is unchanged and any candidate is blocked; fix the cause and run it
  again. After a hard kill, recover the county writer in Django admin first. After a success, run
  load_brazoria_gis --year YEAR (or refresh_brazoria_annual), then approve and apply its candidate in
  Django admin.
- **Decided in:** counties/brazoria/management/commands/load_brazoria_cad.py: Command.handle;
  counties/brazoria/property_import.py: BrazoriaPropertyImport._run_cad_recovery, _preview, _publish,
  outcome_populations; counties/brazoria/cad_refresh.py: CadRefreshStage.prepare,
  _load_entity_info, inspect_cad; counties/common/copy_text.py: replace_year, replace_year_with_text;
  counties/brazoria/portal.py: select_certified_roll,
  select_offline_source_year, fetch_pcloud_file, extract_zip; counties/brazoria/candidate.py:
  BrazoriaCandidatePort.outcomes; counties/common/import_coverage.py: compare_coverage;
  counties/common/candidate_lifecycle.py: prepare, publish; counties/common/import_writers.py:
  county_writer, recover_writer

## `load_brazoria_gis`

- **Needs:** The active BrazoriaPropertySnapshot must be Partial, which normally means load_brazoria_cad
  published last. Otherwise it refuses, so it cannot refresh the parcel layer of a Completed snapshot; use
  refresh_brazoria_annual for that.
- **Year:** --year; the default is the tax_year of the active snapshot, not the newest year in
  PropertyAccount as the help says. Any other year is refused. The parcel layer has no tax year: BCAD's
  current one is used, and coordinate_source_year holds the year of the layer's date.
- **Files:** Downloads by itself. A zip on disk is reused only if it is known to be BCAD's current file,
  otherwise it is replaced without --force; --force always downloads. --skip-download uses the zip on
  disk. The zip is always extracted again; only --skip-extract reads an existing folder: gis/(year of the
  zip's date), or gis/(tax year) when there is no zip. --dry-run still downloads and extracts, but writes
  no property rows.
- **Replaces:** It deletes no property rows. In PropertyAccount of the active tax_year it updates
  latitude, longitude, coordinate_source, coordinate_source_year, situs_state and state_class of matched
  accounts; state_class changes only if the layer has a code, and situs_address only if it was blank. A
  matched account without a usable point gets no coordinates. It adds a new active Completed snapshot and
  deactivates the Partial one. Values, exemptions, history and rates are untouched.
- **Publishes:** Through a candidate, cut over in one transaction. It normally awaits review, because the
  Partial data had no comparables to compare with. An operator approves and then applies it in Django
  admin.
- **After a failure:** The Partial data stays published and any candidate is blocked. Fix the cause and
  run it again; after a hard kill, the next import is refused with "Recovery required" until the county
  writer is recovered in Django admin.
- **Decided in:** counties/brazoria/property_import.py: BrazoriaPropertyImport._run_gis_recovery,
  _preview, _publish, outcome_populations; counties/brazoria/parcel_layer.py: ParcelLayerStage.prepare,
  _load, inspect_parcel_layer; counties/brazoria/portal.py: offered_parcel_layer, fetch_pcloud_file,
  extract_zip; counties/common/import_coverage.py: compare_coverage; counties/common/import_review.py:
  authorize_publication; counties/common/import_writers.py: county_writer, recover_writer

## `import_brazoria_tax_rates`

- **Needs:** Nothing has to be loaded first. It needs a workbook in xlsx format with CODE and TAX ENTITY
  headers, exactly one rate column whose heading names the year, and a rate above 0 for at least one unit;
  otherwise it refuses and the stored rates stay. One rate that is negative or 100% or more also refuses
  the whole workbook. A row with a rate and no code is skipped with a warning.
- **Year:** --year; the default is the newest year among BCAD's workbooks, not the published property
  year. A year not posted, or with several workbooks to choose from, is refused. If BCAD's list could not
  be read in full, the default is refused too, so pass --year (and --url if that year was not found).
  --url names a workbook directly and requires --year.
- **Files:** Always downloads the workbook, also with --dry-run; there is no option to reuse a file, skip
  the download or force it. A real run keeps a copy in the operation's own .imports folder under the
  Brazoria downloads. No zip or extracted folder is used.
- **Replaces:** In TaxUnitRate, county="brazoria" and the target tax_year only: units with a rate are
  created or updated, and every other row of that year is deleted. That includes units that are blank,
  zero, "Will not Collect", unreadable, without a code or absent from the workbook. No other table or year
  changes.
- **Publishes:** Directly on the live rows, without a candidate or review, in one transaction. Rates for
  the published year change the site's tax estimates at once.
- **After a failure:** The rates stored before stay as they were; a kept copy of the workbook may remain.
  Fix the cause or pass --url with --year, and run it again; for a workbook without any adopted rate, look
  first whether a skipped row has one, which means that the layout may have changed; otherwise run it again
  when BCAD has posted one with adopted rates. After a hard kill, the next import is refused
  with "Recovery required" until the county writer is recovered in Django admin.
- **Decided in:** counties/brazoria/management/commands/import_brazoria_tax_rates.py: Command._handle,
  _rate_column; counties/brazoria/portal.py: offered_rate_workbooks, select_rate_workbook, fetch_bytes;
  counties/common/import_writers.py: fenced_write, county_writer, recover_writer

## `import_brazoria_assessment_history`

- **Needs:** Nothing has to be loaded first. It loads every account in a year's file, also those without a
  published home, so it can run before or after a property import. Do not run it while a
  candidate waits: new history of the candidate's year can make it impossible to approve or apply.
- **Year:** --start-year, --end-year and --years (by default 5 years, the end year included). The default
  end year is the tax_year of the active snapshot, and only without one the newest year BCAD offers,
  although the help says the newest; with --skip-download and no active snapshot, --end-year is required.
  A year not posted, or with more than one full roll, is recorded as unavailable unless it has an earlier
  good load, which stays; the command goes on and exits normally. If BCAD's page cannot be read, it
  refuses without --end-year; with it, it handles every requested year that way and exits normally.
- **Files:** Downloads each year's certified roll by itself. A zip on disk is reused, with a warning if
  BCAD offers another; --force downloads again and --skip-download uses zips on disk. Zips are always
  extracted again; only --skip-extract reads existing extracted folders, and their entity file must match
  the zip on disk, which must be there. A year's extracted folder is removed before the next year is
  extracted, also when the year was refused or the command fails. --keep-extracted keeps it unless the
  extraction failed, and --skip-extract removes nothing. --dry-run downloads no zip and checks only those
  on disk.
- **Replaces:** For each good year, all AssessmentHistory rows of that tax_year and county="brazoria" are
  replaced, and its BrazoriaHistoricalCoverage row becomes available. A year whose extracted files were
  refused (entity file missing, unreadable or failing a check) loses its rows and becomes unavailable. A
  year whose file could not be obtained or extracted keeps an earlier good load. PropertyAccount,
  exemptions, coordinates and rates are untouched.
- **Publishes:** Directly on the live rows, without a candidate or review, in one transaction per year.
- **After a failure:** Years already finished stay changed and later years keep their old rows, so new and
  old years can show side by side. Run it again; each year is replaced whole. A normal exit does not mean
  every year loaded: read the warnings, or year_outcomes in the evidence of the operation: loaded,
  not_offered, offered_several_times or failed. After a hard kill, the next import is refused until the
  county writer is recovered in Django admin.
- **Decided in:** counties/brazoria/management/commands/import_brazoria_assessment_history.py:
  Command._handle, _list_archives, _source_roots, _unpacked;
  counties/brazoria/history_year.py: examine, settle, _store, _refuse, ACQUISITION_FAILURE_CATEGORIES;
  counties/brazoria/portal.py: fetch_pcloud_file, extract_zip; counties/brazoria/source_validation.py:
  came_from_archive; counties/common/import_writers.py: county_writer, recover_writer
