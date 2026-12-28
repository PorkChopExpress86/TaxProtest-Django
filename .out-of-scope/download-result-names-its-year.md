# A `DownloadResult` that says which year's file it fetched

`DownloadManager` can fetch the file of the year asked for or, after a 404, that of the year before or, for
the parcels, one with no year in its address. Its `DownloadResult` holds the address that it used, but not
the year. The Harris import orchestrator and `load_gis_data` compare that address with the address of a year
to find it out.

## Why this is out of scope

For every address in the HCAD source catalog both callers store the right year, or none for a file without
one, so the change would fix nothing.

Both comparisons end in stored evidence, which ADR-0024 treats as a contract. That is a risk to take for
a fault, not for a few shorter lines.

What would change this decision: a third caller that needs the year, or a stored year that is wrong
because of the comparison.

## Prior requests

- #555: "DownloadResult should say which year's file it fetched, so that its callers need not compare
  addresses"
