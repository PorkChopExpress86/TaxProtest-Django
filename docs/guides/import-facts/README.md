# What each import command does

For whoever writes a ticket, builds an import, or runs one by hand: what each command needs, which year it
takes, when it reuses a file, what it replaces, how it publishes and what a failure leaves. One file for each
county: [Harris](harris.md), [Brazos](brazos.md), [Brazoria](brazoria.md). For how to run them, see
[DATABASE.md](../DATABASE.md) and [BRAZORIA.md](../BRAZORIA.md).

The code decides. Check a sentence that your change relies on against the functions under "Decided in". A
change that makes a sentence here false corrects it in the same pull request.

## Where the counties differ

| Question | Harris | Brazos | Brazoria |
|---|---|---|---|
| Year of a property import when none is given | `ETL_DATA_YEAR`, then the calendar year | Newest certified export on BCAD's page | Newest full certified roll on BCAD's portal |
| The year is not posted yet | Downloads the year before, then refuses it | Refused before the download | Refused before the download |
| Year of the map data | Of the year, or a file without a year, accepted as unconfirmed | Must be the year of the property data | Has no tax year; the current one is used |
| Property or history zip already on disk | Kept when size and time match the source | Reused, with a warning when it is not known to match | Reused, with a warning when BCAD offers another |
| Map data alone | `load_gis_data`: at once, on the published rows | `load_brazos_gis`: only over a Partial snapshot, usually awaits review | `load_brazoria_gis`: only over a Partial snapshot, usually awaits review |
| Rows that a property import replaces | All rows, whatever their year, but not the exemptions | The rows of its tax year, with its exemptions | The rows of its tax year, with its exemptions |
| Year of the tax rates | `--tax-year` is required, and nothing checks it | The year in the page's heading | Newest workbook |
| Rates that the source no longer lists | Deleted | Kept; one listed only as 0 is deleted | Deleted |
| Accounts in the history | Every account in the files | Only accounts that are loaded, unless `--all-accounts` | Only accounts that are loaded, unless `--all-accounts` |
| Transaction of the history | One for all years | One for each year | One for each year |

## True of all three

- Rates and history go straight onto the published rows; no candidate holds them.
- A property import whose candidate awaits review or is blocked by its comparison still exits with 0. Read its
  output.
- An import starts from the files that the last usable import kept; a file that changed in the base folder
  since then wins. Usable is an import that ended without an error, or that failed only after its candidate was
  complete, such as in the publication step. One whose candidate is blocked, rejected or superseded is not,
  except an incomplete Harris load under --allow-partial: its candidate is blocked, but its files count until
  that candidate is rejected. [The database guide](../DATABASE.md) names one more exception, for
  `enrich_brazos_coordinates --apply`. A recovery counts from when its candidate is published.
  `_reusable_operations` in `counties/common/import_source_selection.py` decides.
- After a kill, the next import can be refused with "Recovery required" until an operator recovers the county
  writer in Django admin.
