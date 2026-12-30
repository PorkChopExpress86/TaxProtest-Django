# Comparables

From a search result, the user opens "Similar" to see the subject property's details and a
ranked table of comparable properties, with match scores, distances and score breakdowns. They
can widen or narrow the search with radius, minimum score and result-count settings.

## Sub-features

- `comps-ranking`: comparables are sorted by match score, best first, with ties broken by
  distance, then value per square foot, then account key.
- `comps-exclusion`: candidates that are too small, out of radius, below the minimum score, or
  ineligible do not appear.
- `comps-closest`: when the search finds no comparable, up to three homes appear anyway, under
  "Closest Matches" with a notice and without a recommendation or a percentile.
- `comps-weak-evidence`: a verdict that rests on comparables with an average score below 50 has the
  warning "Weak evidence: these homes are poor matches…" under it. No seeded home shows it: it takes
  three such weak comparables and a low "Min Match Score".
- `comps-settings`: "Search Radius", "Min Match Score" and "Max Results" with "Update Search"
  re-run the query. A value outside the lists, from the address, is shown as an extra selected option
  and survives a change of another setting.
- `comps-score-details`: each row has an expandable "Score Details" breakdown.
- `comps-history-notice`: above the assessment history, the notice the
  [protest report](./protest-report.md) prints about it: no history, gaps, or a difference from the
  property values.
- `comps-not-found`: an unknown key returns 404.

## How to get to it (user POV)

- Click "Similar" on a search result row: `/similar/<account>/` for Harris,
  `/brazos/similar/<prop_id>/` for Brazos, `/brazoria/similar/<prop_id>/` for Brazoria.
- On the page, "Back to Search" returns to the county search, and "⚖ Protest Analysis" opens
  the [protest report](./protest-report.md).

## Driving it with Playwright MCP

Preconditions:

- `verify.sh doctor` exits 0.
- Arrive from a Harris search for `Golden` by clicking the `HT0000000001` row's "Similar" link.

- **Subject.** The page title is "Similar Properties – 001 Golden St". Heading "Finding
  Properties Similar To:" is followed by heading "001 Golden St".
- **Ranking.** Under heading "Similar Properties Found", the paragraph reads "5 matching
  properties sorted by match score (best match first)". After the "YOUR PROPERTY" row, the rows
  are in this order:
  - `97.2 Best match` (Owner HC0000000001)
  - `81.7 Highly similar` (HC0000000005)
  - `81.1 Highly similar` (HC0000000003)
  - `81.1 Highly similar` (HC0000000004)
  - `54.6 Good match` (HC0000000002)
- **District.** The last line above the site footer names the source in full: "This page uses Harris
  County Appraisal District (HCAD) data." The Brazos and Brazoria pages name their own district, and so
  do the pages of a property without coordinates.
- **Exclusion.** No row for `HC0000000006`, `HX0000000001`, `HX0000000002`, `HX0000000003` or
  `HX0000000004`.
- **Settings.** `browser_select_option` on `role=combobox[name="Min Match Score"]` with `70+`,
  then `browser_click` with target `role=button[name="Update Search"]`. The URL carries
  `min_score=70` and 4 comparables remain; `HC0000000002` (54.6) is gone.
  Then open `/similar/HT0000000001/?max_distance=50`: "Search Radius" shows "50 miles". Change only "Min
  Match Score" and update: the URL still carries `max_distance=50`.
- **Closest matches.** Open `/similar/HT0000000001/?min_score=99`. The page says "No comparable meets
  both the search limits and the minimum score of 99. The closest matches are shown instead." The heading is "Closest Matches", the
  rows are 97.2, 81.7 and 81.1, each labelled "Closest match", and there is no verdict and no percentile.
  Under "Not Enough Data for Recommendation" the advice is to expand the search radius or to
  lower the minimum score, because a search at 10 gives a verdict. With `&max_distance=25` it is only to
  lower the minimum score.
- **Score details.** `browser_click` on the first row's "Score Details". The breakdown shows
  per-factor scores such as "Living Area" and "Distance".
- **History notice.** Under the subject card, the page shows "Assessment history unavailable.
  Qualified property evidence remains available.", although Harris has no history card. After
  `verify.sh seed-history` the notice is the report's; see "History" there.
- **Brazos.** From a Brazos search for `Owner`, click the `BT0000000001` row's "Similar". The
  heading shows "4 matching properties sorted…", and the first comparable is `BC0000000001`.
- **Brazoria.** From a Brazoria search for the Address `MAIN ST`, click the `000000010013` row's "Similar".
  The page shows "3 matching properties sorted…": `000000020001` to `000000020003` at 101, 102 and 103
  MAIN ST, each `99.2 Best match`. 200 MAIN ST (outside the radius) and 201 MAIN ST (no coordinates) have no
  row. The verdict is "Recommend protesting".
- **Not found.** `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18020/similar/NOPE/`
  returns `404`.

## Gotchas

- The 81.1 tie between `HC0000000003` and `HC0000000004` is deliberate. Their order shows the
  account-key tie-break, so a swapped order is a regression.
- The "Borderline – depends on other factors" verdict on the subject card comes from the seeded
  values; it is not an error state.
- The protest page applies its own default minimum score of 70, so it lists fewer comparables
  than this page does at its default of 30+.
