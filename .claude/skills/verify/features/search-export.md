# Search export

After a search, the user clicks "Export All Results to CSV" and downloads the matching rows
of every page, up to 50,000 (`EXPORT_CSV_MAX_ROWS`). Above that, for a search that the export accepts,
the page says that the export will be cut. A search that the export refuses as too broad has no link: in
its place, the page says what an export needs.

## Sub-features

- `export-csv`: the export link carries the current search and returns `text/csv` with one row
  per result, up to 50,000, in the order of the page.
- `export-limit`: above 50,000 results, for a search that the export accepts, the button reads
  "Export First 50,000 Results to CSV", and a line below it gives the total and suggests a narrower
  search. A search that `export-guard` refuses gets neither. The CSV itself says nothing.
- `export-guard`: an export without meaningful criteria returns 400 with an explanation. The results of
  such a search have no export link. In its place the page says "To export, narrow the search: enter a
  whole 5-digit ZIP code, or at least 3 characters, not counting spaces, in one of the other search
  fields."

## How to get to it (user POV)

- Run a search (see [property search](./property-search.md)). Below the results table, click
  `Export All Results to CSV`.
- The link appears only when there are results and the search is one that the export accepts
  (`export-guard`). Its text can change above 50,000 results (`export-limit`).

## Driving it with Playwright MCP

Preconditions:

- `verify.sh doctor` exits 0.
- A Harris search for Street Name `Golden` is showing (9 results).

- **Find the link.** `browser_snapshot`. A link named "Export All Results to CSV" points at
  `/export/?...street_name=Golden...`. Record its URL in the evidence; that URL is what the
  user's click requests.
- **Download.** Fetch that exact URL:
  `curl -s -D "$dir/export.headers" -o "$dir/export.csv" "http://127.0.0.1:18020<link url>"`.
  The headers show `200` and `Content-Type: text/csv`. The CSV header row starts with
  `Account Number,Owner Name,Street Number,Street Name,Zip Code,Assessed Value`. There are 9
  data rows, with no `HX0000000002` or `HX0000000003`.
- **Brazos.** Repeat from a Brazos search for Owner Name `Owner`. The link points at
  `/brazos/export/?...` and returns `text/csv` with 9 rows.
- **Brazoria.** Repeat from a Brazoria search for Address `MAIN ST`. The link points at
  `/brazoria/export/?...` and returns `text/csv` with 6 rows.
- **Limit.** The 9-row seed is far below it. Add 49,992 copies of the subject to the instance, so
  that the same search finds 50,001:

  ```bash
  .claude/skills/verify/scripts/verify.sh exec python manage.py shell -c "
  from counties.harris.models import PropertyRecord
  home = PropertyRecord.objects.get(account_number='HT0000000001')
  def copy(number):
      home.pk, home.account_number = None, f'BULK{number:08d}'
      return PropertyRecord(**{f.attname: getattr(home, f.attname) for f in home._meta.concrete_fields})
  PropertyRecord.objects.bulk_create((copy(n) for n in range(49992)), batch_size=5000)"
  ```

  Search again. The button reads "Export First 50,000 Results to CSV", and the line below it
  "50,001 properties match, but an export holds only 50,000. Narrow the search to get a complete
  file." The CSV has 50,000 data rows. `verify.sh down` removes the copies.
- **Guard.** `curl -s -w '%{http_code}' http://127.0.0.1:18020/brazos/export/` returns `400`
  with body "Export requires meaningful search criteria: a 5-digit ZIP code or at least 3
  non-space characters in a text filter." A Brazos search for Owner Name `Ow` finds the 9 homes of
  `Owner`, shows the sentence of `export-guard` in place of the link, and
  `/brazos/export/?owner_name=Ow` returns `400` too.

## Gotchas

- The page names the limit; the CSV has no row that says it was cut, because spreadsheets and
  scripts read it as data.
- Playwright MCP does not save downloads to a path you choose. Read the link URL from the
  snapshot and fetch it with curl; that is the same request the click makes.
- The export is wired per county by `CountyProfile.supports_search_export`. If a county turns it
  off, its `export/` route disappears (404), and the page should show neither the link nor the sentence that
  can stand in its place.
