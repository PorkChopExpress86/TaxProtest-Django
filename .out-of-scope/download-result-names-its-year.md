# A `DownloadResult` that says which year's file it fetched

`DownloadManager` can fetch the file of the year asked for or, after a 404, that of the year before. Its
`DownloadResult` holds the address that it used, but not the year. The Harris import orchestrator and
`load_gis_data` compare that address with the address of a year to find it out.

## Why this is out of scope

Both callers store the right year today, so the change would fix nothing.

They also need different answers. The orchestrator stores whichever year the address belongs to. For
`load_gis_data` only the address of the current year confirms the year of a parcel layer, and the year
stays unknown for any other, such as one given with `--url`. A year in the result would leave that rule
in the command.

Both comparisons end in stored evidence, which ADR-0024 treats as a contract. That is a risk to take for
a fault, not for a few shorter lines.

What would change this decision: a third caller that needs the year, or a stored year that is wrong
because of the comparison.

## Prior requests

- #555: "DownloadResult should say which year's file it fetched, so that its callers need not compare
  addresses"
